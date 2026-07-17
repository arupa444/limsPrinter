#!/usr/bin/env python3
"""
Virtual Cloud Printer - job uploader.

This script is launched by the mfilemon / clawmon print-port monitor for every
print job that is sent to one of our virtual printers.

The port monitor calls us (see setup.ps1, the registry "UserCommand" value) as:

    pythonw.exe upload.py  "<ps_file>"  "<job_id>"  "<printer_name>"  "<document_name>"

Flow for one job:
    1. mfilemon has already written the raw PostScript of the job to <ps_file>.
    2. We convert that PostScript to a PDF using Ghostscript.
    3. We look up which HTTPS URL belongs to <printer_name> in config.json.
    4. We POST the PDF (multipart/form-data) to that URL together with the
       document name.
    5. On success we delete the temp files; on failure we keep the PDF under
       .\\failed\\ so nothing is ever lost.

Everything is wrapped so the script NEVER raises out to the spooler and always
leaves a trace in log.txt next to this file. It uses only the Python standard
library, so the virtual-env created by `uv` needs no extra packages.
"""

import sys
import os
import io
import re
import json
import time
import uuid
import ssl
import subprocess
import traceback
import urllib.request
import urllib.error
from datetime import datetime

# --------------------------------------------------------------------------- #
# Paths (everything lives next to this file, in %ProgramData%\VirtualCloudPrinter)
# --------------------------------------------------------------------------- #
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOG_PATH = os.path.join(BASE_DIR, "log.txt")
FAILED_DIR = os.path.join(BASE_DIR, "failed")
IDS_DIR = os.path.join(BASE_DIR, "ids")  # per-user pending id written by set-id.bat


def log(message):
    """Append a timestamped line to log.txt (best-effort, never throws)."""
    line = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message)
    try:
        with io.open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass
    # Also print for the case where a console python.exe is used for debugging.
    try:
        print(line)
    except Exception:
        pass


