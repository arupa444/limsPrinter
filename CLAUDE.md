# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Windows **virtual printer** toolkit. It installs one or more printers that appear in the normal print dialog; anything printed to them is converted to a PDF and POSTed (multipart/form-data) to a per-printer HTTPS URL. Target OS is **Windows 10/11 x64**, but the Python HTTP layer is developed and tested on any platform (this repo's dev machine is macOS).

## The pipeline (read this before touching anything)

A single print job flows through four layers that live in different files/tools. Understanding the whole chain requires this map:

```
App ─Print▶ "Printer" ─(v3 PostScript driver → PostScript)▶ redirection port
   ▶ mfilemon/clawmon port monitor ─(writes .ps to spool\, launches UserCommand)▶ upload.py
   ▶ upload.py: Ghostscript PS→PDF, look up URL by printer name, HTTPS POST ▶ your URL
```

- **Printer driver must be v3, not v4.** `setup.ps1` (`Resolve-PsDriver`) uses an inbox **v3 PostScript** driver — `"MS Publisher Color Printer"`, falling back to `"MS Publisher Imagesetter"` (both are pscript5 / `PS5UI.DLL`, from `prnge001.inf`). The inbox `"Microsoft PS Class Driver"` is a **v4 class driver**, and v4 drivers **cannot be attached to a port owned by a third-party port monitor** (mfilemon/clawmon): the spooler rejects `Add-Printer`/`Set-Printer` with **ERROR_NOT_SUPPORTED (0x80070032)** and logs *"…may not be used in conjunction with a non-inbox port monitor."* v3 pscript5 drivers bind cleanly and still emit PostScript for Ghostscript. Don't switch back to a v4/class driver.
- **Port monitor = mfilemon** (`"Multi File Port Monitor"`, `mfilemon.dll`) *or* **clawmon** (`"clawmon printer port monitor"`, `clawmon.dll`) — same C++ code/interface. clawmon has no prebuilt binaries, so `setup.ps1` auto-installs mfilemon by default and uses clawmon only if its DLLs are dropped in `vendor/`. mfilemon is fetched from the author's **GitHub releases** (`lomo74/mfilemon`), not SourceForge (whose `/download` endpoint serves an HTML interstitial / 403s to non-browser clients). `Ensure-Monitor` prefers an offline `vendor\mfilemon-setup.exe` if present, validates the download is a real PE (`Test-IsExe`), and picks the correct silent-install flags per toolkit — the GitHub v1.6.x build is **Inno Setup** (`/VERYSILENT /SUPPRESSMSGBOXES /NORESTART`), the older SourceForge 1.5.2 build is NSIS (`/S`).
- The monitor stores each port as a **direct registry subkey** of `HKLM\SYSTEM\CurrentControlSet\Control\Print\Monitors\<MonitorName>\<PortName>`. `setup.ps1` (`Set-Port`) writes the values via the .NET `Microsoft.Win32.Registry` API (needed because the port name ends in a colon). Value names/types are fixed by the monitor's source: `OutputPath`/`FilePattern`/`UserCommand`/`ExecPath`/`User`/`Domain`/`Password` are `REG_SZ`; `Overwrite`/`WaitTermination`/`WaitTimeout`/`PipeData`/`HideProcess` are `REG_DWORD`.
- Ports are loaded from the registry at **spooler start**, so `Set-Port` uses **stop-Spooler → write registry → start-Spooler** ordering (writing while the spooler runs risks the monitor clobbering the key on shutdown).
- The monitor's macros (from its `pattern.cpp`): **`%f`** = spooled file path, **`%j`** = job id, **`%r`** = **printer name**, **`%t`** = **document/job title**. `PipeData=0` means the job is written to `%f` and *then* `UserCommand` is launched (file already complete); the monitor uses `CreateProcess` (no shell), so no cmd metachar interpretation.

## Critical coupling: the UserCommand ↔ upload.py argv contract

`setup.ps1` writes this exact `UserCommand`:
```
"<venv>\Scripts\pythonw.exe" -P "<base>\upload.py" "%f" "%j" "%r" "%u" "%t"
```
`upload.py:main()` maps it as `ps_file=argv[1]`, `job_id=argv[2]`, `printer=argv[3]`, `user=argv[4]`, `docname=" ".join(argv[5:])` (tail-join so document titles with spaces survive; `%u`=user is a single token placed *before* the docname tail). `-P` is a Python **interpreter** flag (keeps the script dir off `sys.path[0]` — a hardening measure, see below), so it does **not** shift the argv mapping. **If you change the argument order or count in either place, change both.**

