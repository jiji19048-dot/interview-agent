import json
import sqlite3

from fastapi.testclient import TestClient

from app.main import create_app
from app.questions.repository import QuestionRepository


class Model:
    def __init__(self):
        self.text_calls = []
        self.route_calls = []

    def answer(self, prompt):
        if "意图分类" in prompt:
            return '{"intent":"chat"}'
        raise AssertionError("Use the real AutoGen text bridge")

    async def answer_messages_stream(self, messages, *, max_output_tokens):
        if '当前角色：Router' in messages[0]['content']:
            self.route_calls.append(messages)
            yield '{"intent":"chat"}'
            return
        self.text_calls.append(messages)
        yield "先理解问题"
        yield "，再看证据。"


def make(tmp_path, model):
    client = TestClient(create_app(tmp_path, model=model, seed_defaults=False))
    conversation = client.post("/api/agent/conversations").json()["id"]
    return client, conversation


def test_chat_uses_real_autogen_stream_and_records_no_tool(tmp_path):
    model = Model()
    client, cid = make(tmp_path, model)
    response = client.post(f"/api/agent/conversations/{cid}/messages/stream", json={
        "content": "今天有点累，聊聊天", "mode": "auto"})
    assert response.status_code == 200
    assert "event: answer_delta" in response.text
    assert "event: turn_completed" in response.text
    assert len(model.text_calls) == 1
    assert model.text_calls[0][0]["role"] == "system"
    saved = client.get(f"/api/agent/conversations/{cid}").json()
    assert not saved["tool_events"] and not saved["tasks"]
    with sqlite3.connect(tmp_path / "agent-runtime.sqlite") as db:
        assert db.execute("SELECT status FROM runtime_text_runs").fetchall() == [("completed",),("completed",)]
    assert len(model.route_calls)==1


def test_chat_prompt_uses_only_explicit_conversation_preference(tmp_path):
    model = Model()
    client, cid = make(tmp_path, model)
    repo = client.app.state.agent_service.repository
    source = repo.add_message(cid, 'user', 'chat', '以后回答简洁一点，记住这个偏好')
    memory = client.app.state.agent_executor.memory.remember_preference(
        'local_user', 'answer.style', {'verbosity': 'concise'},
        source_message_id=str(source['id']), conversation_id=str(cid))
    assert client.app.state.agent_executor.memory.recall_preferences('local_user', str(cid))[0]['memory_id'] == memory['memory_id']

    response = client.post(f"/api/agent/conversations/{cid}/messages/stream", json={
        'content': '今天感觉有点累，陪我聊聊', 'mode': 'auto'})
    assert response.status_code == 200
    payload = json.loads(model.text_calls[-1][-1]['content'])
    assert payload['state']['answer_style'] == 'concise', payload
    assert payload['state']['group'] == 'a'
    assert memory['memory_id']


def test_bank_answer_keeps_evidence_and_uses_autogen(tmp_path):
    model = Model()
    client, cid = make(tmp_path, model)
    QuestionRepository(tmp_path / "questions.db").add_document_chunk(
        "pdf-test", "page 1", "FastAPI 使用 Depends 实现依赖注入。")
    response = client.post(f"/api/agent/conversations/{cid}/messages", json={
        "content": "FastAPI 如何实现依赖注入？", "mode": "qa"})
    assert response.status_code == 200, response.text
    result = response.json()["answer"]
    assert result["citations"][0]["location"] == "page 1"
    assert result["answer_origin"] == "bank_grounded"
    assert len(model.text_calls) == 1
    payload = json.loads(model.text_calls[0][-1]["content"])
    assert "FastAPI" in str(payload["evidence"])


def test_bank_without_evidence_labels_model_supplement(tmp_path):
    model = Model()
    client, cid = make(tmp_path, model)
    response = client.post(f"/api/agent/conversations/{cid}/messages", json={
        "content": "Redis 哨兵有什么作用？", "mode": "qa"})
    assert response.status_code == 200, response.text
    answer = response.json()["answer"]
    assert answer["citations"] == []
    assert answer["answer_origin"] == "model_supplement"
    assert "非题库依据" in answer["answer"]
    saved = client.get(f"/api/agent/conversations/{cid}").json()
    assert saved["tasks"] == []


def test_plain_public_rag_keeps_strict_policy(tmp_path):
    from app.search.service import SearchService
    class Never:
        def answer(self, prompt):
            raise AssertionError("Public strict search stays unchanged")
    result = SearchService(QuestionRepository(tmp_path / "strict.db"), Never(), embedder=False).ask("Redis")
    assert result["citations"] == []
    assert "依据" in result["answer"]


def test_runtime_status_tells_real_migration_scope_without_creating_data(tmp_path):
    client, _ = make(tmp_path, Model())
    result = client.get('/api/agent/runtime')
    assert result.status_code == 200
    assert result.json()['groups']['A'] == 'autogen_text'
    assert result.json()['groups']['B'] == 'autogen_groupchat_readonly'
    assert result.json()['groups']['C'] == 'autogen_groupchat'
    assert result.json()['adapter']['tools'] is False
    assert not (tmp_path / 'agent-runtime.sqlite').exists()
