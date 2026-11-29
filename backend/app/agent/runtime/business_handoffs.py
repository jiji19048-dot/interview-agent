"""Host-owned entry points for the remaining F→E and E→D handoffs.

These helpers only create typed, durable requests. They never approve an answer,
publish a question, or mutate the graph; the target group remains responsible
for its own review and host approval rules.
"""
import hashlib
import json

from app.agent.runtime.handoffs import HandoffRequest, HandoffStore


def _constraints(store, root, revision, group, run, *, topics, max_items=1,
                 answer_required=False):
    return store.save_artifact(
        root_task_id=root, task_revision=revision, producer_group=group,
        producer_run_id=run, kind='constraints_snapshot',
        payload={'topics': tuple(topics), 'source_refs': (), 'max_items': max_items,
                 'answer_required': answer_required, 'time_scope': ''},
        routed_groups=('E', 'D') if group == 'E' else ('E',))


def _existing(store, root, source_run, key):
    return next((state for state in store.states(root)
                 if state.source_run_id == source_run and
                 state.request.idempotency_key == key), None)


def request_answer_review(store: HandoffStore, *, root_task_id, task_revision,
                          source_run_id, question_id, question, answer, reason):
    """Create an idempotent F→E answer-dispute request."""
    source_run = store.register_run(root_task_id, task_revision, 'F',
                                    group_run_id=source_run_id)
    idem = 'answer-review:' + hashlib.sha256(
        json.dumps([root_task_id, task_revision, question_id, answer, reason],
                   ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]
    existing = _existing(store, root_task_id, source_run, idem)
    if existing is not None:
        return existing
    constraints = _constraints(store, root_task_id, task_revision, 'F', source_run,
                               topics=('answer-review',), answer_required=True)
    candidate = store.save_artifact(
        root_task_id=root_task_id, task_revision=task_revision,
        producer_group='F', producer_run_id=source_run, kind='candidate_batch',
        payload={'candidates': ({'candidate_id': str(question_id),
                                 'question': question, 'answer': answer,
                                 'topics': ('answer-review',), 'source_refs': ()},)},
        routed_groups=('E',))
    return store.request(root_task_id, task_revision, 'F', source_run,
        HandoffRequest(capability='questions.govern',
            objective=f'复核题目 {question_id} 的答案争议：{reason}',
            constraints_ref=constraints.ref, input_artifacts=(candidate.ref,),
            continuation_key='answer-review', idempotency_key=idem,
            summary='用户对参考答案提出争议，等待E组质量复核'))


def request_graph_update(store: HandoffStore, *, root_task_id, task_revision,
                         source_run_id, baseline_version, topics, evidence_refs=()):
    """Create an idempotent E→D graph-change proposal request."""
    source_run = store.register_run(root_task_id, task_revision, 'E',
                                    group_run_id=source_run_id)
    idem = 'graph-update:' + hashlib.sha256(
        json.dumps([root_task_id, task_revision, baseline_version, list(topics),
                    [ref.model_dump(mode='json') for ref in evidence_refs],
                    ], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]
    existing = _existing(store, root_task_id, source_run, idem)
    if existing is not None:
        return existing
    constraints = _constraints(store, root_task_id, task_revision, 'E', source_run,
                               topics=tuple(topics), max_items=100)
    proposal = store.save_artifact(
        root_task_id=root_task_id, task_revision=task_revision,
        producer_group='E', producer_run_id=source_run,
        kind='graph_change_proposal',
        payload={'baseline_version': baseline_version,
                 'proposed_topics': tuple(topics),
                 'evidence_refs': tuple(evidence_refs)}, routed_groups=('D',))
    return store.request(root_task_id, task_revision, 'E', source_run,
        HandoffRequest(capability='graph.propose_changes',
            objective='依据治理结果提出知识图谱变更建议',
            constraints_ref=constraints.ref, input_artifacts=(proposal.ref,),
            continuation_key='graph-update', idempotency_key=idem,
            summary='E组质量治理产出图谱变更候选，等待D组审阅'))
