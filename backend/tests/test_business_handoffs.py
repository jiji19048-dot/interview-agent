import pytest

from app.agent.runtime.business_handoffs import request_answer_review, request_graph_update
from app.agent.runtime.handoffs import HandoffStore, HandoffError


def setup(path):
    store = HandoffStore(path)
    store.bind_root('root-1', 1, 'trace-1')
    return store


def test_f_to_e_answer_review_is_typed_and_idempotent(tmp_path):
    store = setup(tmp_path / 'runtime.sqlite')
    first = request_answer_review(store, root_task_id='root-1', task_revision=1,
        source_run_id='f-run', question_id=12, question='Redis是什么？',
        answer='错误答案', reason='与参考资料冲突')
    second = request_answer_review(store, root_task_id='root-1', task_revision=1,
        source_run_id='f-run', question_id=12, question='Redis是什么？',
        answer='错误答案', reason='与参考资料冲突')
    assert first.handoff_id == second.handoff_id
    assert first.source_group == 'F' and first.target_group == 'E'
    assert first.request.capability == 'questions.govern'
    assert store.read_artifact(first.request.input_artifacts[0], root_task_id='root-1',
                               task_revision=1, group='E').kind == 'candidate_batch'


def test_e_to_d_graph_update_is_typed_and_not_directly_applied(tmp_path):
    store = setup(tmp_path / 'runtime.sqlite')
    handoff = request_graph_update(store, root_task_id='root-1', task_revision=1,
        source_run_id='e-run', baseline_version=3, topics=('FastAPI依赖注入',))
    assert handoff.source_group == 'E' and handoff.target_group == 'D'
    assert handoff.request.capability == 'graph.propose_changes'
    artifact = store.read_artifact(handoff.request.input_artifacts[0], root_task_id='root-1',
                                   task_revision=1, group='D')
    assert artifact.payload.baseline_version == 3
    assert store.states('root-1')[0].status == 'pending'


def test_business_handoff_rejects_unknown_root(tmp_path):
    store = HandoffStore(tmp_path / 'runtime.sqlite')
    with pytest.raises(HandoffError, match='ROOT_NOT_FOUND'):
        request_graph_update(store, root_task_id='missing', task_revision=1,
                             source_run_id='e-run', baseline_version=1, topics=('x',))
