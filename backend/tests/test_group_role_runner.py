import asyncio
import json

import pytest
from pydantic import BaseModel,ConfigDict

from app.agent.runtime.execution_control import ExecutionControl
from app.agent.runtime.group_roles import GroupRoleRunner, RoleOutputError


class Decision(BaseModel):
    model_config=ConfigDict(extra='forbid')
    query:str
    reason:str


class Model:
    def __init__(self): self.calls=[]
    async def answer_messages_stream(self,messages,*,max_output_tokens):
        self.calls.append(messages)
        yield json.dumps({'query':'Redis 持久化面试题','reason':'细化同一主题'},ensure_ascii=False)


def setup(tmp_path,model_limit=4):
    control=ExecutionControl(tmp_path/'runtime.sqlite')
    task={'id':1,'conversation_id':1,'version':1,'approved_version':1,'status':'running'}
    session=control.begin(task,'run',tool_limit=5,model_limit=model_limit)
    model=Model()
    return GroupRoleRunner(control,session,lambda:model,lambda:task),control,session,model,task


def test_actual_autogen_role_has_bound_schema_and_one_budget_charge(tmp_path):
    runner,control,session,model,_=setup(tmp_path)
    result=asyncio.run(runner.run('c.find_sources.v1',{'topic':'Redis'},Decision,key='search1'))
    assert result.query=='Redis 持久化面试题'
    assert len(model.calls)==1
    assert model.calls[0][0]['role']=='system'
    assert 'Decision' in model.calls[0][0]['content']
    assert control.inspect(1)['budget']['model_calls']['used']==1


def test_role_reads_and_writes_only_its_private_memory(tmp_path):
    from app.agent.runtime.memory import MemoryService
    memory=MemoryService(tmp_path/'memory.sqlite')
    runner,control,session,model,task=setup(tmp_path)
    runner.memory=memory
    memory.append_context('local_user','1',session.root['root_task_id'],'C','prior','C','previous result')
    result=asyncio.run(runner.run('c.find_sources.v1',{'topic':'Redis'},Decision,key='memory'))
    assert result.query
    assert 'previous result' in model.calls[0][1]['content']
    assert len(memory.group_context('local_user',session.root['root_task_id'],'C')) == 2
    assert memory.group_context('local_user',session.root['root_task_id'],'D') == []


def test_replay_does_not_invoke_model_again_after_reopen(tmp_path):
    runner,control,session,model,_=setup(tmp_path)
    first=asyncio.run(runner.run('c.find_sources.v1',{'topic':'Redis'},Decision,key='same'))
    second=asyncio.run(GroupRoleRunner(control,session,lambda:model,runner.task_getter).run(
        'c.find_sources.v1',{'topic':'Redis'},Decision,key='same'))
    assert first==second and len(model.calls)==1
    with pytest.raises(RuntimeError):
        asyncio.run(runner.run('c.find_sources.v1',{'topic':'FastAPI'},Decision,key='same'))


def test_completed_role_replays_its_frozen_context_despite_new_private_messages(tmp_path):
    from app.agent.runtime.memory import MemoryService
    runner,control,session,model,_=setup(tmp_path)
    runner.memory=MemoryService(tmp_path/'memory.sqlite')
    first=asyncio.run(runner.run('c.find_sources.v1',{'topic':'Redis'},Decision,key='frozen'))
    runner.memory.append_context('local_user','1',session.root['root_task_id'],'C','later','C','后来写入的其他步骤，不应改写旧输入')
    second=asyncio.run(runner.run('c.find_sources.v1',{'topic':'Redis'},Decision,key='frozen'))
    assert second==first and len(model.calls)==1


def test_invalid_output_never_becomes_valid_decision_or_retries(tmp_path):
    runner,control,session,model,_=setup(tmp_path)
    async def bad(messages,*,max_output_tokens):
        model.calls.append(messages)
        yield '{"approved":true,"query":"bad"}'
    model.answer_messages_stream=bad
    with pytest.raises(RoleOutputError):
        asyncio.run(runner.run('c.find_sources.v1',{},Decision,key='bad'))
    with pytest.raises(RuntimeError):
        asyncio.run(runner.run('c.find_sources.v1',{},Decision,key='bad'))
    assert len(model.calls)==1


def test_cancelled_or_unregistered_role_cannot_call_model(tmp_path):
    runner,_,_,model,task=setup(tmp_path)
    with pytest.raises(ValueError):
        asyncio.run(runner.run('a.respond.v1',{},Decision,key='wrong'))
    task['status']='cancelled'
    with pytest.raises(RuntimeError):
        asyncio.run(runner.run('c.find_sources.v1',{},Decision,key='stopped'))
    assert not model.calls


def test_zero_budget_prevents_fake_provider_dispatch(tmp_path):
    runner,_,_,model,_=setup(tmp_path,model_limit=0)
    with pytest.raises(RuntimeError):
        asyncio.run(runner.run('c.find_sources.v1',{},Decision,key='zero'))
    assert not model.calls


def test_cancel_during_role_rejects_result_and_closes_owned_stream(tmp_path):
    runner,control,session,model,task=setup(tmp_path)
    closed=[]
    async def cancelled(messages,*,max_output_tokens):
        try:
            task['status']='cancelled'
            yield json.dumps({'query':'Redis 面试题','reason':'旧授权'})
        finally:
            closed.append(True)
    model.answer_messages_stream=cancelled
    with pytest.raises(RoleOutputError):
        asyncio.run(runner.run('c.find_sources.v1',{},Decision,key='cancel-in-flight'))
    assert closed==[True]
    assert ExecutionControl.read_snapshot(control.path,1)['roles'][0]['status']=='failed'


def test_budget_denial_can_resume_after_explicit_extension_without_repeating_spend(tmp_path):
    runner,control,session,model,task=setup(tmp_path,model_limit=0)
    with pytest.raises(RuntimeError):
        asyncio.run(runner.run('c.find_sources.v1',{},Decision,key='paused'))
    control.finish(session,'needs_attention',{})
    control.extend(1,revision=1,tool_calls=0,model_calls=1,request_id='user-approved')
    resumed=control.begin(task,'new-run',model_limit=0)
    result=asyncio.run(GroupRoleRunner(control,resumed,lambda:model,lambda:task).run(
        'c.find_sources.v1',{},Decision,key='paused'))
    assert result.query and len(model.calls)==1
