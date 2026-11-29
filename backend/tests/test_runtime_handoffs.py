from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from app.agent.runtime.handoffs import (
    ArtifactRef, HandoffError, HandoffRequest, HandoffResult, HandoffStore,
)


@pytest.fixture
def store(tmp_path):
    result = HandoffStore(tmp_path / 'runtime.sqlite')
    result.bind_root('root', 1, 'trace')
    result.register_run('root', 1, 'C', group_run_id='legacy:c')
    return result


def inputs(store, root='root', revision=1, run='legacy:c', recipients=('E',)):
    constraints = store.save_artifact(
        root_task_id=root, task_revision=revision, producer_group='C',
        producer_run_id=run, kind='constraints_snapshot',
        payload={'topics': ['python'], 'max_items': 10}, routed_groups=recipients)
    candidates = store.save_artifact(
        root_task_id=root, task_revision=revision, producer_group='C',
        producer_run_id=run, kind='candidate_batch',
        payload={'candidates': [{'candidate_id': 'q1', 'question': 'What is a tuple?'}]},
        routed_groups=recipients)
    return constraints.ref, candidates.ref


def request(store, key='request1', **changes):
    constraints, candidate = inputs(store)
    fields = dict(capability='questions.govern', objective='Review candidates',
                  constraints_ref=constraints, input_artifacts=(candidate,),
                  continuation_key='after_governance', idempotency_key=key)
    fields.update(changes)
    return store.request('root', 1, 'C', 'legacy:c', HandoffRequest(**fields))


def test_artifact_precise_immutable_version_acl_and_canonical_hash(store):
    constraints, candidate = inputs(store)
    artifact = store.read_artifact(candidate, root_task_id='root', task_revision=1, group='E')
    assert len(candidate.sha256) == 64 and candidate.version == 1
    assert artifact.payload.candidates[0].question == 'What is a tuple?'
    with pytest.raises(ValidationError):
        artifact.payload.candidates[0].question = 'mutated'
    with pytest.raises(HandoffError, match='ACCESS_DENIED'):
        store.read_artifact(candidate, root_task_id='root', task_revision=1, group='D')
    with pytest.raises(HandoffError, match='ARTIFACT_HASH_MISMATCH'):
        store.read_artifact(candidate.model_copy(update={'sha256': '0' * 64}),
                            root_task_id='root', task_revision=1, group='E')
    with pytest.raises(HandoffError, match='ACCESS_DENIED'):
        store.read_artifact(candidate, root_task_id='other', task_revision=1, group='E')
    with pytest.raises(HandoffError, match='STALE_REVISION'):
        store.read_artifact(candidate, root_task_id='root', task_revision=2, group='E')
    newer = store.save_artifact(root_task_id='root', task_revision=1,
        producer_group='C', producer_run_id='legacy:c', kind='candidate_batch',
        payload={'candidates': [{'candidate_id': 'q2', 'question': 'New?'}]},
        routed_groups=('E',), supersedes=candidate)
    assert newer.ref.artifact_id == candidate.artifact_id and newer.ref.version == 2
    assert store.read_artifact(candidate, root_task_id='root', task_revision=1, group='C') == artifact

def test_artifact_page_is_bounded_and_keeps_group_acl(store):
    _, candidate = inputs(store)
    page = store.read_artifact_page(candidate, root_task_id='root', task_revision=1,
                                    group='E', offset=0, limit=1)
    assert page['total'] == 1 and len(page['items']) == 1 and not page['has_more']
    with pytest.raises(HandoffError, match='ACCESS_DENIED'):
        store.read_artifact_page(candidate, root_task_id='root', task_revision=1,
                                 group='D', offset=0, limit=1)


def test_router_dispatch_and_result_resume_source_without_private_chat(store):
    pending = request(store)
    assert pending.status == 'pending' and pending.source_group == 'C'
    assigned = store.dispatch(pending.handoff_id)
    assert assigned.target_group == 'E' and assigned.trace_id == 'trace'
    assert store.dispatch(pending.handoff_id).assigned_run_id == assigned.assigned_run_id
    report = store.save_artifact(root_task_id='root', task_revision=1,
        producer_group='E', producer_run_id=assigned.assigned_run_id,
        kind='governance_report', payload={'items': [{'candidate_id': 'q1', 'decision': 'accepted'}]},
        routed_groups=('C',))
    result = HandoffResult(outcome='completed', output_artifacts=(report.ref,), summary='One reviewed')
    completed = store.complete(pending.handoff_id, assigned.assigned_run_id, result)
    assert completed.status == 'completed'
    assert completed.return_to.group_run_id == 'legacy:c'
    assert completed.return_to.continuation_key == 'after_governance'
    events = store.events('root')
    assert [event.event_type for event in events] == ['requested', 'dispatched', 'result']
    assert [event.sequence for event in events] == [1, 2, 3]
    assert events[0].destination == 'router' and events[-1].destination == 'router'
    assert store.complete(pending.handoff_id, assigned.assigned_run_id, result) == completed
    assert len(store.events('root')) == 3
    with pytest.raises(HandoffError, match='IDEMPOTENCY_CONFLICT'):
        store.complete(pending.handoff_id, assigned.assigned_run_id,
                       HandoffResult(outcome='failed', summary='different'))
    assert HandoffStore(store.path).states('root') == store.states('root')


