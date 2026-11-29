import json

import pytest

from app.knowledge.service import KnowledgeService
from app.questions.repository import QuestionRepository


def _new_candidate(service, model, text='新知识点出现在原文。'):
    from app.knowledge.discovery import KnowledgeDiscoveryService
    result = KnowledgeDiscoveryService(service, lambda: model).extract(text, topic='agent')
    return result['point_candidates'][0]['id']


class Model:
    def answer(self, prompt):
        return json.dumps({'knowledge_points': [{
            'name': '版本测试知识点', 'aliases': [], 'topic': 'agent',
            'description': '用于验证图谱版本。', 'evidence': '版本测试知识点出现在原文。', 'confidence': 0.9,
        }], 'relations': []}, ensure_ascii=False)


def test_baseline_version_and_approval_change_are_recorded(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    from app.knowledge.versions import KnowledgeGraphVersionService
    versions = KnowledgeGraphVersionService(service)
    assert versions.current()['version'] == 1
    candidate_id = _new_candidate(service, Model(), '版本测试知识点出现在原文。')
    from app.knowledge.discovery import KnowledgeDiscoveryService
    discovery = KnowledgeDiscoveryService(service, lambda: Model())
    discovery.approve_point(candidate_id)
    rows = versions.list()
    assert rows[0]['version'] == 2
    assert rows[0]['change']['kind'] == 'add_point'
    assert rows[0]['change']['candidate_id'] == candidate_id
    assert versions.diff(1, 2)['added_points']


def test_rollback_restores_formal_graph_without_touching_questions(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    from app.knowledge.versions import KnowledgeGraphVersionService
    versions = KnowledgeGraphVersionService(service)
    candidate_id = _new_candidate(service, Model(), '版本测试知识点出现在原文。')
    from app.knowledge.discovery import KnowledgeDiscoveryService
    discovery = KnowledgeDiscoveryService(service, lambda: Model())
    approved = discovery.approve_point(candidate_id)
    assert any(point['name'] == '版本测试知识点' for point in service.find('', 'agent'))
    before = repo.get_question(999999)
    result = versions.rollback(1, confirmation='回滚到版本 1')
    assert result['version'] == 1 and result['rolled_back_from'] == 2
    assert not any(point['name'] == '版本测试知识点' for point in service.find('', 'agent'))
    assert repo.get_question(999999) == before


def test_rollback_requires_explicit_confirmation_and_unknown_version_fails(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    from app.knowledge.versions import KnowledgeGraphVersionService
    versions = KnowledgeGraphVersionService(service)
    with pytest.raises(ValueError):
        versions.rollback(1, confirmation='确认')
    with pytest.raises(LookupError):
        versions.rollback(99, confirmation='回滚到版本 99')
