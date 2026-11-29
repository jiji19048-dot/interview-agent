import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def question(repo, text, *, answer="原帖答案", topic=None):
    post = SourcePost(platform="web", source_id=text, body_text=text,
                      fetched_at=datetime.now(timezone.utc))
    cid = repo.add_candidate(post, text, source_answer=answer, source_context=topic)
    return repo.approve(cid, "待分类", [])


def scan(client, ids=None, **options):
    result = client.post('/api/quality/audits', json={"question_ids": ids, "auto_pass":False,"incremental":False, **options})
    assert result.status_code == 200, result.text
    audit = result.json()
    while audit['status'] != 'ready':
        result = client.post(f"/api/quality/audits/{audit['id']}/continue", json={"limit": 2})
        assert result.status_code == 200, result.text
        audit = result.json()
    return client.get(f"/api/quality/audits/{audit['id']}?limit=100").json()


def apply(client, audit, items, confirm='确认应用'):
    return client.post(f"/api/quality/audits/{audit['id']}/apply", json={
        "items": items, "confirm": confirm,
    })


def test_scan_is_read_only_resumable_and_does_not_match_itself(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    ids = [question(repo, text) for text in ('什么是 FastAPI？', '这个怎么实现？', '今天午饭吃什么？')]
    before = [repo.get_question(qid) for qid in ids]
    with TestClient(create_app(tmp_path)) as client:
        result = client.post('/api/quality/audits', json={"question_ids": ids,"auto_pass":False,"incremental":False}).json()
        assert 'id' in result, result
        audit_id = result['id']
        part = client.post(f'/api/quality/audits/{audit_id}/continue', json={"limit": 1}).json()
        assert part['processed'] == 1 and part['status'] == 'pending'
    with TestClient(create_app(tmp_path)) as client:
        assert client.get(f'/api/quality/audits/{audit_id}').json()['processed'] == 1
        report = client.post(f'/api/quality/audits/{audit_id}/continue', json={"limit": 25}).json()
        assert report['status'] == 'ready' and report['processed'] == 3
        items = client.get(f'/api/quality/audits/{audit_id}').json()['items']
        assert [i['assessment']['verdict'] for i in items] == ['pass', 'reject', 'reject']
    assert [repo.get_question(qid) for qid in ids] == before


def test_source_topic_not_existing_category_drives_relevance(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    qid = question(repo, 'Java HashMap 如何扩容？', topic='FastAPI')
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client, [qid])
    assert report['items'][0]['assessment']['topic_relevance'] == 'unrelated'
    assert report['items'][0]['suggested_action'] == 'quarantine'


def test_apply_difficulty_keeps_manual_values_and_source_answers(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    first = question(repo, '什么是 FastAPI？')
    second = question(repo, '如何设计高并发系统的限流架构？')
    repo.update_question_difficulty(second, 'advanced', '人工结合岗位要求评定')
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client)
        response = apply(client, report, [{"question_id": q, "action": "assess"} for q in (first, second)])
        assert response.status_code == 200, response.text
        assert response.json()['updated'] == 2
    assert repo.get_question(first)['difficulty'] == 'basic'
    assert repo.get_question(second)['difficulty'] == 'advanced'
    assert repo.get_question(first)['answer'] == '原帖答案'


def test_stale_preview_rolls_back_whole_batch_and_cannot_repeat(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    first = question(repo, '什么是 FastAPI？')
    second = question(repo, '什么是 Redis？')
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client)
        repo.update_question_classification(second, 'Redis', ['人工标签'])
        payload = [{"question_id": q, "action": "assess"} for q in (first, second)]
        assert apply(client, report, payload).status_code == 409
        assert repo.get_question(first)['difficulty'] == 'unknown'
        assert apply(client, report, payload[:1]).status_code == 200
        assert apply(client, report, payload[:1]).status_code == 409


def test_quarantine_requires_second_confirmation_and_is_reversible(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    qid = question(repo, '关注我领取完整面试题资料？')
    before = repo.get_question(qid)
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client)
        items = [{"question_id": qid, "action": "quarantine"}]
        assert apply(client, report, items).status_code == 409
        response = apply(client, report, items, '确认隔离与合并')
        assert response.status_code == 200, response.text
        assert repo.get_question(qid) is None
        assert not repo.list_search_entries()[0]
        app_id = response.json()['application_id']
        result = client.post(f'/api/quality/applications/{app_id}/restore', json={"confirm": "确认恢复"})
        assert result.status_code == 200, result.text
        assert repo.get_question(qid) == before
        assert client.post(f'/api/quality/applications/{app_id}/restore', json={"confirm": "确认恢复"}).status_code == 409


def test_duplicate_merge_preserves_sources_manual_answer_and_can_restore(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    first = question(repo, '什么是依赖注入？')
    second = question(repo, '请解释一下依赖注入的概念？', answer='另一份原帖答案')
    repo.save_answer(first, '人工精简答案', 'reviewed')
    before = [repo.get_question(qid) for qid in (first, second)]
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client, [second])
        item = report['items'][0]
        assert item['assessment']['duplicate_of'] == first
        response = apply(client, report, [{"question_id": second, "action": "merge"}], '确认隔离与合并')
        assert response.status_code == 200, response.text
        assert len(repo.get_question(first)['sources']) == 2
        assert repo.get_question(first)['answer'] == '人工精简答案'
        assert repo.get_question(second) is None
        app_id = response.json()['application_id']
        assert client.post(f'/api/quality/applications/{app_id}/restore', json={"confirm": "确认恢复"}).status_code == 200
    assert [repo.get_question(qid) for qid in (first, second)] == before


def test_changed_merge_target_or_new_source_prevents_unsafe_restore(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    first = question(repo, '什么是依赖注入？')
    second = question(repo, '请解释一下依赖注入的概念？')
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client, [second])
        repo.save_answer(first, '人工新答案', 'reviewed')
        items = [{"question_id": second, "action": "merge"}]
        assert apply(client, report, items, '确认隔离与合并').status_code == 409
        fresh = scan(client, [second])
        response = apply(client, fresh, items, '确认隔离与合并').json()
        repo.update_question_difficulty(first, 'expert', '新的人工难度')
        restored = client.post(f"/api/quality/applications/{response['application_id']}/restore", json={"confirm": "确认恢复"})
        assert restored.status_code == 409
        assert repo.get_question(first)['difficulty'] == 'expert'


def test_semantic_review_failure_is_not_a_merge_and_budget_is_per_audit(tmp_path):
    class Model:
        def __init__(self):
            self.calls = 0

        def answer(self, prompt):
            self.calls += 1
            raise RuntimeError('API unavailable')

    repo = QuestionRepository(tmp_path / 'questions.db')
    ids = [question(repo, f'如何说明第 {i} 种 FastAPI 异步请求处理方案？', topic='FastAPI') for i in range(14)]
    model = Model()
    with TestClient(create_app(tmp_path, model=model)) as client:
        report = scan(client, ids, use_model=True)
    assert model.calls == 10
    assert report['model_calls'] == 10
    assert all(item['assessment']['verdict'] != 'duplicate' for item in report['items'])
    assert repo.get_question(ids[-1])['assessment'] is None


def test_api_rejects_foreign_items_invalid_actions_and_missing_model(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    first = question(repo, '什么是 Redis？')
    other = question(repo, '什么是 FastAPI？')
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client, [first])
        assert apply(client, report, [{"question_id": other, "action": "assess"}]).status_code == 409
        assert apply(client, report, [{"question_id": first, "action": "merge"}], '确认隔离与合并').status_code == 409
        assert apply(client, report, [{"question_id": first, "action": "execute_sql"}]).status_code == 422
        assert client.post('/api/quality/audits', json={"question_ids": []}).status_code == 422
        assert client.get(f"/api/quality/audits/{report['id']}?verdict=reject").json()['items'] == []


def test_restoring_difficulty_change_refuses_to_overwrite_manual_edit(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    qid = question(repo, '什么是 Redis？')
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client)
        application = apply(client, report, [{"question_id": qid, "action": "assess"}]).json()
        repo.update_question_difficulty(qid, 'expert', '人工修正')
        response = client.post(f"/api/quality/applications/{application['application_id']}/restore", json={"confirm": "确认恢复"})
        assert response.status_code == 409
    assert repo.get_question(qid)['difficulty'] == 'expert'


def test_merge_target_cannot_be_removed_in_same_batch(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    first = question(repo, '什么是依赖注入？')
    second = question(repo, '请解释一下依赖注入的概念？')
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client)
        result = apply(client, report, [
            {"question_id": first, "action": "quarantine"},
            {"question_id": second, "action": "merge"},
        ], '确认隔离与合并')
        assert result.status_code == 409
    assert len(repo.list_questions()) == 2


def test_scan_lease_and_pagination_and_missing_ids(tmp_path):
    from app.questions.governance import GovernanceRepository
    repo = QuestionRepository(tmp_path / 'questions.db')
    for title in ('什么是 Redis？', '什么是 FastAPI？', '今天午饭吃什么？'):
        question(repo, title)
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client)
        paged = client.get(f"/api/quality/audits/{report['id']}?offset=1&limit=1").json()
        assert paged['filtered_total'] == 3 and len(paged['items']) == 1
        assert client.get('/api/quality/audits/missing').status_code == 404
        pending = client.post('/api/quality/audits', json={"auto_pass":False,"incremental":False}).json()
        GovernanceRepository(repo).reserve(pending['id'])
        assert client.post(f"/api/quality/audits/{pending['id']}/continue", json={}).status_code == 409
        GovernanceRepository(repo).release(pending['id'])
        assert client.post(f"/api/quality/audits/{pending['id']}/continue", json={}).json()['status'] == 'ready'