def test_request_idempotency_conflicts_and_dispatch_single_driver(store):
    constraints, candidate = inputs(store)
    proposed = HandoffRequest(capability='questions.govern', objective='Review',
        constraints_ref=constraints, input_artifacts=(candidate,),
        continuation_key='return', idempotency_key='same')
    pending = store.request('root', 1, 'C', 'legacy:c', proposed)
    assert store.request('root', 1, 'C', 'legacy:c', proposed) == pending
    with pytest.raises(HandoffError, match='IDEMPOTENCY_CONFLICT'):
        store.request('root', 1, 'C', 'legacy:c', proposed.model_copy(update={'objective': 'Different'}))
    calls = []
    def handler(state, artifacts):
        calls.append(state.assigned_run_id)
        assert artifacts[0].payload.candidates[0].candidate_id == 'q1'
        return HandoffResult(outcome='completed', summary='Reviewed')
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: HandoffStore(store.path).execute(pending.handoff_id, handler), range(2)))
    assert len(calls) == 1


def test_strict_bounded_payloads_and_server_identity(store):
    with pytest.raises(ValidationError):
        ArtifactRef(artifact_id='id', version='latest', sha256='0' * 64)
    constraints, _ = inputs(store)
    base = dict(capability='questions.govern', objective='review', constraints_ref=constraints,
                continuation_key='resume', idempotency_key='key')
    for field, value in [('private_chat', 'secret'), ('destination', 'E'),
                         ('handoff_id', 'model-id'), ('return_to', 'https://callback')]:
        with pytest.raises(ValidationError):
            HandoffRequest(**base, **{field: value})
    with pytest.raises(ValidationError):
        HandoffRequest(**{**base, 'objective': 'x' * 2001})
    with pytest.raises(ValidationError):
        HandoffResult(outcome='done')
    with pytest.raises(ValidationError):
        HandoffResult(outcome='needs_approval', terminal=True)
    for payload in [{'candidates': [], 'private_chat': ['secret']},
                    {'candidates': [{'candidate_id': 'q', 'question': 'q', 'trusted': True}]}]:
        with pytest.raises(ValidationError):
            store.save_artifact(root_task_id='root', task_revision=1, producer_group='C',
                producer_run_id='legacy:c', kind='candidate_batch', payload=payload)


def test_acl_edges_run_identity_and_outputs_are_checked(store):
    constraints, candidate = inputs(store, recipients=())
    proposed = HandoffRequest(capability='questions.govern', objective='review',
        constraints_ref=constraints, input_artifacts=(candidate,),
        continuation_key='resume', idempotency_key='key')
    with pytest.raises(HandoffError, match='ACCESS_DENIED'):
        store.request('root', 1, 'C', 'legacy:c', proposed)
    with pytest.raises(HandoffError, match='INVALID_SOURCE_RUN'):
        store.request('root', 1, 'C', 'forged', proposed)
    with pytest.raises(HandoffError, match='UNSUPPORTED_CAPABILITY'):
        store.request('root', 1, 'C', 'legacy:c', proposed.model_copy(update={'capability': 'E'}))
    constraints, candidate = inputs(store)
    proposed = proposed.model_copy(update={'constraints_ref': constraints, 'input_artifacts': (candidate,)})
    assigned = store.dispatch(store.request('root', 1, 'C', 'legacy:c', proposed).handoff_id)
    with pytest.raises(HandoffError, match='INVALID_SOURCE_RUN'):
        store.complete(assigned.handoff_id, 'forged', HandoffResult(outcome='completed'))
    with pytest.raises(HandoffError, match='INVALID_OUTPUT_ARTIFACT'):
        store.complete(assigned.handoff_id, assigned.assigned_run_id,
                       HandoffResult(outcome='completed', output_artifacts=(candidate,)))


