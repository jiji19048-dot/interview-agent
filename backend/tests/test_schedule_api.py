from fastapi.testclient import TestClient

from app.main import create_app


def test_schedule_api_shows_status_and_updates_time(tmp_path, monkeypatch):
    calls = []

    def status():
        return {"installed": True, "enabled": True, "daily_at": "09:00", "next_run": "2026-10-27T09:00:00"}

    def install(at):
        calls.append(at)
        return status()

    monkeypatch.setattr("app.main.schedule_status", status)
    monkeypatch.setattr("app.main.install_schedule", install)
    client = TestClient(create_app(tmp_path, ocr=lambda _: ""))

    assert client.get("/api/schedule").json()["daily_at"] == "09:00"
    assert client.put("/api/schedule", json={"daily_at": "08:30"}).json()["enabled"]
    assert calls == ["08:30"]
    assert client.put("/api/schedule", json={"daily_at": "25:99"}).status_code == 422


def test_schedule_api_reports_install_error(tmp_path, monkeypatch):
    def fail(at):
        raise RuntimeError("Task Scheduler is unavailable")

    monkeypatch.setattr("app.main.install_schedule", fail)
    client = TestClient(create_app(tmp_path, ocr=lambda _: ""))

    response = client.put("/api/schedule", json={"daily_at": "09:00"})

    assert response.status_code == 503
    assert response.json()["detail"] == "Task Scheduler is unavailable"
