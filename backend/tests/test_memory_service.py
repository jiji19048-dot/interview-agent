import pytest

from app.agent.runtime.memory import MemoryService


def test_explicit_preference_is_scoped_and_recall_does_not_cross_user(tmp_path):
    service = MemoryService(tmp_path / 'memory.sqlite')
    saved = service.remember_preference('u1', 'answer.style', {'verbosity': 'concise'},
                                        source_message_id='m1', conversation_id='c1')
    assert saved['status'] == 'active'
    assert service.recall_preferences('u1', 'c1', None)[0]['value']['verbosity'] == 'concise'
    assert service.recall_preferences('u1', 'c2', None) == []
    assert service.recall_preferences('u2', 'c1', None) == []


def test_preference_update_uses_version_and_forget_revokes(tmp_path):
    service = MemoryService(tmp_path / 'memory.sqlite')
    first = service.remember_preference('u1', 'answer.style', {'verbosity': 'concise'}, source_message_id='m1')
    second = service.remember_preference('u1', 'answer.style', {'verbosity': 'detailed'},
                                         source_message_id='m2', expected_version=first['version'])
    assert second['version'] == 2
    with pytest.raises(ValueError, match='版本'):
        service.update(second['memory_id'], {'verbosity': 'short'}, expected_version=1, source_message_id='m3')
    assert service.forget(second['memory_id'], source_message_id='m4')['status'] == 'revoked'
    assert service.recall_preferences('u1', None, None) == []
    import sqlite3
    with sqlite3.connect(tmp_path / 'memory.sqlite') as db:
        assert db.execute('SELECT DISTINCT value_json FROM agent_memories WHERE memory_id=?',
                          (second['memory_id'],)).fetchall() == [('null',)]


def test_group_context_is_private_and_idempotent(tmp_path):
    service = MemoryService(tmp_path / 'memory.sqlite')
    service.append_context('u1', 'c1', 'root1', 'C', 'm1', 'planner', 'collect')
    service.append_context('u1', 'c1', 'root1', 'C', 'm1', 'planner', 'collect')
    assert len(service.group_context('u1', 'root1', 'C')) == 1
    assert service.group_context('u1', 'root1', 'D') == []
    assert service.group_context('u1', 'root2', 'C') == []


def test_preference_api_requires_explicit_user_message_evidence(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app

    app = create_app(tmp_path, seed_defaults=False)
    repo = app.state.agent_service.repository
    conversation = repo.create_conversation()
    user = repo.add_message(conversation['id'], 'user', 'chat', '以后回答请简洁一点，记住这个偏好')
    assistant = repo.add_message(conversation['id'], 'assistant', 'chat', '好的，我会简洁回答')
    with TestClient(app) as client:
        response = client.post(f"/api/agent/conversations/{conversation['id']}/memories", json={
            'key': 'answer.style', 'value': {'verbosity': 'concise'},
            'source_message_id': user['id'],
        })
        assert response.status_code == 200, response.text
        assert response.json()['owner'] == 'local_user'
        assert client.get(f"/api/agent/conversations/{conversation['id']}/memories").json()[0]['key'] == 'answer.style'
        assert client.post(f"/api/agent/conversations/{conversation['id']}/memories", json={
            'key': 'answer.style', 'value': {'verbosity': 'concise'},
            'source_message_id': assistant['id'],
        }).status_code == 422
        assert client.post(f"/api/agent/conversations/{conversation['id']}/memories", json={
            'key': 'answer.style', 'value': {'verbosity': 'concise'},
            'source_message_id': user['id'] + 1000,
        }).status_code == 422


def test_preference_api_rejects_implicit_or_mismatched_memory(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app

    app = create_app(tmp_path, seed_defaults=False)
    repo = app.state.agent_service.repository
    conversation = repo.create_conversation()
    implicit = repo.add_message(conversation['id'], 'user', 'chat', '请用简洁的方式回答这个问题')
    mismatch = repo.add_message(conversation['id'], 'user', 'chat', '以后回答都详细一些，请记住')
    with TestClient(app) as client:
        assert client.post(f"/api/agent/conversations/{conversation['id']}/memories", json={
            'key': 'answer.style', 'value': {'verbosity': 'concise'},
            'source_message_id': implicit['id'],
        }).status_code == 422
        assert client.post(f"/api/agent/conversations/{conversation['id']}/memories", json={
            'key': 'answer.style', 'value': {'verbosity': 'concise'},
            'source_message_id': mismatch['id'],
        }).status_code == 422


def test_preference_api_update_is_versioned_and_forget_needs_explicit_request(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app

    app = create_app(tmp_path, seed_defaults=False)
    repo = app.state.agent_service.repository
    conversation = repo.create_conversation()
    first = repo.add_message(conversation['id'], 'user', 'chat', '以后回答简洁一点，记住')
    second = repo.add_message(conversation['id'], 'user', 'chat', '以后回答详细一点，记住')
    ordinary = repo.add_message(conversation['id'], 'user', 'chat', '你好')
    forget = repo.add_message(conversation['id'], 'user', 'chat', '请忘记这个偏好，不要再记住')
    with TestClient(app) as client:
        created = client.post(f"/api/agent/conversations/{conversation['id']}/memories", json={
            'key': 'answer.style', 'value': {'verbosity': 'concise'}, 'source_message_id': first['id']}).json()
        updated = client.patch(f"/api/agent/memories/{created['memory_id']}", json={
            'value': {'verbosity': 'detailed'}, 'expected_version': 1, 'source_message_id': second['id']})
        assert updated.status_code == 200 and updated.json()['version'] == 2
        assert client.patch(f"/api/agent/memories/{created['memory_id']}", json={
            'value': {'verbosity': 'concise'}, 'expected_version': 1, 'source_message_id': first['id']}).status_code == 409
        assert client.delete(f"/api/agent/memories/{created['memory_id']}", params={'source_message_id': ordinary['id']}).status_code == 422
        assert client.delete(f"/api/agent/memories/{created['memory_id']}", params={'source_message_id': forget['id']}).json()['status'] == 'revoked'
