import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from fastapi.testclient import TestClient

from app.main import create_app
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.agent.intent import IntentRouter


def _conversation(client):
    return client.post("/api/agent/conversations").json()["id"]


def _send(client, conversation_id, content, *, mode="auto", task_id=None):
    return client.post(f"/api/agent/conversations/{conversation_id}/messages", json={
        "mode": mode, "content": content, "task_id": task_id,
    })


def test_general_chat_uses_model_without_rag_or_task(tmp_path):
    class Model:
        def __init__(self):
            self.prompts = []

        def answer(self, prompt):
            self.prompts.append(prompt)
            if "意图分类" in prompt:
                return '{"intent":"chat"}'
            return "先休息一会儿，稍后我们再练一题。"

    model = Model()
    client = TestClient(create_app(tmp_path, model=model, seed_defaults=False))
    conversation_id = _conversation(client)
    response = _send(client, conversation_id, "今天学习有点累，随便聊聊")

    assert response.status_code == 200
    assert response.json()["mode"] == "chat"
    assert "休息" in response.json()["answer"]["answer"]
    assert response.json()["answer"]["citations"] == []
    conversation = client.get(f"/api/agent/conversations/{conversation_id}").json()
    assert conversation["tasks"] == []
    assert conversation["tool_events"] == []
    assert [item["mode"] for item in conversation["messages"]] == ["chat", "chat"]


def test_chat_uses_recent_turns_but_not_other_conversations(tmp_path):
    class Model:
        def __init__(self):
            self.prompts = []

        def answer(self, prompt):
            self.prompts.append(prompt)
            if "意图分类" in prompt:
                return '{"intent":"chat"}'
            return "我们可以慢慢来。"

    model = Model()
    client = TestClient(create_app(tmp_path, model=model, seed_defaults=False))
    first = _conversation(client)
    assert _send(client, first, "我明天要面试 FastAPI").status_code == 200
    assert _send(client, first, "能鼓励我一下吗").status_code == 200
    assert "我明天要面试 FastAPI" in model.prompts[-1]

    second = _conversation(client)
    assert _send(client, second, "今天聊点别的").status_code == 200
    assert "我明天要面试 FastAPI" not in model.prompts[-1]