def test_new_source_after_merge_blocks_restore(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    first = question(repo, '什么是依赖注入？')
    second = question(repo, '请解释一下依赖注入的概念？')
    with TestClient(create_app(tmp_path)) as client:
        report = scan(client, [second])
        response = apply(client, report, [{"question_id": second, "action": "merge"}], '确认隔离与合并').json()
        post = SourcePost(platform='web', source_id='new-origin', body_text='什么是依赖注入？', fetched_at=datetime.now(timezone.utc))
        cid = repo.add_candidate(post, '什么是依赖注入？')
        repo.publish_candidate(cid, '待分类', [])
        result = client.post(f"/api/quality/applications/{response['application_id']}/restore", json={"confirm": "确认恢复"})
        assert result.status_code == 409
        assert len(repo.get_question(first)['sources']) == 3


def test_model_enabled_audit_preserves_progress_if_model_disappears(tmp_path):
    from app.processing.governance import HistoricalAuditService
    from app.questions.governance import GovernanceRepository
    repo = QuestionRepository(tmp_path / 'questions.db')
    question(repo, '什么是 FastAPI？')
    store = GovernanceRepository(repo)
    audit = store.create(use_model=True)
    with pytest.raises(RuntimeError, match='模型'):
        HistoricalAuditService(repo, store).continue_scan(audit['id'], model=None)
    assert store.get(audit['id'])['status'] == 'pending'
    assert store.get(audit['id'])['processed'] == 0
