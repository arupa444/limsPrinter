import os
from concurrent.futures import ThreadPoolExecutor

from hub import db, hubconfig


def _post(client, token, **over):
    data = {
        "docname": "report",
        "registration_number": "REG9",
        "test": "CBC",
        "device_name": "DEV1",
        "printed_by": "alice",
        "printer": "limsPrinter",
        "job_id": "42",
    }
    data.update(over)
    data = {k: v for k, v in data.items() if v is not None}
    return client.post(
        "/ingest/%s" % token,
        data=data,
        files={"file": ("r.pdf", b"%PDF-1.4 test-bytes", "application/pdf")},
    )


def _rows(cfg):
    return db.run_sync(
        hubconfig.db_path(cfg),
        lambda c: [dict(r) for r in c.execute("SELECT * FROM documents").fetchall()],
    )


def test_complete_job_archived_and_queued(client, cfg):
    r = _post(client, cfg["ingest_token"])
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["status"] == "queued"
    rows = _rows(cfg)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "queued"
    assert row["device_name"] == "DEV1"
    assert row["test"] == "CBC"
    path = row["stored_path"]
    assert os.path.isfile(path)
    # limsDocs/<device>/<YYYY-MM>/<reg>_<docname>_<jobid>.pdf
    rel = os.path.relpath(path, cfg["limsdocs_path"])
    parts = rel.split(os.sep)
    assert parts[0] == "DEV1"
    assert len(parts[1]) == 7 and parts[1][4] == "-"  # YYYY-MM
    assert parts[2] == "REG9_report_42.pdf"


def test_missing_test_goes_pending(client, cfg):
    r = _post(client, cfg["ingest_token"], test=None)
    assert r.status_code == 200
    assert r.json()["status"] == "pending"
    row = _rows(cfg)[0]
    assert row["status"] == "pending"
    rel = os.path.relpath(row["stored_path"], cfg["limsdocs_path"])
    assert rel.split(os.sep)[:2] == ["DEV1", "_pending"]
    assert rel.endswith("42_report.pdf")


def test_missing_registration_goes_pending(client, cfg):
    r = _post(client, cfg["ingest_token"], registration_number=None)
    assert r.json()["status"] == "pending"


def test_bad_token_404(client):
    r = _post(client, "wrong-token")
    assert r.status_code == 404


def test_ingest_autoadds_test_to_shared_list(client, cfg):
    _post(client, cfg["ingest_token"], test="Lipid Panel")
    r = client.get("/tests")
    assert "Lipid Panel" in r.json()["tests"]


def test_filename_collision_gets_suffix(client, cfg):
    _post(client, cfg["ingest_token"])
    _post(client, cfg["ingest_token"])  # same reg/doc/jobid
    rows = _rows(cfg)
    paths = {r["stored_path"] for r in rows}
    assert len(paths) == 2
    assert all(os.path.isfile(p) for p in paths)


def test_60_concurrent_jobs_all_stored(client, cfg):
    with ThreadPoolExecutor(max_workers=60) as ex:
        results = list(
            ex.map(
                lambda i: _post(
                    client,
                    cfg["ingest_token"],
                    job_id=str(i),
                    device_name="DEV%02d" % (i % 6),
                    registration_number="R%03d" % i,
                ),
                range(60),
            )
        )
    assert all(r.status_code == 200 for r in results)
    rows = _rows(cfg)
    assert len(rows) == 60
    paths = {r["stored_path"] for r in rows}
    assert len(paths) == 60
    assert all(os.path.isfile(p) for p in paths)