def test_hop_count_survives_restore_and_revision_and_stale_results_do_not_resume(store):
    store.max_hops = 1
    assigned = store.dispatch(request(store).handoff_id)
    store.bind_root('root', 2, 'trace')
    reopened = HandoffStore(store.path, max_hops=1)
    stale = reopened.complete(assigned.handoff_id, assigned.assigned_run_id,
                             HandoffResult(outcome='completed'))
    assert stale.status == 'superseded'
    reopened.register_run('root', 2, 'C', group_run_id='new-c')
    constraints, candidate = inputs(reopened, revision=2, run='new-c')
    with pytest.raises(HandoffError, match='HANDOFF_LIMIT_REACHED'):
        reopened.request('root', 2, 'C', 'new-c', HandoffRequest(
            capability='questions.govern', objective='review', constraints_ref=constraints,
            input_artifacts=(candidate,), continuation_key='resume', idempotency_key='new'))


def test_nested_parent_waits_and_child_result_returns_exact_continuation(store):
    store.register_run('root', 1, 'D', group_run_id='d')
    constraints = store.save_artifact(root_task_id='root', task_revision=1,
        producer_group='D', producer_run_id='d', kind='constraints_snapshot',
        payload={'topics': ['python'], 'max_items': 10}, routed_groups=('C', 'E'))
    parent = store.dispatch(store.request('root', 1, 'D', 'd', HandoffRequest(
        capability='questions.collect', objective='Collect', constraints_ref=constraints.ref,
        continuation_key='verify_once', idempotency_key='collect')).handoff_id)
    candidate = store.save_artifact(root_task_id='root', task_revision=1,
        producer_group='C', producer_run_id=parent.assigned_run_id, kind='candidate_batch',
        payload={'candidates': []}, routed_groups=('E',))
    child = store.request('root', 1, 'C', parent.assigned_run_id, HandoffRequest(
        capability='questions.govern', objective='Govern', constraints_ref=constraints.ref,
        input_artifacts=(candidate.ref,), continuation_key='check_result', idempotency_key='govern'),
        parent_handoff_id=parent.handoff_id)
    assert store.state(parent.handoff_id).status == 'waiting_child'
    with pytest.raises(HandoffError, match='WAITING_CHILD'):
        store.complete(parent.handoff_id, parent.assigned_run_id, HandoffResult(outcome='completed'))
    child = store.dispatch(child.handoff_id)
    store.complete(child.handoff_id, child.assigned_run_id, HandoffResult(outcome='partial'))
    assert store.state(parent.handoff_id).status == 'running'
    assert store.state(child.handoff_id).return_to.group_run_id == parent.assigned_run_id


def test_assigned_run_cannot_omit_parent_to_relax_constraints(store):
    parent = store.dispatch(request(store).handoff_id)
    new_constraints = store.save_artifact(root_task_id='root', task_revision=1,
        producer_group='E', producer_run_id=parent.assigned_run_id, kind='constraints_snapshot',
        payload={'topics': ['unrelated'], 'max_items': 500}, routed_groups=('D',))
    with pytest.raises(HandoffError, match='INVALID_PARENT_HANDOFF'):
        store.request('root', 1, 'E', parent.assigned_run_id, HandoffRequest(
            capability='graph.propose_changes', objective='Change scope', constraints_ref=new_constraints.ref,
            continuation_key='resume', idempotency_key='omitted-parent'))


def test_output_kind_is_limited_to_registered_capability_result_schema(store):
    assigned = store.dispatch(request(store).handoff_id)
    wrong = store.save_artifact(root_task_id='root', task_revision=1,
        producer_group='E', producer_run_id=assigned.assigned_run_id, kind='candidate_batch',
        payload={'candidates': []}, routed_groups=('C',))
    with pytest.raises(HandoffError, match='INVALID_OUTPUT_ARTIFACT'):
        store.complete(assigned.handoff_id, assigned.assigned_run_id,
                       HandoffResult(outcome='completed', output_artifacts=(wrong.ref,)))


def test_same_input_cannot_loop_with_new_key_and_revision_marks_old_work_superseded(store):
    pending = request(store)
    with pytest.raises(HandoffError, match='NO_PROGRESS'):
        store.request('root', 1, 'C', 'legacy:c', pending.request.model_copy(update={'idempotency_key': 'new-key'}))
    store.bind_root('root', 2, 'trace')
    assert store.state(pending.handoff_id).status == 'superseded'
    with pytest.raises(HandoffError, match='STALE_REVISION'):
        store.dispatch(pending.handoff_id)


