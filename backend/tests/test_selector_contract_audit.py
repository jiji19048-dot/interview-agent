from app.agent.runtime.collection_groupchat import select_speaker as c_select
from app.agent.runtime.graph_groupchat import select_speaker as d_select
from app.agent.runtime.governance_groupchat import select_speaker as e_select
from app.agent.runtime.qa_groupchat import select_speaker as b_select
from app.agent.runtime.learning_groupchat import select_speaker as f_select


def test_all_group_selectors_have_explicit_phase_contracts():
    assert [c_select(x) for x in ('prepare_source','search','collect_web','verify','finish')]
    assert [d_select(x) for x in ('plan','extract','analyze','finish')]
    assert [e_select(x) for x in ('load','plan_model','rules','review_model','edit','finalize','publish','advance','finish')]
    assert [b_select(x) for x in ('resolve','retrieve','inspect','answer','validate','finish')]
    assert [f_select(x,'practice.summary') for x in ('plan','execute','finish')]
