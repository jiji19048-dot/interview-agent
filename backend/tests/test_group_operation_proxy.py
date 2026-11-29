import sqlite3
import pytest
from app.agent.runtime.tool_proxy import GroupOperationProxy

def test_e_and_f_actions_are_registered_and_audited(tmp_path):
    e=GroupOperationProxy(tmp_path/'runtime.sqlite','E',root_id='root',revision=1,run_id='e',trace_id='t')
    e_subject={'count':2};e_grant=e.grant('governance.publish',subject=e_subject)
    with e.operation('governance.publish',subject=e_subject,grant_id=e_grant): pass
    f=GroupOperationProxy(tmp_path/'runtime.sqlite','F',root_id='root',revision=1,run_id='f',trace_id='t')
    f_subject={'item':'x'};f_grant=f.grant('practice.submit',subject=f_subject)
    with f.operation('practice.submit',subject=f_subject,grant_id=f_grant): pass
    with sqlite3.connect(tmp_path/'runtime.sqlite') as db:
        assert db.execute("SELECT COUNT(*) FROM runtime_group_operations WHERE status='completed'").fetchone()[0]==2

def test_group_cannot_borrow_another_group_action_and_failure_is_visible(tmp_path):
    f=GroupOperationProxy(tmp_path/'runtime.sqlite','F')
    with pytest.raises(PermissionError):
        with f.operation('governance.publish'): pass
    with pytest.raises(RuntimeError):
        subject={};grant=f.grant('practice.evaluate',subject=subject)
        with f.operation('practice.evaluate',subject=subject,grant_id=grant): raise RuntimeError('provider')
    with sqlite3.connect(tmp_path/'runtime.sqlite') as db:
        assert db.execute("SELECT status FROM runtime_group_operations WHERE action='practice.evaluate'").fetchone()[0]=='failed'

def test_grant_is_host_issued_single_use_and_scope_bound(tmp_path):
    proxy = GroupOperationProxy(tmp_path/'runtime.sqlite', 'E', root_id='root', revision=2)
    grant = proxy.grant('governance.publish', subject={'candidate_ids':[1,2]})
    with proxy.operation('governance.publish', subject={'candidate_ids':[1,2]}, grant_id=grant):
        pass
    with pytest.raises(PermissionError):
        with proxy.operation('governance.publish', subject={'candidate_ids':[1,2]}, grant_id=grant):
            pass
    other = proxy.grant('governance.publish', subject={'candidate_ids':[3]})
    with pytest.raises(PermissionError):
        with proxy.operation('governance.publish', subject={'candidate_ids':[1,2]}, grant_id=other):
            pass

def test_expired_grant_is_rejected(tmp_path):
    proxy = GroupOperationProxy(tmp_path/'runtime.sqlite', 'F', root_id='root', revision=1)
    grant = proxy.grant('practice.submit', subject={'item':'x'}, expires_at='2000-01-01T00:00:00Z')
    with pytest.raises(PermissionError, match='过期'):
        with proxy.operation('practice.submit', subject={'item':'x'}, grant_id=grant):
            pass

def test_group_action_without_host_grant_is_rejected(tmp_path):
    proxy=GroupOperationProxy(tmp_path/'runtime.sqlite','F')
    with pytest.raises(PermissionError,match='一次性授权'):
        with proxy.operation('practice.submit',subject={'item':'x'}):pass
