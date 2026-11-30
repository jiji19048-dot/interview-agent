import asyncio
import json
import sqlite3

import pytest

from app.agent.executor import TaskExecutor
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.questions.repository import QuestionRepository
from app.agent.runtime.collection_groupchat import CollectionGroupChatWorkflow, select_speaker


def scenario(tmp_path,limit=2):
    tasks=AgentRepository(tmp_path/'questions.db')
    questions=QuestionRepository(tmp_path/'questions.db')
    conversation=tasks.create_conversation()
    task=tasks.create_task(conversation['id'],'采集Redis题',TaskPlan(
        topic='Redis',query='Redis 面试题',sources=['web'],limit=limit))
    tasks.approve_task(task['id'],1)
    executor=TaskExecutor(tasks,questions,None,search=lambda q:[])
    return tasks,questions,task,executor


def test_selector_only_allows_legal_role_for_phase():
    assert select_speaker('prepare_source')=='C_Planner'
    assert select_speaker('search')=='C_SourceFinder'
    assert select_speaker('collect_web')=='C_Collector'
    assert select_speaker('verify')=='C_Verifier'
    with pytest.raises(ValueError):select_speaker('e_review')


def test_new_executor_runs_actual_groupchat_not_langgraph(tmp_path,monkeypatch):
    from autogen_agentchat.teams import SelectorGroupChat
    calls=[]
    original=SelectorGroupChat.run_stream
    async def observed(self,*args,**kwargs):
        calls.append(type(self).__name__)
        async for event in original(self,*args,**kwargs):yield event
    monkeypatch.setattr(SelectorGroupChat,'run_stream',observed)
    tasks,_,task,executor=scenario(tmp_path)
    result=asyncio.run(executor.run_next())
    assert result['status']=='completed',result
    assert calls==['SelectorGroupChat']
    events=[e for e in tasks.list_events(task['id']) if e['kind']=='group_role']
    assert {'C_Planner','C_SourceFinder','C_Verifier'} <= {e['result']['speaker'] for e in events}
    assert result['summary']['collection_engine']=='autogen_groupchat'
    assert result['summary']['outcome']=='no_results'
    assert not (tmp_path/'agent-checkpoints.sqlite').exists()
    assert executor.execution_control.inspect(task['id'])['root']['runtime_kind']=='autogen_groupchat'


def test_groupchat_pause_resume_does_not_repeat_completed_search(tmp_path):
    tasks,questions,task,executor=scenario(tmp_path)
    queries=[]
    def search(query):
        queries.append(query)
        tasks.set_task_status(task['id'],'paused')
        return []
    executor.search=search
    assert asyncio.run(executor.run_next())['status']=='paused'
    tasks.set_task_status(task['id'],'queued')
    next_executor=TaskExecutor(tasks,questions,None,search=lambda q:queries.append(q) or [])
    result=asyncio.run(next_executor.run_next())
    assert result['status']=='completed',result
    assert queries==['Redis 面试题','Redis 高频面试题']
    assert result['summary']['tool_calls']==2


def test_groupchat_cancel_stops_before_collector(tmp_path):
    tasks,_,task,executor=scenario(tmp_path)
    def search(query):
        tasks.set_task_status(task['id'],'cancelled')
        return []
    executor.search=search
    assert asyncio.run(executor.run_next())['status']=='cancelled'
    assert not [e for e in tasks.list_events(task['id']) if e['tool_name']=='collect_web_pages']


def test_groupchat_tool_limit_is_cumulative_across_resume(tmp_path):
    tasks,questions,task,executor=scenario(tmp_path)
    executor.max_calls=1
    assert asyncio.run(executor.run_next())['status']=='needs_attention'
    from app.agent.task_actions import ActionBlocked
    runs=tasks.list_runs(task['id'])
    with pytest.raises(ActionBlocked):tasks.set_task_status(task['id'],'queued')
    assert tasks.list_runs(task['id'])==runs
    executor.execution_control.extend(task['id'],revision=1,tool_calls=1,model_calls=0,request_id='explicit-tool-extension')
    tasks.set_task_status(task['id'],'queued')
    result=asyncio.run(TaskExecutor(tasks,questions,None,search=lambda q:[],max_calls=1).run_next())
    assert result['status']=='completed'
    assert result['summary']['tool_calls']==2


