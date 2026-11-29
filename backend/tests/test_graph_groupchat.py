import asyncio
from datetime import datetime,timezone
import json

import pytest

from app.agent.executor import TaskExecutor
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from app.agent.runtime.graph_groupchat import GraphGroupChat,select_speaker


class Model:
    def __init__(self):self.calls=[]
    async def answer_messages_stream(self,messages,*,max_output_tokens):
        self.calls.append(messages)
        yield json.dumps({'knowledge_points':[{'name':'工具调用边界','aliases':[],'topic':'agent',
            'description':'限制工具调用范围。','evidence':'工具调用','confidence':0.9}],'relations':[]},ensure_ascii=False)


def setup(tmp_path,count=2):
    questions=QuestionRepository(tmp_path/'questions.db')
    for index in range(count):
        text=f'工具调用题{index}是什么？'
        cid=questions.add_candidate(SourcePost(platform='web',source_id=str(index),body_text=text,
            fetched_at=datetime.now(timezone.utc)),text,source_answer='工具调用需要限制权限。')
        questions.approve(cid,'Agent',['工具调用'])
    tasks=AgentRepository(tmp_path/'questions.db');conversation=tasks.create_conversation()
    task=tasks.create_task(conversation['id'],'扫描题库发现知识点，最多2道',TaskPlan(
        topic='知识图谱',query='扫描题库发现知识点',sources=['web'],limit=2))
    tasks.approve_task(task['id'],1)
    model=Model();executor=TaskExecutor(tasks,questions,None,model=model)
    return tasks,questions,task,model,executor


def test_graph_selector_separates_extraction_and_analysis():
    assert select_speaker('plan')=='D_Planner'
    assert select_speaker('extract')=='D_KnowledgeExtractor'
    assert select_speaker('analyze')=='D_GraphAnalyst'
    with pytest.raises(ValueError):select_speaker('publish_formal_graph')


def test_actual_d_team_scans_to_candidates_without_formal_graph_writes(tmp_path,monkeypatch):
    from autogen_agentchat.teams import SelectorGroupChat
    calls=[];original=SelectorGroupChat.run_stream
    async def observed(self,*args,**kwargs):
        calls.append('team')
        async for event in original(self,*args,**kwargs):yield event
    monkeypatch.setattr(SelectorGroupChat,'run_stream',observed)
    tasks,repo,task,model,executor=setup(tmp_path)
    with repo._connect() as db:
        before=db.execute('SELECT * FROM knowledge_points ORDER BY id').fetchall()
    result=asyncio.run(executor.run_next())
    assert result['status']=='completed',result
    assert result['summary']['candidate_count']==2 and result['summary']['scanned']==2
    assert result['summary']['knowledge_engine']=='autogen_groupchat'
    relay=result['summary']['follow_up_collection']
    assert relay['capability']=='questions.collect' and relay['target_group']=='C'
    assert relay['requires_confirmation'] is True and relay['max_items']==2
    assert relay['handoff_status'] == 'pending' and relay['handoff_id']
    assert calls==['team'] and len(model.calls)==2
    assert all('当前角色：d.extract_concepts.v1' in call[0]['content'] for call in model.calls)
    with repo._connect() as db:
        assert db.execute('SELECT * FROM knowledge_points ORDER BY id').fetchall()==before
        assert db.execute("SELECT COUNT(*) FROM knowledge_point_candidates WHERE status='pending'").fetchone()[0]==2
    assert executor.execution_control.inspect(task['id'])['budget']['model_calls']['used']==2


def test_incremental_rescan_does_not_pay_for_unchanged_questions(tmp_path):
    tasks,_,task,model,executor=setup(tmp_path)
    assert asyncio.run(executor.run_next())['status']=='completed'
    another=tasks.create_task(task['conversation_id'],'扫描题库发现知识点，最多2道',TaskPlan(
        topic='知识图谱',query='扫描题库发现知识点',sources=['web'],limit=2))
    tasks.approve_task(another['id'],1)
    result=asyncio.run(executor.run_next())
    assert result['summary']['scanned']==0 and len(model.calls)==2


