import json
from datetime import datetime,timezone

import pytest

from app.questions.repository import QuestionRepository
from app.knowledge.service import KnowledgeService
from app.practice.service import PracticeService
from app.sources.contracts import SourcePost


NOW=datetime(2026,11,7,12,tzinfo=timezone.utc)


def setup(tmp_path):
    repo=QuestionRepository(tmp_path/'questions.db')
    return repo,PracticeService(repo,KnowledgeService(repo))


def add(repo,title='FastAPI 的依赖注入如何工作？'):
    post=SourcePost(platform='web',source_id=title,body_text=title,fetched_at=NOW)
    return repo.approve(repo.add_candidate(post,title,source_answer='通过 Depends 声明依赖，由框架解析并注入。'),'Python、FastAPI 与异步编程',['FastAPI'])


def attempt(service,qid,rating=None,gave_up=False,reveal=False,when='2026-11-01 12:00:00'):
    session=service.create_session({'question_ids':[qid],'require_answer':False})
    item=session['items'][0]
    if reveal:service.reveal(session['id'],item['id'])
    result=service.submit(session['id'],item['id'],'' if gave_up else '自己的回答',gave_up)['attempt']
    if rating:service.reflect(result['id'],rating)
    with service.repo._connect() as conn:
        conn.execute('UPDATE practice_attempts SET created_at=? WHERE id=?',(when,result['id']))
    return result['id']


def report(service,**kwargs):
    return service.review_report(now=NOW,**kwargs)


def test_empty_read_report_has_no_invented_weakness_and_no_writes(tmp_path):
    repo,service=setup(tmp_path);add(repo)
    with repo._connect() as conn:before='\n'.join(conn.iterdump())
    result=report(service)
    assert result['unique_questions']==0 and result['due_count']==0
    assert result['groups']==[] and result['recommendations']==[]
    assert '记录' in result['note']
    with repo._connect() as conn:assert '\n'.join(conn.iterdump())==before


def test_latest_attempt_per_question_replaces_old_signal(tmp_path):
    repo,service=setup(tmp_path);qid=add(repo)
    attempt(service,qid,'again')
    latest=attempt(service,qid,'confident',when='2026-11-06 12:00:00')
    result=report(service)
    assert result['unique_questions']==1 and result['due_count']==0
    row=result['questions'][0]
    assert row['attempt_id']==latest and row['signal']=='refresh'
    assert row['due_at']=='2026-11-13T12:00:00+00:00'
    assert all(g['status'] in {'insufficient','unrated'} for g in result['groups'])


@pytest.mark.parametrize('rating,gave_up,reveal,days,signal',[
    ('again',False,False,1,'again'),('partial',False,False,3,'partial'),
    ('confident',False,True,1,'reference_first'),(None,True,False,1,'gave_up'),
    ('confident',False,False,7,'refresh'),(None,False,False,None,'unassessed'),
])
def test_due_rules_preserve_evidence_distinctions(tmp_path,rating,gave_up,reveal,days,signal):
    repo,service=setup(tmp_path);qid=add(repo)
    aid=attempt(service,qid,rating,gave_up,reveal)
    result=report(service);row=result['questions'][0]
    assert row['signal']==signal and row['attempt_id']==aid
    assert row['saw_reference']==reveal and row['gave_up']==gave_up
    assert bool(row['due_at'])==(days is not None)
    assert result['due_count']==(1 if days is not None and days<=6 else 0)
    assert 'answer' not in row and 'reference' not in row


