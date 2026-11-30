import asyncio
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.agent.schemas import TaskPlan


def paused(app, *, exhausted=False):
    tasks=app.state.agent_service.repository
    executor=app.state.agent_executor
    task=tasks.create_task(tasks.create_conversation()['id'],'采集 Redis',
        TaskPlan(topic='Redis',query='Redis 面试题',sources=['web'],limit=1))
    tasks.approve_task(task['id'],1)
    tasks.claim_task(task['id'])
    run=tasks.start_run(task['id'],1)
    session=executor.execution_control.begin(task,run['id'],model_limit=1)
    if exhausted:
        with executor.execution_control.model_call(session):pass
    tasks.finish_task_run(task['id'],run['id'],1,'needs_attention',
        {'control_error':'BUDGET_EXHAUSTED'} if exhausted else {})
    executor.execution_control.finish(session,'needs_attention',{})
    tasks.finish_run(run['id'],'needs_attention',0,0)
    return tasks,executor,task,session,run


def test_zero_budget_resume_is_rejected_before_any_new_run(tmp_path):
    app=create_app(tmp_path,source_search=lambda _:pytest.fail('must not search'))
    tasks,executor,task,_,_=paused(app,exhausted=True)
    before=tasks.list_runs(task['id'])
    with TestClient(app) as client:
        for _ in range(2):
            response=client.post(f"/api/agent/tasks/{task['id']}/resume")
            assert response.status_code==409
            assert response.json()['detail']['reason_code']=='MODEL_BUDGET_EXHAUSTED'
    assert tasks.list_runs(task['id'])==before
    assert executor.execution_control.inspect(task['id'])['budget']['model_calls']['used']==1


def test_safe_stop_releases_slot_without_resetting_budget(tmp_path):
    app=create_app(tmp_path)
    tasks,executor,task,session,run=paused(app,exhausted=True)
    executor.execution_control.acknowledge_stopped(tasks,task,session,run['id'])
    info=executor.execution_control.inspect(task['id'])
    assert not info['root']['slot_owned']
    assert info['budget']['model_calls']['available']==0
    other=tasks.create_task(task['conversation_id'],'采集 FastAPI',
        TaskPlan(topic='FastAPI',query='FastAPI 面试题',sources=['web'],limit=1))
    assert tasks.approve_task(other['id'],1)['status']=='queued'


def test_safe_stop_cannot_release_before_run_has_finished(tmp_path):
    app=create_app(tmp_path)
    tasks,executor,task,session,run=paused(app)
    with tasks._connect() as db:db.execute("UPDATE agent_runs SET status='running' WHERE id=?",(run['id'],))
    assert not executor.execution_control.acknowledge_stopped(tasks,task,session,run['id'])
    assert executor.execution_control.inspect(task['id'])['root']['slot_owned']


def test_action_state_of_unstarted_task_is_read_only(tmp_path):
    app=create_app(tmp_path);tasks=app.state.agent_service.repository
    task=tasks.create_task(tasks.create_conversation()['id'],'Redis',TaskPlan(topic='Redis',query='Redis',sources=['web']))
    with TestClient(app) as client:
        response=client.get(f"/api/agent/tasks/{task['id']}/actions")
        assert response.status_code==200
        assert response.json()['reason_code']=='PLAN_NOT_APPROVED'
    assert not (tmp_path/'agent-runtime.sqlite').exists()


def test_old_stop_receipt_cannot_release_a_new_generation(tmp_path):
    app=create_app(tmp_path)
    tasks,executor,task,session,run=paused(app)
    assert executor.execution_control.acknowledge_stopped(tasks,task,session,run['id'])
    replacement=executor.execution_control.begin(task,'new-run')
    assert not executor.execution_control.acknowledge_stopped(tasks,task,session,run['id'])
    assert executor.execution_control.inspect(task['id'])['root']['slot_owned']
    executor.execution_control.check(replacement)


