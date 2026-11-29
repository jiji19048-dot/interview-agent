import asyncio
import json

import httpx
import pytest
from autogen_core.models import UserMessage

from app.agent.runtime.resource_ledger import ResourceLedger
from app.agent.runtime.model_client import TextModelBridge
from app.llm.client import OpenAICompatibleClient,capture_model_usage,capture_model_gate
from app.llm.metering import resource_scope, meter_external_call
from app.agent.runtime.guards import BudgetExhausted


def provider(transport):
    return OpenAICompatibleClient('https://mock.invalid','private-key','mock-model',transport=transport)


def test_real_sync_client_reports_usage_and_preserves_existing_sink(tmp_path):
    path=tmp_path/'runtime.sqlite';l=ResourceLedger(path);l.ensure('root','trace')
    observed=[];calls=[]
    def respond(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'好'}}],
                                      'usage':{'prompt_tokens':12,'completion_tokens':3}})
    with resource_scope(path,'root','trace','E'),capture_model_usage(observed.append):
        assert provider(httpx.MockTransport(respond)).answer('private prompt')=='好'
    info=l.snapshot('root')
    assert info['requests']==1 and info['input_tokens']['used']==12
    assert info['usage_sources']=={'provider_reported':1}
    assert observed==[{'prompt_tokens':12,'completion_tokens':3}]
    assert calls[0]['max_tokens']==1024


def test_autogen_bridge_and_provider_are_not_double_metered(tmp_path):
    path=tmp_path/'runtime.sqlite'
    def respond(req):
        return httpx.Response(200,text='data: '+json.dumps({'choices':[{'delta':{'content':'简洁回答'}}]})+'\n\ndata: [DONE]\n\n')
    async def run():
        with resource_scope(path,'root','trace','B'):
            bridge=TextModelBridge(provider(httpx.MockTransport(respond)),max_output_tokens=32)
            await bridge.create([UserMessage(content='你好',source='user')])
    asyncio.run(run())
    info=ResourceLedger(path).snapshot('root')
    assert info['requests']==1 and info['usage_sources']=={'estimated':1}
    assert info['output_tokens']['used']==len('简洁回答'.encode())


def test_budget_blocks_provider_and_failure_keeps_unknown_hold(tmp_path):
    path=tmp_path/'runtime.sqlite';l=ResourceLedger(path);l.ensure('root','trace')
    l.configure('root',output_limit=0,request_id='zero')
    calls=[]
    model=provider(httpx.MockTransport(lambda req:calls.append(1)))
    with resource_scope(path,'root','trace','D'),pytest.raises(BudgetExhausted):model.answer('hi')
    assert calls==[] and l.snapshot('root')['requests']==0
    l.configure('root',output_limit=1024,request_id='extend')
    def fail(req):raise httpx.ConnectError('private',request=req)
    with resource_scope(path,'root','trace','D'),pytest.raises(RuntimeError):
        provider(httpx.MockTransport(fail)).answer('hi')
    info=l.snapshot('root')
    assert info['output_tokens']['held']==1024 and info['usage_sources']=={'unknown':1}


def test_fake_provider_still_metered_without_inventing_reported_usage(tmp_path):
    path=tmp_path/'runtime.sqlite'
    class Model:
        def answer(self,prompt):return '答案'
    async def run():
        with resource_scope(path,'root','trace','F'):
            await TextModelBridge(Model(),max_output_tokens=32).create([UserMessage(content='问题',source='user')])
    asyncio.run(run())
    assert ResourceLedger(path).snapshot('root')['usage_sources']=={'estimated':1}


def test_child_adapter_uses_parent_root_and_replay_is_free(tmp_path):
    from app.agent.runtime.autogen_adapter import AutoGenAdapter
    from app.agent.runtime.contracts import RunRequest
    path=tmp_path/'runtime.sqlite'
    class Model:
        def answer(self,prompt):return '好'
    async def run():
        adapter=AutoGenAdapter(path)
        request=RunRequest(conversation_id='test',group='F')
        with resource_scope(path,'parent-root','parent-trace','C'):
            first=[e async for e in adapter.stream(request,Model(),[{'role':'user','content':'问题'}])]
            second=[e async for e in adapter.stream(request,Model(),[{'role':'user','content':'问题'}])]
        assert first==second
        assert ResourceLedger.read_snapshot(path,request.root_task_id) is None
    asyncio.run(run())
    assert ResourceLedger(path).snapshot('parent-root')['requests']==1


