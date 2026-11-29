import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent.executor import TaskExecutor
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.main import create_app
from app.llm.client import OpenAICompatibleClient
from app.jobs.service import SourceService
from app.jobs.worker import run_worker
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from app.agent.scout import SearchHit


def _approved_web_task(tmp_path, query="Redis 面试题"):
    path = tmp_path / "questions.db"
    tasks = AgentRepository(path)
    questions = QuestionRepository(path)
    conversation = tasks.create_conversation()
    task = tasks.create_task(conversation["id"], query, TaskPlan(
        topic="Redis", query=query, sources=["web"],
    ))
    tasks.approve_task(task["id"], task["version"])
    return tasks, questions, task


def test_tool_trace_has_run_id_duration_and_redacted_export(tmp_path):
    tasks, questions, task = _approved_web_task(tmp_path, "Redis PRIVATE_TOKEN_123 面试题")
    result = asyncio.run(TaskExecutor(
        tasks, questions, None, search=lambda _query: [], max_calls=1,
    ).run_next())

    assert result["status"] == "needs_attention"
    runs = tasks.list_runs(task["id"])
    assert len(runs) == 1
    assert runs[0]["status"] == "needs_attention"
    assert runs[0]["duration_ms"] >= 0
    assert runs[0]["tool_calls"] == 1
    tool_event = next(event for event in tasks.list_events(task["id"]) if event["kind"] == "tool")
    assert tool_event["run_id"] == runs[0]["id"]
    assert tool_event["duration_ms"] >= 0

    export = tasks.export_trace(task["id"])
    assert export["runs"][0]["id"] == runs[0]["id"]
    assert export["events"][0]["run_id"] == runs[0]["id"]
    assert "PRIVATE_TOKEN_123" not in str(export)
    assert "args" not in export["events"][0]
    assert "result" not in export["events"][0]


def test_recovered_execution_marks_old_run_and_uses_new_id(tmp_path):
    tasks, questions, task = _approved_web_task(tmp_path)
    tasks.claim_next_task()
    first = tasks.start_run(task["id"], task["version"])
    tasks.record_event(
        task["id"], "tool", tool_name="search_public_sources",
        result={"hits": []}, key="v1:search:web:1", run_id=first["id"], duration_ms=12,
    )
    with tasks._connect() as connection:
        connection.execute(
            "UPDATE agent_tasks SET updated_at='2020-01-01 00:00:00' WHERE id=?", (task["id"],),
        )

    assert tasks.recover_interrupted() == 1
    interrupted = tasks.list_runs(task["id"])[0]
    assert interrupted["status"] == "interrupted"
    assert interrupted["duration_ms"] >= 0
    assert interrupted["tool_calls"] == 1
    result = asyncio.run(TaskExecutor(
        tasks, questions, None, search=lambda _query: [], max_calls=1,
    ).run_next())

    assert result["status"] == "needs_attention"
    runs = tasks.list_runs(task["id"])
    assert len(runs) == 2
    assert runs[0]["id"] != runs[1]["id"]
    assert [run["status"] for run in runs] == ["interrupted", "needs_attention"]


def test_pause_after_claim_returns_current_state_without_starting_run(tmp_path):
    tasks, questions, task = _approved_web_task(tmp_path)
    claimed = tasks.claim_next_task()
    tasks.set_task_status(task["id"], "paused")

    result = asyncio.run(TaskExecutor(tasks, questions, None, search=lambda _query: []).run_claimed(claimed))

    assert result["status"] == "paused"
    assert tasks.list_runs(task["id"]) == []


def test_interrupted_tool_start_counts_toward_plan_budget(tmp_path):
    tasks, questions, task = _approved_web_task(tmp_path)
    tasks.claim_next_task()
    old_run = tasks.start_run(task["id"], task["version"])
    tasks.record_event(
        task["id"], "tool_start", tool_name="search_public_sources",
        result={"call_key": "v1:search:web:1"},
        key=f"v1:tool_start:{old_run['id']}:1", run_id=old_run["id"],
    )
    with tasks._connect() as connection:
        connection.execute(
            "UPDATE agent_tasks SET updated_at='2020-01-01 00:00:00' WHERE id=?", (task["id"],),
        )
    tasks.recover_interrupted()
    searches = []

    result = asyncio.run(TaskExecutor(
        tasks, questions, None, search=lambda query: searches.append(query) or [], max_calls=1,
    ).run_next())

    assert result["status"] == "needs_attention"
    assert searches == []
    assert tasks.list_runs(task["id"])[0]["tool_calls"] == 1


