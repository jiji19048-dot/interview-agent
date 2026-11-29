import asyncio
import pytest
from datetime import datetime, timezone

from app.agent.executor import TaskExecutor
from app.agent.repository import AgentRepository
from app.agent.runtime.guards import BudgetExhausted
from app.agent.runtime.group_teams import current_runner
from app.agent.schemas import TaskPlan
from app.jobs.service import SourceService
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def test_budget_after_publication_keeps_actual_count_and_pauses(tmp_path, monkeypatch):
    questions = QuestionRepository(tmp_path / "questions.db")
    tasks = AgentRepository(tmp_path / "questions.db")
    cid = tasks.create_conversation()["id"]
    task = tasks.create_task(cid, "采集 Redis 面试题", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["github"], limit=2))
    tasks.approve_task(task["id"], 1)
    async def collect(_):
        return [SourcePost(platform="github", source_id="partial", title="Redis 面试题",
            body_text="Redis RDB 持久化是什么？\n答案：Redis RDB 使用快照完成数据持久化。",
            fetched_at=datetime.now(timezone.utc))]
    processor = DocumentProcessor(questions, MediaStore(tmp_path / "media"))
    service = SourceService(questions, processor, collect)
    executor = TaskExecutor(tasks, questions, service, search=lambda _: [])
    session = executor.execution_control.begin(task, "prepare", model_limit=0,
                                               runtime_kind="autogen_groupchat")
    executor.execution_control.finish(session, "paused", {})
    publish = service.publication.publish_assessed_candidate
    def publish_then_hit_budget(*args, **kwargs):
        result = publish(*args, **kwargs)
        runner = current_runner()
        with runner.control.model_call(runner.session):
            raise AssertionError("zero model budget must forbid dispatch")
        return result
    monkeypatch.setattr(service.publication, "publish_assessed_candidate", publish_then_hit_budget)
    result = asyncio.run(executor.run_task(task["id"]))
    assert questions.count_questions() == 1
    assert result["status"] == "needs_attention"
    assert result["summary"]["new_questions"] == 1
    assert result["summary"]["control_error"] == BudgetExhausted.code
    assert executor.execution_control.inspect(task["id"])["root"]["status"] == "paused"
    assert executor.execution_control.unknown_effects(task["id"]) == []


def test_explicit_budget_resume_continues_a_known_stopped_batch(tmp_path, monkeypatch):
    from app.agent.runtime.collection_handoff import CollectionGovernanceRelay
    from app.agent.runtime.execution_control import ExecutionControl
    from app.agent.runtime.group_roles import GroupRoleRunner
    from app.agent.runtime.group_teams import group_scope
    questions = QuestionRepository(tmp_path / 'questions.db')
    task = {'id':1, 'conversation_id':1, 'version':1, 'approved_version':1, 'status':'running',
            'plan':{'topic':'Redis','sources':['github'],'limit':2}}
    control = ExecutionControl(tmp_path / 'agent-runtime.sqlite')
    first = control.begin(task, 'first', model_limit=0)
    processor = DocumentProcessor(questions, MediaStore(tmp_path / 'media'))
    from app.processing.publication import AutoPublicationService
    publication = AutoPublicationService(questions, processor)
    ids = []
    for index, text in enumerate(('Redis RDB 持久化是什么？','Redis 集群如何实现故障自动转移？')):
        ids.append(questions.add_candidate(SourcePost(platform='github',source_id=str(index),body_text=text,
            fetched_at=datetime.now(timezone.utc)),text,source_answer='Redis 持久化将内存数据保存到磁盘。'))
    original = publication.publish_assessed_candidate
    def pause_once(cid, *args, **kwargs):
        if cid == ids[1]:
            with control.model_call(first):
                raise AssertionError('must not dispatch')
        return original(cid, *args, **kwargs)
    monkeypatch.setattr(publication, 'publish_assessed_candidate', pause_once)
    relay = CollectionGovernanceRelay(control, first, questions, publication, lambda:task)
    with group_scope(GroupRoleRunner(control,first,lambda:None,lambda:task)), pytest.raises(BudgetExhausted):
        relay.publish(ids, 'Redis')
    assert questions.count_questions() == 1
    control.finish(first,'needs_attention',{})
    control.extend(1,revision=1,tool_calls=0,model_calls=2,request_id='user-resume')
    second = control.begin(task,'second')
    monkeypatch.setattr(publication, 'publish_assessed_candidate', original)
    resumed = CollectionGovernanceRelay(control,second,questions,publication,lambda:task)
    with group_scope(GroupRoleRunner(control,second,lambda:None,lambda:task)):
        resumed.resume_pending()
    assert questions.count_questions() == 2
