import asyncio

from app.agent.executor import TaskExecutor
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.questions.repository import QuestionRepository


def setup(tmp_path):
    repo = AgentRepository(tmp_path / 'questions.db')
    questions = QuestionRepository(tmp_path / 'questions.db')
    cid = repo.create_conversation()['id']
    task = repo.create_task(cid, '搜 Redis 面试题', TaskPlan(topic='Redis', query='Redis 面试题', sources=['web']))
    repo.approve_task(task['id'], 1)
    return repo, questions, task


def test_actual_executor_binds_root_and_budget_does_not_reset_after_reopen(tmp_path):
    repo, questions, task = setup(tmp_path)
    searches = []
    def search(query):
        searches.append(query)
        return []
    first = TaskExecutor(repo, questions, None, search=search, max_calls=1)
    result = asyncio.run(first.run_task(task['id']))
    info = first.execution_control.inspect(task['id'])
    assert info['root']['trace_id']
    assert info['budget']['tool_calls']['used'] == 1
    assert info['root']['runtime_kind'] == 'autogen_groupchat'
    assert result['status'] == 'needs_attention'
    assert searches == ['Redis 面试题']


def test_second_task_does_not_run_while_first_root_paused(tmp_path):
    repo, questions, first = setup(tmp_path)
    executor = TaskExecutor(repo, questions, None, search=lambda _: [])
    session = executor.execution_control.begin(first, 'reserved-root-owner', tool_limit=5)
    executor.execution_control.finish(session, 'paused', {})
    second = repo.create_task(first['conversation_id'], '搜 FastAPI 面试题',
        TaskPlan(topic='FastAPI', query='FastAPI 面试题', sources=['web']))
    repo.approve_task(second['id'], 1)
    result = asyncio.run(executor.run_task(second['id']))
    assert result['status'] == 'needs_attention'
    assert '会话' in result['summary']['reason']
    assert not any(e['kind'] == 'tool_start' for e in repo.list_events(second['id']))


def test_tool_budget_extension_allows_unfinished_graph_to_resume(tmp_path):
    from app.agent.scout import SearchHit
    repo, questions, task = setup(tmp_path)
    executor = TaskExecutor(repo, questions, None,
        search=lambda _: [SearchHit('https://example.com/redis-interview','Redis 面试题')], max_calls=1)
    executor.tools._tools['collect_web_pages'] = executor.tools._tools['collect_web_pages'].__class__(
        'collect_web_pages', 'write', lambda _: {'new_questions': 0},
        executor.tools._tools['collect_web_pages'].input_model)
    first = asyncio.run(executor.run_task(task['id']))
    assert first['status'] == 'needs_attention'
    executor.execution_control.extend(task['id'], revision=1, tool_calls=1, model_calls=0, request_id='allow-one')
    repo.set_task_status(task['id'], 'queued')
    second = asyncio.run(executor.run_task(task['id']))
    assert second['status'] == 'completed', second
    assert executor.execution_control.inspect(task['id'])['budget']['tool_calls']['used'] == 2


def test_cancelling_idle_paused_task_releases_runtime_slot(tmp_path):
    repo, questions, first = setup(tmp_path)
    executor = TaskExecutor(repo, questions, None, search=lambda _: [])
    session = executor.execution_control.begin(first, 'owner', tool_limit=5)
    assert executor.execution_control.abort_unissued(repo,first,session)
    repo.set_task_status(first['id'], 'cancelled')
    assert executor.execution_control.inspect(first['id'])['root']['slot_owned'] is False
    second = repo.create_task(first['conversation_id'], '搜 Redis 面试题',
        TaskPlan(topic='Redis',query='Redis 面试题',sources=['web']))
    assert executor.execution_control.begin(second, 'new-owner', tool_limit=5)


def test_legacy_plan_revision_immediately_fences_old_runtime_lease(tmp_path):
    import pytest
    repo, questions, first = setup(tmp_path)
    repo.set_task_status(first['id'], 'paused')
    executor = TaskExecutor(repo, questions, None, search=lambda _: [])
    session = executor.execution_control.begin(first, 'owner', tool_limit=5)
    repo.revise_task(first['id'], '改成Redis高频题',TaskPlan(topic='Redis',query='Redis 高频题',sources=['web']))
    with pytest.raises(RuntimeError):
        executor.execution_control.check(session)
    assert executor.execution_control.inspect(first['id'])['root']['task_revision'] == 2