def test_failed_run_trace_excludes_raw_exception(tmp_path):
    tasks, questions, task = _approved_web_task(tmp_path)

    def fail(_query):
        raise RuntimeError("PRIVATE_API_KEY_XYZ")

    result = asyncio.run(TaskExecutor(tasks, questions, None, search=fail).run_next())
    assert result["status"] == "failed"
    run = tasks.list_runs(task["id"])[0]
    assert run["status"] == "failed"
    assert run["failure_kind"] == "RuntimeError"
    assert "PRIVATE_API_KEY_XYZ" not in str(tasks.export_trace(task["id"]))


def test_refinement_records_reported_model_tokens_and_prompt_version(tmp_path):
    tasks, questions, task = _approved_web_task(tmp_path)

    def reply(_request):
        request=json.loads(_request.content)
        result=({'strategy':'refine','reason':'换词'} if '当前角色：c.plan_collection.v1' in request['messages'][0]['content']
                else {'query':'Redis 高频面试题','reason':'换词'})
        payload={
            "choices": [{"delta": {"content": json.dumps(result,ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
        }
        return httpx.Response(200,headers={'content-type':'text/event-stream'},
            text='data: '+json.dumps(payload,ensure_ascii=False)+'\n\ndata: [DONE]\n\n')

    model = OpenAICompatibleClient(
        "https://example.com/v1", "test-key", "test-model", transport=httpx.MockTransport(reply),
    )
    result = asyncio.run(TaskExecutor(
        tasks, questions, None, search=lambda _query: [], model=model, max_calls=2,
    ).run_next())

    assert result["status"] == "completed"
    run = tasks.list_runs(task["id"])[0]
    assert (run["prompt_tokens"], run["completion_tokens"]) == (24, 8)
    from app.agent.runtime.execution_control import ExecutionControl
    snapshot=ExecutionControl.read_snapshot(tmp_path/'agent-runtime.sqlite',task['id'])
    assert snapshot['budget']['model_calls']['used']==2
    decision = next(event for event in tasks.list_events(task["id"]) if event["kind"] == "decision")
    assert decision["prompt_version"] == "autogen-c-plan-source-v1"
    assert next(event for event in tasks.export_trace(task["id"])["events"]
                if event["kind"] == "decision")["prompt_version"] == "autogen-c-plan-source-v1"


def test_trace_api_is_read_only_and_reports_missing_task(tmp_path):
    client = TestClient(create_app(tmp_path, seed_defaults=False))
    conversation = client.post("/api/agent/conversations").json()
    task = client.app.state.agent_service.repository.create_task(
        conversation["id"], "Redis", TaskPlan(topic="Redis", query="Redis 面试题", sources=["web"]),
    )

    response = client.get(f"/api/agent/tasks/{task['id']}/trace")
    assert response.status_code == 200
    assert response.json() == {"task_id": task["id"], "runs": [], "events": []}
    assert client.get("/api/agent/tasks/999999/trace").status_code == 404


def test_second_task_does_not_claim_first_tasks_source_questions(tmp_path):
    path = tmp_path / "questions.db"
    tasks = AgentRepository(path)
    questions = QuestionRepository(path)
    url = "https://example.com/redis-interview"

    async def collector(_config):
        return [SourcePost(
            platform="web", source_id="redis-page", canonical_url=url,
            title="Redis 面试题", body_text="什么是 Redis RDB？\n答案：快照持久化。",
            fetched_at=datetime.now(timezone.utc),
        )]

    service = SourceService(
        questions, DocumentProcessor(questions, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector,
    )
    executor = TaskExecutor(tasks, questions, service, search=lambda _query: [SearchHit(url, "Redis 面试题")])
    summaries = []
    for _ in range(2):
        conversation = tasks.create_conversation()
        task = tasks.create_task(conversation["id"], "找 Redis", TaskPlan(
            topic="Redis", query="Redis 面试题", sources=["web"],
        ))
        tasks.approve_task(task["id"], 1)
        summaries.append(asyncio.run(executor.run_next())["summary"]["new_questions"])

    assert summaries == [1, 0]
    assert questions.count_questions() == 1


def test_keyword_retry_reconciles_committed_questions_without_resetting_run(tmp_path, monkeypatch):
    tasks = AgentRepository(tmp_path / "questions.db")
    questions = QuestionRepository(tmp_path / "questions.db")
    conversation = tasks.create_conversation()
    task = tasks.create_task(conversation["id"], "搜 Redis", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"],
    ))
    tasks.approve_task(task["id"], 1)
    collected = []

    async def collector(_config):
        collected.append(True)
        return [SourcePost(
            platform="github", source_id="redis-post", title="Redis 面试题",
            body_text="什么是 Redis RDB？\n答案：快照持久化。",
            fetched_at=datetime.now(timezone.utc),
        )]

    service = SourceService(
        questions, DocumentProcessor(questions, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector,
    )
    executor = TaskExecutor(tasks, questions, service)
    record_event = tasks.record_event

    def interrupt_after_write(task_id, kind, **kwargs):
        if kind == "tool" and kwargs.get("tool_name") == "collect_keyword_source":
            raise KeyboardInterrupt("worker stopped after import")
        return record_event(task_id, kind, **kwargs)

    monkeypatch.setattr(tasks, "record_event", interrupt_after_write)
    with pytest.raises(KeyboardInterrupt, match="worker stopped"):
        asyncio.run(executor.run_next())
    monkeypatch.setattr(tasks, "record_event", record_event)
    with tasks._connect() as connection:
        connection.execute(
            "UPDATE agent_tasks SET updated_at='2020-01-01 00:00:00' WHERE id=?", (task["id"],),
        )
    tasks.recover_interrupted()
    result = asyncio.run(executor.run_next())

    assert result["status"] == "completed"
    assert result["summary"]["new_questions"] == 1
    assert collected == [True]
    with questions._connect() as connection:
        run = connection.execute("SELECT question_count FROM crawl_runs").fetchone()
    assert run["question_count"] == 1


def test_worker_rechecks_stale_agent_tasks_each_cycle(tmp_path, monkeypatch):
    monkeypatch.setattr(QuestionRepository, "ensure_default_sources", lambda self: None)
    recovered = []
    original = AgentRepository.recover_interrupted

    def track_recovery(self):
        recovered.append(True)
        return original(self)

    async def no_task(_self):
        return None

    cycles = []

    async def stop_after_second_cycle(_seconds):
        cycles.append(True)
        if len(cycles) >= 2:
            raise RuntimeError("stop test worker")

    monkeypatch.setattr(AgentRepository, "recover_interrupted", track_recovery)
    monkeypatch.setattr(TaskExecutor, "run_next", no_task)
    monkeypatch.setattr("app.jobs.worker.asyncio.sleep", stop_after_second_cycle)
    with pytest.raises(RuntimeError, match="stop test worker"):
        asyncio.run(run_worker(tmp_path, interval_seconds=0, once=False))
    assert len(recovered) >= 2


def test_long_tool_call_refreshes_task_heartbeat(tmp_path, monkeypatch):
    tasks, questions, task = _approved_web_task(tmp_path)
    touched = []
    original = tasks.touch_task

    def track_touch(task_id):
        touched.append(task_id)
        original(task_id)

    executor = TaskExecutor(
        tasks, questions, None, search=lambda _query: [],
        max_calls=1, heartbeat_seconds=0.01,
    )

    async def slow_search(_name, _args, *, mode, approved):
        await asyncio.sleep(0.04)
        return {"hits": []}

    monkeypatch.setattr(tasks, "touch_task", track_touch)
    monkeypatch.setattr(executor.tools, "run_async", slow_search)
    result = asyncio.run(executor.run_next())

    assert result["status"] == "needs_attention"
    assert touched.count(task["id"]) >= 2