## Per-job registration number: set-id + print-register

Both helpers run as the **normal user** (no elevation) and write the same file:
`%ProgramData%\VirtualCloudPrinter\ids\<user>.id` (JSON `{id, once}`). `upload.py:read_pending_id()` reads it keyed by `%u`, attaches it as the `registration_field` (default `registration_number`) form field, and **consumes** the file if `once` (deleted at read time, before upload). The `ids\` subfolder is the **only** user-writable path under `$Base` (granted Authenticated Users `M` in `Do-Install`); it is safe because `upload.py` only reads it as opaque text and never imports from it. The username sanitizer must stay identical on **all three** places (`upload.py:sanitize_userfile` ↔ the `-replace` in `set-id.ps1` ↔ the `-replace` in `print-register.ps1`).

- **Per-print prompt (default on)** — `upload.py:get_registration_id()` pops a dialog for **every** print via `prompt_registration_in_user_session()`. Because `upload.py` runs as **SYSTEM in session 0**, it can't show UI directly, so it launches `prompt-id.ps1` **into the interactive console session** with `WTSQueryUserToken` + `CreateProcessAsUser` (`ctypes`, still stdlib-only). The dialog writes the number to `ids\<user>.<jobid>.prompt`; `upload.py` reads+consumes it and attaches it. Fully best-effort: no interactive session / any Win32 failure / user "Skip" / 120 s timeout → returns `None` and the print proceeds (falling back to a pre-set value), so this can never block or lose a job. Toggle with `config.json` `"prompt_registration"` (default `true`); turn off for unattended/batch use. `prompt-id.ps1` is copied into `$Base` and granted the print user `(RX)` (read+execute only — see the ACL invariant) so the user-session PowerShell can open it. Multiple simultaneous prints show one dialog each (per-`jobid` file, no race) — for large batches prefer `print-register.bat`.
- **`set-id.bat` → `set-id.ps1`** — single print: set a number (with `once:true`), print one document, the number is consumed. Used as the fallback when the prompt is skipped/disabled.
- **`print-register.bat` → `print-register.ps1`** — batch: pick files, give each its own number (or auto-increment), and it prints them **sequentially**, writing each `{id, once:true}` and **polling until the id file disappears** (i.e. `read_pending_id` consumed it) before printing the next. This per-user serialization + once-consume is what guarantees a distinct number per PDF under batch/concurrent use. Because the number cannot be prompted at print time (the uploader runs as **SYSTEM in session 0** and can't show UI, and Windows won't let you set a per-job title generically), this pre-write-then-print model is the reliable path. Both helpers get a public-desktop shortcut via `New-DesktopShortcut` in `Do-Install`.

## The Central Hub (`hub/`) — LAN receiver → limsDocs archive → Supabase

Production topology: the ~60 client machines have **no internet** (LAN only); one
central desktop (hosts the `limsDocs` SMB share, e.g. `192.168.1.172`) has both.
Clients POST over LAN to the hub (`hub/app.py`, FastAPI, same async patterns as
the simulator: streamed writes, WAL, threadpool 128); the hub archives to
`limsDocs\<device_name>\<YYYY-MM>\<reg>_<docname>_<jobid>.pdf` and a background
forwarder (`hub/forwarder.py`) drains an SQLite outbox to a **Supabase Edge
Function** (`supabase/functions/ingest-document`) with exponential backoff,
forever — the limsDocs copy is never deleted. Supabase Realtime pushes inserts
to the React `lims-ui/Documents.tsx` in ms.

Contracts to keep in sync:
- **Ingest fields** (upload.py `extra_fields` → hub `POST /ingest/<token>`):
  `registration_number`, `test`, `device_name`, `printed_by`, `printer`,
  `job_id` (+ `docname`, file part `file`). Missing reg/test ⇒ hub stores under
  `<device>\_pending\` with status `pending` (completed on the admin page,
  which renames + queues it) — **a print is never blocked or lost**.
- **Prompt answer file** (prompt-id.ps1 → upload.py): JSON `{"id","test"}`;
  **pending id file** (set-id/print-register → upload.py): `{"id","test","once"}`
  (legacy `{"id","once"}`/plain string still parse).
- **`ids\hub.json`** (`{"hub_base_url"}`, written by setup.ps1/fixqueue) is how
  user-session dialogs find the hub (config.json is SYSTEM+Admins-only). It is a
  **trusted pointer** (test-manager POSTs the super-admin password to the URL it
  names), so `Write-HubPointer` breaks inheritance and makes it **read-only to
  users** (SYSTEM+Admins full) even though the `ids\` folder is user-writable.
  **`ids\tests-cache.json`** is the dialog's offline fallback for the shared Test
  dropdown (`GET /tests`); it is written by the **user-session dialogs**
  (prompt-id/set-id/print-register) on a successful fetch — **never** by
  `upload.py`, which runs as SYSTEM and must only READ `ids\` (writing there
  would reopen the sibling-file/symlink escalation the ACL hardening prevents).
- **Device registry**: install claims `POST /devices/claim {device_name,password}`
  (409 = name taken; unreachable hub aborts the install BEFORE any changes);
  same-password re-claim is idempotent (reinstalls). `set-password.bat` also
  syncs `POST /devices/password`. The hub dashboard (super-admin password, in
  `hub\data\hub-config.json`, never committed) shows device passwords —
  that's the forgot-password path. PDF password is **mandatory at install**.
- Hub admin API is gated by the `X-Admin-Password` header; ingest by the token
  in the URL (`hub-config.json` `ingest_token`, generated on first run).

Dev loop: `uv venv .venv && source .venv/bin/activate && uv pip install -r
hub/requirements.txt -r hub/requirements-dev.txt`, then `pytest tests/ -q`
(38 tests incl. a 60-way concurrent ingest and a full pipeline e2e driving
upload.py's real multipart through hub + forwarder to a stubbed Supabase).
The hub is NOT under the stdlib-only rule (it never runs on the clients).

## Routing: config.json

Everything runs from `%ProgramData%\VirtualCloudPrinter\` (chosen so the SYSTEM-context spooler can read it). `config.json` maps **printer name → URL**; `upload.py` looks up `config["printers"][<%r>]` and falls back to `default_url`. One shared port serves every printer — adding a printer only adds a driver+printer+config entry, never a new port. `config.template.json` is the seed; `setup.ps1` (`Update-Config`) copies it on first install and edits it thereafter via `ConvertFrom-Json`/`ConvertTo-Json`.

## Security / correctness invariants (do not regress)

- **`$Base` ACL is hardened.** `Do-Install` runs `icacls $Base /inheritance:r /grant:r "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F"` because `upload.py` runs as **SYSTEM** from `$Base`; the default `C:\ProgramData` ACL lets any user create files in child folders, which would let a standard user plant a sibling module (`ssl.py`, `json.py`, …) imported ahead of the stdlib → SYSTEM code execution. The `-P` flag on the launch line is the defense-in-depth partner. Keep both.
- **But `spool\` MUST be writable by the print-submitting user** (`Grant-JobDirAccess`). The spooler performs mfilemon's port I/O **impersonating the user who submitted the print job** (print-to-file semantics — confirmed against the Windows DDK and the CVE-2020-1048 "PrintDemon" write-up). If that user can't stat/create in `spool\`, mfilemon's `GetFileAttributes(spool)` fails → `DirectoryExists`→FALSE → `CreateDirectory` on the existing dir returns **`ERROR_ALREADY_EXISTS` (183)** → the job errors and `upload.py` never launches. Tell-tale: prints only reach the endpoint *after* a spooler restart, which reprocesses the retained jobs **as SYSTEM** (the per-job impersonation token is gone). The grant is deliberately minimal — `*S-1-5-11:(CI)(RX,W)` (container-only: stat/list/create, **no** `(OI)` so no ACE lands on the `.ps` files) plus `*S-1-3-0 (CREATOR OWNER):(OI)(CI)F` so each user controls only the file it created (no cross-user disclosure of in-flight documents, important at ~100 users). `failed\` is **not** opened — it is written by `upload.py` as SYSTEM, never by the impersonated user, and holds preserved PDFs. This does **not** regress the sibling-module hardening: `spool\` is not on `upload.py`'s `sys.path` and holds no importable code; only `ids\` and `spool\` are user-writable, and the `$Base` root (upload.py, venv, config.json) stays SYSTEM+Admins-only. `setup.ps1 -Action fixqueue` re-applies this to repair existing installs. **Requires bypass-traverse-checking (SeChangeNotifyPrivilege, on for Everyone by default) so `GetFileAttributes(spool)` can skip the locked `$Base` parent — don't strip it via GPO.**
- **The interpreter (`venv\`, `python\`) is granted Authenticated Users `(OI)(CI)(RX)`** for the same impersonation reason: the spooler also **launches** the UserCommand under the submitting user's token, and `CreateProcess` must *open* `venv\Scripts\pythonw.exe` — locked to SYSTEM+Admins, that open is denied, so the `.ps` is written but `upload.py` **never launches** (no `log.txt`, `.ps` orphaned in spool, no print-queue error; only restart-reprocessed-as-SYSTEM jobs run). **RX is read+execute only — never write** — so it cannot plant an importable module (the escalation needs *write*); `config.json`, `upload.py`, `log.txt` live at the `$Base` root and stay SYSTEM+Admins-only, so auth headers remain unreadable. The launched `upload.py` still runs as SYSTEM (CreateProcess uses the spooler's primary token). Net: the impersonated print thread needs **write on `spool\`** (create the `.ps`) and **read+execute on the interpreter** (launch it); everything else stays locked.
- **config.json must be written BOM-less.** Windows PowerShell 5.1 `Set-Content -Encoding UTF8` prepends a BOM that breaks Python's `json.load`; `Update-Config` uses `[System.IO.File]::WriteAllText(..., UTF8Encoding($false))` and `upload.py` reads with `utf-8-sig`. Don't revert either.

## Hard constraints

- **`upload.py` and `test_server.py` are standard-library only** (no `requests`, no pip). The `uv`-managed venv exists to provide a private Python interpreter, not packages. Keep it that way — the uploader must run under the SYSTEM account with zero install-time package fetches. (The **simulator** under `simulator/` is a separate app and is *not* under this rule — it uses FastAPI/uvicorn.)
- Per the user's global rule, provision Python/venv with **`uv`** (`uv venv`), never pip.
- **The interpreter must live under `$Base`, not in a user profile.** `Do-Install` sets `UV_PYTHON_INSTALL_DIR=$Base\python`, runs `uv python install --install-dir $Base\python --reinstall 3.12`, then builds a **`--relocatable`** venv from that interpreter and **smoke-tests it** (`python -P -c "import ssl, json, …"`). This is required because `upload.py` runs as **SYSTEM**: uv's default managed-Python dir is in the *installing user's* profile (`%AppData%\uv\python`) and can be broken or unreadable for SYSTEM, which makes the port's launch of `pythonw.exe` fail so every print job errors with nothing uploaded. The smoke test surfaces a corrupt interpreter at install time instead of silently per-print.
- `upload.py` must **never raise out to the spooler** and must preserve failed jobs — on upload failure the PDF is kept under `%ProgramData%\VirtualCloudPrinter\failed\` and errors go to `log.txt`.

## The simulator (`simulator/app.py`) — async, sized for ~100 concurrent users

The receiver simulator is the local stand-in for the real endpoint; it is what all the print jobs POST to concurrently, so it is the tier that must scale. It is a **FastAPI** app run by uvicorn and is fully non-blocking:

- **No blocking work on the event loop.** Every SQLite call and file write is offloaded via `starlette.concurrency.run_in_threadpool` (the `run_db` helper). Uploads are **streamed to disk in 1 MiB chunks** (`_stream_to_disk`) rather than `read()` into memory, so 100 concurrent PDFs don't balloon RAM. Don't reintroduce a synchronous `db()`/`open().write()` inside an `async def`.
- **SQLite is set to WAL + `busy_timeout=30s`** (and `synchronous=NORMAL`) so concurrent readers/writers don't raise "database is locked".
- The anyio threadpool ceiling is raised to `THREADPOOL_TOKENS = 128` (from the default 40) in the `lifespan` handler so a burst of ~100 uploads runs in parallel.
- Binds **`127.0.0.1`** by default (openable in a browser; override with `SIM_HOST`/`SIM_PORT`). It is HTTP for dev — real confidential documents require HTTPS/TLS in front (see `simulator/README.md`).

## Optional AES-256 PDF encryption

Off by default. When `config.json` `pdf_encryption.enabled` is true, `upload.py`
encrypts each PDF with **AES-256 (AESv3)** *after* the Ghostscript conversion, in a
separate **qpdf** step (`encrypt_pdf` → `qpdf --encrypt pw pw 256 -- --replace-input`).
Ghostscript is **not** used for encryption — its pdfwrite only supports weak RC4
(revisions 2/3); qpdf does real AES-256 and is lossless (no recompression, so full
quality is preserved). qpdf is installed like the other tools (`Get-Qpdf`: GitHub
release zip → `vendor\qpdf-*.zip` → winget) into a private `%ProgramData%\…\qpdf\`,
and `upload.py:find_qpdf()` resolves it via `config.qpdf_path` → PATH → that folder.
qpdf runs as SYSTEM (invoked by `upload.py`, not the impersonated thread), so it needs
no extra ACL. The passphrase is set most reliably with **`set-password.bat`** (`-Action setpassword`,
elevated) which writes `pdf_encryption.enabled`+`password` and ensures qpdf; it can
also come from the **`VCP_PDF_PASSWORD` machine env var** (must be `/M`/machine scope
— SYSTEM can't see a user var — and needs a spooler restart) or directly from
`pdf_encryption.password`. Encryption is ON if the config flag is true **or** the env
var is present (so the env var alone enables it). **Fail closed:** if encryption is enabled but no passphrase
is set, or qpdf is missing, `get_pdf_password`/`encrypt_pdf` raise → the job is
preserved in `failed\`, never uploaded in the clear. Decrypt with `decode-pdf.bat`
(qpdf-on-PATH → Ghostscript fallback) or any PDF reader + the password.

## Commands

```bash
# Syntax-check the Python (works anywhere)
python3 -m py_compile upload.py test_server.py

