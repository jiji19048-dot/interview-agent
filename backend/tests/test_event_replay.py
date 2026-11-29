import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from app.main import create_app
from app.agent.repository import AgentRepository


def test_event_store_reopens_and_deduplicates_by_event_key(tmp_path):
    from app.agent.event_store import AgentEventStore
    tasks=AgentRepository(tmp_path/'questions.db'); cid=tasks.create_conversation()['id']
    store=AgentEventStore(tasks)
    operation,created=store.begin(cid,'test-request',{'mode':'auto'})
    assert created
    first=store.append(operation['id'],'tool_started',{'tool':'search','tool_call_id':'call-1'},event_key='once')
    assert store.append(operation['id'],'tool_started',{'tool':'search','tool_call_id':'call-1'},event_key='once')==first
    second=store.append(operation['id'],'tool_completed',{'tool':'search','tool_call_id':'call-1'})
    assert second['seq']>first['seq'] and second['tool_call_id']==first['tool_call_id']
    assert AgentEventStore(tasks).events(cid,after=first['seq'])==[second]
    with pytest.raises(ValueError):
        store.begin(cid,'test-request',{'mode':'different'})


def test_stream_retry_and_history_cursor_do_not_execute_again(tmp_path,monkeypatch):
    app=create_app(tmp_path)
    repository=app.state.agent_service.repository
    cid=repository.create_conversation()['id']; calls=[]
    async def fake_send(conversation_id,mode,content,task_id,event_sink):
        calls.append(content)
        message=repository.add_message(cid,'assistant','chat','你好')
        await event_sink('answer_delta',{'text':'你好'})
        return {'conversation_id':cid,'mode':'chat','answer':{'answer':'你好'},'message_id':message['id']}
    monkeypatch.setattr(app.state.agent_service,'send',fake_send)
    with TestClient(app) as client:
        first=client.post(f'/api/agent/conversations/{cid}/messages/stream',json={'mode':'auto','content':'你好','request_id':'same-message'})
        assert first.status_code==200
        replay=client.post(f'/api/agent/conversations/{cid}/messages/stream',json={'mode':'auto','content':'你好','request_id':'same-message'})
        assert replay.status_code==200 and calls==['你好']
        history=client.get(f'/api/agent/conversations/{cid}/events').json()['events']
        assert len(history)>1 and all(e['event_id'] and e['conversation_id']==cid for e in history)
        subset=client.get(f"/api/agent/conversations/{cid}/events?after={history[-2]['seq']}").json()['events']
        assert subset==[history[-1]]
        assert calls==['你好']


def test_unsubscribing_does_not_cancel_approved_work(tmp_path):
    from app.agent.event_store import AgentEventStore, AgentEventBroker
    async def run():
        repo=AgentRepository(tmp_path/'questions.db');cid=repo.create_conversation()['id']
        broker=AgentEventBroker(AgentEventStore(repo)); finished=asyncio.Event();release=asyncio.Event()
        async def action(sink):
            await release.wait();finished.set();return {'status':'completed'}
        operation=broker.start(cid,'one',{},action)
        subscription=broker.subscribe(cid,operation['id'])
        await anext(subscription)
        await subscription.aclose()
        release.set()
        await asyncio.wait_for(finished.wait(),3)
        await asyncio.gather(*broker.jobs)
        assert broker.store.operation(operation['id'])['status']=='completed'
    asyncio.run(run())


def test_dead_process_operations_are_marked_interrupted_without_reexecuting(tmp_path):
    from app.agent.event_store import AgentEventStore
    repo=AgentRepository(tmp_path/'questions.db');cid=repo.create_conversation()['id']
    store=AgentEventStore(repo);operation,_=store.begin(cid,'abandoned',{'mode':'auto'})
    turn=repo.start_workflow(cid)
    store.append(operation['id'],'node_started',{'node':'chat','turn_id':turn['id']})
    assert store.recover_interrupted(process_alive=lambda pid:False)==1
    assert store.operation(operation['id'])['status']=='interrupted'
    assert store.events(cid)[-1]['type']=='message.failed'
    assert repo.list_workflows(cid)[0]['status']=='failed'
    assert store.recover_interrupted(process_alive=lambda pid:False)==0