def test_group_needs_multiple_distinct_questions_for_weakness_hint(tmp_path):
    repo,service=setup(tmp_path)
    ids=[add(repo,title) for title in ('FastAPI 依赖注入的作用是什么？','FastAPI 依赖注入如何释放连接？','FastAPI 依赖注入如何测试？')]
    for qid in ids[:2]:attempt(service,qid,'again')
    assert all(g['status'] in {'insufficient','unrated'} for g in report(service)['groups'])
    attempt(service,ids[2],'confident')
    result=report(service)
    point=next(g for g in result['groups'] if g['kind']=='point' and g['id']=='dependency-injection')
    assert point['status']=='needs_review' and point['unique_questions']==3 and point['review_signals']==2
    assert set(point['question_ids'])==set(ids)
    assert all(g['status']!='needs_review' for g in result['groups'] if g['kind']=='difficulty' and g['id']=='unknown')


@pytest.mark.parametrize('change',[
    "title='已修改题干'","answer='已修改答案'","difficulty='expert'",
    "tags_json='[]'","review_status='deleted'","assessment_json='{\"verdict\":\"reject\"}'",
])
def test_changed_deleted_or_quality_rejected_questions_do_not_drive_current_advice(tmp_path,change):
    repo,service=setup(tmp_path);qid=add(repo);attempt(service,qid,'again')
    with repo._connect() as conn:conn.execute(f'UPDATE questions SET {change} WHERE id=?',(qid,))
    result=report(service)
    assert result['unique_questions']==0 and result['due_count']==0
    assert result['excluded_count']==1
    assert service.summary()['answers']==1


def test_ai_feedback_is_separate_not_a_mastery_signal(tmp_path):
    repo,service=setup(tmp_path);qid=add(repo);aid=attempt(service,qid)
    with repo._connect() as conn:
        conn.execute("UPDATE practice_attempts SET evaluation_status='completed',evaluation_json=? WHERE id=?",(
            json.dumps({'summary':'需要核对。','covered':[],'missing':['生命周期'],'suggestion':'补充时机。'}),aid))
    row=report(service)['questions'][0]
    assert row['signal']=='unassessed' and row['model_feedback']['missing']==['生命周期']
    assert report(service)['due_count']==0


def test_due_queue_orders_and_creates_only_due_questions(tmp_path):
    repo,service=setup(tmp_path)
    fresh=add(repo,'FastAPI 依赖注入如何使用？');weak=add(repo,'FastAPI 依赖注入如何释放资源？')
    attempt(service,fresh,'confident',when='2026-10-01 00:00:00')
    attempt(service,weak,'again')
    result=report(service)
    assert [q['question_id'] for q in result['recommendations']]==[weak,fresh]
    session=service.create_review_session({'limit':1},now=NOW)
    assert session['items'][0]['question_id']==weak and 'reference' not in session['items'][0]
    attempt(service,weak,'confident',when='2026-11-07 11:00:00')
    session=service.create_review_session({'limit':5},now=NOW)
    assert [q['question_id'] for q in session['items']]==[fresh]