def test_network_request_does_not_hold_sqlite_write_lock(tmp_path):
    path=tmp_path/'runtime.sqlite'
    def respond(req):
        ResourceLedger(path).ensure('other','other-trace')
        return httpx.Response(200,json={'choices':[{'message':{'content':'好'}}]})
    with resource_scope(path,'root','trace','C'):
        assert provider(httpx.MockTransport(respond)).answer('hi')=='好'


def test_cancelled_adapter_has_unknown_resource_hold(tmp_path):
    from app.agent.runtime.autogen_adapter import AutoGenAdapter
    from app.agent.runtime.contracts import RunRequest
    path=tmp_path/'runtime.sqlite';req=RunRequest(conversation_id='test',group='A')
    class Slow:
        async def answer_messages_stream(self,messages,**kwargs):
            yield '部分'
            await asyncio.Event().wait()
    async def run():
        stream=AutoGenAdapter(path).stream(req,Slow(),[{'role':'user','content':'问题'}])
        await anext(stream)
        await anext(stream)
        await stream.aclose()
    asyncio.run(run())
    info=ResourceLedger(path).snapshot(req.root_task_id)
    assert info['usage_sources']=={'unknown':1} and info['output_tokens']['held']==1024


def test_resource_rejection_precedes_call_count_gate(tmp_path):
    from contextlib import contextmanager
    path=tmp_path/'runtime.sqlite';l=ResourceLedger(path);l.ensure('root','trace')
    l.configure('root',output_limit=0,request_id='zero')
    counts=[]
    @contextmanager
    def count():
        counts.append(1)
        yield
    with resource_scope(path,'root','trace','C'),capture_model_gate(count),pytest.raises(BudgetExhausted):
        provider(httpx.MockTransport(lambda req:None)).answer('问题')
    assert not counts


def test_blocked_role_can_resume_same_step_after_resource_extension(tmp_path):
    from test_group_role_runner import setup as role_setup,Decision
    runner,control,session,model,task=role_setup(tmp_path)
    ledger=ResourceLedger(control.path)
    ledger.ensure(session.root['root_task_id'],session.root['trace_id'])
    ledger.configure(session.root['root_task_id'],output_limit=0,request_id='zero')
    with pytest.raises(BudgetExhausted):
        asyncio.run(runner.run('c.find_sources.v1',{'topic':'Redis'},Decision,key='same'))
    assert not model.calls
    assert control.inspect(1)['budget']['model_calls']['used']==0
    ledger.configure(session.root['root_task_id'],output_limit=2048,request_id='extend')
    result=asyncio.run(runner.run('c.find_sources.v1',{'topic':'Redis'},Decision,key='same'))
    assert result.query and len(model.calls)==1
    assert control.inspect(1)['budget']['model_calls']['used']==1


def test_count_budget_failure_releases_unissued_resource_reservation(tmp_path):
    from test_group_role_runner import setup as role_setup,Decision
    runner,control,session,model,task=role_setup(tmp_path,model_limit=0)
    with pytest.raises(BudgetExhausted):
        asyncio.run(runner.run('c.find_sources.v1',{},Decision,key='zero'))
    info=ResourceLedger(control.path).snapshot(session.root['root_task_id'])
    assert not model.calls and info['requests']==0
    assert info['input_tokens']['held']==0 and info['output_tokens']['held']==0


def test_embedding_or_ocr_external_work_uses_same_root_budget(tmp_path):
    path=tmp_path/'runtime.sqlite'; ledger=ResourceLedger(path); ledger.ensure('root','trace')
    with resource_scope(path,'root','trace','C'):
        assert meter_external_call(12, lambda value: value.upper(), 'ocr text', model='ocr') == 'OCR TEXT'
    info=ledger.snapshot('root')
    assert info['requests']==1 and info['input_tokens']['used']==12
    assert info['usage_sources']=={'estimated':1}


def test_external_work_without_root_scope_is_not_falsely_metered(tmp_path):
    assert meter_external_call(3, lambda: 'local', model='embedding') == 'local'
    assert not (tmp_path/'runtime.sqlite').exists()


def test_unknown_resource_requires_host_resolver_before_settlement(tmp_path):
    path=tmp_path/'runtime.sqlite'; ledger=ResourceLedger(path); ledger.ensure('root','trace')
    key=ledger.reserve('root',input_estimate=10,output_limit=20,group='A',model='mock')
    ledger.dispatch(key); ledger.unknown(key)
    assert ledger.reconcile(key, None, resolver=lambda row: {'complete':False})['status']=='unknown'
    result=ledger.reconcile(key, None, resolver=lambda row: {'complete':True,'input_tokens':8,'output_tokens':4})
    assert result['status']=='settled' and ledger.snapshot('root')['usage_sources']=={'provider_reported':1}
