from app.agent.runtime.execution_control import ExecutionControl
from app.agent.runtime.guards import ExecutionContext, Gateway, ToolDefinition


def test_gateway_unknown_can_only_be_settled_by_server_resolver(tmp_path):
    control = ExecutionControl(tmp_path / 'runtime.sqlite')
    task = {'id': 1, 'conversation_id': 1, 'version': 1, 'status': 'running',
            'approved_version': 1}
    session = control.begin(task, 'run', tool_limit=2, model_limit=0)
    ctx = ExecutionContext(session.root['root_task_id'], 1, 'E', 'local_user', 'e-run')
    tool = ToolDefinition('domain-write', '1', frozenset({'E'}), 'domain_write')
    control.guards.issue_grant('g', context=ctx, tool=tool, arguments={'id': 1},
                               source='user_approval')
    gateway = Gateway(control.guards)
    gateway.register(tool, lambda _: (_ for _ in ()).throw(TimeoutError('provider')))
    result = gateway.invoke(context=ctx, tool_id='domain-write', version='1',
                            arguments={'id': 1}, idempotency_key='op', grant_id='g')
    assert result.state == 'unknown'
    # The endpoint receives the reservation id; resolve it from the gateway row.
    import sqlite3
    with sqlite3.connect(control.path) as db:
        reservation_id = db.execute('SELECT reservation_id FROM guard_executions WHERE execution_id=?',
                                    (result.execution_id,)).fetchone()[0]
    unresolved = control.reconcile_gateway_effect(task, reservation_id,
                                                  lambda _: {'complete': False})
    assert unresolved['status'] == 'unknown'
    settled = control.reconcile_gateway_effect(task, reservation_id,
                                                lambda meta: {'complete': True, 'result': {'saved': True}})
    assert settled['status'] == 'settled'
    assert control.guards.reservation(reservation_id).state == 'settled'
