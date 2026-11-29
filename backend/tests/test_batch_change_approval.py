import pytest

from app.questions.batch_change_approval import BatchQuestionApproval
from app.questions.repository import QuestionRepository


def setup(tmp_path):
    return QuestionRepository(tmp_path/'questions.db')


def candidate(repo, source_id, text, answer=None):
    from app.sources.contracts import SourcePost
    from datetime import datetime,timezone
    return repo.add_candidate(SourcePost(platform='web',source_id=source_id,body_text=text,
        fetched_at=datetime.now(timezone.utc)), text, source_answer=answer)


def test_batch_delete_freezes_scope_and_requires_approval(tmp_path):
    repo=setup(tmp_path)
    q1=repo.approve(candidate(repo,'q1','Redis 是什么？','Redis 是内存数据库。'),'Redis',[])
    q2=repo.approve(candidate(repo,'q2','AOF 是什么？','AOF 是追加日志。'),'Redis',[])
    service=BatchQuestionApproval(repo)
    request=service.preview('delete',[q1,q2],request_id='batch-delete')
    assert request['status']=='pending' and request['items']==[{'question_id':q1},{'question_id':q2}]
    with pytest.raises(ValueError): service.apply(request['id'])
    service.decide(request['id'],'approve',request['scope_hash'],request_id='decision')
    assert service.apply(request['id']) == {'deleted':2}
    assert repo.get_question(q1) is None and repo.get_question(q2) is None


def test_batch_merge_rejects_changed_candidate_before_apply(tmp_path):
    repo=setup(tmp_path)
    qid=repo.approve(candidate(repo,'base','Redis 持久化？','RDB 和 AOF。'),'Redis',[])
    cid=candidate(repo,'batch','Redis持久化？','RDB 和 AOF。')
    service=BatchQuestionApproval(repo)
    request=service.preview('merge',[{'candidate_id':cid,'question_id':qid}],request_id='batch-merge')
    service.decide(request['id'],'approve',request['scope_hash'],request_id='decision')
    repo.reject_candidate(cid,'先处理')
    with pytest.raises(ValueError, match='对象'):
        service.apply(request['id'])


def test_batch_change_api_exposes_preview_decide_apply(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    app=create_app(tmp_path,seed_defaults=False); repo=app.state.agent_service.repository
    questions=app.state.agent_executor.questions
    qid=questions.approve(candidate(questions,'api','FastAPI 是什么？','Web 框架'),'FastAPI',[])
    with TestClient(app) as client:
        preview=client.post('/api/question-batch-changes',json={
            'action':'delete','items':[qid],'request_id':'api-batch'}).json()
        assert 'id' in preview, preview
        assert client.post(f"/api/question-batch-changes/{preview['id']}/decision",json={
            'decision':'approve','scope_hash':preview['scope_hash'],'request_id':'api-decision'}).status_code==200
        response=client.post(f"/api/question-batch-changes/{preview['id']}/apply")
        assert response.status_code==200 and response.json()=={'deleted':1}