def populated(tmp_path):
    from datetime import datetime,timezone
    from app.sources.contracts import SourcePost
    from app.agent.scout import SearchHit
    from app.jobs.service import SourceService
    from app.processing.documents import DocumentProcessor
    from app.processing.storage import MediaStore
    tasks,questions,task,_=scenario(tmp_path)
    calls=[]
    async def collect(config):
        calls.append(config['platform'])
        return [SourcePost(platform='web',source_id='redis-post',body_text='什么是 Redis RDB？\n答案：通过快照持久化数据。',
            fetched_at=datetime.now(timezone.utc))]
    service=SourceService(questions,DocumentProcessor(questions,MediaStore(tmp_path/'media')),collect)
    executor=TaskExecutor(tasks,questions,service,search=lambda q:[SearchHit('https://example.com/interview','Redis 面试题')])
    return tasks,questions,task,executor,calls


def test_real_collector_routes_to_e_and_verifies_accepted_receipt(tmp_path):
    from app.agent.runtime.handoffs import HandoffStore
    tasks,questions,task,executor,calls=populated(tmp_path)
    result=asyncio.run(executor.run_next())
    assert result['status']=='completed' and result['summary']['new_questions']==1,result
    assert result['summary']['outcome']=='partial'
    assert calls==['web'] and questions.count_questions()==1
    assert HandoffStore(tmp_path/'agent-runtime.sqlite').states(f"legacy-task:{task['id']}")[0].status=='completed'
    assert {e['result']['speaker'] for e in tasks.list_events(task['id']) if e['kind']=='group_role'}=={
        'C_Planner','C_SourceFinder','C_Collector','C_Verifier'}
    trace=tasks.export_trace(task['id'])
    assert 'example.com' not in str(trace)
    assert any(e['result_summary'].get('engine')=='autogen_groupchat' for e in trace['events'])


def test_committed_write_before_group_checkpoint_is_reconciled_not_repeated(tmp_path,monkeypatch):
    class Crash(BaseException):pass
    tasks,questions,task,executor,calls=populated(tmp_path)
    original=CollectionGroupChatWorkflow.save
    def crash(self):
        if self.state['last_node']=='collect_web':raise Crash()
        original(self)
    monkeypatch.setattr(CollectionGroupChatWorkflow,'save',crash)
    with pytest.raises(Crash):asyncio.run(executor.run_next())
    assert questions.count_questions()==1
    with tasks._connect() as db:
        db.execute("UPDATE agent_tasks SET updated_at='2020-01-01' WHERE id=?",(task['id'],))
    assert tasks.recover_interrupted()==1
    monkeypatch.setattr(CollectionGroupChatWorkflow,'save',original)
    resumed=TaskExecutor(tasks,questions,executor.source_service,search=executor.search)
    result=asyncio.run(resumed.run_next())
    assert result['status']=='completed' and result['summary']['new_questions']==1,result
    assert calls==['web'] and result['summary']['tool_calls']==2




def test_hard_turn_limit_pauses_instead_of_claiming_success(tmp_path):
    tasks,questions,task,executor=scenario(tmp_path)
    executor.max_calls=1
    asyncio.run(executor.run_next())
    with sqlite3.connect(tmp_path/'agent-runtime.sqlite') as db:
        row=db.execute('SELECT state_json FROM collection_group_checkpoints').fetchone()
        state=json.loads(row[0]);state['turns']=64
        db.execute('UPDATE collection_group_checkpoints SET state_json=?',(json.dumps(state),))
    from app.agent.task_actions import ActionBlocked,TaskActionService
    runs=tasks.list_runs(task['id'])
    with pytest.raises(ActionBlocked):tasks.set_task_status(task['id'],'queued')
    state=TaskActionService(tasks).read_action_state(task['id'])
    assert state['reason_code']=='TURN_LIMIT_REACHED' and '轮次' in state['message']
    assert tasks.list_runs(task['id'])==runs
    assert tasks.get_task(task['id'])['status']=='needs_attention'


def test_outer_cancellation_does_not_drain_team_into_next_write(tmp_path):
    tasks,_,_,executor=scenario(tmp_path)
    writes=[]
    async def run():
        started=asyncio.Event();release=asyncio.Event()
        async def search(args):
            started.set()
            await release.wait()
            return {'hits':[{'url':'https://example.com/interview','title':'Redis 面试题'}]}
        async def collect(args):
            writes.append('unexpected write after cancel')
            return {'new_questions':0}
        for name,handler in [('search_public_sources',search),('collect_web_pages',collect)]:
            spec=executor.tools.spec(name)
            executor.tools._tools[name]=type(spec)(name,spec.access,handler,spec.input_model)
        worker=asyncio.create_task(executor.run_next())
        await asyncio.wait_for(started.wait(),5)
        worker.cancel()
        await asyncio.sleep(0.02)
        release.set()
        with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(worker,5)
        assert writes==[]
    asyncio.run(run())
