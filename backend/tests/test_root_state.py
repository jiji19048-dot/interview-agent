from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from app.agent.runtime.guards import GuardStore, PermissionDenied


@pytest.fixture
def store(tmp_path):
    from app.agent.runtime.root_state import RootStore
    return RootStore(tmp_path / 'runtime.sqlite')


def test_identity_and_exact_runtime_binding_survive_reopen(store):
    from app.agent.runtime.root_state import RootStateError, RootStore
    first = store.ensure_root('task', 'conversation', 1)
    assert first['root_task_id'] == 'task'
    assert first['trace_id']
    assert first['status'] == 'queued'
    assert RootStore(store.path).ensure_root('task', 'conversation', 1) == first
    for conversation, runtime in [('other', 'legacy_langgraph'), ('conversation', 'autogen')]:
        with pytest.raises(RootStateError):
            store.ensure_root('task', conversation, 1, runtime_kind=runtime)


@pytest.mark.parametrize('status', ['paused', 'waiting_user', 'waiting_approval', 'waiting_child', 'waiting_tool'])
def test_waiting_retains_conversation_slot_and_can_resume(store, status):
    from app.agent.runtime.root_state import SlotOccupied
    store.ensure_root('first', 'conversation', 1)
    store.ensure_root('second', 'conversation', 1)
    lease = store.claim('first', 1, 'worker')
    paused = store.transition(lease, status, reason='waiting')
    assert paused['slot_owned']
    with pytest.raises(SlotOccupied):
        store.claim('second', 1, 'worker-two')
    assert store.get_root('second')['status'] == 'queued'
    resumed = store.claim('first', 1, 'replacement')
    assert resumed.generation > lease.generation


@pytest.mark.parametrize('status', ['completed', 'partial', 'failed', 'cancelled'])
def test_terminal_state_releases_slot_without_starting_queued_root(store, status):
    store.ensure_root('first', 'conversation', 1)
    store.ensure_root('second', 'conversation', 1)
    lease = store.claim('first', 1, 'worker')
    assert not store.transition(lease, status)['slot_owned']
    assert store.get_root('second')['status'] == 'queued'
    store.claim('second', 1, 'confirmed-worker')


def test_unknown_effects_survive_failure_and_prevent_slot_release(store):
    from app.agent.runtime.root_state import RootStateError, RootStore, SlotOccupied
    store.ensure_root('first', 'conversation', 1)
    lease = store.claim('first', 1, 'worker')
    failed = store.transition(lease, 'failed', unknown_effects=True)
    assert failed['unknown_effects'] and failed['slot_owned']
    reopened = RootStore(store.path)
    reopened.ensure_root('second', 'conversation', 1)
    with pytest.raises(SlotOccupied):
        reopened.claim('second', 1, 'worker-two')
    with pytest.raises(RootStateError):
        reopened.claim('first', 1, 'blind-retry')


def test_lease_expiration_and_generation_fence_old_workers(tmp_path):
    from app.agent.runtime.root_state import LeaseLost, RootStore
    now = [100.0]
    store = RootStore(tmp_path / 'clock.sqlite', clock=lambda: now[0])
    store.ensure_root('task', 'conversation', 1)
    old = store.claim('task', 1, 'old', ttl=10)
    now[0] = 110
    for operation in [lambda: store.assert_lease(old), lambda: store.heartbeat(old),
                      lambda: store.transition(old, 'completed')]:
        with pytest.raises(LeaseLost):
            operation()
    fresh = store.claim('task', 1, 'new')
    assert fresh.generation == old.generation + 1
    with pytest.raises(LeaseLost):
        store.transition(old, 'failed')
    assert store.assert_lease(fresh)['status'] == 'running'


def test_heartbeat_extends_only_current_lease(tmp_path):
    from app.agent.runtime.root_state import LeaseLost, RootStore
    now = [100.0]
    store = RootStore(tmp_path / 'heartbeat.sqlite', clock=lambda: now[0])
    store.ensure_root('task', 'conversation', 1)
    lease = store.claim('task', 1, 'worker', ttl=10)
    now[0] = 105
    renewed = store.heartbeat(lease, ttl=20)
    assert renewed.expires_at == 125
    now[0] = 111
    store.assert_lease(lease)
    with pytest.raises(LeaseLost):
        store.assert_lease(replace(lease, token='forged'))
    assert store.get_root('task')['lease_expires_at'] == 125


