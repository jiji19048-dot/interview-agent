from datetime import datetime,timezone
from fastapi.testclient import TestClient
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from app.main import create_app

def add(repo,title):
    post=SourcePost(platform='web',source_id=title,body_text=title,fetched_at=datetime.now(timezone.utc))
    return repo.approve(repo.add_candidate(post,title,source_answer='参考答案'),'Python、FastAPI 与异步编程',['FastAPI'])

def test_interview_isolated_hidden_reference_and_finish(tmp_path):
    repo=QuestionRepository(tmp_path/'questions.db');ids=[add(repo,f'FastAPI 题目 {i}') for i in range(2)]
    app=create_app(tmp_path)
    with TestClient(app) as client:
        session=client.post('/api/interviews',json={'question_ids':ids,'limit':2}).json()
        assert session['total']==2 and all('reference' not in item for item in session['items'])
        assert client.get('/api/practice/sessions').json()==[]
        item=session['items'][0]
        result=client.post(f"/api/interviews/{session['id']}/items/{item['id']}/answer",json={'answer':'我的回答'}).json()
        assert result['answered']==1 and result['items'][0]['answer']=='我的回答'
        assert client.post(f"/api/interviews/{session['id']}/finish").json()['status']=='completed'
        summary=client.get(f"/api/interviews/{session['id']}/summary").json()
        assert summary['answered']==1 and summary['unanswered']==1 and summary['gave_up']==0
        assert client.post(f"/api/interviews/{session['id']}/items/{session['items'][1]['id']}/answer",json={'answer':'x'}).status_code==409


def test_ai_summary_is_explicit_concise_and_has_no_score(tmp_path):
    class Model:
        def answer(self,prompt):
            assert '不要打分' in prompt
            return '{"summary":"回答完成一次复盘。","strengths":["结构清楚"],"gaps":["补充边界"],"next_steps":["再练一题"]}'
    repo=QuestionRepository(tmp_path/'questions.db'); ids=[add(repo,f'题目 {i}') for i in range(1)]
    app=create_app(tmp_path); app.state.agent_executor.model_getter=lambda:Model()
    from app.interview.service import InterviewService
    service=InterviewService(app.state.agent_executor.questions,app.state.agent_executor.practice,lambda:Model())
    session=service.start({'question_ids':ids,'limit':1})
    service.answer(session['id'],session['items'][0]['id'],'我的答案')
    value=service.ai_summary(session['id'])
    assert value['ai_summary']['summary'] and 'score' not in value['ai_summary']


def test_followup_is_explicit_and_does_not_submit_or_score(tmp_path):
    class Model:
        def answer(self,prompt):
            assert '不要评分' in prompt
            return '{"question":"如果依赖创建失败，你如何处理？","reason":"追问异常路径"}'
    repo=QuestionRepository(tmp_path/'questions.db'); ids=[add(repo,'追问题目')]
    from app.interview.service import InterviewService
    app=create_app(tmp_path)
    service=InterviewService(app.state.agent_executor.questions,app.state.agent_executor.practice,lambda:Model())
    session=service.start({'question_ids':ids,'limit':1}); item=session['items'][0]
    service.answer(session['id'],item['id'],'我会捕获异常')
    followup=service.followup(session['id'],item['id'])
    assert 'question' in followup and service.get(session['id'])['answered']==1
