from hub import db, hubconfig


def test_init_db_creates_tables(tmp_path):
    path = str(tmp_path / "hub.db")
    db.init_db(path)
    conn = db.connect(path)
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"documents", "devices", "tests"} <= names


def test_config_autocreates(tmp_path):
    path = str(tmp_path / "hub-config.json")
    cfg = hubconfig.load(path, defaults={"super_admin_password": "x"})
    assert cfg["ingest_token"]
    assert cfg["port"] == 8000
    assert cfg["super_admin_password"] == "x"
    # Reloading returns the SAME generated token (persisted, not regenerated).
    cfg2 = hubconfig.load(path)
    assert cfg2["ingest_token"] == cfg["ingest_token"]