def test_review_api_is_explicit_and_empty_does_not_fall_back_to_new_questions(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    with TestClient(create_app(tmp_path)) as client:
        assert client.get('/api/practice/review').status_code==200
        assert client.post('/api/practice/review/sessions',json={'limit':21}).status_code==422
        assert client.post('/api/practice/review/sessions',json={}).status_code==409
        assert client.get('/api/practice/summary').json()['sessions']==0


def test_agent_weakness_and_revision_requests_use_read_tools_without_collecting(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    class NoModel:
        def answer(self,prompt):raise AssertionError('Review analysis must not invoke the model')
    app=create_app(tmp_path,model=NoModel())
    with TestClient(app) as client:
        cid=client.post('/api/agent/conversations',json={}).json()['id']
        for content in ('我的薄弱点有哪些','我有哪些薄弱点','我不熟悉哪些知识点','查看复习建议','今天该复习什么','帮我安排针对性练习','帮我安排复习'):
            response=client.post(f'/api/agent/conversations/{cid}/messages',json={'content':content,'mode':'auto'})
            assert response.status_code==200,response.text
            assert response.json()['mode']=='qa' and 'task' not in response.json()
            assert '记录' in response.json()['answer']['answer']
        assert app.state.agent_service.repository.list_tasks(cid)==[]
        assert client.get('/api/practice/summary').json()['sessions']==0
    from app.practice.agent import practice_request,practice_create_request
    assert practice_create_request('帮我安排针对性练习') is None
    assert practice_create_request('帮我安排复习') is None
    for content in ('帮我采集 Redis 复习题','删除练习记录','FastAPI 的依赖注入是什么','什么是间隔复习'):
        assert practice_request(content) is None


def test_agent_does_not_silently_drop_unknown_practice_topic(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    app=create_app(tmp_path)
    with TestClient(app) as client:
        cid=client.post('/api/agent/conversations',json={}).json()['id']
        response=client.post(f'/api/agent/conversations/{cid}/messages',json={
            'content':'帮我开始练习 Django 面试题','mode':'auto'})
        assert response.status_code==200,response.text
        assert response.json()['mode']=='qa'
        assert response.json()['practice_session'] is None
        assert '没有找到' in response.json()['answer']['answer']
        assert client.get('/api/practice/sessions').json()==[]


def test_exact_due_boundary_is_inclusive_and_self_assessment_refreshes_advice(tmp_path):
    repo,service=setup(tmp_path);qid=add(repo)
    aid=attempt(service,qid,'again',when='2026-11-06 12:00:01')
    assert report(service)['due_count']==0
    with repo._connect() as conn:conn.execute("UPDATE practice_attempts SET created_at='2026-11-06 12:00:00' WHERE id=?",(aid,))
    assert report(service)['due_count']==1
    service.reflect(aid,'confident')
    assert report(service)['due_count']==0


def test_changed_question_between_advice_and_creation_is_rechecked(tmp_path):
    repo,service=setup(tmp_path);qid=add(repo);attempt(service,qid,'again')
    create=service.create_session
    def edited(filters,**kwargs):
        with repo._connect() as conn:conn.execute("UPDATE questions SET answer='新版参考' WHERE id=?",(qid,))
        return create(filters,**kwargs)
    service.create_session=edited
    assert service.create_review_session({},now=NOW) is None
    assert service.summary()['sessions']==1


def test_review_filters_category_subtree_difficulty_and_knowledge(tmp_path):
    repo,service=setup(tmp_path)
    root=repo.category_change('create',name='复习目录')
    child=repo.category_change('create',name='FastAPI 复习',parent_id=root['id'])
    qid=add(repo)
    with repo._connect() as conn:
        conn.execute("UPDATE questions SET category_id=?,difficulty='advanced' WHERE id=?",(child['id'],qid))
    attempt(service,qid,'partial')
    filters={'category_id':root['id'],'point_id':'dependency-injection','difficulty':'advanced'}
    assert service.create_review_session(filters,now=NOW)['items'][0]['question_id']==qid
    assert service.create_review_session({**filters,'difficulty':'expert'},now=NOW) is None
    with pytest.raises(LookupError):service.review_report({'point_id':'not-a-point'},now=NOW)


def test_reference_first_without_self_assessment_is_not_labeled_blind_or_mastered(tmp_path):
    repo,service=setup(tmp_path);qid=add(repo);attempt(service,qid,reveal=True)
    result=report(service)
    assert result['unassessed_count']==1 and result['due_count']==1
    assert all(g['blind_answers']==0 for g in result['groups'])
    assert result['questions'][0]['signal']=='reference_first'


def test_no_reference_can_be_reviewed_without_fabricated_ai_feedback(tmp_path):
    repo,service=setup(tmp_path);qid=add(repo)
    with repo._connect() as conn:conn.execute("UPDATE questions SET answer='' WHERE id=?",(qid,))
    attempt(service,qid,'again')
    assert service.create_review_session({'require_answer':True},now=NOW) is None
    session=service.create_review_session({},now=NOW)
    assert not session['items'][0]['has_reference']
    assert report(service)['questions'][0]['model_feedback'] is None