def load_config():
    # utf-8-sig transparently strips a UTF-8 BOM if one is present (Windows
    # PowerShell tools often add one) and still reads BOM-less files fine.
    with io.open(CONFIG_PATH, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def sanitize_userfile(name):
    """Map a Windows user name to a safe filename stem (must match set-id.ps1)."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", name or "")


def read_pending_fields(user_name):
    """Return (registration_id, test) pre-set by the user via set-id.bat /
    print-register.bat, or (None, None).

    The values live in ids\\<user>.id as JSON {"id": ..., "test": ..., "once": bool}
    (legacy files without "test" still work). If marked 'apply to the next print
    only', the file is consumed (deleted) here.
    """
    if not user_name:
        return None, None
    path = os.path.join(IDS_DIR, sanitize_userfile(user_name) + ".id")
    if not os.path.isfile(path):
        return None, None
    try:
        with io.open(path, "r", encoding="utf-8-sig") as fh:
            raw = fh.read().strip()
    except Exception:
        return None, None
    if not raw:
        return None, None
    reg_id, test, once = raw, None, False
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            reg_id = str(obj.get("id", "")).strip()
            test = str(obj.get("test", "")).strip() or None
            once = bool(obj.get("once", False))
    except Exception:
        pass  # not JSON -> treat the whole file as the id (sticky)
    if not reg_id and not test:
        return None, None
    if once:
        try:
            os.remove(path)
        except Exception:
            pass
    return (reg_id or None), test


def prompt_registration_in_user_session(out_file, doc_name, tests_url="",
                                         cache_file="", timeout_sec=120):
    """Pop the Test + registration-number dialog on the interactive user's screen
    and return {"id": ..., "test": ...} (missing keys = not provided), or None.

    upload.py runs as SYSTEM in session 0, so it cannot show UI directly - it must
    launch the prompt INTO the active console session with the user's token
    (WTSQueryUserToken + CreateProcessAsUser). This is entirely best-effort: if
    there is no interactive session, any Win32 call fails, the user skips, or the
    dialog exceeds the timeout, it returns None and NEVER raises - so a print is
    never blocked or lost by this feature.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        a32 = ctypes.WinDLL("advapi32", use_last_error=True)
        w32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        env_api = ctypes.WinDLL("userenv", use_last_error=True)

        class STARTUPINFO(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                        ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                        ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

        # NB: WTSGetActiveConsoleSessionId lives in kernel32, NOT wtsapi32.
        k32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
        w32.WTSQueryUserToken.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        w32.WTSQueryUserToken.restype = wintypes.BOOL
        a32.DuplicateTokenEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                         ctypes.c_int, ctypes.c_int, ctypes.POINTER(wintypes.HANDLE)]
        a32.DuplicateTokenEx.restype = wintypes.BOOL
        env_api.CreateEnvironmentBlock.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.BOOL]
        env_api.CreateEnvironmentBlock.restype = wintypes.BOOL
        env_api.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
        a32.CreateProcessAsUserW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR,
                                             ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD,
                                             ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(STARTUPINFO),
                                             ctypes.POINTER(PROCESS_INFORMATION)]
        a32.CreateProcessAsUserW.restype = wintypes.BOOL
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.GetCurrentProcess.restype = wintypes.HANDLE

        # WTSQueryUserToken needs SeTcbPrivilege and CreateProcessAsUser needs
        # SeAssignPrimaryTokenPrivilege + SeIncreaseQuotaPrivilege. SYSTEM holds
        # them but they are often present-but-DISABLED in the spooler's token, which
        # makes those calls fail (1314 ERROR_PRIVILEGE_NOT_HELD) - so enable them.
        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

        class LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

        class TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Privileges", LUID_AND_ATTRIBUTES * 1)]

        a32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        a32.OpenProcessToken.restype = wintypes.BOOL
        a32.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(LUID)]
        a32.LookupPrivilegeValueW.restype = wintypes.BOOL
        a32.AdjustTokenPrivileges.argtypes = [wintypes.HANDLE, wintypes.BOOL,
                                              ctypes.POINTER(TOKEN_PRIVILEGES), wintypes.DWORD,
                                              ctypes.c_void_p, ctypes.c_void_p]
        a32.AdjustTokenPrivileges.restype = wintypes.BOOL

        def _enable_privileges(names):
            TOKEN_ADJUST_PRIVILEGES, TOKEN_QUERY, SE_PRIVILEGE_ENABLED = 0x20, 0x8, 0x2
            htok = wintypes.HANDLE()
            if not a32.OpenProcessToken(k32.GetCurrentProcess(),
                                        TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, ctypes.byref(htok)):
                return
            try:
                for nm in names:
                    luid = LUID()
                    if not a32.LookupPrivilegeValueW(None, nm, ctypes.byref(luid)):
                        continue
                    tp = TOKEN_PRIVILEGES()
                    tp.PrivilegeCount = 1
                    tp.Privileges[0].Luid = luid
                    tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
                    a32.AdjustTokenPrivileges(htok, False, ctypes.byref(tp), 0, None, None)
            finally:
                k32.CloseHandle(htok)

        _enable_privileges(["SeTcbPrivilege", "SeAssignPrimaryTokenPrivilege",
                            "SeIncreaseQuotaPrivilege"])

        INVALID_SESSION = 0xFFFFFFFF
        session_id = k32.WTSGetActiveConsoleSessionId()
        if session_id == INVALID_SESSION:
            log("Registration prompt: no interactive session; skipping.")
            return None

        user_tok = wintypes.HANDLE()
        if not w32.WTSQueryUserToken(session_id, ctypes.byref(user_tok)):
            log("Registration prompt: WTSQueryUserToken failed (%d)." % ctypes.get_last_error())
            return None

        primary = wintypes.HANDLE()
        env_block = ctypes.c_void_p()
        try:
            TOKEN_ALL_ACCESS = 0xF01FF
            SecurityImpersonation, TokenPrimary = 2, 1
            if not a32.DuplicateTokenEx(user_tok, TOKEN_ALL_ACCESS, None,
                                        SecurityImpersonation, TokenPrimary, ctypes.byref(primary)):
                log("Registration prompt: DuplicateTokenEx failed (%d)." % ctypes.get_last_error())
                return None
            env_api.CreateEnvironmentBlock(ctypes.byref(env_block), primary, False)

            ps_exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                                  "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
            script = os.path.join(BASE_DIR, "prompt-id.ps1")
            safe_doc = (doc_name or "").replace('"', "'")
            cmdline = ('"%s" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden '
                       '-File "%s" -OutFile "%s" -DocName "%s" -TestsUrl "%s" '
                       '-CacheFile "%s"'
                       % (ps_exe, script, out_file, safe_doc, tests_url or "",
                          cache_file or ""))
            cmd_buf = ctypes.create_unicode_buffer(cmdline)

            si = STARTUPINFO()
            si.cb = ctypes.sizeof(si)
            si.lpDesktop = "winsta0\\default"
            pi = PROCESS_INFORMATION()
            CREATE_UNICODE_ENVIRONMENT, CREATE_NO_WINDOW = 0x00000400, 0x08000000
            ok = a32.CreateProcessAsUserW(primary, None, cmd_buf, None, None, False,
                                          CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW,
                                          env_block, BASE_DIR, ctypes.byref(si), ctypes.byref(pi))
            if not ok:
                log("Registration prompt: CreateProcessAsUser failed (%d)." % ctypes.get_last_error())
                return None
            log("Registration prompt: launched dialog in session %d (pid %d); waiting."
                % (session_id, pi.dwProcessId))
            try:
                k32.WaitForSingleObject(pi.hProcess, int(timeout_sec * 1000))
            finally:
                k32.CloseHandle(pi.hThread)
                k32.CloseHandle(pi.hProcess)
        finally:
            if env_block:
                env_api.DestroyEnvironmentBlock(env_block)
            if primary:
                k32.CloseHandle(primary)
            k32.CloseHandle(user_tok)
    except Exception as exc:
        log("Registration prompt error (ignored): %s" % exc)
        return None

    # Read whatever the dialog wrote (JSON {"id": ..., "test": ...}); consume it.
    try:
        if os.path.isfile(out_file):
            with io.open(out_file, "r", encoding="utf-8-sig") as fh:
                raw = fh.read().strip()
            try:
                os.remove(out_file)
            except Exception:
                pass
            if raw:
                try:
                    obj = json.loads(raw)
                    if not isinstance(obj, dict):
                        obj = {"id": str(obj)}
                except Exception:
                    obj = {"id": raw}
                return obj
    except Exception:
        pass
    return None