def test_revision_fences_worker_preserves_trace_budget_and_slot(store):
    from app.agent.runtime.root_state import LeaseLost, RootStateError
    guards = GuardStore(store.path)
    guards.create_budget('task', model_calls=3, tool_calls=2)
    reservation = guards.reserve('task', kind='tool', operation_key='one')
    guards.dispatch(reservation.reservation_id)
    guards.settle(reservation.reservation_id)
    before = store.ensure_root('task', 'conversation', 1)
    lease = store.claim('task', 1, 'worker')
    revised = store.revise('task', 2, expected_revision=1)
    assert revised['trace_id'] == before['trace_id']
    assert revised['slot_owned'] and revised['status'] == 'paused'
    assert guards.budget('task')['tool_calls']['used'] == 1
    with pytest.raises(PermissionDenied):
        guards.reserve('task', kind='tool', operation_key='stale', task_revision=1)
    with pytest.raises(LeaseLost):
        store.assert_lease(lease)
    with pytest.raises(RootStateError):
        store.ensure_root('task', 'conversation', 1)
    with pytest.raises(RootStateError):
        store.revise('task', 3, expected_revision=1)
    store.claim('task', 2, 'new-worker')


def test_slot_claim_is_atomic_across_store_instances(store):
    from app.agent.runtime.root_state import RootStore, SlotOccupied
    for root in ['first', 'second']:
        store.ensure_root(root, 'conversation', 1)
    barrier = Barrier(2)

    def claim(root):
        other = RootStore(store.path)
        barrier.wait()
        try:
            return other.claim(root, 1, root)
        except SlotOccupied:
            return None

    with ThreadPoolExecutor(2) as pool:
        leases = list(pool.map(claim, ['first', 'second']))
    assert sum(lease is not None for lease in leases) == 1


def test_live_lease_cannot_be_claimed_even_by_same_owner(store):
    from app.agent.runtime.root_state import LeaseLost
    store.ensure_root('task', 'conversation', 1)
    store.claim('task', 1, 'worker')
    with pytest.raises(LeaseLost):
        store.claim('task', 1, 'worker')


def test_invalid_transitions_and_cas_do_not_mutate_or_append_events(store):
    from app.agent.runtime.root_state import RootStateError
    store.ensure_root('task', 'conversation', 1)
    lease = store.claim('task', 1, 'worker')
    root = store.get_root('task')
    for status, expected_version in [('made_up', None), ('queued', None),
                                     ('completed', root['row_version'] - 1)]:
        with pytest.raises(RootStateError):
            store.transition(lease, status, expected_version=expected_version)
    assert store.get_root('task') == root
    assert [event['type'] for event in store.events('task')] == ['root.created', 'root.claimed']
    store.transition(lease, 'completed', expected_version=root['row_version'])
    events = store.events('task')
    assert [event['sequence'] for event in events] == [1, 2, 3]
    assert all(event['trace_id'] == root['trace_id'] for event in events)


@pytest.mark.parametrize('ttl', [0, -1, float('nan'), float('inf'), True])
def test_invalid_ttl_is_rejected(store, ttl):
    store.ensure_root('task', 'conversation', 1)
    with pytest.raises(ValueError):
        store.claim('task', 1, 'worker', ttl=ttl)


def test_trusted_fence_requires_exact_owner_and_preserves_slot(store):
    from app.agent.runtime.root_state import LeaseLost, RootStateError
    store.ensure_root('task', 'conversation', 1)
    lease = store.claim('task', 1, 'old-run')
    with pytest.raises(RootStateError):
        store.fence('task', expected_owner='different-run', expected_revision=1, reason='inactive')
    fenced = store.fence('task', expected_owner='old-run', expected_revision=1, reason='inactive')
    assert fenced['slot_owned'] and fenced['status'] == 'paused'
    with pytest.raises(LeaseLost):
        store.heartbeat(lease)
    assert store.claim('task', 1, 'new-run').generation > lease.generation


