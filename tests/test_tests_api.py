def test_get_tests_empty(client):
    assert client.get("/tests").json() == {"tests": []}


def test_post_adds_and_dedupes_case_insensitively(client):
    assert client.post("/tests", json={"name": "CBC"}).status_code == 200
    assert client.post("/tests", json={"name": "cbc"}).status_code == 200
    assert client.get("/tests").json()["tests"] == ["CBC"]


def test_post_rejects_empty_and_too_long(client):
    assert client.post("/tests", json={"name": "  "}).status_code == 400
    assert client.post("/tests", json={"name": "x" * 101}).status_code == 400


def test_delete_requires_admin(client):
    client.post("/tests", json={"name": "CBC"})
    assert client.delete("/tests/CBC").status_code == 401
    assert client.delete(
        "/tests/CBC", headers={"X-Admin-Password": "wrong"}
    ).status_code == 401
    assert client.delete(
        "/tests/CBC", headers={"X-Admin-Password": "admin-pw"}
    ).status_code == 200
    assert client.get("/tests").json()["tests"] == []


def test_sorted_output(client):
    for n in ["Urine", "CBC", "Lipid"]:
        client.post("/tests", json={"name": n})
    assert client.get("/tests").json()["tests"] == ["CBC", "Lipid", "Urine"]
