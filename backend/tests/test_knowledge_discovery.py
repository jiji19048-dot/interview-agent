import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.knowledge.service import KnowledgeService
from app.questions.repository import QuestionRepository


class FakeModel:
    def __init__(self, response):
        self.response = response
        self.prompts = []

    def answer(self, prompt):
        self.prompts.append(prompt)
        return self.response


class FakeEmbedder:
    def embed(self, text):
        text = text.casefold()
        return [float('tool' in text), float('调用' in text), float('缓存' in text), float(len(text) % 7)]


def result_json(points=None, relations=None):
    return json.dumps({
        'knowledge_points': points or [{
            'name': '工具调用', 'aliases': ['Function Calling'], 'topic': 'agent',
            'description': '模型选择受控工具并传入结构化参数。',
            'evidence': '系统通过工具调用执行检索。', 'confidence': 0.9,
        }],
        'relations': relations or [],
    }, ensure_ascii=False)


def test_extract_strict_json_keeps_prompt_and_evidence_without_publishing(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    from app.knowledge.discovery import KnowledgeDiscoveryService
    model = FakeModel(result_json())
    discovery = KnowledgeDiscoveryService(service, lambda: model, FakeEmbedder())

    result = discovery.extract('系统通过工具调用执行检索。', topic='agent', source={'url': 'https://example.com/a'})
    assert result['status'] == 'pending'
    assert result['prompt_version'] == 'knowledge-extraction-v1'
    assert result['point_candidates'][0]['status'] == 'pending'
    assert result['point_candidates'][0]['evidence'][0]['text'] in '系统通过工具调用执行检索。'
    with repo._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM knowledge_points WHERE name=?', ('工具调用',)).fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM knowledge_point_candidates').fetchone()[0] == 1


