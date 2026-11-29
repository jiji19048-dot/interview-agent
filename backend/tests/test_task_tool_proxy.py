import asyncio
import sqlite3

import pytest

from app.agent.executor import TaskExecutor, _root_session
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.questions.repository import QuestionRepository


def setup(tmp_path, group='C'):
    tasks = AgentRepository(tmp_path / 'questions.db')
    questions = QuestionRepository(tmp_path / 'questions.db')
    task = tasks.create_task(tasks.create_conversation()['id'], '搜 Redis 面试题',
        TaskPlan(topic='Redis', query='Redis 面试题', sources=['web']))
    tasks.approve_task(task['id'], 1)
    tasks.claim_task(task['id'])
    run = tasks.start_run(task['id'], 1)
    executor = TaskExecutor(tasks, questions, None, search=lambda _: [])
    session = executor.execution_control.begin(tasks.get_task(task['id']), run['id'], group=group)
    return tasks, task, executor, session


def test_approved_boolean_alone_cannot_invoke_real_write_tools(tmp_path):
    tasks, task, executor, session = setup(tmp_path)
    calls = []
    spec = executor.tools.spec('discover_knowledge_candidates')
    executor.tools._tools[spec.name] = type(spec)(spec.name, spec.access, lambda _: calls.append(1), spec.input_model)
    with pytest.raises(PermissionError):
        asyncio.run(executor.tools.run_async(spec.name, {}, mode='task', approved=True))
    assert not calls
    with sqlite3.connect(tmp_path/'agent-runtime.sqlite') as db:
        assert db.execute('SELECT status FROM runtime_tool_calls').fetchone()[0]=='rejected'


def test_group_boundary_and_stale_approval_stop_before_handler(tmp_path):
    tasks, task, executor, session = setup(tmp_path)
    token = _root_session.set(session)
    try:
        with pytest.raises(PermissionError):
            asyncio.run(executor.tools.run_async('discover_knowledge_candidates', {}, mode='task', approved=True))
        with tasks._connect() as db:
            db.execute('UPDATE agent_tasks SET approved_version=NULL WHERE id=?', (task['id'],))
        with pytest.raises(PermissionError):
            asyncio.run(executor.tools.run_async('search_public_sources', {'query':'Redis 面试题'}, mode='task', approved=True))
    finally:
        _root_session.reset(token)


def test_bound_task_arguments_cannot_target_another_task(tmp_path):
    tasks, task, executor, session = setup(tmp_path)
    token = _root_session.set(session)
    try:
        with pytest.raises(PermissionError):
            asyncio.run(executor.tools.run_async('collect_web_pages', {
                'hits':[], 'topic':'Redis', 'query':'Redis 面试题', 'remaining':1,
                'task_id':task['id']+1, 'plan_version':1, 'run_id':session.run_id,
            }, mode='task', approved=True))
    finally:
        _root_session.reset(token)


def test_actual_search_has_safe_proxy_audit_and_no_double_budget(tmp_path):
    from test_root_executor_binding import setup as seed
    tasks, questions, task = seed(tmp_path)
    executor = TaskExecutor(tasks, questions, None, search=lambda _: [], max_calls=1)
    asyncio.run(executor.run_task(task['id']))
    with sqlite3.connect(tmp_path/'agent-runtime.sqlite') as db:
        rows = db.execute('SELECT tool_name,actor_group,status,input_hash FROM runtime_tool_calls').fetchall()
    assert rows == [('search_public_sources','C','succeeded',rows[0][3])]
    assert len(rows[0][3]) == 64
    assert executor.execution_control.inspect(task['id'])['budget']['tool_calls']['used'] == 1


def test_user_proxy_approval_has_atomic_audit_and_stale_reject(tmp_path):
    from app.agent.runtime.tool_proxy import UserProxy
    tasks = AgentRepository(tmp_path/'questions.db')
    task=tasks.create_task(tasks.create_conversation()['id'], '采集Redis面试题',
        TaskPlan(topic='Redis',query='Redis面试题',sources=['web']))
    proxy=UserProxy(tasks)
    assert proxy.approve_task(task['id'],1)['approved_version']==1
    with pytest.raises(ValueError):proxy.approve_task(task['id'],1)
    with tasks._connect() as db:
        rows=db.execute('SELECT task_id,task_revision,kind FROM agent_approval_audit').fetchall()
    assert [tuple(r) for r in rows]==[(task['id'],1,'task_scope')]