def get_job_fields(config, user_name, job_id, doc_name):
    """Resolve (registration_number, test) for this job: prompt the user at print
    time if enabled, filling any still-missing field from a value pre-set via
    set-id/print-register. Either element may be None (job then goes 'pending'
    on the hub - never blocked, never lost)."""
    reg_id, test = None, None
    if config.get("prompt_registration", True):
        stem = sanitize_userfile(user_name) or "user"
        out_file = os.path.join(IDS_DIR, "%s.%s.prompt" % (stem, job_id or "job"))
        hub = (config.get("hub_base_url", "") or "").rstrip("/")
        answer = prompt_registration_in_user_session(
            out_file, doc_name,
            tests_url=(hub + "/tests") if hub else "",
            cache_file=os.path.join(IDS_DIR, "tests-cache.json"))
        if answer:
            reg_id = str(answer.get("id", "")).strip() or None
            test = str(answer.get("test", "")).strip() or None
    if not reg_id or not test:
        pre_id, pre_test = read_pending_fields(user_name)
        reg_id = reg_id or pre_id
        test = test or pre_test
    return reg_id, test


def refresh_tests_cache(config):
    """Best-effort: fetch the hub's shared Test list and cache it under ids\\ so
    the print dialog still has a dropdown when the hub is briefly unreachable.
    Never raises; runs after the upload so it cannot delay the job."""
    hub = (config.get("hub_base_url", "") or "").rstrip("/")
    if not hub:
        return
    try:
        with urllib.request.urlopen(hub + "/tests", timeout=3) as resp:
            raw = resp.read().decode("utf-8", "replace")
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("tests"), list):
            cache = os.path.join(IDS_DIR, "tests-cache.json")
            with io.open(cache, "w", encoding="utf-8") as fh:
                json.dump({"tests": obj["tests"]}, fh)
    except Exception as exc:
        log("Test-list cache refresh skipped: %s" % exc)


