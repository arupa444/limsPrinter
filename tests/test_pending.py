import os

from tests.test_ingest import _post, _rows

ADMIN = {"X-Admin-Password": "admin-pw"}


def test_complete_pending_document(client, cfg):
    _post(client, cfg["ingest_token"], test=None, registration_number=None)
    doc_id = _rows(cfg)[0]["id"]
    r = client.post(
        "/api/documents/%d/complete" % doc_id,
        json={"registration_number": "REG7", "test": "CBC"},
        headers=ADMIN,
    )
    assert r.status_code == 200
    row = _rows(cfg)[0]
    assert row["status"] == "queued"
    assert row["registration_number"] == "REG7" and row["test"] == "CBC"
    rel = os.path.relpath(row["stored_path"], cfg["limsdocs_path"])
    parts = rel.split(os.sep)
    assert parts[1] != "_pending"
    assert parts[2] == "REG7_report_42.pdf"
    assert os.path.isfile(row["stored_path"])


def test_complete_requires_admin(client, cfg):
    _post(client, cfg["ingest_token"], test=None)
    doc_id = _rows(cfg)[0]["id"]
    r = client.post("/api/documents/%d/complete" % doc_id,
                    json={"registration_number": "R", "test": "T"})
    assert r.status_code == 401


def test_complete_unknown_id_404(client):
    r = client.post("/api/documents/999/complete",
                    json={"registration_number": "R", "test": "T"}, headers=ADMIN)
    assert r.status_code == 404


def test_complete_rejects_blank_or_nonpending(client, cfg):
    _post(client, cfg["ingest_token"])  # complete doc -> queued
    doc_id = _rows(cfg)[0]["id"]
    r = client.post("/api/documents/%d/complete" % doc_id,
                    json={"registration_number": "R", "test": "T"}, headers=ADMIN)
    assert r.status_code == 400
    _post(client, cfg["ingest_token"], test=None, job_id="43")
    pend = [r for r in _rows(cfg) if r["status"] == "pending"][0]
    r = client.post("/api/documents/%d/complete" % pend["id"],
                    json={"registration_number": "", "test": "T"}, headers=ADMIN)
    assert r.status_code == 400


def test_documents_listing_and_filter(client, cfg):
    _post(client, cfg["ingest_token"])
    _post(client, cfg["ingest_token"], test=None, job_id="43")
    assert client.get("/api/documents").status_code == 401
    all_docs = client.get("/api/documents", headers=ADMIN).json()
    assert len(all_docs) == 2
    pending = client.get("/api/documents?status=pending", headers=ADMIN).json()
    assert len(pending) == 1 and pending[0]["status"] == "pending"


def test_document_file_download(client, cfg):
    _post(client, cfg["ingest_token"])
    doc_id = _rows(cfg)[0]["id"]
    assert client.get("/api/documents/%d/file" % doc_id).status_code == 401
    r = client.get("/api/documents/%d/file" % doc_id, headers=ADMIN)
    assert r.status_code == 200
    assert r.content.startswith(b"%PDF")
