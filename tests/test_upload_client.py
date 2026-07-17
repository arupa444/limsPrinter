"""Contract tests for the client uploader (upload.py) against the real hub app.

upload.py stays stdlib-only and Windows-oriented, but its field assembly and
multipart wire format are cross-platform - these tests drive post_pdf straight
at the hub TestClient's ASGI transport via a local socket server stand-in.
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import upload
from hub import db, hubconfig


def test_read_pending_fields_new_format(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "IDS_DIR", str(tmp_path))
    p = tmp_path / "alice.id"
    p.write_text(json.dumps({"id": "R1", "test": "CBC", "once": True}))
    assert upload.read_pending_fields("alice") == ("R1", "CBC")
    assert not p.exists()  # consumed


def test_read_pending_fields_legacy_and_plain(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "IDS_DIR", str(tmp_path))
    (tmp_path / "bob.id").write_text(json.dumps({"id": "R2", "once": False}))
    assert upload.read_pending_fields("bob") == ("R2", None)
    assert (tmp_path / "bob.id").exists()  # sticky
    (tmp_path / "eve.id").write_text("plain-uuid")
    assert upload.read_pending_fields("eve") == ("plain-uuid", None)


def test_read_pending_fields_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "IDS_DIR", str(tmp_path))
    assert upload.read_pending_fields("nobody") == (None, None)
    assert upload.read_pending_fields("") == (None, None)


def test_post_pdf_sends_all_hub_fields(tmp_path):
    """End-to-end wire check: upload.py -> live HTTP -> hub ingest."""
    import uvicorn
    from hub.app import create_app

    cfg = hubconfig.load(str(tmp_path / "hub-config.json"), defaults={
        "limsdocs_path": str(tmp_path / "limsDocs"),
        "super_admin_password": "x", "forward_enabled": False,
        "host": "127.0.0.1", "port": 0})
    server = uvicorn.Server(uvicorn.Config(
        create_app(cfg), host="127.0.0.1", port=0, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        pass
    port = server.servers[0].sockets[0].getsockname()[1]

    try:
        printer_cfg = {
            "url": "http://127.0.0.1:%d/ingest/%s" % (port, cfg["ingest_token"]),
            "extra_fields": {
                "registration_number": "REG77", "test": "CBC",
                "device_name": "LAB-PC-09", "printed_by": "alice",
                "printer": "limsPrinter", "job_id": "7",
            },
        }
        status, _ = upload.post_pdf({}, printer_cfg, "My Report",
                                    b"%PDF-1.4 hello", "My Report.pdf")
        assert status == 200
    finally:
        server.should_exit = True
        t.join(timeout=5)

    rows = db.run_sync(hubconfig.db_path(cfg), lambda c: [
        dict(r) for r in c.execute("SELECT * FROM documents").fetchall()])
    assert len(rows) == 1
    row = rows[0]
    assert row["registration_number"] == "REG77"
    assert row["test"] == "CBC"
    assert row["device_name"] == "LAB-PC-09"
    assert row["printed_by"] == "alice"
    assert row["printer"] == "limsPrinter"
    assert row["docname"] == "My Report"
    assert row["status"] == "queued"
    assert os.path.basename(row["stored_path"]) == "REG77_My Report_7.pdf"


def test_refresh_tests_cache(tmp_path, monkeypatch):
    class Stub(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"tests": ["CBC", "Lipid"]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(upload, "IDS_DIR", str(tmp_path))
    try:
        upload.refresh_tests_cache(
            {"hub_base_url": "http://127.0.0.1:%d" % srv.server_port})
    finally:
        srv.shutdown()
    cache = json.loads((tmp_path / "tests-cache.json").read_text())
    assert cache == {"tests": ["CBC", "Lipid"]}


def test_refresh_tests_cache_unreachable_is_silent(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "IDS_DIR", str(tmp_path))
    upload.refresh_tests_cache({"hub_base_url": "http://127.0.0.1:1"})
    assert not (tmp_path / "tests-cache.json").exists()
    upload.refresh_tests_cache({})  # no hub configured -> no-op