def test_knowledge_question_still_uses_read_only_rag(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return '{"intent":"knowledge_qa"}'
            return "FastAPI 使用 Depends 声明依赖。"

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    conversation_id = _conversation(client)
    response = _send(client, conversation_id, "FastAPI 的依赖注入是什么？")

    assert response.status_code == 200
    assert response.json()["mode"] == "qa"
    assert response.json()["answer"]["answer_origin"] == "model_supplement"
    assert "非题库依据" in response.json()["answer"]["answer"]
    events = client.get(f"/api/agent/conversations/{conversation_id}").json()["tool_events"]
    assert [event["tool_name"] for event in events] == ["answer_question"]
    messages = client.get(f"/api/agent/conversations/{conversation_id}").json()["messages"]
    assert events[0]["user_message_id"] == messages[0]["id"]


def test_existing_tool_event_table_gains_message_link_without_losing_history(tmp_path):
    path = tmp_path / "questions.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TABLE agent_conversation_events (
               id INTEGER PRIMARY KEY, conversation_id INTEGER NOT NULL,
               tool_name TEXT NOT NULL, args_json TEXT NOT NULL, result_json TEXT,
               error TEXT, duration_ms INTEGER NOT NULL,
               created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"""
        )
        connection.execute(
            """INSERT INTO agent_conversation_events
               (conversation_id, tool_name, args_json, duration_ms)
               VALUES (1, 'answer_question', '{"query":"Redis"}', 100)"""
        )
    repo = AgentRepository(path)
    conversation = repo.create_conversation()
    message = repo.add_message(conversation["id"], "user", "qa", "FastAPI 是什么？")

    assert repo.list_conversation_tool_events(1)[0]["user_message_id"] is None
    repo.record_conversation_tool_event(
        conversation["id"], "answer_question", {"query": "FastAPI 是什么？"},
        result={"citation_count": 0}, user_message_id=message["id"],
    )
    assert repo.list_conversation_tool_events(conversation["id"])[-1]["user_message_id"] == message["id"]


def test_ambiguous_instruction_asks_for_clarification_without_tools(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return json.dumps({"intent": "clarify", "question": "你是想继续采集，还是查看上次结果？"}, ensure_ascii=False)
            raise AssertionError("Ambiguous instructions must not reach a tool")

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    conversation_id = _conversation(client)
    response = _send(client, conversation_id, "弄一下刚才那个")

    assert response.status_code == 200
    assert response.json()["mode"] == "clarify"
    assert "采集" in response.json()["answer"]["answer"]
    conversation = client.get(f"/api/agent/conversations/{conversation_id}").json()
    assert conversation["tasks"] == []
    assert conversation["tool_events"] == []


def test_invalid_intent_json_never_creates_task_for_small_talk(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return "not json"
            return "你好，我在这里。"

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    conversation_id = _conversation(client)
    response = _send(client, conversation_id, "今天心情怎么样")

    assert response.status_code == 200
    assert response.json()["mode"] == "chat"
    assert client.get(f"/api/agent/conversations/{conversation_id}").json()["tasks"] == []


def test_task_status_reads_existing_task_without_creating_plan(tmp_path):
    class Model:
        def answer(self, prompt):
            return '{"intent":"task_status"}'

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = _conversation(client)
    task = repo.create_task(conversation_id, "找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"],
    ))
    response = _send(client, conversation_id, "刚才的任务进度怎么样？")

    assert response.status_code == 200
    assert response.json()["mode"] == "task_status"
    assert response.json()["task"]["id"] == task["id"]
    assert len(repo.list_tasks(conversation_id)) == 1


def test_task_control_requires_ui_confirmation_and_does_not_mutate(tmp_path):
    class Model:
        def answer(self, prompt):
            return '{"intent":"task_control","action":"pause"}'

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = _conversation(client)
    task = repo.create_task(conversation_id, "找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"],
    ))
    repo.approve_task(task["id"], 1)
    response = _send(client, conversation_id, "暂停刚才的任务")

    assert response.status_code == 200
    assert response.json()["mode"] == "task_control"
    assert response.json()["action"] == "pause"
    assert response.json()["task"]["id"] == task["id"]
    assert repo.get_task(task["id"])["status"] == "queued"
    assert len(repo.list_tasks(conversation_id)) == 1


def test_task_control_rejects_missing_action_and_ambiguous_target(tmp_path):
    class Model:
        def answer(self, prompt):
            return '{"intent":"task_control","action":"cancel"}'

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = _conversation(client)
    for topic in ("Redis", "FastAPI"):
        repo.create_task(conversation_id, f"找 {topic} 面试题", TaskPlan(
            topic=topic, query=f"{topic} 面试题", sources=["github"],
        ))
    response = _send(client, conversation_id, "取消一个任务")

    assert response.status_code == 200
    assert response.json()["mode"] == "clarify"
    assert all(task["status"] == "awaiting_approval" for task in repo.list_tasks(conversation_id))


def test_modify_existing_task_revises_single_task_instead_of_creating_another(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return '{"intent":"task_modify"}'
            return json.dumps({"topic": "Redis", "query": "Redis 高级面试题",
                               "sources": ["github"], "limit": 5, "schedule": "once"})

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = _conversation(client)
    original = repo.create_task(conversation_id, "找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"],
    ))

    response = _send(client, conversation_id, "把刚才的任务改成只找进阶题")

    assert response.status_code == 200
    assert response.json()["task"]["id"] == original["id"]
    assert response.json()["task"]["version"] == 2
    assert len(repo.list_tasks(conversation_id)) == 1


def test_technical_followup_expands_search_query_from_prior_user_question(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return '{"intent":"knowledge_qa"}'
            return "Depends 用于声明依赖。"

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    conversation_id = _conversation(client)
    assert _send(client, conversation_id, "FastAPI 依赖注入是什么？").status_code == 200
    response = _send(client, conversation_id, "它和 Depends 有什么关系？")

    assert response.status_code == 200
    events = client.get(f"/api/agent/conversations/{conversation_id}").json()["tool_events"]
    assert "FastAPI" in events[-1]["args"]["query"]
    assert "Depends" in events[-1]["args"]["query"]


def test_explicit_task_control_and_status_route_without_model():
    router = IntentRouter(None)

    assert router.route("暂停刚才的任务").action == "pause"
    assert router.route("恢复任务 12").intent == "task_control"
    assert router.route("取消任务 12").action == "cancel"
    assert router.route("刚才任务采到了几道题？").intent == "task_status"
    assert router.route("如何暂停一个任务？").intent != "task_control"


def test_route_trace_is_persisted_and_linked_to_user_message(tmp_path):
    class Model:
        def answer(self, prompt):
            return '{"intent":"chat"}' if "意图分类" in prompt else "你好。"

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    conversation_id = _conversation(client)

    assert _send(client, conversation_id, "今天聊聊学习安排").status_code == 200
    conversation = client.get(f"/api/agent/conversations/{conversation_id}").json()

    assert len(conversation["route_events"]) == 1
    trace = conversation["route_events"][0]
    assert trace["user_message_id"] == conversation["messages"][0]["id"]
    assert trace["intent"] == "chat"
    assert trace["prompt_version"]
    assert trace["duration_ms"] >= 0


def test_modify_explicit_task_number_when_conversation_has_multiple_tasks(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return '{"intent":"task_modify"}'
            return json.dumps({"topic": "Redis", "query": "Redis 进阶面试题",
                               "sources": ["github"], "limit": 5, "schedule": "once"})

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = _conversation(client)
    redis = repo.create_task(conversation_id, "找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"],
    ))
    repo.create_task(conversation_id, "找 FastAPI 面试题", TaskPlan(
        topic="FastAPI", query="FastAPI 面试题", sources=["github"],
    ))

    response = _send(client, conversation_id, f"把任务 {redis['id']} 改成只要进阶题")

    assert response.status_code == 200
    assert response.json()["task"]["id"] == redis["id"]
    assert len(repo.list_tasks(conversation_id)) == 2


def test_route_feedback_records_correction_without_replaying_task(tmp_path):
    class Model:
        def answer(self, prompt):
            return '{"intent":"chat"}' if "意图分类" in prompt else "你好。"

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    conversation_id = _conversation(client)
    assert _send(client, conversation_id, "今天聊聊学习安排").status_code == 200
    before = client.get(f"/api/agent/conversations/{conversation_id}").json()
    user_message_id = before["messages"][0]["id"]

    response = client.post(f"/api/agent/messages/{user_message_id}/route-feedback", json={
        "corrected_intent": "knowledge_qa",
    })

    assert response.status_code == 200
    after = client.get(f"/api/agent/conversations/{conversation_id}").json()
    assert after["route_feedback"][0]["corrected_intent"] == "knowledge_qa"
    assert after["tasks"] == []
    assert after["tool_events"] == []
    assert client.post(f"/api/agent/messages/{user_message_id}/route-feedback", json={
        "corrected_intent": "delete_everything",
    }).status_code == 422


def test_task_status_reports_next_schedule_run(tmp_path):
    client = TestClient(create_app(tmp_path, model=None, seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = _conversation(client)
    task = repo.create_task(conversation_id, "每天找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"], schedule="daily",
    ))
    repo.approve_task(task["id"], 1)
    schedule = repo.ensure_schedule(task["id"])

    response = _send(client, conversation_id, "这个任务下次什么时候运行？")

    assert response.status_code == 200
    assert response.json()["mode"] == "task_status"
    assert schedule["next_run_at"][:16].replace("T", " ") in response.json()["answer"]["answer"]


def test_recurring_task_pause_targets_schedule_after_initial_run(tmp_path):
    client = TestClient(create_app(tmp_path, model=None, seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = _conversation(client)
    task = repo.create_task(conversation_id, "每天找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"], schedule="daily",
    ))
    repo.approve_task(task["id"], 1)
    schedule = repo.ensure_schedule(task["id"])
    repo.set_task_status(task["id"], "running")
    repo.set_task_status(task["id"], "completed")

    response = _send(client, conversation_id, "暂停这个每天任务")

    assert response.status_code == 200
    assert response.json()["mode"] == "task_control"
    assert response.json()["schedule_id"] == schedule["id"]
    assert response.json()["action"] == "pause"
    assert repo.list_schedules()[0]["enabled"] == 1


def test_task_transition_rechecks_state_after_waiting_for_writer(tmp_path):
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = repo.create_conversation()["id"]
    task = repo.create_task(conversation_id, "找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"],
    ))
    repo.approve_task(task["id"], 1)
    repo.set_task_status(task["id"], "running")
    writer = sqlite3.connect(repo.path)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE agent_tasks SET status='cancelled' WHERE id=?", (task["id"],))
    started = Event()

    def complete_after_lock():
        started.set()
        return repo.set_task_status(task["id"], "completed")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(complete_after_lock)
        assert started.wait(2)
        time.sleep(0.2)
        writer.commit()
        writer.close()
        with pytest.raises(ValueError, match="transition"):
            future.result(timeout=5)
    assert repo.get_task(task["id"])["status"] == "cancelled"


def test_model_task_reference_is_used_only_when_number_is_in_message(tmp_path):
    class Model:
        def answer(self, prompt):
            return json.dumps({"intent": "task_control", "action": "pause", "task_id": first_id})

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = _conversation(client)
    first = repo.create_task(conversation_id, "找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"],
    ))
    first_id = first["id"]
    repo.create_task(conversation_id, "找 FastAPI 面试题", TaskPlan(
        topic="FastAPI", query="FastAPI 面试题", sources=["github"],
    ))
    repo.approve_task(first_id, 1)

    explicit = _send(client, conversation_id, f"暂停第 {first_id} 个")
    assert explicit.status_code == 200
    assert explicit.json()["mode"] == "task_control"
    assert explicit.json()["task"]["id"] == first_id

    ambiguous = _send(client, conversation_id, "暂停某个任务")
    assert ambiguous.json()["mode"] == "clarify"


@pytest.mark.parametrize("content", [
    "可以介绍一下你的功能吗？", "你是什么助手？", "你的主要用途是什么？",
    "题库助手有什么功能？", "我可以怎样用你？",
])
def test_capability_questions_override_model_small_talk_guess(content):
    class Model:
        def answer(self, prompt):
            return '{"intent":"chat"}'

    assert IntentRouter(Model()).route(content).intent == "product_help"


def test_recurring_schedule_time_change_is_previewed_without_duplicate_task(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return '{"intent":"task_modify"}'
            return json.dumps({"topic": "Redis", "query": "Redis 面试题", "sources": ["github"],
                               "schedule": "daily", "run_at": "10:00"}, ensure_ascii=False)

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation_id = _conversation(client)
    task = repo.create_task(conversation_id, "每天找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"], schedule="daily", run_at="09:00",
    ))
    repo.approve_task(task["id"], 1)
    schedule = repo.ensure_schedule(task["id"])
    repo.set_task_status(task["id"], "running")
    repo.set_task_status(task["id"], "completed")

    response = _send(client, conversation_id, f"把任务 {task['id']} 改成每天 10:00 运行")

    assert response.status_code == 200
    assert response.json()["mode"] == "schedule_modify"
    assert response.json()["schedule_id"] == schedule["id"]
    assert response.json()["changes"] == {"run_at": "10:00"}
    assert "执行时间" in response.json()["answer"]["answer"]
    assert repo.list_schedules()[0]["run_at"] == "09:00"
    assert len(repo.list_tasks(conversation_id)) == 1