def test_read_only_d_analysis_runs_without_execution_root(tmp_path):
    async def run():
        calls=[]
        async def analyze():calls.append('read');return {'missing':2,'covered':1}
        result=await GraphGroupChat(read_call=analyze,root_path=tmp_path,run_key='read-1').run()
        assert result['result']['missing']==2
        assert result['roles']==['D_Planner','D_GraphAnalyst']
        assert calls==['read']
    asyncio.run(run())


def test_cancel_during_extraction_prevents_candidates_and_next_model(tmp_path):
    import threading
    tasks,repo,task,_,executor=setup(tmp_path)
    started=threading.Event();release=threading.Event()
    class Waiting(Model):
        async def answer_messages_stream(self,messages,*,max_output_tokens):
            started.set()
            await asyncio.to_thread(release.wait,5)
            async for chunk in super().answer_messages_stream(messages,max_output_tokens=max_output_tokens):yield chunk
    model=Waiting();executor.model_getter=lambda:model
    executor.knowledge_discovery.model_getter=lambda:model
    async def run():
        worker=asyncio.create_task(executor.run_next())
        assert await asyncio.to_thread(started.wait,5)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):await worker
        release.set()
        await asyncio.sleep(.15)
    asyncio.run(run())
    with repo._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM knowledge_point_candidates').fetchone()[0]==0
    assert len(model.calls)==1


def test_repeated_same_extraction_uses_candidate_receipt_not_duplicate_candidates(tmp_path):
    from app.agent.runtime.group_roles import GroupRoleRunner
    from app.agent.runtime.group_teams import group_scope
    tasks,repo,task,model,executor=setup(tmp_path,1)
    tasks.claim_task(task['id']);run=tasks.start_run(task['id'],1)
    session=executor.execution_control.begin(tasks.get_task(task['id']),run['id'])
    runner=GroupRoleRunner(executor.execution_control,session,lambda:model,lambda:tasks.get_task(task['id']))
    with group_scope(runner):
        first=executor.knowledge_discovery.extract('工具调用需要限制权限。',topic='agent')
        second=executor.knowledge_discovery.extract('工具调用需要限制权限。',topic='agent')
    assert first['run_id']==second['run_id'] and len(model.calls)==1
    with repo._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM knowledge_point_candidates').fetchone()[0]==1


def test_failed_model_extractions_are_not_reported_as_completed(tmp_path):
    tasks,_,task,_,executor=setup(tmp_path)
    class Invalid(Model):
        async def answer_messages_stream(self,messages,*,max_output_tokens):yield 'not json'
    model=Invalid();executor.model_getter=lambda:model;executor.knowledge_discovery.model_getter=lambda:model
    result=asyncio.run(executor.run_next())
    assert result['status']=='needs_attention',result
    assert result['summary']['failed']==2 and result['summary']['completed']==0


def test_graph_lookup_failure_returns_readable_reply(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app
    import app.agent.service as service_module
    app=create_app(tmp_path,seed_defaults=False)
    monkeypatch.setattr(service_module,'knowledge_request',lambda content:('query_knowledge',{'query':'不存在','topic':'fastapi'}))
    spec=app.state.agent_executor.tools.spec('query_knowledge')
    def missing(args):raise LookupError('知识点不存在，请检查主题')
    app.state.agent_executor.tools._tools['query_knowledge']=type(spec)(spec.name,spec.access,missing,spec.input_model)
    with TestClient(app) as client:
        cid=client.post('/api/agent/conversations').json()['id']
        response=client.post(f'/api/agent/conversations/{cid}/messages',json={'mode':'auto','content':'查看不存在的知识点'})
        assert response.status_code==200,response.text
        assert '知识点不存在' in response.json()['answer']['answer']
