from fastapi.testclient import TestClient

from app.api import create_app
from app.main import Context
from conftest import hourly, local


def make_client(rig):
    r = rig(local(2026, 12, 27, 18))
    r.prices.set_slots(hourly(local(2026, 12, 27, 18), [0.30] * 7 + [0.10] * 4 + [0.25] * 2))
    r.tick()
    ctx = Context(r.config, r.settings, r.db, r.controller, r.tracker, r.recorder, r.prices, r.world, r.clock, None)
    return r, TestClient(create_app(ctx))


def test_pin_setup_login_and_protection(rig):
    r, client = make_client(rig)
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/auth").json() == {"setup_needed": True, "authenticated": False}
    assert client.post("/api/setup", json={"pin": "12"}).status_code == 400
    assert client.post("/api/setup", json={"pin": "4821"}).status_code == 200
    assert client.post("/api/setup", json={"pin": "0000"}).status_code == 409
    assert client.get("/api/state").json()["mode"] == "smart"
    assert "4821" not in (r.tmp_path / "settings.json").read_text()

    other = TestClient(client.app)
    for _ in range(5):
        assert other.post("/api/login", json={"pin": "0000"}).status_code == 401
    assert other.post("/api/login", json={"pin": "4821"}).status_code == 429  # locked out
    fresh = TestClient(client.app, client=("10.0.0.9", 1234))
    assert fresh.post("/api/login", json={"pin": "4821"}).status_code == 200
    assert fresh.get("/api/state").status_code == 200


def test_mode_settings_soc_and_history(rig):
    r, client = make_client(rig)
    client.post("/api/setup", json={"pin": "4821"})
    assert client.post("/api/mode", json={"mode": "turbo"}).status_code == 400
    assert client.post("/api/mode", json={"mode": "pause"}).json()["mode"] == "pause"
    assert client.put("/api/settings", json={"target_soc": 150}).status_code == 400
    assert client.put("/api/settings", json={"deadline": "7am"}).status_code == 400
    saved = client.put("/api/settings", json={"target_soc": 90, "deadline": "06:30", "kia_username": "a@b.c",
                                              "kia_password": "secret"}).json()
    assert saved["target_soc"] == 90 and saved["deadline"] == "06:30" and saved["kia_password_set"]
    assert "secret" not in str(saved)
    assert client.post("/api/soc", json={"soc": 55}).json()["car"]["soc"] == 55
    assert client.get("/api/sessions").json() == []
    assert client.get("/api/totals?group=month").json() == []
    assert client.get("/api/sessions/1").status_code == 404
    assert client.post("/api/sim", json={"plugged": True, "scan": True, "soc": 40}).json()["charger"]["plugged"]
