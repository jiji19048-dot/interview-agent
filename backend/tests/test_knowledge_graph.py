from datetime import datetime, timezone

import pytest

from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from app.knowledge.service import KnowledgeService


def add(repo, title, tags=None, category='Python、FastAPI 与异步编程'):
    post = SourcePost(platform='web', source_id=title, canonical_url='https://example.com/evidence',
                      body_text=title, fetched_at=datetime.now(timezone.utc))
    return repo.approve(repo.add_candidate(post, title, source_answer='保留的原始答案'), category, tags or [])


def test_scope_evidence_and_no_answer_only_false_links(tmp_path):
    repo = QuestionRepository(tmp_path/'questions.db')
    good = add(repo, 'FastAPI 的 Depends 依赖注入如何工作？')
    unrelated = add(repo, 'Python 的依赖注入是什么？')
    answer_only = add(repo, 'FastAPI 是什么？')
    repo.save_answer(answer_only, 'Depends 依赖注入 Pydantic', 'reviewed')
    service = KnowledgeService(repo)
    detail = service.detail('dependency-injection')
    assert [q['id'] for q in detail['questions']] == [good]
    assert detail['questions'][0]['evidence']['method'] == 'title-rule-v1'
    assert 'Depends' in detail['questions'][0]['evidence']['matched']
    assert detail['questions'][0]['sources'][0]['source_url'].startswith('https://example.com/')
    assert service.find('Depends')[0]['id'] == 'dependency-injection'
    assert service.find('Redis') == []
    assert service.coverage('Redis')['topic'] == 'redis'
    assert unrelated not in [q['id'] for q in detail['questions']]


def test_live_association_deletion_and_original_fields_untouched(tmp_path):
    repo = QuestionRepository(tmp_path/'questions.db')
    qid = add(repo, 'FastAPI 的依赖注入是什么？')
    before = repo.get_question(qid)
    service = KnowledgeService(repo)
    service.coverage(); service.graph('dependency-injection', hops=2)
    assert repo.get_question(qid) == before
    with repo._connect() as conn:
        conn.execute('UPDATE questions SET title=? WHERE id=?', ('FastAPI 中间件如何实现？', qid))
    assert service.detail('dependency-injection')['questions'] == []
    assert service.detail('middleware')['questions'][0]['id'] == qid
    with repo._connect() as conn:
        conn.execute("UPDATE questions SET review_status='deleted' WHERE id=?", (qid,))
    assert service.detail('middleware')['questions'] == []
    assert not any(n['id'] == f'question:{qid}' for n in service.graph('middleware')['nodes'])


def test_outline_coverage_difficulty_and_bounded_graph(tmp_path):
    repo = QuestionRepository(tmp_path/'questions.db')
    for index in range(4):
        add(repo, f'FastAPI 依赖注入在场景 {index} 如何使用？')
    service = KnowledgeService(repo)
    report = service.coverage()
    point = next(p for p in report['points'] if p['id'] == 'dependency-injection')
    assert point['status'] == 'covered' and point['question_count'] == 4
    assert sum(point['difficulty'].values()) == 4
    assert report['missing'] > 0 and report['target_per_point'] == 3
    assert report['scope'] == 'FastAPI 试点大纲'
    graph = service.graph('dependency-injection', hops=2, limit=8)
    ids = {n['id'] for n in graph['nodes']}
    assert len(ids) <= 8
    assert all(e['source'] in ids and e['target'] in ids for e in graph['edges'])
    assert graph['truncated']
    assert service.prerequisites('dependency-injection')['relations']
    for edge in service.prerequisites('dependency-injection')['relations']:
        assert edge['method'] == 'curated-learning-order' and edge['reference'].startswith('https://fastapi.tiangolo.com/')
    assert any(e['kind'] == 'contrasts_with' for e in service.graph('async')['edges'])
    with pytest.raises(ValueError):
        service.graph('dependency-injection', hops=5)


def test_category_alias_anchor_and_rename(tmp_path):
    repo = QuestionRepository(tmp_path/'questions.db')
    cat = repo.category_change('create', name='接口框架', aliases=['FastAPI'])
    qid = add(repo, '依赖注入如何实现？', category='接口框架')
    service = KnowledgeService(repo)
    assert service.detail('dependency-injection')['questions'][0]['id'] == qid
    repo.category_change('edit', cat['id'], name='服务框架')
    assert service.detail('dependency-injection')['questions'][0]['id'] == qid


