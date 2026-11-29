"""End-to-end regressions for control signals and truthful SSE outcomes."""
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.agent.runtime.collection_handoff import governance_scope, publish_scoped
from app.agent.runtime.guards import BudgetExhausted
from app.agent.schemas import TaskPlan
from app.jobs.service import SourceService
from app.main import create_app
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def test_governance_boundary_preserves_budget_signal():
    error = BudgetExhausted("model allowance exhausted")
    def stop(*args):
        raise error
    with governance_scope(SimpleNamespace(publish=stop)):
        with pytest.raises(BudgetExhausted) as captured:
            publish_scoped(None, [1])
    assert captured.value is error


def test_source_does_not_swallow_budget_as_a_failed_source(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_agent_keyword("github", "Redis 面试题", "Redis", 1, 2)
    async def collect(_):
        return [SourcePost(
            platform="github", source_id="budget-source", title="Redis 面试题",
            body_text="Redis RDB 是什么？\n答案：RDB 是快照持久化机制。",
            fetched_at=datetime.now(timezone.utc),
        )]
    error = BudgetExhausted("model allowance exhausted")
    def stop(*args):
        raise error
    service = SourceService(repo, DocumentProcessor(repo, MediaStore(tmp_path / "media")), collect)
    async def run():
        with governance_scope(SimpleNamespace(publish=stop)):
            await service.run(source["id"])
    with pytest.raises(BudgetExhausted):
        asyncio.run(run())
    record = repo.latest_source_run(source["id"])
    assert record["status"] == "paused"
    assert record["candidate_count"] == 1
    assert repo.count_questions() == 0


@pytest.mark.parametrize("status", ["failed", "needs_attention", "paused", "cancelled"])
def test_approval_stream_never_reports_unsuccessful_task_as_completed(tmp_path, monkeypatch, status):
    app = create_app(tmp_path, source_search=lambda _: [])
    repo = app.state.agent_service.repository
    conversation = repo.create_conversation()
    task = repo.create_task(conversation["id"], "收集 Redis 题目",
                            TaskPlan(topic="Redis", query="Redis 面试题", sources=["github"]))
    async def finish(task_id, event_sink=None):
        return {**repo.get_task(task_id), "status": status,
                "summary": {"new_questions": 4, "reason": "bounded stop"}}
    monkeypatch.setattr(app.state.agent_service, "execute_approved_task", finish)
    with TestClient(app) as client:
        response = client.post(f"/api/agent/tasks/{task['id']}/approve/stream", json={"version": 1})
    assert response.status_code == 200
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    turn = next(event["data"] for event in events if event["event"] == "turn_completed")
    assert turn["status"] == status
    assert not any(event["event"] == "task_completed" for event in events)
    stopped = next(event["data"] for event in events if event["event"] == "task_stopped")
    assert stopped["summary"]["new_questions"] == 4


@pytest.mark.parametrize("status,summary,execution_status,outcome", [
    ("completed", {"new_questions": 10}, "finished", "target_reached"),
    ("completed", {"new_questions": 4}, "finished", "partial"),
    ("completed", {"new_questions": 0}, "finished", "no_results"),
    ("needs_attention", {"new_questions": 4, "control_error": "BUDGET_EXHAUSTED"}, "paused", "partial"),
    ("needs_attention", {"new_questions": 4, "control_error": "WRITE_RECONCILIATION_REQUIRED"}, "needs_reconciliation", "partial"),
    ("failed", {"new_questions": 4}, "failed", "partial"),
    ("failed", {"new_questions": 0}, "failed", "source_failed"),
    ("cancelled", {"new_questions": 4}, "cancelled", "cancelled"),
])
def test_result_contract_separates_lifecycle_from_verified_output(status, summary, execution_status, outcome):
    from app.agent.results import execution_result
    task = {"id": 1, "version": 2, "status": status, "plan": {"limit": 10}, "summary": summary}
    result = execution_result(task)
    assert result["execution_status"] == execution_status
    assert result["outcome"] == outcome
    assert result["new_questions"] == summary["new_questions"]
    assert result["target_reached"] is (summary["new_questions"] >= 10)


def test_original_answer_requirement_is_part_of_target_completion():
    from app.agent.results import execution_result
    result = execution_result({"id": 1, "version": 1, "status": "completed",
        "plan": {"limit": 2, "require_source_answer": True},
        "summary": {"new_questions": 2, "source_answers": 1, "ai_answers": 1}})
    assert result["outcome"] == "partial"
    assert result["target_reached"] is False


def test_knowledge_scan_summary_does_not_describe_candidates_as_new_questions():
    from app.agent.router_summary import RouterSummary
    from app.agent.results import execution_result
    task={'id':1,'version':1,'status':'completed','plan':{'topic':'知识图谱','limit':2},
          'summary':{'new_questions':0,'knowledge_engine':'autogen_groupchat','candidate_count':2,'scanned':2,'failed':0}}
    result=execution_result(task)
    assert result['operation_kind']=='knowledge_scan'
    text=RouterSummary._format(task,result,task['summary'])
    assert '扫描 2 道' in text and '2 条知识候选' in text
    assert '入库 0 道' not in text
