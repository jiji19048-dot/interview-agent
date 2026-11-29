import json
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, ValidationError

from app.agent.planner import TaskPlanner
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.agent.tools import ToolRegistry
from app.agent.executor import TaskExecutor
from app.agent.scout import SearchHit
from app.jobs.service import SourceService
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.search.service import SearchService
from app.sources.contracts import SourcePost
from app.main import create_app
from app.jobs.worker import run_worker


class PlanModel:
    def __init__(self):
        self.prompts = []

    def answer(self, prompt):
        self.prompts.append(prompt)
        return json.dumps({
            "topic": "Redis", "query": "Redis 持久化 面试题",
            "sources": ["nowcoder", "github"], "limit": 12,
            "months": 3, "require_source_answer": True,
            "difficulty": "advanced", "schedule": "once",
        }, ensure_ascii=False)


def test_conversation_is_named_from_first_substantive_user_message(tmp_path):
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    assert conversation["title"] is None

    repo.add_message(conversation["id"], "user", "chat", "你好")
    repo.add_message(conversation["id"], "assistant", "chat", "你好，有什么可以帮你？")
    assert repo.get_conversation(conversation["id"])["title"] is None

    repo.add_message(conversation["id"], "user", "task", "请帮我搜索 FastAPI 面试题，优先牛客")
    assert repo.get_conversation(conversation["id"])["title"] == "FastAPI 面试题"
    repo.add_message(conversation["id"], "user", "qa", "Redis 持久化是什么？")
    assert repo.list_conversations()[0]["title"] == "FastAPI 面试题"


def test_first_collection_plan_refines_conversation_title(tmp_path):
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    repo.add_message(conversation["id"], "user", "task", "帮我找牛客上面的关于 Redis 的面试题 10 道")
    repo.create_task(conversation["id"], "帮我找牛客上面的关于 Redis 的面试题 10 道", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["nowcoder"],
    ))
    assert repo.get_conversation(conversation["id"])["title"] == "Redis 面试题采集"


def test_greeting_before_topic_in_same_message_is_not_the_title(tmp_path):
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    repo.add_message(conversation["id"], "user", "qa", "你好，FastAPI 的依赖注入是什么？")
    assert repo.get_conversation(conversation["id"])["title"] == "FastAPI 的依赖注入是什么"