def sanitize_filename(name, default="document"):
    """Make a string safe to use as an upload filename and ensure a .pdf suffix."""
    if not name:
        name = default
    # Strip characters that are illegal in Windows filenames / HTTP headers.
    bad = '<>:"/\\|?*\r\n\t'
    cleaned = "".join(ch for ch in name if ch not in bad).strip()
    if not cleaned:
        cleaned = default
    # Trim absurd lengths.
    cleaned = cleaned[:180]
    if not cleaned.lower().endswith(".pdf"):
        cleaned += ".pdf"
    return cleaned


def _version_key(name):
    """Sort key that orders 'gs10.03.1' above 'gs9.55' (numeric, not lexicographic)."""
    nums = re.findall(r"\d+", name)
    return [int(x) for x in nums] if nums else [0]


def find_ghostscript(config):
    """Return a usable Ghostscript console executable path, or None."""
    # 1. Explicit path from config.
    gs = (config.get("ghostscript_path") or "").strip()
    if gs and os.path.isfile(gs):
        return gs
    # 2. Search the usual install locations (highest version first).
    for root in (
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    ):
        gs_root = os.path.join(root, "gs")
        if os.path.isdir(gs_root):
            for ver in sorted(os.listdir(gs_root), key=_version_key, reverse=True):
                for exe in ("gswin64c.exe", "gswin32c.exe"):
                    p = os.path.join(gs_root, ver, "bin", exe)
                    if os.path.isfile(p):
                        return p
    # 3. Rely on PATH (no console window, bounded).
    creationflags = 0x08000000 if os.name == "nt" else 0
    for exe in ("gswin64c.exe", "gswin32c.exe", "gs"):
        try:
            subprocess.run(
                [exe, "--version"],
                capture_output=True,
                check=True,
                timeout=15,
                creationflags=creationflags,
            )
            return exe
        except Exception:
            continue
    return None


# Environment variable that overrides the config passphrase. Must be a MACHINE
# (system) variable so the SYSTEM print process can see it, and the spooler must
# be restarted after setting it (fix-queue.bat does that).
PDF_PASSWORD_ENV = "VCP_PDF_PASSWORD"


def get_pdf_password(config):
    """Return the PDF encryption passphrase, or None if encryption is off.

    Enabled by `pdf_encryption.enabled` in config.json. The passphrase comes from
    the VCP_PDF_PASSWORD machine env var (preferred) or `pdf_encryption.password`.
    If encryption is enabled but no passphrase is available we RAISE, so the job is
    preserved in failed\\ rather than uploaded in the clear (fail closed).
    """
    enc = config.get("pdf_encryption") or {}
    env_pw = (os.environ.get(PDF_PASSWORD_ENV) or "").strip()
    # Encryption is ON if the config flag is set OR the env var is present - so
    # setting the VCP_PDF_PASSWORD machine env var alone enables it (no config edit).
    if not enc.get("enabled") and not env_pw:
        return None
    pw = env_pw or str(enc.get("password") or "").strip()
    if not pw:
        raise RuntimeError(
            "PDF encryption is enabled but no passphrase is set (define the %s machine "
            "env var or pdf_encryption.password). Refusing to upload the document "
            "unencrypted." % PDF_PASSWORD_ENV
        )
    return pw