def test_cancellation_keeps_slot_until_active_producer_returns(tmp_path):
    app=create_app(tmp_path)
    tasks,executor,task,session,run=paused(app)
    # Reconstruct an active producer to exercise user cancellation, not a
    # graceful finish transition.
    live=executor.execution_control.begin(task,'active-run')
    root=executor.execution_control.roots.control(live.root['root_task_id'],'cancelled',expected_revision=1)
    assert root['slot_owned']
    executor.execution_control.finish(live,'cancelled',{})


def test_exhaustion_projection_cannot_erase_budget_block(tmp_path):
    from app.agent.task_actions import TaskActionService
    app=create_app(tmp_path)
    tasks,executor,task,session,run=paused(app,exhausted=True)
    with tasks._connect() as db:
        db.execute("UPDATE agent_tasks SET summary_json=? WHERE id=?", ('{"control_error":"MODEL_BUDGET_EXHAUSTED"}',task['id']))
    assert TaskActionService(tasks).read_action_state(task['id'])['reason_code']=='MODEL_BUDGET_EXHAUSTED'


def test_zero_model_budget_allows_saved_deterministic_finish(tmp_path):
    import json
    from app.agent.task_actions import TaskActionService
    app=create_app(tmp_path,source_search=lambda _:pytest.fail('must not search'))
    tasks,executor,task,session,run=paused(app,exhausted=True)
    with executor.execution_control.guards._transaction() as db:
        db.execute('CREATE TABLE collection_group_checkpoints (root TEXT,revision INTEGER,state_json TEXT,PRIMARY KEY(root,revision))')
        db.execute('INSERT INTO collection_group_checkpoints VALUES (?,?,?)', (session.root['root_task_id'],1,json.dumps({
            'task_id':task['id'],'version':1,'phase':'finish','index':1,'total':0,'turns':2,
            'query':'Redis','hits':[],'search_round':1,'after':None,'last_node':'advance','after_collection':None})))
    assert TaskActionService(tasks).read_action_state(task['id'])['can_resume']
    tasks.set_task_status(task['id'],'queued')
    result=asyncio.run(executor.run_task(task['id']))
    assert result['status']=='completed'
    assert executor.execution_control.inspect(task['id'])['budget']['model_calls']['used']==1


def test_unknown_effects_still_block_and_retain_slot(tmp_path):
    from app.agent.task_actions import TaskActionService
    app=create_app(tmp_path)
    tasks,executor,task,session,run=paused(app)
    with executor.execution_control.guards._transaction() as db:
        db.execute('UPDATE runtime_roots SET unknown_effects=1 WHERE root_task_id=?',(session.root['root_task_id'],))
    assert not executor.execution_control.acknowledge_stopped(tasks,task,session,run['id'])
    assert TaskActionService(tasks).read_action_state(task['id'])['reason_code']=='WRITE_RECONCILIATION_REQUIRED'


def test_unstarted_execution_does_not_fence_an_unknown_owner(tmp_path):
    from app.agent.runtime.root_state import RootStateError
    app=create_app(tmp_path)
    tasks,executor,task,session,run=paused(app)
    owner=executor.execution_control.begin(task,'reserved-before-start-run')
    with pytest.raises(RootStateError):executor._prepare_execution_session(task,'racing-worker')
    executor.execution_control.check(owner)


def test_start_run_failure_releases_only_the_unissued_lease(tmp_path,monkeypatch):
    app=create_app(tmp_path)
    tasks=app.state.agent_service.repository;executor=app.state.agent_executor
    task=tasks.create_task(tasks.create_conversation()['id'],'Redis',TaskPlan(topic='Redis',query='Redis',sources=['web']))
    tasks.approve_task(task['id'],1);task=tasks.claim_task(task['id'])
    def fail(*args,**kwargs):
        tasks.set_task_status(task['id'],'paused')
        raise ValueError('state changed')
    monkeypatch.setattr(tasks,'start_run',fail)
    asyncio.run(executor.run_claimed(task))
    assert not executor.execution_control.inspect(task['id'])['root']['slot_owned']
    assert not tasks.list_runs(task['id'])


