import asyncio
import json

import pytest

from app.agent.runtime.learning_groupchat import LearningGroupChat,select_speaker
from test_practice import setup,add
from app.practice.agent import practice_create_request


def test_f_selector_rejects_question_bank_writes():
    assert select_speaker('plan','practice.submit')=='F_Planner'
    assert select_speaker('execute','practice.submit')=='F_Interviewer'
    assert select_speaker('execute','practice.evaluate')=='F_Evaluator'
    with pytest.raises(ValueError):select_speaker('execute','questions.delete')

def test_practice_natural_language_parser_is_explicit_and_bounded():
    assert practice_create_request('帮我开始练习 30 道 FastAPI 高级题') == {
        'limit':20,'difficulty':'expert','topic':'FastAPI','require_answer':True}
    assert practice_create_request('采集 FastAPI 面试题') is None


def test_actual_f_team_executes_explicit_action_once(tmp_path,monkeypatch):
    from autogen_agentchat.teams import SelectorGroupChat
    calls=[];original=SelectorGroupChat.run_stream
    async def observed(self,*args,**kwargs):
        calls.append('groupchat')
        async for event in original(self,*args,**kwargs):yield event
    monkeypatch.setattr(SelectorGroupChat,'run_stream',observed)
    actions=[]
    async def read():actions.append('read');return {'answers':0}
    result=asyncio.run(LearningGroupChat('practice.summary',read,root_path=tmp_path).run())
    assert result['result']=={'answers':0} and calls==['groupchat'] and actions==['read']
    assert result['roles']==['F_Planner','F_Evaluator']