def test_paused_outcome_is_not_terminal_and_duplicate_does_not_restart_handler(store):
    pending = request(store)
    calls = []
    def handler(state, artifacts):
        calls.append(state.handoff_id)
        return HandoffResult(outcome='needs_approval', summary='Permission required')
    waiting = store.execute(pending.handoff_id, handler)
    assert waiting.status == 'needs_approval' and waiting.result.terminal is False
    assert HandoffStore(store.path).execute(pending.handoff_id, handler) == waiting
    assert calls == [pending.handoff_id]


def test_completed_must_meet_typed_acceptance_and_artifact_size_is_bounded(store):
    from app.agent.runtime.handoffs import Acceptance, Metric
    constraints, candidate = inputs(store)
    pending = store.request('root', 1, 'C', 'legacy:c', HandoffRequest(
        capability='questions.govern', objective='Review', constraints_ref=constraints,
        input_artifacts=(candidate,), continuation_key='resume', idempotency_key='one',
        acceptance=(Acceptance(metric='accepted_new_questions', operator='gte', target=2, scope_ref=candidate),)))
    assigned = store.dispatch(pending.handoff_id)
    with pytest.raises(HandoffError, match='ACCEPTANCE_NOT_MET'):
        store.complete(assigned.handoff_id, assigned.assigned_run_id, HandoffResult(
            outcome='completed', metrics=(Metric(metric='accepted_new_questions', value=1,
                unit='questions', scope_ref=candidate),)))
    assert store.state(pending.handoff_id).result is None
    with pytest.raises(HandoffError, match='ARTIFACT_TOO_LARGE'):
        store.save_artifact(root_task_id='root', task_revision=1, producer_group='C',
            producer_run_id='legacy:c', kind='candidate_batch', payload={'candidates': [
                {'candidate_id': str(i), 'question': 'x' * 2000} for i in range(40)]})


def test_nested_depth_and_wrong_source_edge_are_rejected(store):
    constraints, _ = inputs(store, recipients=('C', 'D', 'E'))
    store.max_depth = 2
    parent = store.dispatch(store.request('root', 1, 'C', 'legacy:c', HandoffRequest(
        capability='questions.govern', objective='Govern', constraints_ref=constraints,
        continuation_key='return', idempotency_key='parent')).handoff_id)
    child = store.dispatch(store.request('root', 1, 'E', parent.assigned_run_id, HandoffRequest(
        capability='graph.propose_changes', objective='Propose', constraints_ref=constraints,
        continuation_key='return', idempotency_key='child'), parent_handoff_id=parent.handoff_id).handoff_id)
    with pytest.raises(HandoffError, match='HANDOFF_LIMIT_REACHED'):
        store.request('root', 1, 'D', child.assigned_run_id, HandoffRequest(
            capability='questions.collect', objective='Collect', constraints_ref=constraints,
            continuation_key='return', idempotency_key='too-deep'), parent_handoff_id=child.handoff_id)
    with pytest.raises(HandoffError, match='UNSUPPORTED_CAPABILITY'):
        store.request('root', 1, 'C', 'legacy:c', HandoffRequest(
            capability='questions.collect', objective='Borrow group tools', constraints_ref=constraints,
            continuation_key='return', idempotency_key='wrong-edge'))


def test_interrupted_claim_is_not_redispatched_after_restore(store):
    pending = request(store)
    calls = []
    def interrupted(state, artifacts):
        calls.append(state.assigned_run_id)
        raise RuntimeError('interrupted')
    with pytest.raises(RuntimeError, match='interrupted'):
        store.execute(pending.handoff_id, interrupted)
    held = HandoffStore(store.path).execute(pending.handoff_id, interrupted)
    assert held.status == 'running' and held.handler_claimed is True
    assert len(calls) == 1
    assert [e.event_type for e in store.events('root')] == ['requested', 'dispatched']


def test_output_must_be_explicitly_shared_to_returning_group(store):
    assigned = store.dispatch(request(store).handoff_id)
    report = store.save_artifact(root_task_id='root', task_revision=1,
        producer_group='E', producer_run_id=assigned.assigned_run_id,
        kind='governance_report', payload={'items': []})
    with pytest.raises(HandoffError, match='ACCESS_DENIED'):
        store.complete(assigned.handoff_id, assigned.assigned_run_id,
                       HandoffResult(outcome='completed', output_artifacts=(report.ref,)))


def test_model_copy_cannot_bypass_wire_schema_validation(store):
    pending = request(store)
    forged = pending.request.model_copy(update={'input_artifacts': ({'artifact_id': 'x', 'version': 1,
        'sha256': '0' * 64, 'private_chat': 'secret'},)})
    with pytest.warns(UserWarning, match='Pydantic serializer warnings'), pytest.raises(ValidationError):
        store.request('root', 1, 'C', 'legacy:c', forged)


