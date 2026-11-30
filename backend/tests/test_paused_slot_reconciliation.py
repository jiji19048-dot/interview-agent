import importlib.util
from pathlib import Path
import sqlite3
import pytest
from test_pause_resume_flow import paused
from app.main import create_app

spec=importlib.util.spec_from_file_location('slot_reconcile',Path(__file__).parents[1]/'scripts/reconcile_paused_slots.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


def test_preview_read_only_and_apply_idempotent(tmp_path):
    app=create_app(tmp_path);tasks,executor,task,session,run=paused(app,exhausted=True)
    db=tmp_path/'agent-runtime.sqlite';before=db.read_bytes()
    preview=module.reconcile(tmp_path)
    assert preview['roots'][0]['eligible']
    assert db.read_bytes()==before
    fingerprint=module.fingerprint(tmp_path/'questions.db')
    result=module.reconcile(tmp_path,apply=True,service_stopped=True,backup_dir=tmp_path/'first-backup')
    assert result['released']==[session.root['root_task_id']]
    assert module.fingerprint(tmp_path/'questions.db')==fingerprint
    count=len(executor.execution_control.roots.events(session.root['root_task_id']))
    result=module.reconcile(tmp_path,apply=True,service_stopped=True,backup_dir=tmp_path/'second-backup')
    assert not result['released']
    assert len(executor.execution_control.roots.events(session.root['root_task_id']))==count
    assert executor.execution_control.inspect(task['id'])['budget']['model_calls']['used']==1


def test_reconciliation_refuses_active_or_unknown_state(tmp_path):
    app=create_app(tmp_path);tasks,executor,task,session,run=paused(app)
    with pytest.raises(ValueError):module.reconcile(tmp_path,apply=True)
    with executor.execution_control.guards._transaction() as db:
        db.execute('UPDATE runtime_roots SET unknown_effects=1')
    assert not module.reconcile(tmp_path)['roots'][0]['eligible']
    with tasks._connect() as db:db.execute("UPDATE agent_runs SET status='running'")
    with pytest.raises(ValueError):module.reconcile(tmp_path,apply=True,service_stopped=True)
