"""Sign-in throttling, secret key handling and demo mode."""

from fastapi.testclient import TestClient

from app import config
from app.routers import auth


def test_repeated_failed_sign_ins_are_blocked(client: TestClient) -> None:
    body = {"email": "throttle@example.com", "password": "wrong-password"}
    for _ in range(auth.MAX_FAILURES):
        assert client.post("/api/auth/login", json=body).status_code == 401
    assert client.post("/api/auth/login", json=body).status_code == 429


def test_published_secret_keys_are_replaced(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(config, "BACKEND_DIR", tmp_path)
    monkeypatch.setenv("SECRET_KEY", "change-me-to-a-long-random-string")
    key = config._secret_key()
    assert len(key) >= 32 and key not in config._PUBLISHED_KEYS
    assert config._secret_key() == key


def test_sign_in_screen_is_told_about_demo_mode(client: TestClient) -> None:
    assert client.get("/api/auth/config").json() == {"demo_mode": True}