def test_extract_rejects_non_json_extra_fields_and_missing_evidence(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    from app.knowledge.discovery import KnowledgeDiscoveryService
    for response in ('not json', json.dumps({'knowledge_points': [], 'relations': [], 'extra': 1}),
                     result_json(points=[{'name': '幻觉点', 'aliases': [], 'topic': 'agent',
                                          'description': '描述', 'evidence': '原文不存在', 'confidence': 0.8}])):
        discovery = KnowledgeDiscoveryService(service, lambda response=response: FakeModel(response), FakeEmbedder())
        with pytest.raises(ValueError):
            discovery.extract('系统通过工具调用执行检索。', topic='agent')


def test_dedup_keeps_adjacent_concepts_separate_and_marks_same_concept(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    from app.knowledge.discovery import KnowledgeDiscoveryService
    same = result_json(points=[{'name': 'Function Calling', 'aliases': ['工具调用'], 'topic': 'agent',
                                'description': '模型选择工具。', 'evidence': '系统通过工具调用执行检索。', 'confidence': 0.8}])
    discovery = KnowledgeDiscoveryService(service, lambda: FakeModel(same), FakeEmbedder())
    result = discovery.extract('系统通过工具调用执行检索。', topic='agent')
    assert result['point_candidates'][0]['duplicate_of'] == 'agent-tools'
    assert result['point_candidates'][0]['decision'] == 'merge_candidate'

    adjacent = result_json(points=[{'name': '工具审计', 'aliases': [], 'topic': 'agent',
                                    'description': '记录工具审计。', 'evidence': '系统通过工具审计执行检索。', 'confidence': 0.8}])
    result = KnowledgeDiscoveryService(service, lambda: FakeModel(adjacent), FakeEmbedder()).extract(
        '系统通过工具审计执行检索。', topic='agent')
    assert result['point_candidates'][0]['status'] == 'pending'
    assert result['point_candidates'][0]['duplicate_of'] is None


def test_approve_reject_and_relation_candidates_are_separate_from_formal_graph(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    from app.knowledge.discovery import KnowledgeDiscoveryService
    response = result_json(
        points=[{'name': '新知识点', 'aliases': [], 'topic': 'agent', 'description': '简洁说明',
                 'evidence': '新知识点出现在原文。', 'confidence': 0.7}],
        relations=[{'source_name': '新知识点', 'target_name': '工具调用与权限', 'kind': 'related_to',
                    'evidence': '新知识点关联工具调用与权限。', 'confidence': 0.7}],
    )
    discovery = KnowledgeDiscoveryService(service, lambda: FakeModel(response), FakeEmbedder())
    result = discovery.extract('新知识点出现在原文。新知识点关联工具调用与权限。', topic='agent')
    point_id = result['point_candidates'][0]['id']
    relation_id = result['relation_candidates'][0]['id']
    assert discovery.approve_point(point_id)['status'] == 'approved'
    assert discovery.reject_relation(relation_id, '关系证据不足')['status'] == 'rejected'
    with repo._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM knowledge_points WHERE name=?', ('新知识点',)).fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM knowledge_relations WHERE source=?', (point_id,)).fetchone()[0] == 0


def test_discovery_api_lists_and_approves_candidates(tmp_path):
    from app.main import create_app
    response = result_json(points=[{'name': '新知识点', 'aliases': [], 'topic': 'agent',
                                    'description': '简洁说明', 'evidence': '新知识点出现在原文。', 'confidence': 0.7}])
    app = create_app(tmp_path, model=FakeModel(response))
    with TestClient(app) as client:
        extracted = client.post('/api/knowledge/discovery/extract', json={
            'text': '新知识点出现在原文。', 'topic': 'agent', 'source': {'url': 'https://example.com/a'},
        })
        assert extracted.status_code == 200, extracted.text
        candidates = client.get('/api/knowledge/candidates?status=pending')
        assert candidates.status_code == 200 and candidates.json()['total'] == 1
        cid = candidates.json()['items'][0]['id']
        approved = client.post(f'/api/knowledge/candidates/{cid}/approve', json={})
        assert approved.status_code == 200
        assert client.get('/api/knowledge/candidates?status=approved').json()['total'] == 1


def test_batch_scan_is_idempotent_and_reprocesses_changed_question(tmp_path):
    from datetime import datetime, timezone
    from app.sources.contracts import SourcePost
    from app.knowledge.discovery import KnowledgeDiscoveryService
    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    for title in ('工具调用题一', '工具调用题二'):
        post = SourcePost(platform='web', source_id=title, canonical_url='https://example.com/' + title,
                          body_text=title, fetched_at=datetime.now(timezone.utc))
        repo.approve(repo.add_candidate(post, title), 'Agent', [])

    model = FakeModel(result_json(points=[{
        'name': '工具调用边界', 'aliases': [], 'topic': 'agent', 'description': '限制调用范围。',
        'evidence': '工具调用', 'confidence': 0.8,
    }]))
    discovery = KnowledgeDiscoveryService(service, lambda: model, FakeEmbedder())
    first = discovery.scan_questions(topic='all', limit=2)
    assert first['scanned'] == first['completed'] == 2
    assert first['candidate_count'] == 2
    second = discovery.scan_questions(topic='all', limit=2)
    assert second['scanned'] == 0 and second['skipped'] == 2
    with repo._connect() as conn:
        conn.execute("UPDATE questions SET title='工具调用题二已更新' WHERE id=2")
    third = discovery.scan_questions(topic='all', limit=2)
    assert third['scanned'] == 1 and third['completed'] == 1


def test_full_scan_automatically_pages_through_unprocessed_questions(tmp_path):
    from datetime import datetime, timezone
    from app.sources.contracts import SourcePost
    from app.knowledge.discovery import KnowledgeDiscoveryService

    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    for index in range(5):
        title = f'工具调用题 {index} 如何工作？'
        post = SourcePost(platform='web', source_id=str(index), canonical_url=f'https://example.com/full/{index}',
                          body_text=title, fetched_at=datetime.now(timezone.utc))
        repo.approve(repo.add_candidate(post, title), 'Agent', [])

    model = FakeModel(result_json(points=[{
        'name': '工具边界', 'aliases': [], 'topic': 'agent', 'description': '限制工具调用范围。',
        'evidence': '工具调用', 'confidence': 0.8,
    }]))
    discovery = KnowledgeDiscoveryService(service, lambda: model, FakeEmbedder())

    result = discovery.scan_all_questions(topic='all', batch_size=2)

    assert result['scanned'] == 5
    assert result['completed'] == 5
    assert result['batches'] == 3
    assert result['truncated'] is False
    assert len(model.prompts) == 5

    again = discovery.scan_all_questions(topic='all', batch_size=2)
    assert again['scanned'] == 0
    assert again['batches'] == 0


def test_scan_retries_a_transient_sqlite_lock(tmp_path):
    """A transient writer lock must not fail the discovery run immediately."""
    from datetime import datetime, timezone
    from app.sources.contracts import SourcePost
    from app.knowledge.discovery import KnowledgeDiscoveryService

    repo = QuestionRepository(tmp_path / 'questions.db')
    service = KnowledgeService(repo)
    post = SourcePost(platform='web', source_id='locked-1', canonical_url='https://example.com/locked-1',
                      body_text='工具调用题', fetched_at=datetime.now(timezone.utc))
    repo.approve(repo.add_candidate(post, '工具调用题'), 'Agent', [])
    model = FakeModel(result_json(points=[{
        'name': '工具边界', 'aliases': [], 'topic': 'agent', 'description': '限制工具调用范围。',
        'evidence': '工具调用', 'confidence': 0.8,
    }]))
    discovery = KnowledgeDiscoveryService(service, lambda: model, FakeEmbedder())

    original_connect = repo._connect
    state = {'locked': True}

    class FlakyConnection:
        def __init__(self, connection):
            self.connection = connection

        def __enter__(self):
            self.connection.__enter__()
            return self

        def __exit__(self, *args):
            return self.connection.__exit__(*args)

        def execute(self, sql, *args):
            if state['locked'] and sql.lstrip().upper().startswith(('CREATE', 'INSERT', 'UPDATE')):
                state['locked'] = False
                raise sqlite3.OperationalError('database is locked')
            return self.connection.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def flaky_connect():
        return FlakyConnection(original_connect())

    repo._connect = flaky_connect
    result = discovery.scan_questions(topic='all', limit=1)
    assert result['completed'] == 1
    assert result['failed'] == 0


def test_knowledge_discovery_request_is_explicit_and_bounded():
    from app.knowledge.agent import (knowledge_discovery_full_scan_request,
                                     knowledge_discovery_read_request, knowledge_discovery_request)
    assert knowledge_discovery_request('扫描整个题库，自动发现新的知识点，最多 7 道') == {
        'topic': 'all', 'limit': 7, 'query': '扫描整个题库，自动发现新的知识点，最多 7 道',
    }
    assert knowledge_discovery_request('帮我采集 FastAPI 面试题并提取知识点') is None
    assert knowledge_discovery_full_scan_request('扫描整个题库，自动发现新的知识点') is True
    assert knowledge_discovery_full_scan_request('扫描整个题库，最多 20 道') is False
    assert knowledge_discovery_read_request('查看待审核知识候选') == 'knowledge_candidate_summary'
    assert knowledge_discovery_read_request('查看图谱版本历史') == 'knowledge_graph_versions'


def test_agent_approved_scan_task_scans_questions_and_leaves_candidates_pending(tmp_path):
    from datetime import datetime, timezone
    from app.main import create_app
    from app.sources.contracts import SourcePost

    class ScanModel(FakeModel):
        def __init__(self):
            super().__init__(result_json(points=[{
                'name': '工具边界', 'aliases': [], 'topic': 'agent', 'description': '限制工具调用范围。',
                'evidence': '工具调用', 'confidence': 0.8,
            }]))

    repo = QuestionRepository(tmp_path / 'questions.db')
    for index in range(2):
        title = f'题目 {index} 包含工具调用'
        post = SourcePost(platform='web', source_id=str(index), canonical_url=f'https://example.com/{index}',
                          body_text=title, fetched_at=datetime.now(timezone.utc))
        repo.approve(repo.add_candidate(post, title), 'Agent', [])
    model = ScanModel()
    from fastapi.testclient import TestClient
    with TestClient(create_app(tmp_path, model=model)) as client:
        conversation = client.post('/api/agent/conversations', json={}).json()
        response = client.post(f"/api/agent/conversations/{conversation['id']}/messages", json={
            'mode': 'auto', 'content': '扫描整个题库，自动发现新的知识点',
        })
        assert response.status_code == 200, response.text
        task = response.json()['task']
        assert task['status'] == 'awaiting_approval'
        approved = client.post(f"/api/agent/tasks/{task['id']}/approve", json={'version': task['version']})
        assert approved.status_code == 200, approved.text
        current = client.get(f"/api/agent/tasks/{task['id']}").json()['task']
        assert current['status'] == 'completed'
        assert current['summary']['scanned'] == 2
        assert client.get('/api/knowledge/candidates?status=pending').json()['total'] == 2