def convert_ps_to_pdf(gs_exe, ps_file, pdf_file):
    """Convert a PostScript file to PDF using Ghostscript. Raises on failure.
    Full quality - no downsampling. (Encryption is a separate qpdf step; Ghostscript
    pdfwrite only supports weak RC4, so we do not use it for encryption.)"""
    cmd = [
        gs_exe,
        "-dBATCH",
        "-dNOPAUSE",
        "-dSAFER",
        "-dQUIET",
        "-sDEVICE=pdfwrite",
        "-sOutputFile=" + pdf_file,
        ps_file,
    ]
    # CREATE_NO_WINDOW so nothing flashes when run from the spooler.
    creationflags = 0x08000000 if os.name == "nt" else 0
    result = subprocess.run(
        cmd, capture_output=True, creationflags=creationflags
    )
    if result.returncode != 0 or not os.path.isfile(pdf_file):
        raise RuntimeError(
            "Ghostscript failed (rc=%s): %s"
            % (result.returncode, result.stderr.decode("utf-8", "replace")[:500])
        )


def find_qpdf(config):
    """Locate the qpdf executable (for AES-256 PDF encryption). Order: config
    'qpdf_path', PATH, then the private copy under %ProgramData%\\...\\qpdf\\."""
    cfg = str((config or {}).get("qpdf_path") or "").strip()
    if cfg and os.path.isfile(cfg):
        return cfg
    creationflags = 0x08000000 if os.name == "nt" else 0
    exe_names = ("qpdf.exe", "qpdf") if os.name == "nt" else ("qpdf",)
    # bundled private copy first (deterministic), then PATH.
    for base in (os.path.join(BASE_DIR, "qpdf"),):
        if os.path.isdir(base):
            for root, _dirs, files in os.walk(base):
                for n in exe_names:
                    if n in files:
                        return os.path.join(root, n)
    for exe in exe_names:
        try:
            subprocess.run([exe, "--version"], capture_output=True, check=True,
                           timeout=15, creationflags=creationflags)
            return exe
        except Exception:
            continue
    return None


def encrypt_pdf(config, pdf_file, password):
    """Encrypt pdf_file IN PLACE with AES-256 using qpdf (lossless - no recompress).
    Raises if qpdf is unavailable or fails, so the caller can fail closed rather
    than upload an unencrypted document."""
    qpdf = find_qpdf(config)
    if not qpdf:
        raise RuntimeError(
            "PDF encryption is enabled but qpdf was not found. Re-run install.bat "
            "(it installs qpdf), or set 'qpdf_path' in config.json."
        )
    creationflags = 0x08000000 if os.name == "nt" else 0
    # qpdf --encrypt <user-pw> <owner-pw> 256 [restrictions] -- --replace-input <file>
    cmd = [qpdf, "--encrypt", password, password, "256", "--", "--replace-input", pdf_file]
    result = subprocess.run(cmd, capture_output=True, creationflags=creationflags)
    # qpdf exit code 3 = warnings (still succeeded); 0 = ok; 2 = error.
    if result.returncode not in (0, 3):
        raise RuntimeError(
            "qpdf encryption failed (rc=%s): %s"
            % (result.returncode, result.stderr.decode("utf-8", "replace")[:500])
        )


def build_multipart(fields, file_field, file_name, file_bytes, content_type):
    """Build a multipart/form-data body. Returns (body_bytes, content_type_header)."""
    boundary = "----VirtualCloudPrinter" + uuid.uuid4().hex
    crlf = b"\r\n"
    buf = io.BytesIO()

    for key, value in fields.items():
        buf.write(b"--" + boundary.encode() + crlf)
        buf.write(
            ('Content-Disposition: form-data; name="%s"' % key).encode("utf-8") + crlf
        )
        buf.write(crlf)
        buf.write(str(value).encode("utf-8") + crlf)

    buf.write(b"--" + boundary.encode() + crlf)
    buf.write(
        (
            'Content-Disposition: form-data; name="%s"; filename="%s"'
            % (file_field, file_name)
        ).encode("utf-8")
        + crlf
    )
    buf.write(("Content-Type: %s" % content_type).encode("utf-8") + crlf)
    buf.write(crlf)
    buf.write(file_bytes)
    buf.write(crlf)
    buf.write(b"--" + boundary.encode() + b"--" + crlf)

    return buf.getvalue(), "multipart/form-data; boundary=%s" % boundary