def test_resume_request_replay_does_not_schedule_twice(tmp_path,monkeypatch):
    app=create_app(tmp_path);tasks,executor,task,session,run=paused(app)
    calls=[]
    async def dispatch(task_id):calls.append(task_id)
    monkeypatch.setattr(app.state.agent_service,'execute_approved_task',dispatch)
    url=f"/api/agent/tasks/{task['id']}/resume"
    with TestClient(app) as client:
        payload={'version':1,'request_id':'resume-once'}
        assert client.post(url,json=payload).status_code==200
        assert client.post(url,json=payload).status_code==200
        assert client.post(url,json={**payload,'version':2}).status_code==409
    assert calls==[task['id']]
    assert len(tasks.list_runs(task['id']))==1


def test_positive_but_insufficient_token_budget_blocks_before_run(tmp_path):
    import json
    from app.agent.runtime.resource_ledger import ResourceLedger
    from app.agent.runtime.guards import BudgetExhausted
    from app.agent.task_actions import TaskActionService
    app=create_app(tmp_path);tasks,executor,task,session,run=paused(app)
    ledger=ResourceLedger(executor.execution_control.path)
    ledger.ensure(session.root['root_task_id'],session.root['trace_id'])
    ledger.configure(session.root['root_task_id'],input_limit=100,request_id='initial')
    with pytest.raises(BudgetExhausted) as raised:
        ledger.reserve(session.root['root_task_id'],input_estimate=500,output_limit=100,group='E',model='fake')
    error=raised.value
    assert error.kind=='resource'
    summary={'control_error':error.code,'budget_kind':error.kind,'required_resources':error.required_resources}
    with tasks._connect() as db:db.execute('UPDATE agent_tasks SET summary_json=? WHERE id=?',(json.dumps(summary),task['id']))
    assert TaskActionService(tasks).read_action_state(task['id'])['reason_code']=='RESOURCE_BUDGET_EXHAUSTED'
    ledger.configure(session.root['root_task_id'],input_limit=1000,request_id='explicit-increase')
    assert TaskActionService(tasks).read_action_state(task['id'])['can_resume']
    assert len(tasks.list_runs(task['id']))==1
    assert tasks.list_runs(task['id'])[0]['id']==run['id']


@pytest.mark.parametrize('failure_point',['before_receipt','after_receipt'])
def test_crash_between_finish_receipt_and_release_recovers_conservatively(tmp_path,monkeypatch,failure_point):
    app=create_app(tmp_path);tasks,executor,task,session,run=paused(app)
    control=executor.execution_control
    if failure_point=='after_receipt':
        with monkeypatch.context() as patch:
            patch.setattr(control.roots,'release_quiescent_slot',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('simulated host stop')))
            with pytest.raises(RuntimeError):control.acknowledge_stopped(tasks,task,session,run['id'])
    assert control.inspect(task['id'])['root']['slot_owned']
    assert control.acknowledge_stopped(tasks,task,session,run['id'])
    assert not control.inspect(task['id'])['root']['slot_owned']
    assert control.acknowledge_stopped(tasks,task,session,run['id'])


def test_timeout_interruption_does_not_prove_producer_is_dead(tmp_path):
    app=create_app(tmp_path);tasks,executor,task,session,run=paused(app)
    with tasks._connect() as db:db.execute("UPDATE agent_runs SET status='interrupted' WHERE id=?",(run['id'],))
    assert not tasks.is_run_stopped(run['id'])
    assert not executor.execution_control.acknowledge_recovered_stop(tasks,task)


def test_recovered_stop_cannot_release_an_active_run(tmp_path):
    app=create_app(tmp_path);tasks,executor,task,session,run=paused(app)
    with tasks._connect() as db:db.execute("UPDATE agent_runs SET status='running' WHERE id=?",(run['id'],))
    assert not executor.execution_control.acknowledge_recovered_stop(tasks,task)
    assert executor.execution_control.inspect(task['id'])['root']['slot_owned']