def test_practice_api_uses_team_and_preserves_hidden_reference_and_idempotency(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from autogen_agentchat.teams import SelectorGroupChat
    calls=[];original=SelectorGroupChat.run_stream
    async def observed(self,*args,**kwargs):
        calls.append('team')
        async for event in original(self,*args,**kwargs):yield event
    monkeypatch.setattr(SelectorGroupChat,'run_stream',observed)
    app=create_app(tmp_path,seed_defaults=False)
    repo=app.state.agent_executor.questions;add(repo)
    with TestClient(app) as client:
        session=client.post('/api/practice/sessions',json={'limit':1}).json()
        item=session['items'][0];assert 'reference' not in item
        url=f"/api/practice/sessions/{session['id']}/items/{item['id']}/submit"
        first=client.post(url,json={'answer':'我的答案'});second=client.post(url,json={'answer':'我的答案'})
        assert first.status_code==second.status_code==200
        assert first.json()['attempt']['id']==second.json()['attempt']['id']
        assert client.get('/api/practice/summary').json()['answers']==1
    assert calls


def test_explicit_feedback_uses_f_autogen_and_one_call(tmp_path,monkeypatch):
    from autogen_agentchat.agents import AssistantAgent
    calls=[];original=AssistantAgent.run_stream
    async def observed(self,*args,**kwargs):
        calls.append(self.name)
        async for event in original(self,*args,**kwargs):yield event
    monkeypatch.setattr(AssistantAgent,'run_stream',observed)
    class Model:
        def __init__(self):self.calls=[]
        def answer(self,prompt):
            self.calls.append(prompt)
            return json.dumps({'summary':'答到了核心。','covered':['核心概念'],'missing':[],
                               'suggestion':'补一个例子。'},ensure_ascii=False)
    model=Model();repo,service=setup(tmp_path,model);add(repo)
    session=service.create_session({'limit':1});item=session['items'][0]
    attempt=service.submit(session['id'],item['id'],'自己的答案')['attempt']
    first=service.evaluate(attempt['id']);second=service.evaluate(attempt['id'])
    assert first['evaluation_status']==second['evaluation_status']=='completed'
    assert calls==['F_answer'] and len(model.calls)==1
    assert '当前角色：F_Evaluator' in model.calls[0]


def test_cancelled_f_turn_never_starts_explicit_write(tmp_path):
    calls=[]
    async def write():calls.append('write');return {}
    team=LearningGroupChat('practice.submit',write,root_path=tmp_path)
    team.token.cancel()
    with pytest.raises(asyncio.CancelledError):asyncio.run(team.run())
    assert calls==[]


def test_learning_record_queries_do_not_create_sessions_or_call_model(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    class Never:
        def answer(self,prompt):raise AssertionError('Record lookup is deterministic')
    app=create_app(tmp_path,model=Never(),seed_defaults=False)
    with TestClient(app) as client:
        cid=client.post('/api/agent/conversations').json()['id']
        response=client.post(f'/api/agent/conversations/{cid}/messages',
            json={'mode':'auto','content':'查看最近练习记录'})
        assert response.status_code==200,response.text
        events=client.get(f'/api/agent/conversations/{cid}').json()['tool_events']
        assert events and all(e['result']['group_roles']==['F_Planner','F_Evaluator'] for e in events)
        assert client.get('/api/practice/sessions').json()==[]


def test_agent_can_start_an_explicit_practice_session(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    app=create_app(tmp_path,seed_defaults=False)
    repo=app.state.agent_executor.questions
    add(repo)
    with TestClient(app) as client:
        cid=client.post('/api/agent/conversations').json()['id']
        response=client.post(f'/api/agent/conversations/{cid}/messages',json={
            'mode':'auto','content':'帮我开始练习 1 道题'})
        assert response.status_code==200,response.text
        session=response.json()['practice_session']
        assert session['total']==1
        assert client.get('/api/practice/sessions').json()[0]['id']==session['id']
        conversation=client.get(f'/api/agent/conversations/{cid}').json()
        events=[event for event in conversation['tool_events'] if event['tool_name']=='practice.create']
        assert events and events[0]['result']['total']==1


def test_feedback_provider_failure_keeps_answer_and_failure_separate(tmp_path):
    class Broken:
        def answer(self,prompt):raise RuntimeError('provider unavailable')
    repo,service=setup(tmp_path,Broken());add(repo)
    session=service.create_session({'limit':1});item=session['items'][0]
    attempt=service.submit(session['id'],item['id'],'真实作答')['attempt']
    result=service.evaluate(attempt['id'])
    assert result['evaluation_status']=='failed' and result['answer']=='真实作答'
    assert result['evaluation'] is None and result['evaluation_tries']==1


def test_oversized_feedback_input_does_not_consume_manual_attempts(tmp_path):
    class Never:
        calls=0
        def answer(self,prompt):self.calls+=1;raise AssertionError('Preflight must happen first')
    model=Never();repo,service=setup(tmp_path,model);add(repo,answer='参考'*3000)
    session=service.create_session({'limit':1});item=session['items'][0]
    attempt=service.submit(session['id'],item['id'],'作答'*3000)['attempt']
    for _ in range(3):
        with pytest.raises(ValueError,match='上下文'):
            service.evaluate(attempt['id'])
    assert model.calls==0
    assert service.get_session(session['id'])['items'][0]['attempt']['evaluation_tries']==0


def test_cancel_waits_until_inflight_explicit_action_has_settled(tmp_path):
    import threading
    from app.agent.runtime.learning_groupchat import invoke_learning
    repo,service=setup(tmp_path)
    started=threading.Event();release=threading.Event();committed=[]
    async def run():
        async def action():
            return await asyncio.to_thread(write)
        def write():
            started.set();release.wait(5);committed.append(True);return {}
        group=LearningGroupChat('practice.submit',action,root_path=tmp_path)
        worker=asyncio.create_task(group.run())
        assert await asyncio.to_thread(started.wait,5)
        worker.cancel();await asyncio.sleep(.03)
        assert not worker.done(),'Do not report stopped while an explicit write is still in flight'
        release.set()
        with pytest.raises(asyncio.CancelledError):await worker
        assert committed==[True]
    asyncio.run(run())