def test_approval_audit_failure_rolls_back_authorization(tmp_path):
    tasks=AgentRepository(tmp_path/'questions.db')
    task=tasks.create_task(tasks.create_conversation()['id'],'搜Redis',
        TaskPlan(topic='Redis',query='Redis面试题',sources=['web']))
    with tasks._connect() as db:
        db.execute("""CREATE TRIGGER fail_approval BEFORE INSERT ON agent_approval_audit
                      BEGIN SELECT RAISE(ABORT,'audit unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError):tasks.approve_task(task['id'],1)
    assert tasks.get_task(task['id'])['approved_version'] is None


def test_source_scope_and_missing_identity_fields_cannot_bypass_task(tmp_path):
    tasks, task, executor, session=setup(tmp_path)
    token=_root_session.set(session)
    try:
        # This task allows web only, not GitHub or social platforms.
        with pytest.raises(PermissionError):
            asyncio.run(executor.tools.run_async('collect_keyword_source',{
                'platform':'github','topic':'Redis','query':'Redis 面试题','remaining':1,
                'task_id':task['id'],'plan_version':1,'run_id':session.run_id,
            },mode='task',approved=True))
        with pytest.raises(PermissionError):
            asyncio.run(executor.tools.run_async('collect_web_pages',{
                'hits':[],'topic':'Redis','query':'Redis 面试题','remaining':1,
            },mode='task',approved=True))
    finally:_root_session.reset(token)


def test_every_production_registered_tool_has_a_published_policy(tmp_path):
    from app.agent.runtime.tool_proxy import POLICIES,READ_TOOLS
    tasks,task,executor,session=setup(tmp_path)
    assert set(executor.tools._tools) <= set(POLICIES)|READ_TOOLS
    # A read-only conversation must not gain external search just by changing mode.
    with pytest.raises(PermissionError):
        asyncio.run(executor.tools.run_async('search_public_sources',{'query':'Redis面试题'},mode='qa',approved=False))


def test_tool_errors_do_not_store_private_arguments_or_exception_text(tmp_path):
    tasks,task,executor,session=setup(tmp_path)
    spec=executor.tools.spec('search_public_sources')
    def fail(args):raise ConnectionError('PRIVATE provider secret')
    executor.tools._tools[spec.name]=type(spec)(spec.name,spec.access,fail,spec.input_model)
    token=_root_session.set(session)
    try:
        with pytest.raises(ConnectionError):
            asyncio.run(executor.tools.run_async(spec.name,{'query':'PRIVATE search'},mode='task',approved=True))
    finally:_root_session.reset(token)
    with sqlite3.connect(tmp_path/'agent-runtime.sqlite') as db:
        row=db.execute('SELECT * FROM runtime_tool_calls').fetchone()
    assert 'PRIVATE' not in repr(row) and 'failed' in row


def test_cancel_during_last_audit_write_stops_handler(tmp_path):
    from app.agent.runtime.tool_proxy import TaskToolProxy,ToolAuthority
    from app.agent.tools import ToolRegistry
    state=[ToolAuthority('C',1,1,'run','root','trace',('web',),2)]
    proxy=TaskToolProxy(tmp_path/'runtime.sqlite',lambda:state[0])
    registry=ToolRegistry();registry.proxy=proxy
    calls=[]
    registry.register('collect_web_pages','write',lambda args:calls.append(args))
    finish=proxy._finish
    def cancel(execution_id,status):
        finish(execution_id,status)
        if status=='dispatched':state[0]=None
    proxy._finish=cancel
    with pytest.raises(PermissionError):
        registry.execute('collect_web_pages',{'task_id':1,'plan_version':1,'run_id':'run','remaining':1},mode='task',approved=True)
    assert not calls


def test_d_scope_cannot_upgrade_limited_scan_to_entire_bank(tmp_path):
    from app.agent.runtime.tool_proxy import TaskToolProxy,ToolAuthority
    from app.agent.tools import ToolRegistry
    authority=ToolAuthority('D',1,1,'run','root','trace',(),2,('fastapi',2,True,False))
    proxy=TaskToolProxy(tmp_path/'runtime.sqlite',lambda:authority)
    registry=ToolRegistry();registry.proxy=proxy
    calls=[]
    registry.register('discover_knowledge_candidates','write',lambda args:calls.append(args))
    with pytest.raises(PermissionError):
        registry.execute('discover_knowledge_candidates',{'topic':'all','limit':50,'only_unprocessed':True,'scan_all':True},mode='task',approved=True)
    assert not calls
    registry.execute('discover_knowledge_candidates',{'topic':'fastapi','limit':2,'only_unprocessed':True,'scan_all':False},mode='task',approved=True)
    assert len(calls)==1
