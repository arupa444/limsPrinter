"""Outbox forwarder: drains 'queued' documents to the Supabase Edge Function.

The limsDocs copy is the archive and is never deleted; forwarding only flips a
row to 'sent'. Failures back off exponentially (5 s .. 10 min) and retry
forever, so an internet blip on the central desktop loses nothing.
"""

import asyncio
import io
import os
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

from . import db, hubconfig

BATCH = 8
POLL_SECONDS = 2
TIME_FMT = "%Y-%m-%d %H:%M:%S"


def now_dt():
    return datetime.now(timezone.utc)


def now_iso():
    return now_dt().strftime(TIME_FMT)


def to_iso8601(ts):
    """Convert a hub timestamp ("YYYY-MM-DD HH:MM:SS", UTC) to strict ISO-8601
    ("YYYY-MM-DDTHH:MM:SSZ") so the Supabase edge function's `new Date(...)`
    parses it. A space-separated string with a trailing 'Z' is INVALID in V8/
    Deno (RangeError), so the hub form must not be sent verbatim. Passes through
    anything already containing a 'T', and returns "" for empties."""
    ts = (ts or "").strip()
    if not ts:
        return ""
    if "T" in ts:
        return ts
    return ts.replace(" ", "T") + "Z"


def build_multipart(fields, file_field, file_name, file_bytes, content_type):
    """Same wire format as upload.py:build_multipart (kept in sync by the
    forwarder tests asserting the field/file layout)."""
    boundary = "----VirtualCloudPrinterHub" + uuid.uuid4().hex
    crlf = b"\r\n"
    buf = io.BytesIO()
    for key, value in fields.items():
        buf.write(b"--" + boundary.encode() + crlf)
        buf.write(('Content-Disposition: form-data; name="%s"' % key).encode() + crlf)
        buf.write(crlf)
        buf.write(str(value).encode("utf-8") + crlf)
    buf.write(b"--" + boundary.encode() + crlf)
    buf.write(('Content-Disposition: form-data; name="%s"; filename="%s"'
               % (file_field, file_name)).encode("utf-8") + crlf)
    buf.write(("Content-Type: %s" % content_type).encode() + crlf)
    buf.write(crlf)
    buf.write(file_bytes)
    buf.write(crlf)
    buf.write(b"--" + boundary.encode() + b"--" + crlf)
    return buf.getvalue(), "multipart/form-data; boundary=%s" % boundary


def _send_one(cfg, row):
    """POST one document to the Edge Function. Raises on any failure."""
    with open(row["stored_path"], "rb") as fh:
        pdf = fh.read()
    fields = {
        "registration_number": row["registration_number"] or "",
        "test": row["test"] or "",
        "device_name": row["device_name"] or "",
        "printed_by": row["printed_by"] or "",
        "docname": row["docname"] or "",
        "printed_at": to_iso8601(row["printed_at"] or row["received_at"]),
    }
    body, ctype = build_multipart(
        fields, "file", os.path.basename(row["stored_path"]), pdf, "application/pdf")
    req = urllib.request.Request(
        cfg["supabase"]["function_url"], data=body, method="POST",
        headers={"Content-Type": ctype,
                 "x-ingest-secret": cfg["supabase"].get("ingest_secret", "")})
    with urllib.request.urlopen(req, timeout=60) as resp:
        status = getattr(resp, "status", resp.getcode())
        if not (200 <= status < 300):
            raise RuntimeError("Edge function returned HTTP %s" % status)


def forward_once(cfg):
    """One drain pass (blocking). Returns how many documents were sent."""
    if not cfg.get("forward_enabled"):
        return 0
    if not (cfg.get("supabase") or {}).get("function_url", "").strip():
        return 0
    path = hubconfig.db_path(cfg)
    now = now_iso()
    rows = db.run_sync(path, lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM documents WHERE status='queued' "
        "AND (next_attempt IS NULL OR next_attempt <= ?) "
        "ORDER BY id LIMIT ?", (now, BATCH)).fetchall()])
    sent = 0
    for row in rows:
        try:
            _send_one(cfg, row)
            db.run_sync(path, lambda c, r=row: c.execute(
                "UPDATE documents SET status='sent', sent_at=?, last_error=NULL "
                "WHERE id=?", (now_iso(), r["id"])))
            sent += 1
        except Exception as exc:
            attempts = int(row["attempts"] or 0) + 1
            delay = min(600, 5 * (2 ** (attempts - 1)))
            nxt = (now_dt() + timedelta(seconds=delay)).strftime(TIME_FMT)
            db.run_sync(path, lambda c, r=row: c.execute(
                "UPDATE documents SET attempts=?, next_attempt=?, last_error=? "
                "WHERE id=?", (attempts, nxt, str(exc)[:500], r["id"])))
    return sent


async def run(cfg):
    """Background loop started by the app lifespan when forwarding is enabled."""
    from starlette.concurrency import run_in_threadpool
    while True:
        try:
            await run_in_threadpool(forward_once, cfg)
        except Exception:
            pass  # never let the loop die; next pass retries
        await asyncio.sleep(POLL_SECONDS)