def test_trusted_control_fences_running_worker_and_rejects_stale_revision(store):
    from app.agent.runtime.root_state import LeaseLost, RootStateError
    store.ensure_root('task', 'conversation', 1)
    lease = store.claim('task', 1, 'worker')
    with pytest.raises(RootStateError):
        store.control('task', 'cancelled', expected_revision=2)
    paused = store.control('task', 'paused', expected_revision=1, reason='user pause')
    assert paused['slot_owned']
    with pytest.raises(LeaseLost):
        store.assert_lease(lease)
    cancelled = store.control('task', 'cancelled', expected_revision=1)
    assert cancelled['slot_owned']  # The producer has not acknowledged stopping.


def test_tool_cost_unknown_does_not_imply_unknown_domain_effects(store):
    guards = GuardStore(store.path)
    guards.create_budget('task', model_calls=0, tool_calls=1)
    store.ensure_root('task', 'conversation', 1)
    store.claim('task', 1, 'worker')
    reservation = guards.reserve('task', kind='tool', operation_key='inflight')
    guards.dispatch(reservation.reservation_id)
    guards.hold_unknown(reservation.reservation_id)
    cancelled = store.control('task', 'cancelled', expected_revision=1, unknown_effects=False)
    assert not cancelled['unknown_effects']
    assert cancelled['slot_owned']  # Cost uncertainty is separate from producer drain.


def test_missing_root_returns_none(store):
    assert store.get_root('missing') is None


def test_receipt_reconciliation_allows_explicit_resume_without_clearing_budget(store):
    from app.agent.runtime.root_state import RootStateError
    store.ensure_root('task', 'conversation', 1)
    lease = store.claim('task', 1, 'worker')
    store.transition(lease, 'failed', unknown_effects=True)
    with pytest.raises(ValueError):
        store.reconcile_unknown('task', expected_revision=1, receipt_ref='')
    with pytest.raises(RootStateError):
        store.reconcile_unknown('task', expected_revision=2, receipt_ref='receipt:1')
    reconciled = store.reconcile_unknown('task', expected_revision=1, receipt_ref='receipt:1')
    assert reconciled['status'] == 'paused' and reconciled['slot_owned']
    assert not reconciled['unknown_effects']
    assert store.events('task')[-1]['data']['receipt_ref'] == 'receipt:1'
    store.claim('task', 1, 'confirmed-recovery')


def test_unknown_gateway_write_must_reconcile_before_root_releases_slot(store):
    from app.agent.runtime.guards import ExecutionContext, Gateway, ToolDefinition
    from app.agent.runtime.root_state import RootStateError
    guards = GuardStore(store.path)
    guards.create_budget('task', model_calls=0, tool_calls=1)
    store.ensure_root('task', 'conversation', 1)
    lease = store.claim('task', 1, 'worker')
    ctx = ExecutionContext('task', 1, 'E', 'user', 'run')
    tool = ToolDefinition('write', '1', frozenset({'E'}), 'staging_write')
    guards.issue_grant('write-grant', context=ctx, tool=tool, arguments={})
    gateway = Gateway(guards)

    def timeout(args):
        raise TimeoutError('Unknown write outcome')

    gateway.register(tool, timeout)
    result = gateway.invoke(context=ctx, tool_id='write', version='1', arguments={},
                            idempotency_key='write', grant_id='write-grant')
    assert result.state == 'unknown'
    failed = store.transition(lease, 'failed', unknown_effects=False)
    assert failed['unknown_effects'] and failed['slot_owned']
    with pytest.raises(RootStateError):
        store.reconcile_unknown('task', expected_revision=1, receipt_ref='not-yet-reconciled')


def test_fence_cannot_reopen_a_root_without_a_running_owner(store):
    from app.agent.runtime.root_state import RootStateError
    store.ensure_root('task', 'conversation', 1)
    lease = store.claim('task', 1, 'worker')
    store.transition(lease, 'completed')
    with pytest.raises(RootStateError):
        store.fence('task', expected_owner=None, expected_revision=1, reason='inactive')
    assert store.get_root('task')['status'] == 'completed'


def test_unknown_cancelled_root_releases_only_after_authoritative_reconciliation(store):
    store.ensure_root('task', 'conversation', 1)
    store.claim('task', 1, 'worker')
    cancelled = store.control('task', 'cancelled', expected_revision=1, unknown_effects=True)
    assert cancelled['slot_owned']
    reconciled = store.reconcile_unknown('task', expected_revision=1, receipt_ref='receipt:cancel')
    assert reconciled['status'] == 'cancelled' and not reconciled['slot_owned']
