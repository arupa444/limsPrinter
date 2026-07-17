"""End-to-end (local): upload.py -> hub ingest -> archive -> forwarder ->
"supabase" stub, including the pending-then-complete path. This is the whole
pipeline minus Windows (spooler/Ghostscript) and the real cloud."""

import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import upload
from hub import db, forwarder, hubconfig
from tests.test_ingest import _rows

ADMIN = {"X-Admin-Password": "admin-pw"}


def _js_parsable_printed_at(body):
    """Mimic the Supabase edge function: printed_at must be a value that JS
    `new Date(...)` accepts. The function appends nothing now (hub sends ISO),
    but the hub's legacy space form + "Z" is a RangeError in V8 - so reject the
    space form here to catch a #1-style regression without needing Deno."""
    import re
    m = re.search(rb'name="printed_at"\r\n\r\n([^\r]*)\r\n', body)
    if not m:
        return True  # absent is fine (stored as null)
    val = m.group(1).decode()
    if not val:
        return True
    # Strict ISO-8601 with T + trailing Z is what the edge function parses.
    return bool(re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$", val))


class _Supa(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Supa.received.append(body)
        # Reject a printed_at the real edge function's new Date() would choke on,
        # so the full-pipeline test fails if the hub ever reverts to the space form.
        if not _js_parsable_printed_at(body):
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error":"bad printed_at"}')
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


def test_full_pipeline(client, cfg):
    supa = HTTPServer(("127.0.0.1", 0), _Supa)
    threading.Thread(target=supa.serve_forever, daemon=True).start()
    _Supa.received = []
    cfg["forward_enabled"] = True
    cfg["supabase"] = {
        "function_url": "http://127.0.0.1:%d/f" % supa.server_port,
        "ingest_secret": "s",
    }

    # httpx's ASGI test client and upload.py's urllib both speak plain HTTP
    # multipart; drive upload.py's real builder through the hub route.
    def print_job(job_id, reg, test):
        ef = {"device_name": "LAB-PC-01", "printed_by": "alice",
              "printer": "limsPrinter", "job_id": job_id}
        if reg:
            ef["registration_number"] = reg
        if test:
            ef["test"] = test
        body, ctype = upload.build_multipart(
            dict(ef, docname="Blood Report"), "file",
            "Blood Report.pdf", b"%PDF-1.4 e2e", "application/pdf")
        return client.post("/ingest/" + cfg["ingest_token"],
                           content=body, headers={"Content-Type": ctype})

    # 1. A complete job: archived + forwarded.
    assert print_job("101", "REG-101", "CBC").json()["status"] == "queued"
    # 2. An incomplete job: held pending, NOT forwarded.
    assert print_job("102", "REG-102", None).json()["status"] == "pending"

    try:
        assert forwarder.forward_once(cfg) == 1
        by_status = {r["status"] for r in _rows(cfg)}
        assert by_status == {"sent", "pending"}
        assert len(_Supa.received) == 1
        assert b"REG-101" in _Supa.received[0]
        assert b'name="test"' in _Supa.received[0]

        # 3. Complete the pending one from the admin API -> it forwards too.
        pend = [r for r in _rows(cfg) if r["status"] == "pending"][0]
        r = client.post("/api/documents/%d/complete" % pend["id"],
                        json={"registration_number": "REG-102", "test": "Lipid"},
                        headers=ADMIN)
        assert r.status_code == 200
        assert forwarder.forward_once(cfg) == 1
        assert all(r["status"] == "sent" for r in _rows(cfg))
        assert b"REG-102" in _Supa.received[1]
    finally:
        supa.shutdown()

    # 4. Archive layout on disk: complete docs under <device>/<YYYY-MM>/.
    for row in _rows(cfg):
        rel = os.path.relpath(row["stored_path"], cfg["limsdocs_path"])
        parts = rel.split(os.sep)
        assert parts[0] == "LAB-PC-01" and parts[1] != "_pending"
        assert os.path.isfile(row["stored_path"])
    names = {os.path.basename(r["stored_path"]) for r in _rows(cfg)}
    assert names == {"REG-101_Blood Report_101.pdf", "REG-102_Blood Report_102.pdf"}
