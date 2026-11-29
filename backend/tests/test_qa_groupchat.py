import asyncio
import pytest
from app.agent.runtime.qa_groupchat import QAGroupChat,select_speaker

class Model:
    def __init__(self):self.calls=[]
    async def answer_messages_stream(self,messages,*,max_output_tokens):
        self.calls.append(messages)
        yield '答案：Redis使用RDB快照持久化。[1]'

class Search:
    def __init__(self,evidence):self.evidence=evidence;self.calls=[]
    def _prepare_answer(self,query,*,read_only=False):
        self.calls.append((query,read_only))
        return {'citations':self.evidence,'knowledge_context':[]}

def test_selector_is_read_only_and_rejects_write_phase():
    assert select_speaker('resolve')=='B_Planner'
    assert select_speaker('retrieve')=='B_Retriever'
    assert select_speaker('answer')=='B_Answerer'
    assert select_speaker('validate')=='B_CitationChecker'
    with pytest.raises(ValueError):select_speaker('collect')

def test_no_evidence_finishes_without_model_or_collection(tmp_path):
    model=Model();search=Search([])
    result=asyncio.run(QAGroupChat(search,model,'Redis是什么？',root_path=tmp_path).run())
    assert result['answer']=='没有找到足够的题目或文档依据。'
    assert result['citations']==[] and result['answer_origin']=='bank_grounded'
    assert model.calls==[] and len(search.calls)==2
    assert all(read_only is True for _, read_only in search.calls)
    assert result['write_tools']==[]

def test_answer_and_citations_are_checked_before_return(tmp_path):
    evidence=[{'title':'Redis RDB','text':'Redis RDB通过快照持久化。','question_id':1,'url':'https://example.test'}]
    result=asyncio.run(QAGroupChat(Search(evidence),Model(),'Redis RDB是什么？',root_path=tmp_path).run())
    assert '[1]' in result['answer'] and result['citations'][0]['question_id']==1
    assert result['roles']==['B_Planner','B_Retriever','B_EvidenceInspector','B_Answerer','B_CitationChecker']
    assert result['write_tools']==[]

def test_followup_uses_previous_question_as_query_context(tmp_path):
    search=Search([])
    result=asyncio.run(QAGroupChat(search,None,'它和AOF有什么区别？',previous_question='Redis持久化有哪些方式？',root_path=tmp_path).run())
    assert search.calls[0][0]=='Redis持久化有哪些方式？ 它和AOF有什么区别？'
    assert result['answer'].startswith('没有找到')

def test_invalid_citation_is_rejected_without_fabricating_answer(tmp_path):
    evidence=[{'title':'Redis','text':'Redis缓存。','question_id':1,'url':None}]
    class BadModel(Model):
        async def answer_messages_stream(self,messages,*,max_output_tokens):
            self.calls.append(messages);yield '结论来自[2]。'
    with pytest.raises(ValueError,match='引用'):
        asyncio.run(QAGroupChat(Search(evidence),BadModel(),'Redis是什么？',root_path=tmp_path).run())

def test_cancellation_stops_before_second_model_or_write(tmp_path):
    async def run():
        model=Model();search=Search([])
        team=QAGroupChat(search,model,'Redis是什么？',root_path=tmp_path)
        task=asyncio.create_task(team.run());task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
        assert team.write_tools==[]
    asyncio.run(run())

def test_actual_selector_groupchat_runs_with_one_guarded_model_call(tmp_path,monkeypatch):
    from autogen_agentchat.teams import SelectorGroupChat
    from app.agent.runtime.autogen_adapter import AutoGenAdapter
    from app.agent.runtime.contracts import RunRequest
    calls=[];original=SelectorGroupChat.run_stream
    async def observed(self,*args,**kwargs):
        calls.append('team')
        async for event in original(self,*args,**kwargs):yield event
    monkeypatch.setattr(SelectorGroupChat,'run_stream',observed)
    evidence=[{'title':'Redis','text':'Redis RDB快照。','question_id':1}]
    model=Model();runtime=AutoGenAdapter(tmp_path/'runtime.sqlite')
    request=RunRequest(conversation_id='test',group='B')
    first=asyncio.run(QAGroupChat(Search(evidence),model,'Redis RDB',runtime=runtime,request=request).run())
    second=asyncio.run(QAGroupChat(Search(evidence),model,'Redis RDB',runtime=runtime,request=request).run())
    assert calls and first==second and len(model.calls)==1
    assert runtime.guards.budget(request.root_task_id)['model_calls']['used']==1

def test_zero_model_budget_never_dispatches_or_marks_completed(tmp_path):
    from app.agent.runtime.contracts import RunRequest
    evidence=[{'title':'Redis','text':'Redis RDB快照。','question_id':1}]
    model=Model();request=RunRequest(conversation_id='test',group='B',model_call_limit=0)
    with pytest.raises(RuntimeError,match='预算'):
        asyncio.run(QAGroupChat(Search(evidence),model,'Redis RDB',root_path=tmp_path,request=request).run())
    assert model.calls==[]