def test_existing_conversations_receive_titles_from_message_history(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE agent_conversations (id INTEGER PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE agent_messages (id INTEGER PRIMARY KEY, conversation_id INTEGER, role TEXT,
                mode TEXT, content TEXT, task_id INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            INSERT INTO agent_conversations (id) VALUES (1);
            INSERT INTO agent_messages (conversation_id, role, mode, content) VALUES
                (1, 'user', 'chat', '你好'),
                (1, 'assistant', 'chat', '你好'),
                (1, 'user', 'qa', 'Redis 持久化有哪些方式？');
        """)

    repo = AgentRepository(path)
    assert repo.get_conversation(1)["title"] == "Redis 持久化有哪些方式"


def test_planner_keeps_user_topic_and_validates_structured_plan():
    model = PlanModel()
    plan = TaskPlanner(model).plan("找近三个月 Redis 持久化进阶面试题，只看牛客和 GitHub，要原帖答案")

    assert plan.topic == "Redis"
    assert plan.sources == ["nowcoder", "github"]
    assert plan.require_source_answer is True
    assert "AI Agent" not in model.prompts[0]


def test_planner_rejects_model_topic_drift():
    class DriftModel:
        def answer(self, prompt):
            return json.dumps({
                "topic": "Agent", "query": "Agent 面试题", "sources": ["web"],
            }, ensure_ascii=False)

    with pytest.raises(ValueError, match="主题"):
        TaskPlanner(DriftModel()).plan("帮我搜 Redis 持久化面试题")


def test_run_once_followup_uses_previous_plan_without_model_guessing():
    class NoPlanningModel:
        def answer(self, prompt):
            raise AssertionError("A run-once follow-up must keep the existing plan")

    previous = TaskPlan(
        topic="ai infra", query="ai infra 面试题", sources=["web", "github"],
        limit=10, schedule="daily", run_at="09:00",
    )

    plan = TaskPlanner(NoPlanningModel()).plan("现在就执行一次呢", previous)

    assert plan.topic == previous.topic
    assert plan.query == previous.query
    assert plan.sources == previous.sources
    assert plan.limit == 10
    assert plan.schedule == "once"
    assert previous.schedule == "daily"


def test_run_once_followup_clones_completed_task_and_keeps_daily_schedule(tmp_path):
    class NoPlanningModel:
        def answer(self, prompt):
            raise AssertionError("The existing plan is sufficient for a one-off run")

    client = TestClient(create_app(tmp_path, model=NoPlanningModel(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    original = repo.create_task(conversation["id"], "每天收集10道 ai infra 面试题", TaskPlan(
        topic="ai infra", query="ai infra 面试题", sources=["web", "github"],
        limit=10, schedule="daily",
    ))
    repo.approve_task(original["id"], 1)
    repo.ensure_schedule(original["id"])
    repo.set_task_status(original["id"], "running")
    repo.set_task_status(original["id"], "completed")

    response = client.post(f"/api/agent/conversations/{conversation['id']}/messages", json={
        "mode": "task", "content": "现在就执行一次呢",
    })

    assert response.status_code == 200
    one_off = response.json()["task"]
    assert one_off["id"] != original["id"]
    assert one_off["status"] == "awaiting_approval"
    assert one_off["plan"]["topic"] == "ai infra"
    assert one_off["plan"]["limit"] == 10
    assert one_off["plan"]["schedule"] == "once"
    assert repo.get_task(original["id"])["plan"]["schedule"] == "daily"
    assert repo.list_schedules()[0]["source_task_id"] == original["id"]


def test_unified_chat_routes_questions_without_creating_collection_tasks(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return '{"intent":"task"}'
            if "采集要求转换" in prompt:
                raise AssertionError("A question must not be passed to the collection planner")
            return "先理解核心概念，再结合项目练习。"

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    conversation_id = client.post("/api/agent/conversations").json()["id"]
    for content in ("你是谁", "FastAPI 是什么？", "如何准备 Redis 面试？", "采集面试题有哪些风险？"):
        response = client.post(f"/api/agent/conversations/{conversation_id}/messages", json={
            "mode": "task", "content": content,
        })
        assert response.status_code == 200
        assert response.json()["mode"] == "qa"
        assert "task" not in response.json()
        if content == "你是谁":
            assert "面试题库助手" in response.json()["answer"]["answer"]
    assert client.get(f"/api/agent/conversations/{conversation_id}").json()["tasks"] == []
    events = client.get(f"/api/agent/conversations/{conversation_id}").json()["tool_events"]
    assert all(event["args"]["query"] != "你是谁" for event in events)


@pytest.mark.parametrize("content", [
    "我能让你干什么", "你能做什么？", "这个 Agent 有什么功能", "你能帮我做哪些事？",
])
@pytest.mark.parametrize("mode", ["task", "qa"])
def test_assistant_capability_questions_bypass_rag_and_planning(tmp_path, content, mode):
    class NoModelCalls:
        def answer(self, prompt):
            raise AssertionError("Capability questions must not invoke the model")

    client = TestClient(create_app(tmp_path, model=NoModelCalls(), seed_defaults=False))
    conversation_id = client.post("/api/agent/conversations").json()["id"]
    response = client.post(f"/api/agent/conversations/{conversation_id}/messages", json={
        "mode": mode, "content": content,
    })

    assert response.status_code == 200
    assert response.json()["mode"] == "qa"
    assert "搜集" in response.json()["answer"]["answer"]
    assert "题库" in response.json()["answer"]["answer"]
    assert response.json()["answer"]["citations"] == []
    conversation = client.get(f"/api/agent/conversations/{conversation_id}").json()
    assert conversation["tasks"] == []
    assert conversation["tool_events"] == []
    assert [item["mode"] for item in conversation["messages"]] == ["qa", "qa"]


@pytest.mark.parametrize("followup", [
    "还有什么其他的功能", "还有呢？", "除了这些还能做什么？",
])
def test_capability_followups_use_conversation_context_without_rag(tmp_path, followup):
    class NoModelCalls:
        def answer(self, prompt):
            raise AssertionError("Capability follow-ups must not invoke the model")

    client = TestClient(create_app(tmp_path, model=NoModelCalls(), seed_defaults=False))
    conversation_id = client.post("/api/agent/conversations").json()["id"]
    for content in ("我能让你干什么", followup):
        response = client.post(f"/api/agent/conversations/{conversation_id}/messages", json={
            "mode": "task", "content": content,
        })
        assert response.status_code == 200
        assert response.json()["mode"] == "qa"
    assert "PDF" in response.json()["answer"]["answer"]
    assert response.json()["answer"]["citations"] == []
    conversation = client.get(f"/api/agent/conversations/{conversation_id}").json()
    assert conversation["tasks"] == []
    assert conversation["tool_events"] == []


def test_technical_question_after_capability_reply_still_uses_rag(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return '{"intent":"qa"}'
            return "FastAPI 通过类型声明进行参数校验。"

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    conversation_id = client.post("/api/agent/conversations").json()["id"]
    client.post(f"/api/agent/conversations/{conversation_id}/messages", json={
        "mode": "task", "content": "你能做什么？",
    })
    response = client.post(f"/api/agent/conversations/{conversation_id}/messages", json={
        "mode": "task", "content": "FastAPI 的依赖注入是什么？",
    })
    assert response.status_code == 200
    assert response.json()["mode"] == "qa"
    events = client.get(f"/api/agent/conversations/{conversation_id}").json()["tool_events"]
    assert [event["tool_name"] for event in events] == ["answer_question"]
    messages = client.get(f"/api/agent/conversations/{conversation_id}").json()["messages"]
    assert events[0]["user_message_id"] == next(
        message["id"] for message in messages
        if message["role"] == "user" and message["content"] == "FastAPI 的依赖注入是什么？"
    )


def test_unified_chat_collects_only_explicit_collection_requests(tmp_path):
    class Model:
        def answer(self, prompt):
            if "意图分类" in prompt:
                return '{"intent":"task"}'
            return json.dumps({"topic": "FastAPI", "query": "FastAPI 面试题", "sources": ["github"],
                               "limit": 10, "schedule": "once"}, ensure_ascii=False)

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    conversation_id = client.post("/api/agent/conversations").json()["id"]
    response = client.post(f"/api/agent/conversations/{conversation_id}/messages", json={
        "mode": "task", "content": "帮我搜集 FastAPI 面试题",
    })
    assert response.status_code == 200
    assert response.json()["mode"] == "task"
    assert response.json()["task"]["plan"]["topic"] == "FastAPI"


def test_run_once_followup_reuses_pending_task(tmp_path):
    class Model:
        def answer(self, prompt):
            raise AssertionError("A run-once follow-up must reuse the existing plan")

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    original = repo.create_task(conversation["id"], "每天找 FastAPI 面试题", TaskPlan(
        topic="FastAPI", query="FastAPI 面试题", sources=["github"], schedule="daily",
    ))
    response = client.post(f"/api/agent/conversations/{conversation['id']}/messages", json={
        "mode": "task", "content": "现在就执行一次呢", "task_id": original["id"],
    })
    assert response.status_code == 200
    assert response.json()["task"]["id"] == original["id"]
    assert response.json()["task"]["plan"]["schedule"] == "once"
    assert len(repo.list_tasks(conversation["id"])) == 1


@pytest.mark.parametrize("status", ["awaiting_approval", "queued", "running"])
def test_run_once_followup_does_not_duplicate_existing_one_off_task(tmp_path, status):
    class Model:
        def answer(self, prompt):
            raise AssertionError("The existing plan must be reused")

    client = TestClient(create_app(tmp_path, model=Model(), seed_defaults=False))
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    original = repo.create_task(conversation["id"], "搜 FastAPI 面试题", TaskPlan(
        topic="FastAPI", query="FastAPI 面试题", sources=["github"], schedule="once",
    ))
    if status != "awaiting_approval":
        repo.approve_task(original["id"], original["version"])
    if status == "running":
        repo.set_task_status(original["id"], "running")

    response = client.post(f"/api/agent/conversations/{conversation['id']}/messages", json={
        "mode": "task", "content": "现在就执行一次呢",
    })
    assert response.status_code == 200
    assert response.json()["task"]["id"] == original["id"]
    assert response.json()["task"]["version"] == original["version"]
    assert response.json()["task"]["status"] == status
    assert len(repo.list_tasks(conversation["id"])) == 1
    if status in {"queued", "running"}:
        assert "请确认" not in repo.list_messages(conversation["id"])[-1]["content"]


@pytest.mark.parametrize("message", ["把刚才的任务现在执行一次", "现在跑一下刚才的任务", "执行上一条任务"])
def test_run_once_followup_understands_task_references(message):
    assert TaskPlanner.is_run_once_followup(message)


def test_plan_approval_is_versioned_and_claim_is_unique(tmp_path):
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    plan = TaskPlan(topic="Redis", query="Redis 面试题", sources=["github"])
    task = repo.create_task(conversation["id"], "搜 Redis 面试题", plan)

    assert task["status"] == "awaiting_approval"
    assert repo.claim_next_task() is None
    approved = repo.approve_task(task["id"], version=1)
    assert approved["status"] == "queued"
    assert repo.claim_next_task()["id"] == task["id"]
    assert repo.claim_next_task() is None

    repo.set_task_status(task["id"], "paused")
    revised = repo.revise_task(task["id"], "只要牛客", plan.model_copy(update={"sources": ["nowcoder"]}))
    assert revised["version"] == 2
    assert revised["approved_version"] is None
    assert revised["status"] == "awaiting_approval"
    with pytest.raises(ValueError, match="version"):
        repo.approve_task(task["id"], version=1)


def test_registry_denies_unknown_and_unapproved_write_tools():
    class SearchArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")
        query: str

    registry = ToolRegistry()
    registry.register("search_bank", "read", lambda args: args, input_model=SearchArgs)
    registry.register("import_questions", "write", lambda args: args)

    assert registry.execute("search_bank", {"query": "Redis"}, mode="qa", approved=False) == {"query": "Redis"}
    with pytest.raises(ValueError, match="unknown"):
        registry.execute("shell", {}, mode="task", approved=True)
    with pytest.raises(PermissionError, match="approval"):
        registry.execute("import_questions", {}, mode="task", approved=False)
    with pytest.raises(PermissionError, match="read-only"):
        registry.execute("import_questions", {}, mode="qa", approved=True)
    with pytest.raises(ValidationError):
        registry.execute("search_bank", {"query": "Redis", "sql": "DELETE FROM questions"}, mode="qa", approved=False)


def test_interrupted_approved_task_is_requeued_once(tmp_path):
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    task = repo.create_task(conversation["id"], "搜 Redis", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["web"],
    ))
    repo.approve_task(task["id"], 1)
    repo.claim_next_task()

    assert repo.recover_interrupted() == 0
    with repo._connect() as connection:
        connection.execute("UPDATE agent_tasks SET updated_at='2020-01-01 00:00:00' WHERE id=?", (task["id"],))
    assert repo.recover_interrupted() == 1
    assert repo.recover_interrupted() == 0
    assert repo.claim_next_task()["id"] == task["id"]


def test_collection_filters_missing_dates_and_answers_before_import(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "Redis 面试题", 5, "Redis")

    async def collector(_config):
        return [
            SourcePost(platform="github", source_id="old", body_text="什么是 Redis？\n答案：内存数据库。",
                       fetched_at=datetime.now(timezone.utc), published_at=datetime(2020, 1, 1, tzinfo=timezone.utc)),
            SourcePost(platform="github", source_id="unknown", body_text="什么是 Redis 持久化？\n答案：写入磁盘。",
                       fetched_at=datetime.now(timezone.utc)),
            SourcePost(platform="github", source_id="recent",
                       body_text="什么是 Redis RDB？\n答案：快照。\n如何配置 Redis AOF？",
                       fetched_at=datetime.now(timezone.utc), published_at=datetime.now(timezone.utc)),
        ]

    service = SourceService(repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector)
    run = asyncio.run(service.run(source["id"], local_date="2026-10-31", after=datetime(2026, 7, 31, tzinfo=timezone.utc),
                                  require_source_answer=True, max_questions=1))

    assert run["question_count"] == 1
    assert repo.count_questions() == 1
    assert "RDB" in repo.list_questions()[0]["title"]


def test_collection_enforces_topic_and_expert_question_filter(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "Redis 面试题", 5, "Redis")

    async def collector(_config):
        return [
            SourcePost(platform="github", source_id="off-topic", title="Agent 面试题",
                       body_text="什么是 Agent？\n答案：智能体。", fetched_at=datetime.now(timezone.utc)),
            SourcePost(platform="github", source_id="redis", title="Redis 面试题",
                       body_text="什么是 Redis？\n答案：内存数据库。\n如何设计 Redis 的高可用架构？\n答案：使用主从和哨兵。",
                       fetched_at=datetime.now(timezone.utc)),
        ]

    service = SourceService(repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector)
    run = asyncio.run(service.run(source["id"], local_date="2026-11-01", topic_filter="Redis", difficulty="expert"))

    assert run["question_count"] == 1
    assert "高可用" in repo.list_questions()[0]["title"]


def test_read_only_rag_does_not_write_embedding_cache(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    post = SourcePost(platform="web", source_id="redis", body_text="什么是 Redis 持久化？",
                      fetched_at=datetime.now(timezone.utc))
    candidate_id = repo.add_candidate(post, "什么是 Redis 持久化？")
    repo.approve(candidate_id, "Redis", ["Redis"])

    class EmbeddingModel:
        embedding_model = "test"
        base_url = "http://example.invalid"

        def embed(self, text):
            return [1.0, 0.0]

        def answer(self, prompt):
            return "Redis 会把数据保存到磁盘 [1]"

    search = SearchService(repo, EmbeddingModel())
    assert search.ask("Redis 持久化是什么？", read_only=True)["citations"]
    assert repo.load_search_embeddings("app.agent.test") == {}
    with repo._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM search_embeddings").fetchone()[0] == 0


def test_executor_imports_only_after_approval_and_records_tool_trace(tmp_path):
    questions = QuestionRepository(tmp_path / "questions.db")
    tasks = AgentRepository(tmp_path / "questions.db")
    conversation = tasks.create_conversation()
    task = tasks.create_task(conversation["id"], "找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["web"], limit=2,
    ))
    url = "https://example.com/redis-interview"

    async def collector(config):
        return [SourcePost(
            platform="web", source_id="redis-page", canonical_url=url,
            title="Redis 面试题", body_text="什么是 Redis RDB？\n答案：快照持久化。",
            fetched_at=datetime.now(timezone.utc),
        )]

    service = SourceService(
        questions, DocumentProcessor(questions, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector,
    )
    executor = TaskExecutor(tasks, questions, service, search=lambda query: [SearchHit(url, "Redis 面试题")])

    assert asyncio.run(executor.run_next()) is None
    assert questions.count_questions() == 0

    tasks.approve_task(task["id"], 1)
    completed = asyncio.run(executor.run_next())

    assert completed["status"] == "completed"
    assert completed["summary"]["new_questions"] == 1
    assert "Redis" in questions.list_questions()[0]["title"]
    assert [event["tool_name"] for event in tasks.list_events(task["id"]) if event["kind"] == "tool"] == [
        "search_public_sources", "collect_web_pages",
    ]


def test_executor_stops_at_tool_limit_before_a_write(tmp_path):
    questions = QuestionRepository(tmp_path / "questions.db")
    tasks = AgentRepository(tmp_path / "questions.db")
    conversation = tasks.create_conversation()
    task = tasks.create_task(conversation["id"], "找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["web"],
    ))
    tasks.approve_task(task["id"], 1)
    executor = TaskExecutor(tasks, questions, None, search=lambda query: [
        SearchHit("https://example.com/redis", "Redis 面试题"),
    ], max_calls=1)

    result = asyncio.run(executor.run_next())

    assert result["status"] == "needs_attention"
    assert questions.count_questions() == 0
    assert len([event for event in tasks.list_events(task["id"]) if event["kind"] == "tool"]) == 1


def test_executor_rewrites_empty_search_once_and_records_reason(tmp_path):
    questions = QuestionRepository(tmp_path / "questions.db")
    tasks = AgentRepository(tmp_path / "questions.db")
    conversation = tasks.create_conversation()
    task = tasks.create_task(conversation["id"], "搜 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["web"], limit=2,
    ))
    tasks.approve_task(task["id"], 1)
    queries = []
    url = "https://example.com/redis-questions"

    def search(query):
        queries.append(query)
        return [SearchHit(url, "Redis 高频面试题")] if "高频" in query else []

    class RewriteModel:
        def answer(self, prompt):
            if '当前角色：c.plan_collection.v1' in prompt:
                return json.dumps({'strategy':'refine','reason':'首次搜索没有相关页面'},ensure_ascii=False)
            return json.dumps({"query": "Redis 高频面试题", "reason": "首次搜索没有相关页面"}, ensure_ascii=False)

    async def collector(_config):
        return [SourcePost(platform="web", source_id="redis", canonical_url=url,
                           title="Redis 高频面试题", body_text="什么是 Redis RDB？\n答案：快照。",
                           fetched_at=datetime.now(timezone.utc))]

    service = SourceService(
        questions, DocumentProcessor(questions, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector,
    )
    result = asyncio.run(TaskExecutor(tasks, questions, service, search=search,
                                      model=RewriteModel()).run_next())

    assert result["status"] == "completed"
    assert result["summary"]["new_questions"] == 1
    assert queries == ["Redis 面试题", "Redis 高频面试题"]
    assert any(event["kind"] == "decision" and "首次搜索" in event["reason"]
               for event in tasks.list_events(task["id"]))


def test_one_time_chat_collection_does_not_enable_daily_source(tmp_path):
    questions = QuestionRepository(tmp_path / "questions.db")
    original = questions.create_source("github", "Redis 面试题", 5, "Redis")
    questions.archive_source(original["id"])
    tasks = AgentRepository(tmp_path / "questions.db")
    conversation = tasks.create_conversation()
    task = tasks.create_task(conversation["id"], "只搜一次 Redis", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"], schedule="once",
    ))
    tasks.approve_task(task["id"], 1)
    seen = []

    async def collector(config):
        seen.append(config["keywords"])
        return [SourcePost(platform="github", source_id="redis", title="Redis 面试题",
                           body_text="什么是 Redis？\n答案：内存数据库。",
                           fetched_at=datetime.now(timezone.utc))]

    service = SourceService(
        questions, DocumentProcessor(questions, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector,
    )
    result = asyncio.run(TaskExecutor(tasks, questions, service).run_next())

    assert result["status"] == "completed"
    assert result["summary"]["new_questions"] == 1
    assert seen == ["Redis 面试题"]
    with questions._connect() as connection:
        rows = connection.execute(
            "SELECT id, source_type, enabled, archived FROM source_configs WHERE platform='github' ORDER BY id"
        ).fetchall()
    assert [(row["source_type"], row["enabled"], row["archived"]) for row in rows] == [
        ("keyword", 0, 1), ("agent_keyword", 0, 0),
    ]


def test_resumed_task_keeps_previous_tool_calls_in_budget(tmp_path):
    questions = QuestionRepository(tmp_path / "questions.db")
    tasks = AgentRepository(tmp_path / "questions.db")
    conversation = tasks.create_conversation()
    task = tasks.create_task(conversation["id"], "找 Redis", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["web"],
    ))
    tasks.approve_task(task["id"], 1)
    tasks.claim_next_task()
    tasks.record_event(task["id"], "tool", tool_name="search_public_sources",
                       args={"query": "Redis 面试题"},
                       result={"hits": [{"url": "https://example.com/redis", "title": "Redis 面试题"}]},
                       key="v1:search:web:1")
    with tasks._connect() as connection:
        connection.execute("UPDATE agent_tasks SET updated_at='2020-01-01 00:00:00' WHERE id=?", (task["id"],))
    tasks.recover_interrupted()
    executor = TaskExecutor(tasks, questions, None, search=lambda query: [], max_calls=1)

    result = asyncio.run(executor.run_next())

    assert result["status"] == "needs_attention"
    assert questions.count_questions() == 0


def test_resumed_task_collects_page_created_before_interruption(tmp_path):
    questions = QuestionRepository(tmp_path / "questions.db")
    tasks = AgentRepository(tmp_path / "questions.db")
    conversation = tasks.create_conversation()
    task = tasks.create_task(conversation["id"], "找 Redis", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["web"],
    ))
    url = "https://example.com/redis-interview"
    questions.create_agent_page(url, "Redis 面试题", "Redis", 0, "Redis 面试题")
    tasks.approve_task(task["id"], 1)

    async def collector(_config):
        return [SourcePost(platform="web", source_id="redis-interview", canonical_url=url,
                           title="Redis 面试题", body_text="什么是 Redis RDB？\n答案：快照持久化。",
                           fetched_at=datetime.now(timezone.utc))]

    service = SourceService(
        questions, DocumentProcessor(questions, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector,
    )
    executor = TaskExecutor(tasks, questions, service, search=lambda query: [SearchHit(url, "Redis 面试题")])

    result = asyncio.run(executor.run_next())

    assert result["status"] == "completed"
    assert result["summary"]["new_questions"] == 1
    assert questions.count_questions() == 1


def test_chat_api_plans_approved_collection_and_read_only_qa(tmp_path):
    class Model:
        def answer(self, prompt):
            if "转换为一个 JSON 对象" in prompt:
                return json.dumps({
                    "topic": "Redis", "query": "Redis 面试题", "sources": ["web"],
                    "limit": 3, "schedule": "once",
                }, ensure_ascii=False)
            return "Redis RDB 是快照持久化 [1]"

    url = "https://example.com/redis-questions"

    async def collector(_config):
        return [SourcePost(platform="web", source_id="redis-questions", canonical_url=url,
                           title="Redis 面试题", body_text="什么是 Redis RDB？\n答案：快照持久化。",
                           fetched_at=datetime.now(timezone.utc))]

    client = TestClient(create_app(
        tmp_path, model=Model(), source_collector=collector,
        source_search=lambda query: [SearchHit(url, "Redis 面试题")],
    ))
    assert client.app.state.agent_executor.tools.spec("answer_question").access == "read"
    conversation_id = client.post("/api/agent/conversations").json()["id"]
    planned = client.post(
        f"/api/agent/conversations/{conversation_id}/messages",
        json={"mode": "task", "content": "搜 Redis 面试题"},
    )
    assert planned.status_code == 200
    task = planned.json()["task"]
    assert task["plan"]["topic"] == "Redis"
    assert client.get("/api/questions").json() == []

    approved = client.post(f"/api/agent/tasks/{task['id']}/approve", json={"version": 1})
    assert approved.status_code == 200
    detail = client.get(f"/api/agent/tasks/{task['id']}").json()
    assert detail["task"]["status"] == "completed"
    assert detail["task"]["summary"]["new_questions"] == 1
    assert len([event for event in detail["events"] if event["kind"] == "tool"]) == 2

    before = QuestionRepository(tmp_path / "questions.db").count_questions()
    answer = client.post(
        f"/api/agent/conversations/{conversation_id}/messages",
        json={"mode": "qa", "content": "Redis RDB 是什么？"},
    )
    assert answer.status_code == 200
    assert "快照" in answer.json()["answer"]["answer"]
    assert QuestionRepository(tmp_path / "questions.db").count_questions() == before
    conversation = client.get(f"/api/agent/conversations/{conversation_id}").json()
    assert conversation["tool_events"][-1]["tool_name"] == "answer_question"
    assert conversation["tool_events"][-1]["result"]["citation_count"] >= 1


def test_daily_worker_resumes_agent_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(QuestionRepository, "ensure_default_sources", lambda self: None)
    called = []

    async def fake_run_next(self):
        called.append(True)
        return None

    monkeypatch.setattr(TaskExecutor, "run_next", fake_run_next)
    asyncio.run(run_worker(tmp_path, interval_seconds=1, once=True))

    assert called == [True]


def test_approved_daily_task_materializes_once_per_due_date(tmp_path):
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    task = repo.create_task(conversation["id"], "每天找 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"], schedule="daily",
    ))
    repo.approve_task(task["id"], 1)
    today = datetime(2026, 10, 31, 10, tzinfo=timezone(timedelta(hours=8)))

    schedule = repo.ensure_schedule(task["id"], now=today)
    assert schedule["frequency"] == "daily"
    assert repo.materialize_due_schedules(now=today) == []

    tomorrow = today + timedelta(days=1)
    due = repo.materialize_due_schedules(now=tomorrow)
    assert len(due) == 1
    assert due[0]["approved_version"] == 1
    assert due[0]["status"] == "queued"
    assert repo.materialize_due_schedules(now=tomorrow) == []

    repo.set_schedule_enabled(schedule["id"], False)
    assert repo.materialize_due_schedules(now=tomorrow + timedelta(days=1)) == []


def test_schedule_can_change_time_and_be_archived(tmp_path):
    repo = AgentRepository(tmp_path / "questions.db")
    conversation = repo.create_conversation()
    task = repo.create_task(conversation["id"], "每周找 Redis", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"], schedule="weekly",
    ))
    repo.approve_task(task["id"], 1)
    now = datetime(2026, 10, 31, 10, tzinfo=timezone(timedelta(hours=8)))
    schedule = repo.ensure_schedule(task["id"], now=now)

    updated = repo.update_schedule(schedule["id"], run_at="10:15", weekday=2, now=now)
    assert updated["run_at"] == "10:15"
    assert updated["weekday"] == 2
    assert datetime.fromisoformat(updated["next_run_at"]).weekday() == 2

    repo.archive_schedule(schedule["id"])
    assert repo.list_schedules() == []
    assert repo.materialize_due_schedules(now=now + timedelta(days=14)) == []


def test_chat_api_saves_approved_recurring_task_and_template(tmp_path):
    class Model:
        def answer(self, prompt):
            return json.dumps({
                "topic": "Java 并发", "query": "Java 并发 面试题", "sources": ["web"],
                "schedule": "weekly", "run_at": "08:30", "weekday": 1,
            }, ensure_ascii=False)

    client = TestClient(create_app(tmp_path, model=Model(), source_search=lambda query: []))
    conversation_id = client.post("/api/agent/conversations").json()["id"]
    task = client.post(
        f"/api/agent/conversations/{conversation_id}/messages",
        json={"mode": "task", "content": "每周二 08:30 搜 Java 并发面试题"},
    ).json()["task"]
    client.post(f"/api/agent/tasks/{task['id']}/approve", json={"version": 1})

    schedules = client.get("/api/agent/schedules").json()
    assert len(schedules) == 1
    assert schedules[0]["plan"]["topic"] == "Java 并发"
    assert schedules[0]["run_at"] == "08:30"
    assert client.patch(f"/api/agent/schedules/{schedules[0]['id']}", json={"enabled": False}).json()["enabled"] == 0
    changed = client.patch(f"/api/agent/schedules/{schedules[0]['id']}", json={"run_at": "10:15", "weekday": 3})
    assert changed.status_code == 200
    assert changed.json()["run_at"] == "10:15"

    saved = client.post("/api/agent/templates", json={"name": "Java 周二", "task_id": task["id"]})
    assert saved.status_code == 200
    assert client.get("/api/agent/templates").json()[0]["name"] == "Java 周二"
    reused = client.post(
        f"/api/agent/templates/{saved.json()['id']}/use",
        json={"conversation_id": conversation_id},
    )
    assert reused.status_code == 200
    assert reused.json()["plan"] == task["plan"]
    assert reused.json()["status"] == "awaiting_approval"
    assert client.delete(f"/api/agent/schedules/{schedules[0]['id']}").status_code == 200
    assert client.get("/api/agent/schedules").json() == []


def test_homepage_exposes_agent_conversation_controls(tmp_path):
    page = TestClient(create_app(tmp_path)).get("/").text

    assert 'id="agent-view"' in page
    assert 'id="agent-composer"' in page
    assert 'id="model-settings-dialog"' in page
    assert 'agent-task-panel' not in page
    assert 'data-agent-mode="qa"' not in page
    assert 'data-agent-mode="task"' not in page