# Local end-to-end test of the HTTP contract (no Windows needed):
python3 test_server.py 8000        # terminal 1 — prints received docname + saves PDF to ./received/
#   then point a printer/config URL at http://localhost:8000/upload and print,
#   or drive upload.py's post_pdf()/build_multipart() directly against it.
```

```powershell
# Windows install/manage (the .bat wrappers just elevate and call these):
powershell -ExecutionPolicy Bypass -File setup.ps1 -Action install                     # deps + first printer
powershell -ExecutionPolicy Bypass -File setup.ps1 -Action add -PrinterName N -Url U    # add a printer
powershell -ExecutionPolicy Bypass -File setup.ps1 -Action status                       # monitor/printers/log tail
powershell -ExecutionPolicy Bypass -File setup.ps1 -Action fixqueue                     # unjam queue + full diagnostics
powershell -ExecutionPolicy Bypass -File setup.ps1 -Action setpassword                  # set/clear the AES-256 PDF passphrase
powershell -ExecutionPolicy Bypass -File setup.ps1 -Action uninstall                    # remove printers/port/files/shortcuts
```

`setup.ps1` requires Administrator (the `.bat` files self-elevate via UAC) and internet on first run (fetches `uv`, Ghostscript, mfilemon). `-Action status` and reading `%ProgramData%\VirtualCloudPrinter\log.txt` are the primary debugging tools; switch the port's `UserCommand` from `pythonw.exe` to `python.exe` to see a job run in a console. **`-Action fixqueue`** (`fix-queue.bat`) is the go-to repair: it refreshes `upload.py`/`prompt-id.ps1`, re-applies the print-user ACLs (spool write + interpreter/prompt RX), restarts the spooler to clear poison jobs, enables mfilemon DEBUG logging, and writes a full report to `vcp-diagnostics.txt` in the repo (the one SYSTEM-side dump readable without elevation). `SETUP.md` is the clone-to-running guide; `README.md` is the user-facing overview.

## Debugging print jobs

Every job writes a block to `log.txt`. If nothing reaches the URL: confirm the printer name exactly matches a `config.json` key (`%r` is case/space-sensitive), confirm `ghostscript_path` resolves, and check `failed/` for preserved PDFs.
