from fastapi.testclient import TestClient

from app.main import create_app
from app.llm.settings import ModelSettingsStore
from app.llm.client import configured_model


def test_saved_model_key_cannot_follow_a_changed_base_url_without_a_new_key(tmp_path):
    store=ModelSettingsStore(tmp_path)
    store.save('compatible','https://first.test','m','secret-first')
    with TestClient(create_app(tmp_path,seed_defaults=False)) as client:
        response=client.patch('/api/settings/model',json={
            'provider':'compatible','base_url':'https://different.test','model':'m'})
        assert response.status_code==422
    assert store.effective()['base_url']=='https://first.test'


def test_clearing_local_key_never_sends_env_fallback_key_to_another_host(tmp_path,monkeypatch):
    env_file=tmp_path/'fallback.env'
    env_file.write_text('DEEPSEEK_API_KEY=original-host-secret\nINTERVIEW_BANK_API_BASE=https://original.test\n',encoding='utf-8')
    monkeypatch.setenv('INTERVIEW_BANK_ENV_FILE',str(env_file))
    store=ModelSettingsStore(tmp_path)
    store.save('compatible','https://different.test','m','different-host-secret')
    store.clear_secret()
    assert store.effective()['api_key']==''
    assert store.public()['configured'] is False


def test_config_revision_is_frozen_for_an_inflight_execution(tmp_path):
    from app.llm.settings import model_configuration_snapshot
    store = ModelSettingsStore(tmp_path)
    store.save('compatible', 'https://first.test', 'first', 'secret-one')
    with model_configuration_snapshot(tmp_path):
        assert configured_model(data_root=tmp_path).chat_model == 'first'
        store.save('compatible', 'https://second.test', 'second', 'secret-two')
        assert configured_model(data_root=tmp_path).chat_model == 'first'
    assert configured_model(data_root=tmp_path).chat_model == 'second'


def test_saved_secret_is_encrypted_and_environment_lock_is_honest(tmp_path, monkeypatch):
    store = ModelSettingsStore(tmp_path)
    store.save('compatible', 'https://local.test', 'local', 'synthetic-secret')
    assert 'synthetic-secret' not in store.path.read_text()
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'environment-secret')
    monkeypatch.setenv('INTERVIEW_BANK_CHAT_MODEL', 'locked-model')
    with TestClient(create_app(tmp_path)) as client:
        public = client.get('/api/settings/model').json()
        assert public['locked'] is True and public['source'] == 'environment'
        assert public['model'] == 'locked-model'
        assert client.patch('/api/settings/model', json={'provider':'compatible', 'base_url':'https://local.test', 'model':'new'}).status_code == 409
        assert client.delete('/api/settings/model/secret').status_code == 409
        assert 'environment-secret' not in str(public)


def test_model_settings_are_persisted_without_returning_the_secret(tmp_path):
    first = TestClient(create_app(tmp_path, model=None, seed_defaults=False))
    saved = first.patch("/api/settings/model", json={
        "provider": "deepseek",
        "base_url": "https://example.test/v1",
        "model": "deepseek-chat",
        "api_key": "sk-test-secret",
    })
    assert saved.status_code == 200
    body = saved.json()
    assert body["configured"] is True
    assert body["model"] == "deepseek-chat"
    assert "api_key" not in body
    assert "sk-test-secret" not in saved.text

    second = TestClient(create_app(tmp_path, model=None, seed_defaults=False))
    current = second.get("/api/settings/model")
    assert current.status_code == 200
    assert current.json()["configured"] is True
    assert current.json()["base_url"] == "https://example.test/v1"
    assert "api_key" not in current.json()

    removed = second.delete("/api/settings/model/secret")
    assert removed.status_code == 200
    assert removed.json()["configured"] is False


def test_model_settings_connection_test_can_use_unsaved_values(tmp_path, monkeypatch):
    app = create_app(tmp_path, model=None, seed_defaults=False)
    calls = []

    class FakeModel:
        def answer(self, prompt):
            calls.append(prompt)
            return "OK"

    monkeypatch.setattr("app.main.configured_model", lambda settings=None, **_: FakeModel())
    with TestClient(app) as client:
        response = client.post("/api/settings/model/test", json={
            "provider": "deepseek", "base_url": "https://example.test",
            "model": "deepseek-chat", "api_key": "temporary-only",
        })
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert calls == ["只回答 OK。"]


def test_model_settings_validation_and_remote_access_never_expose_a_key(tmp_path):
    app=create_app(tmp_path)
    secret='private-secret-value-'*300
    with TestClient(app) as client:
        response=client.patch('/api/settings/model',json={'provider':'compatible','base_url':'https://example.test','model':'m','api_key':secret})
        assert response.status_code==422
        assert 'private-secret-value' not in response.text
    with TestClient(app,client=('198.51.100.3',12345)) as remote:
        response=remote.patch('/api/settings/model',json={'provider':'compatible','base_url':'https://example.test','model':'m','api_key':'secret'})
        assert response.status_code==403
