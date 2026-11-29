from fastapi.testclient import TestClient

from app import main


def test_health_reports_ready_status():
    response = TestClient(main.app).get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_model_status_reports_configuration_without_secret(tmp_path):
    class Model:
        def answer(self, prompt):
            return "ok"

    response = TestClient(main.create_app(tmp_path, model=Model())).get("/api/model-status")

    assert response.status_code == 200
    assert response.json() == {"configured": True}
    assert "key" not in response.text.lower()


def test_model_connection_check_calls_configured_model_without_returning_answer(tmp_path):
    class Model:
        def answer(self, prompt):
            assert "OK" in prompt
            return "OK"

    response = TestClient(main.create_app(tmp_path, model=Model())).post("/api/model-status/check")

    assert response.status_code == 200
    assert response.json() == {"available": True}


def test_model_connection_check_reports_api_failure(tmp_path):
    class Model:
        def answer(self, prompt):
            raise RuntimeError("Model API rate limit (429)")

    response = TestClient(main.create_app(tmp_path, model=Model())).post("/api/model-status/check")

    assert response.status_code == 503
    assert "rate limit" in response.json()["detail"]


def test_model_status_reloads_configuration_after_app_start(tmp_path, monkeypatch):
    class Model:
        def answer(self, prompt):
            return "OK"

    monkeypatch.setattr(main, "configured_model", lambda **kwargs: None)
    application = main.create_app(tmp_path, model=None)
    monkeypatch.setattr(main, "configured_model", lambda **kwargs: Model())

    response = TestClient(application).get("/api/model-status")

    assert response.status_code == 200
    assert response.json() == {"configured": True}