@pytest.mark.parametrize('outcome', ['needs_input', 'needs_approval', 'paused'])
def test_explicit_resume_runs_new_generation_and_retains_previous_result(store, outcome):
    pending = request(store)
    waiting = store.execute(pending.handoff_id, lambda state, artifacts: HandoffResult(outcome=outcome))
    result_event_id = store.events('root')[-1].event_id
    with pytest.raises(HandoffError, match='IDEMPOTENCY_CONFLICT'):
        store.complete(pending.handoff_id, waiting.assigned_run_id, HandoffResult(outcome='completed'))
    resumed = store.resume(pending.handoff_id, expected_result_event_id=result_event_id,
                           interaction_ref='explicit-user-interaction')
    assert resumed.status == 'dispatched' and resumed.result is None
    assert resumed.assigned_run_id != waiting.assigned_run_id
    assert resumed.root_task_id == waiting.root_task_id and resumed.task_revision == waiting.task_revision
    assert resumed.dispatch_attempt == 2 and resumed.handler_claimed is False
    with pytest.raises(HandoffError, match='INVALID_SOURCE_RUN'):
        store.complete(pending.handoff_id, waiting.assigned_run_id, HandoffResult(outcome='completed'))
    with pytest.raises(HandoffError, match='INVALID_SOURCE_RUN'):
        store.save_artifact(root_task_id='root', task_revision=1, producer_group='E',
            producer_run_id=waiting.assigned_run_id, kind='governance_report', payload={'items': []})
    calls = []
    def finish(state, artifacts):
        calls.append(state.assigned_run_id)
        return HandoffResult(outcome='completed')
    completed = store.execute(pending.handoff_id, finish)
    assert completed.status == 'completed' and calls == [resumed.assigned_run_id]
    assert [event.event_type for event in store.events('root')] == [
        'requested', 'dispatched', 'result', 'dispatched', 'result']
    assert store.events('root')[2].payload.outcome == outcome
    assert store.events('root')[3].payload.dispatch_attempt == 2
    assert store.events('root')[3].payload.resumed_from_result_event_id == result_event_id
    assert store.events('root')[3].payload.interaction_ref == 'explicit-user-interaction'
    # A delivery retry after completion returns current state; it never starts generation 3.
    assert HandoffStore(store.path).resume(pending.handoff_id,
        expected_result_event_id=result_event_id, interaction_ref='explicit-user-interaction') == completed
    assert len(store.events('root')) == 5


def test_resume_requires_current_exact_waiting_result_and_terminal_cannot_resume(store):
    pending = request(store)
    waiting = store.execute(pending.handoff_id, lambda state, artifacts: HandoffResult(outcome='needs_input'))
    event_id = store.events('root')[-1].event_id
    with pytest.raises(HandoffError, match='RESULT_EVENT_MISMATCH'):
        store.resume(pending.handoff_id, expected_result_event_id='forged', interaction_ref='input')
    resumed = store.resume(pending.handoff_id, expected_result_event_id=event_id, interaction_ref='input')
    with pytest.raises(HandoffError, match='IDEMPOTENCY_CONFLICT'):
        store.resume(pending.handoff_id, expected_result_event_id='different', interaction_ref='input')
    with pytest.raises(HandoffError, match='HANDOFF_NOT_WAITING'):
        store.resume(pending.handoff_id, expected_result_event_id=event_id, interaction_ref='second-input')
    store.complete(pending.handoff_id, resumed.assigned_run_id, HandoffResult(outcome='completed'))
    terminal_event = store.events('root')[-1]
    with pytest.raises(HandoffError, match='HANDOFF_NOT_WAITING'):
        store.resume(pending.handoff_id, expected_result_event_id=terminal_event.event_id, interaction_ref='third-input')


def test_resume_requires_current_root_revision_and_atomic_idempotency(store):
    pending = request(store)
    store.execute(pending.handoff_id, lambda state, artifacts: HandoffResult(outcome='paused'))
    event_id = store.events('root')[-1].event_id
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: HandoffStore(store.path).resume(pending.handoff_id,
            expected_result_event_id=event_id, interaction_ref='resume-once'), range(2)))
    assert results[0] == results[1]
    assert len([e for e in store.events('root') if e.event_type == 'dispatched']) == 2
    store.complete(pending.handoff_id, results[0].assigned_run_id, HandoffResult(outcome='paused'))
    event_id = store.events('root')[-1].event_id
    store.bind_root('root', 2, 'trace')
    with pytest.raises(HandoffError, match='STALE_REVISION'):
        store.resume(pending.handoff_id, expected_result_event_id=event_id, interaction_ref='stale-resume')
