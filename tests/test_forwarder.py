import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from hub import db, forwarder, hubconfig
from tests.test_ingest import _post, _rows


class _Stub(BaseHTTPRequestHandler):
    status = 200
    received = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Stub.received.append({
            "secret": self.headers.get("x-ingest-secret"),
            "content_type": self.headers.get("Content-Type", ""),
            "body": body,
        })
        self.send_response(_Stub.status)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


def _serve():
    srv = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/functions/v1/ingest-document" % srv.server_port


def _setup(client, cfg, url):
    cfg["forward_enabled"] = True
    cfg["supabase"] = {"function_url": url, "ingest_secret": "s3cr3t"}
    _Stub.received = []
    r = _post(client, cfg["ingest_token"])
    assert r.json()["status"] == "queued"


def test_forward_success_marks_sent(client, cfg):
    srv, url = _serve()
    try:
        _Stub.status = 200
        _setup(client, cfg, url)
        n = forwarder.forward_once(cfg)
        assert n == 1
        row = _rows(cfg)[0]
        assert row["status"] == "sent" and row["sent_at"]
        rec = _Stub.received[0]
        assert rec["secret"] == "s3cr3t"
        assert b'name="registration_number"' in rec["body"]
        assert b"REG9" in rec["body"]
        assert b'name="test"' in rec["body"]
        assert b'name="device_name"' in rec["body"]
        assert b'filename="REG9_report_42.pdf"' in rec["body"]
        # printed_at must be ISO-8601 (what the Supabase edge function's
        # `new Date(...)` can parse) - NOT the hub's space-separated "%Y-%m-%d
        # %H:%M:%S" form, which is invalid once a 'Z' is appended.
        import re as _re
        m = _re.search(rb'name="printed_at"\r\n\r\n([^\r]*)\r\n', rec["body"])
        assert m, "printed_at field missing from forwarded body"
        sent = m.group(1).decode()
        assert _re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", sent), sent
    finally:
        srv.shutdown()


def test_forward_failure_backs_off(client, cfg):
    srv, url = _serve()
    try:
        _Stub.status = 500
        _setup(client, cfg, url)
        n = forwarder.forward_once(cfg)
        assert n == 0
        row = _rows(cfg)[0]
        assert row["status"] == "queued"
        assert row["attempts"] == 1
        assert row["next_attempt"] > row["received_at"]
        assert row["last_error"]
        # Not retried before next_attempt.
        assert forwarder.forward_once(cfg) == 0
        assert _rows(cfg)[0]["attempts"] == 1
    finally:
        srv.shutdown()


def test_forward_disabled_is_noop(client, cfg):
    _setup(client, cfg, "http://127.0.0.1:1/x")
    cfg["forward_enabled"] = False
    assert forwarder.forward_once(cfg) == 0
    assert _rows(cfg)[0]["status"] == "queued"


def test_forward_no_url_is_noop(client, cfg):
    _setup(client, cfg, "")
    assert forwarder.forward_once(cfg) == 0