def post_pdf(config, printer_cfg, doc_name, pdf_bytes, upload_name):
    """POST the PDF to the printer's URL. Raises on non-2xx / network error."""
    url = printer_cfg.get("url", "").strip()
    if not url:
        raise RuntimeError("No URL configured for this printer.")

    docname_field = printer_cfg.get("docname_field", config.get("docname_field", "docname"))
    file_field = printer_cfg.get("file_field", config.get("file_field", "file"))

    fields = {}
    fields.update(config.get("extra_fields", {}) or {})
    fields.update(printer_cfg.get("extra_fields", {}) or {})
    fields[docname_field] = doc_name

    body, content_type = build_multipart(
        fields, file_field, upload_name, pdf_bytes, "application/pdf"
    )

    headers = {}
    headers.update(config.get("headers", {}) or {})
    headers.update(printer_cfg.get("headers", {}) or {})
    headers["Content-Type"] = content_type

    request = urllib.request.Request(url, data=body, headers=headers, method="POST")

    timeout = float(config.get("timeout_seconds", 60))
    verify_tls = bool(printer_cfg.get("verify_tls", config.get("verify_tls", True)))
    ctx = None
    if url.lower().startswith("https"):
        ctx = ssl.create_default_context()
        if not verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

    with urllib.request.urlopen(request, timeout=timeout, context=ctx) as resp:
        status = getattr(resp, "status", resp.getcode())
        preview = resp.read(500).decode("utf-8", "replace")
        if not (200 <= status < 300):
            raise RuntimeError("Server returned HTTP %s: %s" % (status, preview))
        return status, preview


def keep_failed(pdf_file, upload_name):
    r"""Copy the PDF into .\failed\ so a failed upload is never lost."""
    try:
        if not os.path.isdir(FAILED_DIR):
            os.makedirs(FAILED_DIR)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # Include a short random token so two failures in the same second with
        # the same document name cannot overwrite each other.
        dest = os.path.join(FAILED_DIR, "%s_%s_%s" % (stamp, uuid.uuid4().hex[:8], upload_name))
        if os.path.isfile(pdf_file):
            with open(pdf_file, "rb") as src, open(dest, "wb") as dst:
                dst.write(src.read())
            log("Saved un-uploaded PDF to %s" % dest)
    except Exception as exc:
        log("Could not save failed PDF: %s" % exc)


