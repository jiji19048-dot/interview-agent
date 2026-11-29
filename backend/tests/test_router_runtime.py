import asyncio
import json

import pytest

from app.agent.runtime.router import RouterController,RouterDispatch
from app.agent.runtime.contracts import RunRequest


class Model:
    def __init__(self,result=None):self.calls=[];self.result=result or {'intent':'chat','reason':'普通聊天'}
    async def answer_messages_stream(self,messages,*,max_output_tokens):
        self.calls.append(messages);yield json.dumps(self.result,ensure_ascii=False)


def test_ambiguous_message_uses_actual_autogen_router_and_maps_to_group(tmp_path,monkeypatch):
    from autogen_agentchat.agents import AssistantAgent
    calls=[];original=AssistantAgent.run_stream
    async def observed(self,*args,**kwargs):
        calls.append(self.name)
        async for event in original(self,*args,**kwargs):yield event
    monkeypatch.setattr(AssistantAgent,'run_stream',observed)
    model=Model();router=RouterController(tmp_path/'runtime.sqlite')
    dispatch=asyncio.run(router.route('event-1',1,'今天想聊聊',model=model))
    assert calls==['Router'] and len(model.calls)==1
    assert dispatch.target_group=='A' and dispatch.handler=='chat'
    assert '意图分类' in model.calls[0][0]['content']
    assert router.inspect('event-1')['provenance']=='autogen'


def test_explicit_rule_collection_does_not_call_model_or_grant_approval(tmp_path):
    model=Model();router=RouterController(tmp_path/'runtime.sqlite')
    dispatch=asyncio.run(router.route('event-1',1,'帮我采集10道Redis面试题',model=model))
    assert model.calls==[] and dispatch.target_group=='C'
    assert dispatch.handler=='plan' and dispatch.requires_confirmation
    assert 'approved' not in dispatch.model_dump()


def test_invalid_model_write_or_extra_schema_does_not_create_execution(tmp_path):
    model=Model({'intent':'task_create','approved':True,'tools':['delete_all']})
    router=RouterController(tmp_path/'runtime.sqlite')
    dispatch=asyncio.run(router.route('event-1',1,'今天想聊聊',model=model))
    assert dispatch.target_group=='A' and dispatch.handler=='chat'
    assert router.inspect('event-1')['provenance']=='fallback'


def test_router_replay_and_input_conflict_never_spend_twice(tmp_path):
    model=Model();router=RouterController(tmp_path/'runtime.sqlite')
    first=asyncio.run(router.route('event-1',1,'今天想聊聊',model=model))
    second=asyncio.run(router.route('event-1',1,'今天想聊聊',model=model))
    assert first==second and len(model.calls)==1
    with pytest.raises(RuntimeError,match='冲突'):
        asyncio.run(router.route('event-1',2,'今天想聊聊',model=model))


def test_dispatch_schema_cannot_select_unregistered_handler(tmp_path):
    router=RouterController(tmp_path/'runtime.sqlite')
    with pytest.raises(ValueError):
        router.validate_dispatch({'event_id':'x','conversation_id':1,'intent':'chat',
            'target_group':'E','capability':'delete.all','handler':'delete_all','requires_confirmation':False})


def test_router_aggregation_preserves_group_result_and_checks_conversation(tmp_path):
    router=RouterController(tmp_path/'runtime.sqlite')
    dispatch=asyncio.run(router.route('event-1',1,'Redis的持久化是什么？',model=None))
    result={'conversation_id':1,'mode':'qa','answer':{'answer':'依据不足','citations':[]}}
    combined=router.aggregate(dispatch,result)
    assert combined['answer']==result['answer'] and combined['routing']['target_group']=='B'
    with pytest.raises(ValueError):router.aggregate(dispatch,{**result,'conversation_id':2})


def test_typed_governance_handoff_uses_router_without_model_or_repeat_write(tmp_path):
    from test_collection_handoff import setup,candidate
    repo,_,control,session,relay,_=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    assert relay.publish([cid],'Redis')['published']==1
    assert relay.publish([cid],'Redis')['published']==1
    assert repo.count_questions()==1
    with control.guards._transaction() as db:
        rows=db.execute('SELECT target_group,status,trace_id FROM runtime_router_relays').fetchall()
        assert len(rows)==1 and rows[0]['target_group']=='E' and rows[0]['status']=='completed'
        assert rows[0]['trace_id']==session.root['trace_id']


def test_router_cancel_during_semantic_call_closes_stream(tmp_path):
    async def run():
        started=asyncio.Event();closed=[]
        class Waiting(Model):
            async def answer_messages_stream(self,messages,*,max_output_tokens):
                self.calls.append(messages)
                try:
                    yield '{';started.set();await asyncio.Event().wait()
                finally:closed.append(True)
        model=Waiting();router=RouterController(tmp_path/'runtime.sqlite')
        worker=asyncio.create_task(router.route('event-1',1,'今天想聊聊',model=model))
        await asyncio.wait_for(started.wait(),5);worker.cancel()
        with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(worker,5)
        assert closed==[True] and len(model.calls)==1
        assert router.inspect('event-1')['status']=='interrupted'
    asyncio.run(run())


def test_zero_router_budget_uses_rules_and_never_calls_model(tmp_path):
    model=Model();router=RouterController(tmp_path/'runtime.sqlite')
    dispatch=asyncio.run(router.route('event-1',1,'今天想聊聊',model=model,model_call_limit=0))
    assert model.calls==[] and dispatch.target_group=='A'
    assert router.inspect('event-1')['provenance']=='fallback'


def test_recovered_handoff_receipt_updates_router_audit_without_republishing(tmp_path,monkeypatch):
    from test_collection_handoff import setup,candidate
    repo,_,control,_,relay,_=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    original=relay.store.complete
    def crash(*args,**kwargs):raise RuntimeError('receipt persistence interruption')
    monkeypatch.setattr(relay.store,'complete',crash)
    with pytest.raises(RuntimeError):relay.publish([cid],'Redis')
    assert repo.count_questions()==1
    monkeypatch.setattr(relay.store,'complete',original)
    assert relay.publish([cid],'Redis')['published']==1
    with control.guards._transaction() as db:
        assert db.execute('SELECT status FROM runtime_router_relays').fetchone()[0]=='completed'
    assert repo.count_questions()==1


def test_public_router_projection_is_read_only_and_conversation_scoped(tmp_path):
    path=tmp_path/'runtime.sqlite'
    assert RouterController.public_routes(path,1)==[] and not path.exists()
    router=RouterController(path)
    asyncio.run(router.route('one',1,'Redis的原理是什么？'))
    asyncio.run(router.route('two',2,'帮我采集Redis面试题'))
    visible=RouterController.public_routes(path,1)
    assert len(visible)==1 and visible[0]['event_id']=='one'
    assert visible[0]['target_group']=='B' and 'dispatch_json' not in visible[0] and 'input_hash' not in visible[0]