def test_discovery_uses_same_root_tool_budget(tmp_path):
    from dataclasses import replace
    repo, questions, _ = setup(tmp_path)
    discovery = repo.create_task(repo.list_conversations()[0]['id'], '扫描题库提取知识点',
        TaskPlan(topic='知识图谱',query='扫描题库发现新知识点',sources=['web']))
    repo.approve_task(discovery['id'], 1)
    executor = TaskExecutor(repo, questions, None, search=lambda _: [])
    session = executor.execution_control.begin(discovery,'prepare',tool_limit=0)
    executor.execution_control.finish(session,'paused',{})
    calls=[]
    executor.tools._tools['discover_knowledge_candidates'] = replace(
        executor.tools.spec('discover_knowledge_candidates'), handler=lambda _: calls.append(True) or {})
    result = asyncio.run(executor.run_task(discovery['id']))
    assert result['status']=='needs_attention'
    assert calls==[]


def test_caught_model_exhaustion_cannot_commit_completed_task(tmp_path):
    from dataclasses import replace
    import httpx
    from app.llm.client import OpenAICompatibleClient
    repo, questions, _ = setup(tmp_path)
    discovery = repo.create_task(repo.list_conversations()[0]['id'], '扫描题库提取知识点',
        TaskPlan(topic='知识图谱',query='扫描题库发现新知识点',sources=['web']))
    repo.approve_task(discovery['id'],1)
    model=OpenAICompatibleClient('https://model.test','test-key','deepseek-chat',transport=httpx.MockTransport(
        lambda _:httpx.Response(200,json={'choices':[{'message':{'content':'答案'}}]})))
    executor=TaskExecutor(repo,questions,None,search=lambda _:[],model=model)
    session=executor.execution_control.begin(discovery,'prepare',tool_limit=2,model_limit=1)
    executor.execution_control.finish(session,'paused',{})
    def scan(_):
        model.answer('first')
        try:
            model.answer('second')
        except RuntimeError:
            pass
        return {'candidate_count':0,'scanned':0,'skipped':0}
    executor.tools._tools['discover_knowledge_candidates']=replace(
        executor.tools.spec('discover_knowledge_candidates'),handler=scan)
    result=asyncio.run(executor.run_task(discovery['id']))
    assert result['status']=='needs_attention'
    assert executor.execution_control.inspect(discovery['id'])['root']['status']=='paused'


def test_refinement_budget_caught_by_fallback_still_pauses_root(tmp_path):
    import httpx
    from app.llm.client import OpenAICompatibleClient
    repo, questions, first=setup(tmp_path)
    repo.set_task_status(first['id'],'paused')
    revised=repo.revise_task(first['id'],'搜Redis高频面试题',TaskPlan(
        topic='Redis',query='Redis 高频面试题',sources=['web']))
    repo.approve_task(revised['id'],revised['version'])
    model=OpenAICompatibleClient('https://model.test','test-key','deepseek-chat',transport=httpx.MockTransport(
        lambda _:(_ for _ in ()).throw(AssertionError('zero model budget forbids dispatch'))))
    executor=TaskExecutor(repo,questions,None,search=lambda _:[],model=model)
    session=executor.execution_control.begin(revised,'prepare',model_limit=0)
    executor.execution_control.finish(session,'paused',{})
    result=asyncio.run(executor.run_task(revised['id']))
    assert result['status']=='needs_attention'
    assert executor.execution_control.inspect(revised['id'])['root']['status']=='paused'


def test_approved_busy_conversation_does_not_auto_run_next_task(tmp_path):
    repo, questions, first=setup(tmp_path)
    second=repo.create_task(first['conversation_id'],'搜FastAPI题目',TaskPlan(
        topic='FastAPI',query='FastAPI 面试题',sources=['web']))
    waiting=repo.approve_task(second['id'],1)
    assert waiting['status']=='needs_attention'
    assert waiting['summary']['queue_confirmation_required'] is True
    executor=TaskExecutor(repo,questions,None,search=lambda _:[])
    asyncio.run(executor.run_task(first['id']))
    assert repo.get_task(second['id'])['status']=='needs_attention'
    assert asyncio.run(executor.run_next()) is None
