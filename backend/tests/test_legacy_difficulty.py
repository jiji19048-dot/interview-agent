from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import create_app
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def add(repo, title):
    post=SourcePost(platform='web',source_id=title,body_text=title,fetched_at=datetime.now(timezone.utc))
    return repo.approve(repo.add_candidate(post,title,source_answer='原始答案'),'自定义分类',['保留标签'])


def test_startup_initializes_historical_difficulty_for_all_filters(tmp_path):
    repo=QuestionRepository(tmp_path/'questions.db')
    ids=[add(repo,title) for title in ('什么是 Redis？','RDB 与 AOF 有什么区别？','如何定位 FastAPI 服务高并发下的延迟升高？')]
    before=[repo.get_question(qid) for qid in ids]
    with TestClient(create_app(tmp_path,seed_defaults=True)) as client:
        for level,qid in zip(('basic','advanced','expert'),ids):
            result=client.get('/api/questions',params={'difficulty':level})
            assert result.status_code==200
            assert [q['id'] for q in result.json()]==[qid]
            q=repo.get_question(qid)
            assert q['difficulty_reason'] and q['difficulty_method']=='rules-v1'
        assert client.get('/api/questions?difficulty=unknown').json()==[]
    for previous,qid in zip(before,ids):
        q=repo.get_question(qid)
        for key in ('answer','answer_status','category','tags','assessment','sources'):
            assert q[key]==previous[key]
    assert repo.initialize_missing_difficulties()==0


def test_initialization_preserves_manual_unknown_existing_ratings_and_deleted(tmp_path):
    repo=QuestionRepository(tmp_path/'questions.db')
    manual=add(repo,'什么是 FastAPI？')
    rated=add(repo,'如何设计分布式系统？')
    deleted=add(repo,'什么是 MySQL？')
    repo.update_question_difficulty(manual,'unknown','需要人工进一步判断')
    repo.update_question_difficulty(rated,'advanced','人工确认')
    repo.delete_question(deleted)
    with repo._connect() as conn:
        baseline=[tuple(r) for r in conn.execute('SELECT * FROM questions ORDER BY id')]
    assert repo.initialize_missing_difficulties()==0
    with repo._connect() as conn:
        assert [tuple(r) for r in conn.execute('SELECT * FROM questions ORDER BY id')]==baseline
