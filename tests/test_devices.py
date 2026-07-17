def _claim(client, name="LAB-PC-01", pw="secret1"):
    return client.post("/devices/claim", json={"device_name": name, "password": pw})


def test_first_claim_ok(client):
    assert _claim(client).status_code == 200


def test_reclaim_same_password_is_idempotent(client):
    _claim(client)
    assert _claim(client).status_code == 200


def test_claim_taken_name_different_password_409(client):
    _claim(client)
    assert _claim(client, pw="other").status_code == 409


def test_claim_requires_fields(client):
    r = client.post("/devices/claim", json={"device_name": "", "password": "x"})
    assert r.status_code == 400
    r = client.post("/devices/claim", json={"device_name": "A", "password": ""})
    assert r.status_code == 400


def test_password_change_with_correct_old(client):
    _claim(client)
    r = client.post("/devices/password", json={
        "device_name": "LAB-PC-01", "old_password": "secret1",
        "new_password": "secret2"})
    assert r.status_code == 200
    # New claim with the new password is idempotent-ok now.
    assert _claim(client, pw="secret2").status_code == 200


def test_password_change_wrong_old_403(client):
    _claim(client)
    r = client.post("/devices/password", json={
        "device_name": "LAB-PC-01", "old_password": "nope",
        "new_password": "secret2"})
    assert r.status_code == 403


def test_admin_devices_listing_gated(client):
    _claim(client)
    assert client.get("/api/devices").status_code == 401
    r = client.get("/api/devices", headers={"X-Admin-Password": "admin-pw"})
    assert r.status_code == 200
    rows = r.json()
    assert rows[0]["device_name"] == "LAB-PC-01"
    assert rows[0]["password"] == "secret1"
