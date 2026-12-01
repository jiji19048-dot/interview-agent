import pytest
from test_collection_handoff import setup,candidate
from app.agent.runtime.collection_reconciliation import collection_stop_evidence


def test_completed_and_staged_batches_have_safe_stop_evidence(tmp_path):
    repo,pub,control,session,relay,task=setup(tmp_path)
    first=candidate(repo,'Redis RDB是什么？','first');second=candidate(repo,'Redis哨兵是什么？','second')
    relay.publish([first],'Redis');relay.publish([second],'Redis',_stage_only=True)
    proof=collection_stop_evidence(control.path,repo,task,session.run_id)
    assert proof['safe'] and proof['completed_batches']==proof['staged_batches']==1


def test_claimed_handler_without_receipt_cannot_be_declared_safe(tmp_path,monkeypatch):
    repo,pub,control,session,relay,task=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    monkeypatch.setattr(pub,'publish_candidates',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('unknown writer')))
    with pytest.raises(RuntimeError):relay.publish([cid],'Redis')
    proof=collection_stop_evidence(control.path,repo,task,session.run_id)
    assert not proof['safe'] and proof['reason']=='unresolved_handler'


def test_missing_batch_handoff_reference_does_not_hide_claimed_handler(tmp_path,monkeypatch):
    repo,pub,control,session,relay,task=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    monkeypatch.setattr(pub,'publish_candidates',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('unknown writer')))
    with pytest.raises(RuntimeError):relay.publish([cid],'Redis')
    with control.guards._transaction() as db:db.execute('UPDATE collection_governance_batches SET handoff_id=NULL')
    assert not collection_stop_evidence(control.path,repo,task,session.run_id)['safe']


def test_changed_frozen_candidate_cannot_be_reconciled(tmp_path):
    repo,pub,control,session,relay,task=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？');relay.publish([cid],'Redis',_stage_only=True)
    with repo._connect() as db:db.execute('UPDATE candidates SET source_answer=? WHERE id=?',('changed',cid))
    assert not collection_stop_evidence(control.path,repo,task,session.run_id)['safe']


def legacy_stopped_task(app):
    from app.agent.schemas import TaskPlan
    from app.agent.runtime.collection_handoff import CollectionGovernanceRelay
    from app.sources.contracts import SourcePost
    from datetime import datetime,timezone
    tasks=app.state.agent_service.repository;executor=app.state.agent_executor;questions=executor.questions
    task=tasks.create_task(tasks.create_conversation()['id'],'采集Docker',TaskPlan(topic='docker',query='Docker 面试题',sources=['github'],limit=20))
    tasks.approve_task(task['id'],1);tasks.claim_task(task['id']);run=tasks.start_run(task['id'],1)
    control=executor.execution_control;session=control.begin(task,run['id'])
    source=questions.create_agent_keyword('github','Docker 面试题','docker',task['id'],20)
    source_run,_=questions.start_run(source['id'],'2026-12-01',True)
    questions.finish_run(source_run['id'],'failed',post_count=0,candidate_count=1,question_count=0,error='historical handoff limit')
    cid=questions.add_candidate(SourcePost(platform='github',source_id='historical',title='Docker 面试题',body_text='Docker镜像分层是什么？',fetched_at=datetime.now(timezone.utc)),
        'Docker镜像分层是什么？',source_context='docker',source_config_id=source['id'])
    relay=CollectionGovernanceRelay(control,session,questions,executor.source_service.publication,lambda:tasks.get_task(task['id']))
    relay.publish([cid],_stage_only=True)
    args={'run_id':run['id'],'task_id':task['id'],'plan_version':1,'platform':'github','query':'Docker 面试题','remaining':20}
    reservation=control.reserve_tool(session,'historical')
    control.dispatch_tool(session,reservation,name='collect_keyword_source',args=args,effectful=True)
    control.uncertain_tool(reservation)
    tasks.record_event(task['id'],'source_attempt',result={'source_id':source['id'],'baseline_question_id':0,'accounting':'committed_receipts'},key=f"v1:source:github:{source['id']}",run_id=run['id'])
    tasks.finish_task_run(task['id'],run['id'],1,'needs_attention',{'control_error':'WRITE_RECONCILIATION_REQUIRED'})
    control.finish(session,'needs_attention',{});tasks.finish_run(run['id'],'needs_attention',0,1)
    tasks.set_task_status(task['id'],'cancelled')
    return task,reservation


def reconciliation_script():
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('collection_script',Path(__file__).parents[1]/'scripts/reconcile_collection_failures.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def test_old_cancelled_source_is_reconciled_without_business_changes(tmp_path):
    from app.main import create_app
    app=create_app(tmp_path);task,reservation=legacy_stopped_task(app);script=reconciliation_script()
    runtime=tmp_path/'agent-runtime.sqlite';before=runtime.read_bytes()
    preview=script.reconcile(tmp_path)
    assert preview['roots'][0]['eligible']
    assert runtime.read_bytes()==before
    budget=app.state.agent_executor.execution_control.inspect(task['id'])['budget']
    result=script.reconcile(tmp_path,apply=True,service_stopped=True,backup_dir=tmp_path/'first-backup')
    assert result['released_tasks']==[task['id']] and result['business_unchanged']
    assert app.state.agent_service.repository.get_task(task['id'])['status']=='cancelled'
    assert app.state.agent_executor.execution_control.inspect(task['id'])['budget']==budget
    second=script.reconcile(tmp_path,apply=True,service_stopped=True,backup_dir=tmp_path/'second-backup')
    assert second['released_tasks']==[]


def test_public_reconcile_endpoint_releases_stopped_cancelled_source(tmp_path):
    from app.main import create_app
    from fastapi.testclient import TestClient
    app=create_app(tmp_path);task,reservation=legacy_stopped_task(app)
    with TestClient(app) as client:
        assert client.get(f"/api/agent/tasks/{task['id']}/actions").json()['reconciliation_required'] is True
        result=client.post(f"/api/agent/tasks/{task['id']}/unknown-effects/{reservation.reservation_id}/reconcile")
        assert result.status_code==200,result.text
        assert not client.get(f"/api/agent/tasks/{task['id']}/runtime").json()['root']['slot_owned']
        assert client.get(f"/api/agent/tasks/{task['id']}/actions").json()['reconciliation_required'] is False
        assert app.state.agent_service.repository.get_task(task['id'])['status']=='cancelled'


def test_stale_generation_proof_cannot_settle_a_new_execution(tmp_path):
    from app.main import create_app
    app=create_app(tmp_path);task,reservation=legacy_stopped_task(app)
    executor=app.state.agent_executor;control=executor.execution_control
    proof=collection_stop_evidence(control.path,executor.questions,task,app.state.agent_service.repository.list_runs(task['id'])[-1]['id'])
    assert proof['safe']
    with control.guards._transaction() as db:db.execute('UPDATE runtime_roots SET lease_generation=lease_generation+1')
    with pytest.raises(ValueError):control.reconcile_legacy_effect(task,reservation.reservation_id,lambda row:{'safe_stop_evidence':proof})
    assert control.unknown_effects(task['id'])
    assert control.guards.reservation(reservation.reservation_id).state=='held_unknown'