def test_cancelling_active_answer_closes_stream_without_second_request(tmp_path):
    async def run():
        started=asyncio.Event();closed=[]
        class Waiting(Model):
            async def answer_messages_stream(self,messages,*,max_output_tokens):
                self.calls.append(messages)
                try:
                    yield '正在回答';started.set()
                    await asyncio.Event().wait()
                finally:closed.append(True)
        model=Waiting();evidence=[{'title':'Redis','text':'Redis RDB快照。','question_id':1}]
        team=QAGroupChat(Search(evidence),model,'Redis RDB',root_path=tmp_path)
        worker=asyncio.create_task(team.run())
        await asyncio.wait_for(started.wait(),5);worker.cancel()
        with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(worker,5)
        assert len(model.calls)==1 and closed==[True]
    asyncio.run(run())

def test_blank_evidence_is_filtered_before_generation(tmp_path):
    model=Model()
    result=asyncio.run(QAGroupChat(Search([{'title':'广告','text':' '}]),model,'Redis RDB',root_path=tmp_path).run())
    assert result['citations']==[] and model.calls==[]

def test_no_evidence_run_identity_conflict_is_rejected(tmp_path):
    from app.agent.runtime.contracts import RunRequest
    request=RunRequest(conversation_id='one',group='B')
    asyncio.run(QAGroupChat(Search([]),None,'Redis是什么？',root_path=tmp_path,request=request).run())
    with pytest.raises(RuntimeError,match='冲突'):
        asyncio.run(QAGroupChat(Search([]),None,'FastAPI是什么？',root_path=tmp_path,request=request).run())

def test_group_audit_persists_stages_without_private_evidence(tmp_path):
    import sqlite3
    evidence=[{'title':'Redis','text':'private-evidence Redis RDB快照。','question_id':1}]
    asyncio.run(QAGroupChat(Search(evidence),Model(),'Redis RDB',root_path=tmp_path).run())
    with sqlite3.connect(tmp_path/'agent-runtime.sqlite') as db:
        rows=db.execute('SELECT speaker,phase,status FROM runtime_qa_group_events ORDER BY sequence').fetchall()
        assert rows and any(row[:2]==('B_CitationChecker','validate') for row in rows)
        assert 'private-evidence' not in str(rows)
        assert db.execute('SELECT status FROM runtime_qa_groups').fetchall()==[('completed',)]

def test_array_code_is_not_mistaken_for_a_citation(tmp_path):
    class CodeModel(Model):
        async def answer_messages_stream(self,messages,*,max_output_tokens):
            self.calls.append(messages);yield '例如 `arr[0]` 取首项。[1]'
    evidence=[{'title':'Python数组','text':'Python支持通过下标访问列表。','question_id':1}]
    result=asyncio.run(QAGroupChat(Search(evidence),CodeModel(),'Python列表',root_path=tmp_path).run())
    assert '`arr[0]`' in result['answer']

def test_agent_qa_leaves_business_question_rows_unchanged(tmp_path):
    import sqlite3
    from datetime import datetime,timezone
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.sources.contracts import SourcePost
    class AppModel(Model):
        def answer(self,prompt):return '{"intent":"knowledge_qa"}'
    app=create_app(tmp_path,model=AppModel(),seed_defaults=False)
    repo=app.state.agent_executor.questions
    cid=repo.add_candidate(SourcePost(platform='web',source_id='fixture',body_text='Redis RDB是什么？',
        fetched_at=datetime.now(timezone.utc)),'Redis RDB是什么？',source_answer='Redis RDB通过快照持久化。')
    repo.approve(cid,'Redis',['RDB'])
    app.state.agent_service.search.embedder=False
    with sqlite3.connect(tmp_path/'questions.db') as db:
        before={table:db.execute('SELECT * FROM '+table+' ORDER BY id').fetchall() for table in ('questions','candidates')}
    with TestClient(app) as client:
        conversation=client.post('/api/agent/conversations').json()['id']
        result=client.post(f'/api/agent/conversations/{conversation}/messages',json={'mode':'qa','content':'Redis RDB是什么？'})
        assert result.status_code==200,result.text
        assert result.json()['answer']['roles'][0]=='B_Planner'
        assert client.get(f'/api/agent/conversations/{conversation}').json()['tasks']==[]
    with sqlite3.connect(tmp_path/'questions.db') as db:
        assert all(db.execute('SELECT * FROM '+table+' ORDER BY id').fetchall()==rows for table,rows in before.items())

def test_changed_evidence_is_not_finalized_as_current_citation(tmp_path):
    from datetime import datetime,timezone
    from app.questions.repository import QuestionRepository
    from app.sources.contracts import SourcePost
    from app.search.service import SearchService
    repo=QuestionRepository(tmp_path/'questions.db')
    cid=repo.add_candidate(SourcePost(platform='web',source_id='fixture',body_text='Redis RDB是什么？',
        fetched_at=datetime.now(timezone.utc)),'Redis RDB是什么？',source_answer='Redis RDB通过快照持久化。')
    qid=repo.approve(cid,'Redis',['RDB'])
    class ChangedModel(Model):
        async def answer_messages_stream(self,messages,*,max_output_tokens):
            self.calls.append(messages)
            repo.delete_question(qid)  # Simulate a concurrent user edit, not a B tool.
            yield 'Redis RDB通过快照持久化。[1]'
    model=ChangedModel()
    with pytest.raises(ValueError,match='证据.*变化'):
        asyncio.run(QAGroupChat(SearchService(repo,model,embedder=False),model,'Redis RDB是什么？',root_path=tmp_path).run())
