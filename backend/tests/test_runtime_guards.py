from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from app.agent.runtime.guards import (
    BudgetExhausted, ExecutionContext, Gateway, GuardError, GuardStore,
    IdempotencyConflict, PermissionDenied, ToolDefinition,
)


@pytest.fixture
def store(tmp_path):
    return GuardStore(tmp_path / 'guards.sqlite')


def test_last_root_quota_is_atomic_across_connections_and_revisions(store):
    store.create_budget('root', model_calls=1, tool_calls=0)
    barrier = Barrier(2)

    def reserve(key):
        other = GuardStore(store.path)
        barrier.wait()
        try:
            return other.reserve('root', kind='model', operation_key=key)
        except BudgetExhausted:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(reserve, ['one', 'two']))
    winner, = [r for r in results if r is not None]
    store.dispatch(winner.reservation_id)
    store.settle(winner.reservation_id)
    store.set_revision('root', 2)
    with pytest.raises(BudgetExhausted):
        store.reserve('root', kind='model', operation_key='three', task_revision=2)
    assert store.budget('root')['model_calls']['used'] == 1


def test_reservation_release_unknown_hold_and_idempotency_survive_reopen(store):
    store.create_budget('root', model_calls=1, tool_calls=1)
    r = store.reserve('root', kind='model', operation_key='one')
    assert store.reserve('root', kind='model', operation_key='one') == r
    with pytest.raises(IdempotencyConflict):
        store.reserve('root', kind='tool', operation_key='one')
    store.release(r.reservation_id)
    r = store.reserve('root', kind='model', operation_key='two')
    store.dispatch(r.reservation_id)
    store.hold_unknown(r.reservation_id)
    reopened = GuardStore(store.path)
    assert reopened.reservation(r.reservation_id).state == 'held_unknown'
    with pytest.raises(GuardError):
        reopened.release(r.reservation_id)
    with pytest.raises(BudgetExhausted):
        reopened.reserve('root', kind='model', operation_key='three')
    reopened.settle(r.reservation_id)
    reopened.settle(r.reservation_id)
    assert reopened.budget('root')['model_calls']['used'] == 1


@pytest.fixture
def configured(store):
    store.create_budget('root', model_calls=0, tool_calls=8)
    ctx = ExecutionContext('root', 1, 'E', 'user', 'run')
    tool = ToolDefinition('overwrite', '1', frozenset({'E'}), 'destructive')
    return store, ctx, tool


def grant(store, ctx, tool, args, **kwargs):
    store.issue_grant('grant', context=ctx, tool=tool, arguments=args,
                      source='user_approval', **kwargs)


def test_gateway_blocks_missing_approval_wrong_group_revision_and_scope(configured):
    store, ctx, tool = configured
    gateway = Gateway(store)
    calls = []
    gateway.register(tool, lambda args: calls.append(args))
    args = {'question': 'q1', 'expected_version': 3}
    with pytest.raises(PermissionDenied):
        gateway.invoke(context=ctx, tool_id=tool.tool_id, version='1',
                       arguments=args, idempotency_key='no-grant')
    store.issue_grant('policy', context=ctx, tool=tool, arguments=args,
                      source='product_policy')
    with pytest.raises(PermissionDenied):
        gateway.invoke(context=ctx, tool_id=tool.tool_id, version='1',
                       arguments=args, idempotency_key='policy', grant_id='policy')
    grant(store, ctx, tool, args)
    for altered_ctx, altered_args in [
        (replace(ctx, group='B'), args),
        (replace(ctx, principal='another-user'), args),
        (replace(ctx, group_run_id='another-run'), args),
        (ctx, {'question': 'q2', 'expected_version': 3}),
    ]:
        with pytest.raises(PermissionDenied):
            gateway.invoke(context=altered_ctx, tool_id=tool.tool_id, version='1',
                           arguments=altered_args, idempotency_key='bad', grant_id='grant')
    store.set_revision('root', 2)
    with pytest.raises(PermissionDenied):
        gateway.invoke(context=ctx, tool_id=tool.tool_id, version='1',
                       arguments=args, idempotency_key='old', grant_id='grant')
    assert not calls
    assert store.budget('root')['tool_calls']['used'] == 0


def test_success_reused_and_mismatched_key_rejected(configured):
    store, ctx, tool = configured
    args = {'id': 1}
    grant(store, ctx, tool, args)
    gateway = Gateway(store)
    calls = []
    gateway.register(tool, lambda data: calls.append(data) or {'saved': True})
    kw = dict(context=ctx, tool_id='overwrite', version='1', arguments=args,
              idempotency_key='stable', grant_id='grant')
    first = gateway.invoke(**kw)
    assert first.state == 'succeeded'
    assert gateway.invoke(**kw) == first
    assert calls == [args]
    with pytest.raises(IdempotencyConflict):
        gateway.invoke(**{**kw, 'arguments': {'id': 2}})
    assert store.budget('root')['tool_calls']['used'] == 1


def test_unknown_write_not_retried_and_claim_not_reused(configured):
    store, ctx, tool = configured
    args = {'id': 1}
    grant(store, ctx, tool, args)
    count = []

    def handler(data):
        count.append(data)
        raise TimeoutError('SECRET provider body')

    gateway = Gateway(store)
    gateway.register(tool, handler)
    kw = dict(context=ctx, tool_id='overwrite', version='1', arguments=args,
              idempotency_key='stable', grant_id='grant')
    assert gateway.invoke(**kw).state == 'unknown'
    recovered = Gateway(GuardStore(store.path))
    recovered.register(tool, handler)
    result = recovered.invoke(**kw)
    assert result.state == 'unknown'
    assert 'SECRET' not in repr(result)
    assert len(count) == 1
    with pytest.raises(PermissionDenied):
        recovered.invoke(**{**kw, 'idempotency_key': 'different'})