def test_api_read_queries_limits_and_unknown_scope(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    with TestClient(create_app(tmp_path)) as client:
        assert client.get('/api/knowledge/coverage').status_code == 200
        assert client.get('/api/knowledge/coverage?topic=Redis').status_code == 200
        assert client.get('/api/knowledge/coverage?topic=Rust').status_code == 404
        assert client.get('/api/knowledge/points/routing/graph?hops=3').status_code == 422
        assert client.get('/api/knowledge/points/nonexistent').status_code == 404
        assert len(client.get('/api/knowledge/points').json()) == 12


def test_rag_supplements_only_explicit_related_topic_and_keeps_citations(tmp_path):
    from app.search.service import SearchService
    class Model:
        prompt = ''
        def answer(self, prompt):
            self.prompt = prompt
            return '简洁回答 [1]'
    repo = QuestionRepository(tmp_path/'questions.db')
    qid = add(repo, 'FastAPI 的依赖注入是什么？')
    model = Model()
    search = SearchService(repo, model, embedder=False)
    search.knowledge = KnowledgeService(repo)
    answer = search.ask('FastAPI 的依赖注入是什么？', read_only=True)
    assert answer['citations'][0]['question_id'] == qid
    assert answer['knowledge_context'][0]['id'] == 'dependency-injection'
    assert '学习提示' in model.prompt
    assert search.knowledge.context('Redis 依赖注入') == []
    assert search.ask('ZZZZ完全不相干问题', read_only=True)['citations'] == []


def test_agent_knowledge_routes_read_only_without_model_or_task(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    class NoModel:
        def answer(self, prompt):
            raise AssertionError('knowledge queries must use real read tools')
    app = create_app(tmp_path, model=NoModel())
    with TestClient(app) as client:
        conversation = client.post('/api/agent/conversations', json={}).json()
        for content in ('查看 FastAPI 知识图谱', 'FastAPI 题库覆盖缺少哪些知识点', '查看 FastAPI 依赖注入的前置知识'):
            response = client.post(f"/api/agent/conversations/{conversation['id']}/messages", json={'mode': 'auto', 'content': content})
            assert response.status_code == 200, response.text
            assert response.json()['mode'] == 'qa'
            assert 'task' not in response.json()
            assert 'FastAPI' in response.json()['answer']['answer']
        assert app.state.agent_service.repository.list_tasks(conversation['id']) == []
        events = app.state.agent_service.repository.list_conversation_tool_events(conversation['id'])
        assert {e['tool_name'] for e in events if e.get('tool_name')} >= {'query_knowledge', 'knowledge_coverage_gaps', 'query_prerequisites'}


def test_knowledge_operational_intent_does_not_capture_theory_or_collection():
    from app.knowledge.agent import knowledge_request
    for text in ('知识图谱是什么？', '知识图谱有什么用？', 'FastAPI 知识图谱有什么用？', '前置依赖是什么？', '请采集 FastAPI 知识图谱相关面试题'):
        assert knowledge_request(text) is None
    assert knowledge_request('查看 Rust 知识图谱')[1]['topic'] == 'Rust'
    assert knowledge_request('查看 FastAPI 依赖注入的前置知识')[0] == 'query_prerequisites'
    assert knowledge_request('查看 Depends 的前置知识')[1]['topic'] == 'fastapi'


def test_queries_do_not_write_even_derived_graph_state(tmp_path):
    repo = QuestionRepository(tmp_path/'questions.db')
    add(repo, 'FastAPI 的依赖注入是什么？')
    service = KnowledgeService(repo)
    with repo._connect() as conn:
        before = '\n'.join(conn.iterdump())
    service.coverage(); service.detail('dependency-injection'); service.graph('dependency-injection', 2)
    with repo._connect() as conn:
        assert '\n'.join(conn.iterdump()) == before


def test_multitopic_catalog_and_scope_isolation(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app

    with TestClient(create_app(tmp_path)) as client:
        topics = client.get('/api/knowledge/topics')
        assert topics.status_code == 200
        topic_ids = {item['id'] for item in topics.json()}
        assert {'fastapi', 'agent', 'rag', 'redis', 'backend'} <= topic_ids
        assert len(client.get('/api/knowledge/points').json()) == 12
        agent = client.get('/api/knowledge/points?topic=agent')
        redis = client.get('/api/knowledge/points?topic=redis')
        assert agent.status_code == redis.status_code == 200
        assert agent.json() and redis.json()
        assert {item['topic'] for item in agent.json()} == {'agent'}
        assert {item['topic'] for item in redis.json()} == {'redis'}
        assert client.get('/api/knowledge/coverage?topic=not-a-topic').status_code == 404
        assert client.get('/api/knowledge/coverage?topic=agent').json()['scope'] != 'FastAPI 试点大纲'


def test_multitopic_graph_does_not_leak_fastapi_nodes(tmp_path):
    from app.knowledge.service import KnowledgeService

    repo = QuestionRepository(tmp_path/'questions.db')
    service = KnowledgeService(repo)
    agent = service.find('', 'agent')
    assert agent
    graph = service.graph(agent[0]['id'], topic='agent')
    assert graph['nodes'] and all(node['id'].startswith(('agent-', 'topic:agent')) for node in graph['nodes'])
    assert service.detail(agent[0]['id'], topic='agent')['topic'] == 'agent'
    with pytest.raises(LookupError):
        service.detail(agent[0]['id'], topic='fastapi')
