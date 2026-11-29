from app.knowledge.service import KnowledgeService
from app.knowledge.discovery import KnowledgeDiscoveryService
from app.questions.repository import QuestionRepository
import pytest


def test_e_to_d_handoff_stages_reviewable_graph_proposal(tmp_path):
    repo=QuestionRepository(tmp_path/'questions.db')
    knowledge=KnowledgeService(repo)
    discovery=KnowledgeDiscoveryService(knowledge)
    first=discovery.stage_handoff_proposal('h1',1,('FastAPI 依赖注入',),('evidence:1',))
    second=discovery.stage_handoff_proposal('h1',1,('FastAPI 依赖注入',),('evidence:1',))
    assert first==second and first['status']=='pending_review'
    assert discovery.versions.current()['version']==1
    assert discovery.list_handoff_proposals()[0]['handoff_id']=='h1'
    assert discovery.list_handoff_proposals()[0]['status'] == 'pending_review'
    receipt = discovery.review_handoff_proposal('h1', 'approve', '证据足够')
    assert receipt['status'] == 'approved'
    assert receipt['formal_publish'] is False
    assert discovery.review_handoff_proposal('h1', 'approve')['status'] == 'approved'
    with pytest.raises(ValueError, match='相反决定'):
        discovery.review_handoff_proposal('h1', 'reject')