def main():
    # ---- parse the arguments handed to us by the port monitor ----
    args = sys.argv[1:]
    ps_file = args[0] if len(args) > 0 else ""
    job_id = args[1] if len(args) > 1 else ""
    printer_name = args[2] if len(args) > 2 else ""
    user_name = args[3] if len(args) > 3 else ""
    # The document name is the tail so titles with spaces survive even if the
    # monitor did not quote them. (user_name = %u is a single token before it.)
    doc_name = " ".join(args[4:]).strip() if len(args) > 4 else ""
    if not doc_name:
        doc_name = os.path.splitext(os.path.basename(ps_file or "document"))[0]

    log("---- job start ---- printer=%r doc=%r jobid=%r user=%r ps=%r"
        % (printer_name, doc_name, job_id, user_name, ps_file))

    pdf_file = None
    try:
        config = load_config()

        if not ps_file or not os.path.isfile(ps_file):
            raise RuntimeError("PostScript spool file not found: %r" % ps_file)

        # Which printer / URL? Match exactly first, then case/space-insensitively,
        # so a small mismatch between the Windows printer name and the config key
        # does not silently mis-route the job.
        printers = config.get("printers", {}) or {}
        printer_cfg = printers.get(printer_name)
        if printer_cfg is None:
            norm = {str(k).strip().casefold(): v for k, v in printers.items()}
            printer_cfg = norm.get((printer_name or "").strip().casefold())
            if printer_cfg is not None:
                log("Printer %r matched a config entry after normalization." % printer_name)
        if printer_cfg is None:
            # Fall back to a default URL if the printer is not explicitly listed.
            default_url = config.get("default_url", "").strip()
            if default_url:
                printer_cfg = {"url": default_url}
                log("WARNING: printer %r not found in config; falling back to default_url %r."
                    % (printer_name, default_url))
            else:
                raise RuntimeError(
                    "Printer %r is not configured and no default_url is set." % printer_name
                )

        # Ask the user for this job's Test + registration number NOW (before the
        # slow PS->PDF step) so the dialog appears promptly after they print. Falls
        # back to values pre-set via set-id/print-register. Best-effort - never
        # blocks the job beyond its own timeout.
        reg_id, test_name = get_job_fields(config, user_name, job_id, doc_name)

        # Convert PS -> PDF (optionally AES-256 encrypted, same pass = no quality
        # loss). Resolve the passphrase before conversion so an encryption-required
        # job with no passphrase fails closed (preserved, never uploaded in clear).
        gs_exe = find_ghostscript(config)
        if not gs_exe:
            raise RuntimeError("Ghostscript not found. Set 'ghostscript_path' in config.json.")
        pdf_password = get_pdf_password(config)
        pdf_file = os.path.splitext(ps_file)[0] + ".pdf"
        convert_ps_to_pdf(gs_exe, ps_file, pdf_file)
        log("Converted to PDF: %s (%d bytes)" % (pdf_file, os.path.getsize(pdf_file)))
        if pdf_password:
            # AES-256 encrypt in place (lossless) before it is read/uploaded.
            encrypt_pdf(config, pdf_file, pdf_password)
            log("Encrypted PDF with AES-256 (qpdf): %s (%d bytes)"
                % (pdf_file, os.path.getsize(pdf_file)))

        with open(pdf_file, "rb") as fh:
            pdf_bytes = fh.read()

        upload_name = sanitize_filename(doc_name)

        # Attach the job metadata the hub routes/archives by. Missing Test/Reg#
        # simply means the hub holds the document as 'pending' - never an error.
        printer_cfg = dict(printer_cfg)
        ef = dict(printer_cfg.get("extra_fields") or {})
        if reg_id:
            reg_field = config.get("registration_field", "registration_number")
            ef[reg_field] = reg_id
            log("Attached %s=%r." % (reg_field, reg_id))
        if test_name:
            ef["test"] = test_name
            log("Attached test=%r." % test_name)
        ef["device_name"] = config.get("device_name", "")
        ef["printed_by"] = user_name
        ef["printer"] = printer_name
        ef["job_id"] = job_id
        printer_cfg["extra_fields"] = ef

        # Upload, with retries. Clamp so retry_count <= 0 still means one attempt.
        retries = max(0, int(config.get("retry_count", 2)))
        delay = float(config.get("retry_delay_seconds", 3))
        success = False
        for attempt in range(1, retries + 2):
            try:
                status, preview = post_pdf(
                    config, printer_cfg, doc_name, pdf_bytes, upload_name
                )
                log("Upload OK (HTTP %s) on attempt %d -> %s"
                    % (status, attempt, printer_cfg.get("url")))
                success = True
                break
            except Exception as exc:
                log("Upload attempt %d failed: %s" % (attempt, exc))
                if attempt <= retries:
                    time.sleep(delay)

        if not success:
            # Preserve the PDF so the job is never lost, then clean the spool copies.
            keep_failed(pdf_file, upload_name)
        else:
            # Keep the local Test-dropdown cache fresh for the next print dialog.
            refresh_tests_cache(config)

        # Remove the temporary spool files (the PDF is preserved in .\failed\ on
        # failure; only delete the .ps once we have a PDF so a conversion failure
        # leaves the PostScript behind for debugging).
        for path in (ps_file, pdf_file):
            try:
                if path and os.path.isfile(path):
                    os.remove(path)
            except Exception:
                pass
        log("---- job %s ----" % ("done" if success else "FAILED (preserved in failed/)"))

    except Exception as exc:
        # Never propagate to the spooler. On a hard error (e.g. Ghostscript
        # failed) the .ps is intentionally left in spool\ for debugging.
        log("ERROR: %s" % exc)
        log(traceback.format_exc())


if __name__ == "__main__":
    main()