def test_handler_runs_without_sqlite_write_transaction(configured):
    store, ctx, tool = configured
    args = {'id': 1}
    grant(store, ctx, tool, args)
    gateway = Gateway(store)

    def handler(data):
        other = GuardStore(store.path)
        other.create_budget('unrelated', model_calls=1, tool_calls=0)
        return 'done'

    gateway.register(tool, handler)
    assert gateway.invoke(context=ctx, tool_id='overwrite', version='1',
                          arguments=args, idempotency_key='one', grant_id='grant').result == 'done'


def test_grants_immutable_expired_and_revoked_fail_closed(configured):
    store, ctx, tool = configured
    args = {'id': 1}
    grant(store, ctx, tool, args, expires_at=1)
    with pytest.raises(IdempotencyConflict):
        grant(store, ctx, tool, {'id': 2})
    gateway = Gateway(store)
    gateway.register(tool, lambda data: 'forbidden')
    with pytest.raises(PermissionDenied):
        gateway.invoke(context=ctx, tool_id='overwrite', version='1', arguments=args,
                       idempotency_key='expired', grant_id='grant')
    store.issue_grant('valid', context=ctx, tool=tool, arguments=args, source='user_approval')
    store.revoke_grant('valid')
    with pytest.raises(PermissionDenied):
        gateway.invoke(context=ctx, tool_id='overwrite', version='1', arguments=args,
                       idempotency_key='revoked', grant_id='valid')


def test_budget_configuration_is_immutable_and_zero_is_not_unlimited(store):
    store.create_budget('root', model_calls=None, tool_calls=0)
    store.create_budget('root', model_calls=None, tool_calls=0)
    with pytest.raises(IdempotencyConflict):
        store.create_budget('root', model_calls=None, tool_calls=1)
    with pytest.raises(BudgetExhausted):
        store.reserve('root', kind='tool', operation_key='zero')
    assert store.budget('root')['model_calls']['available'] is None
    for i in range(2):
        r = store.reserve('root', kind='model', operation_key=str(i))
        store.dispatch(r.reservation_id)
        store.settle(r.reservation_id)
    assert store.budget('root')['model_calls']['used'] == 2


def test_budget_failure_does_not_consume_grant_claim(configured):
    store, ctx, tool = configured
    args = {'id': 1}
    grant(store, ctx, tool, args)
    holds = [store.reserve('root', kind='tool', operation_key=f'hold{i}') for i in range(8)]
    gateway = Gateway(store)
    gateway.register(tool, lambda data: 'saved')
    kw = dict(context=ctx, tool_id='overwrite', version='1', arguments=args,
              idempotency_key='stable', grant_id='grant')
    with pytest.raises(BudgetExhausted):
        gateway.invoke(**kw)
    store.release(holds[0].reservation_id)
    assert gateway.invoke(**kw).result == 'saved'


def test_concurrent_invocations_cannot_double_consume_last_grant(configured):
    store, ctx, tool = configured
    args = {'id': 1}
    grant(store, ctx, tool, args)
    barrier = Barrier(2)
    calls = []

    def invoke(key):
        gateway = Gateway(GuardStore(store.path))
        gateway.register(tool, lambda data: calls.append(data) or 'saved')
        barrier.wait()
        try:
            return gateway.invoke(context=ctx, tool_id='overwrite', version='1', arguments=args,
                                  idempotency_key=key, grant_id='grant')
        except PermissionDenied:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(invoke, ['one', 'two']))
    assert len([result for result in results if result is not None]) == 1
    assert calls == [args]
    assert store.budget('root')['tool_calls']['used'] == 1


def test_dispatched_model_call_remains_charged_when_revision_changes(store):
    store.create_budget('root', model_calls=1, tool_calls=0)
    r = store.reserve('root', kind='model', operation_key='old')
    store.set_revision('root', 2)
    with pytest.raises(PermissionDenied):
        store.dispatch(r.reservation_id)
    store.release(r.reservation_id)
    r = store.reserve('root', kind='model', operation_key='new', task_revision=2)
    store.dispatch(r.reservation_id)
    store.set_revision('root', 3)
    store.settle(r.reservation_id)
    assert store.budget('root')['model_calls']['used'] == 1


def test_read_failure_is_charged_and_unregistered_tools_are_rejected(store):
    store.create_budget('root', model_calls=0, tool_calls=1)
    ctx = ExecutionContext('root', 1, 'B', 'user')
    tool = ToolDefinition('read', '1', frozenset({'B'}))
    store.issue_grant('read', context=ctx, tool=tool, arguments={})
    gateway = Gateway(store)
    kw = dict(context=ctx, tool_id='read', version='1', arguments={},
              idempotency_key='read', grant_id='read')
    with pytest.raises(PermissionDenied):
        gateway.invoke(**kw)

    def fail(data):
        raise ConnectionError('private')

    gateway.register(tool, fail)
    assert gateway.invoke(**kw).state == 'failed'
    assert gateway.invoke(**kw).state == 'failed'
    assert store.budget('root')['tool_calls']['used'] == 1
