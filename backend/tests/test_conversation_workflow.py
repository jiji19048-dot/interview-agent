"""Application conversation coordinator/receipts with fake models, sites and isolated DBs."""

import asyncio
import json
import re

import pytest
from fastapi.testclient import TestClient
import sqlite3

from app.main import create_app
from app.agent.schemas import TaskPlan


class Model:
    def answer(self, prompt):
        if '意图分类' in prompt:
            return json.dumps({'intent':'chat'})
        if '采集要求转换' in prompt:
            return json.dumps({'topic':'Redis', 'query':'Redis 面试题', 'sources':['github'], 'limit':3})
        return '可以先休息一会儿。'


class StreamingModel(Model):
    async def answer_stream(self, prompt):
        yield '可以先'
        yield '休息一会儿。'


def setup(tmp_path):
    calls = []
    async def collect(config):
        calls.append(config['platform'])
        return []
    app = create_app(tmp_path, model=Model(), source_collector=collect, source_search=lambda _: [])
    client = TestClient(app)
    cid = client.post('/api/agent/conversations').json()['id']
    return client, cid, calls


def send(client, cid, text, **kwargs):
    response = client.post(f'/api/agent/conversations/{cid}/messages', json={'content':text,'mode':'auto', **kwargs})
    assert response.status_code == 200, response.text
    return response.json()


def workflows(client, cid):
    return client.get(f'/api/agent/conversations/{cid}').json()['workflows']


async def saved(tmp_path, turn):
    with sqlite3.connect(tmp_path/'questions.db') as db:
        row=db.execute('SELECT state_json,phase FROM agent_coordinator_checkpoints WHERE turn_id=?',(turn['id'],)).fetchone()
    return {'state':json.loads(row[0]),'phase':row[1]}


@pytest.mark.parametrize('text,kwargs,node,mode', [
    ('你能做什么', {}, 'help', 'qa'),
    ('今天有点累，聊聊天', {}, 'chat', 'chat'),
    ('什么是 Redis？', {'mode':'qa'}, 'rag', 'qa'),
    ('弄一下刚才那个', {}, 'clarify', 'clarify'),
])
def test_message_runs_real_branch_nodes(tmp_path, text, kwargs, node, mode):
    client, cid, calls = setup(tmp_path)
    assert send(client,cid,text,**kwargs)['mode'] == mode
    turn = workflows(client,cid)[0]
    assert turn['status'] == 'completed'
    assert turn['nodes'] == ['context','route',node,'respond']
    state = asyncio.run(saved(tmp_path,turn))['state']
    assert state['response']['mode'] == mode
    assert calls == []
    assert turn['assistant_message_id'] is not None
    assert 'content' not in turn and 'response' not in turn


def test_stream_endpoint_emits_answer_deltas_and_final_response(tmp_path):
    app = create_app(tmp_path, model=StreamingModel(), source_collector=lambda _: [], source_search=lambda _: [])
    with TestClient(app) as client:
        cid = client.post('/api/agent/conversations').json()['id']
        response = client.post(f'/api/agent/conversations/{cid}/messages/stream', json={
            'content': '今天有点累，聊聊天', 'mode': 'auto',
        })

    assert response.status_code == 200, response.text
    assert 'event: answer_delta' in response.text
    assert '可以先' in response.text and '休息一会儿。' in response.text
    assert 'event: turn_completed' in response.text
    assert re.search(r'id: [0-9a-f]+:1\nevent: turn_started', response.text)
    ids = re.findall(r'^id: ([^\n]+)$', response.text, re.MULTILINE)
    assert ids and len(ids) == len(set(ids))
    assert [int(item.rsplit(':', 1)[1]) for item in ids] == list(range(1, len(ids) + 1))


def test_stream_endpoint_emits_inline_plan_event_before_task_completion(tmp_path):
    client, cid, calls = setup(tmp_path)
    response = client.post(f'/api/agent/conversations/{cid}/messages/stream', json={
        'content': '收集 3 道 Redis 面试题，只看 GitHub', 'mode': 'auto',
    })

    assert response.status_code == 200, response.text
    assert 'event: plan_ready' in response.text
    assert 'event: turn_completed' in response.text
    assert calls == []


def test_approval_stream_emits_collection_progress(tmp_path):
    client, cid, calls = setup(tmp_path)
    plan = send(client, cid, '收集 3 道 Redis 面试题，只看 GitHub')['task']

    response = client.post(f'/api/agent/tasks/{plan["id"]}/approve/stream', json={'version': plan['version']})

    assert response.status_code == 200, response.text
    assert 'event: task_approved' in response.text
    assert 'event: collection_node_started' in response.text
    assert 'event: tool_started' in response.text
    assert 'event: task_completed' in response.text
    assert 'event: turn_completed' in response.text
    assert client.get(f'/api/agent/tasks/{plan["id"]}').json()['task']['status'] == 'completed'


def test_plan_interrupt_survives_chat_and_new_app_instance(tmp_path):
    client,cid,calls = setup(tmp_path)
    plan = send(client,cid,'收集 3 道 Redis 面试题，只看 GitHub')['task']
    turn = workflows(client,cid)[0]
    assert turn['status'] == 'waiting_confirmation'
    assert turn['task_id'] == plan['id'] and turn['plan_version'] == 1
    checkpoint = asyncio.run(saved(tmp_path,turn))
    assert checkpoint['phase'] == 'await_confirmation'
    assert calls == []
    send(client,cid,'你能做什么')
    assert len(workflows(client,cid)) == 2
    async def empty(config):
        calls.append(config['platform'])
        return []
    second = TestClient(create_app(tmp_path, model=Model(), source_collector=empty, source_search=lambda _: []))
    response = second.post(f"/api/agent/tasks/{plan['id']}/approve",json={'version':1})
    assert response.status_code == 200
    task = second.get(f"/api/agent/tasks/{plan['id']}").json()['task']
    assert task['status'] == 'completed'
    old = next(t for t in workflows(second,cid) if t['id']==turn['id'])
    assert old['status'] == 'completed'
    assert old['nodes'][-3:] == ['authorize','execute','feedback']
    assert calls == ['github']
    assert second.post(f"/api/agent/tasks/{plan['id']}/approve",json={'version':1}).status_code == 409
    assert calls == ['github']


def test_approval_executes_requested_task_not_oldest_queued_task(tmp_path):
    client,cid,calls = setup(tmp_path)
    repo = client.app.state.agent_service.repository
    other_cid = repo.create_conversation()['id']
    other = repo.create_task(other_cid,'Redis task A',TaskPlan(topic='Redis',query='Redis 面试题',sources=['nowcoder']))
    repo.approve_task(other['id'],1)
    selected = send(client,cid,'收集 3 道 Redis 面试题，只看 GitHub')['task']
    assert client.post(f"/api/agent/tasks/{selected['id']}/approve",json={'version':1}).status_code == 200
    assert repo.get_task(other['id'])['status'] == 'queued'
    assert repo.get_task(selected['id'])['status'] == 'completed'
    assert calls == ['github']


def test_revised_plan_supersedes_old_confirmation(tmp_path):
    client,cid,calls = setup(tmp_path)
    task = send(client,cid,'收集 3 道 Redis 面试题，只看 GitHub')['task']
    before = workflows(client,cid)[0]
    changed = send(client,cid,'改成 5 道题',task_id=task['id'])['task']
    turns = workflows(client,cid)
    assert next(t for t in turns if t['id']==before['id'])['status'] == 'superseded'
    assert client.post(f"/api/agent/tasks/{task['id']}/approve",json={'version':1}).status_code == 409
    assert calls == []
    assert changed['version'] == 2
    assert client.post(f"/api/agent/tasks/{task['id']}/approve",json={'version':2}).status_code == 200
    assert calls == ['github']


def test_run_followup_reuses_task_and_still_requires_confirmation(tmp_path):
    client,cid,calls = setup(tmp_path)
    task = send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    again = send(client,cid,'执行刚才的任务',task_id=task['id'])
    assert again['task']['id'] == task['id']
    assert len(client.app.state.agent_service.repository.list_tasks(cid)) == 1
    assert calls == []


def test_graph_resume_without_server_approval_does_not_collect(tmp_path):
    client,cid,calls = setup(tmp_path)
    task = send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    service = client.app.state.agent_service
    asyncio.run(service.execute_approved_task(task['id']))
    assert calls == []
    assert service.repository.get_task(task['id'])['status'] == 'awaiting_approval'


def test_task_status_and_control_have_separate_graph_nodes(tmp_path):
    client,cid,calls = setup(tmp_path)
    task = send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    send(client,cid,f"查看任务 {task['id']} 的状态")
    assert workflows(client,cid)[-1]['nodes'] == ['context','route','status','respond']
    send(client,cid,f"取消任务 {task['id']}")
    assert workflows(client,cid)[-1]['nodes'] == ['context','route','control','respond']
    assert calls == []


def test_failed_reply_releases_conversation_for_next_message(tmp_path):
    client,cid,calls = setup(tmp_path)
    service = client.app.state.agent_service
    def fail():
        raise RuntimeError('simulated model error')
    original=service.model_getter
    service.model_getter=fail
    assert client.post(f'/api/agent/conversations/{cid}/messages',json={'content':'聊聊天','mode':'auto'}).status_code==503
    service.model_getter=original
    assert send(client,cid,'你能做什么')['mode']=='qa'
    assert [t['status'] for t in workflows(client,cid)] == ['failed','completed']


def test_cancellation_closes_waiting_workflow(tmp_path):
    client,cid,calls = setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    assert client.post(f"/api/agent/tasks/{task['id']}/cancel").status_code==200
    assert workflows(client,cid)[0]['status']=='cancelled'
    asyncio.run(client.app.state.agent_service.execute_approved_task(task['id']))
    assert calls==[]


def test_executor_does_not_claim_new_version_for_old_parent(tmp_path):
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    repo=client.app.state.agent_service.repository
    repo.approve_task(task['id'],1)
    repo.set_task_status(task['id'],'paused')
    changed=repo.revise_task(task['id'],'改为新计划',TaskPlan.model_validate(task['plan']))
    repo.approve_task(task['id'],changed['version'])
    result=asyncio.run(client.app.state.agent_executor.run_task(task['id'],expected_version=1))
    assert result['status']=='queued' and result['version']==2
    assert calls==[]


def test_same_conversation_rejects_parallel_reply_but_other_conversation_works(tmp_path):
    client,cid,calls=setup(tmp_path)
    repo=client.app.state.agent_service.repository
    turn=repo.start_workflow(cid)
    response=client.post(f'/api/agent/conversations/{cid}/messages',json={'mode':'auto','content':'你能做什么'})
    assert response.status_code==422
    cid2=client.post('/api/agent/conversations').json()['id']
    assert send(client,cid2,'你能做什么')['mode']=='qa'
    repo.finish_workflow(turn['id'],'failed')
    assert send(client,cid,'你能做什么')['mode']=='qa'


def test_parent_feedback_recovers_after_child_completed_before_parent_checkpoint(tmp_path,monkeypatch):
    from app.agent.conversation_coordinator import ConversationCoordinator as ConversationWorkflow
    class Crash(BaseException):
        pass
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    service=client.app.state.agent_service
    service.repository.approve_task(task['id'],1)
    feedback=ConversationWorkflow.feedback
    async def crash(self,state):
        raise Crash('child committed; parent feedback not saved')
    monkeypatch.setattr(ConversationWorkflow,'feedback',crash)
    with pytest.raises(Crash):
        asyncio.run(service.execute_approved_task(task['id']))
    assert calls==['github']
    monkeypatch.setattr(ConversationWorkflow,'feedback',feedback)
    second=TestClient(create_app(tmp_path,model=Model(),source_search=lambda _: []))
    asyncio.run(second.app.state.agent_executor.run_next())
    turn=workflows(second,cid)[0]
    assert turn['status']=='completed'
    assert turn['outcome']=={'status':'completed','new_questions':0,'tool_calls':1}
    assert calls==['github']


def test_duplicate_confirmation_does_not_bypass_active_parent(tmp_path,monkeypatch):
    from app.agent.conversation_coordinator import ConversationCoordinator as ConversationWorkflow
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    service=client.app.state.agent_service
    service.repository.approve_task(task['id'],1)
    authorize=ConversationWorkflow.authorize
    async def race():
        entered,release=asyncio.Event(),asyncio.Event()
        async def slow(self,state):
            entered.set()
            await release.wait()
            return await authorize(self,state)
        monkeypatch.setattr(ConversationWorkflow,'authorize',slow)
        first=asyncio.create_task(service.execute_approved_task(task['id']))
        await asyncio.wait_for(entered.wait(),5)
        try:
            second=await service.execute_approved_task(task['id'])
            assert second['status']=='queued'
            assert calls==[], 'Duplicate dispatch must wait for the active parent'
        finally:
            release.set()
            await first
    asyncio.run(race())
    assert calls==['github']


def test_worker_dispatch_finishes_parent_not_only_child(tmp_path):
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    service=client.app.state.agent_service
    service.repository.approve_task(task['id'],1)
    asyncio.run(client.app.state.agent_executor.run_next())
    assert workflows(client,cid)[0]['status']=='completed'
    assert workflows(client,cid)[0]['outcome']['status']=='completed'
    assert calls==['github']


def test_stale_confirmation_claim_can_be_recovered(tmp_path):
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    service=client.app.state.agent_service
    service.repository.approve_task(task['id'],1)
    turn=service.repository.claim_confirmation_workflow(task['id'],1)
    with service.repository._connect() as conn:
        conn.execute("UPDATE agent_workflows SET updated_at='2020-01-01 00:00:00' WHERE id=?",(turn['id'],))
    asyncio.run(client.app.state.agent_executor.run_next())
    assert workflows(client,cid)[0]['status']=='completed'
    assert calls==['github']


def test_fast_pause_resume_waits_for_old_run_then_dispatches_parent(tmp_path):
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    repo=client.app.state.agent_service.repository
    repo.approve_task(task['id'],1)
    repo.claim_task(task['id'])
    old=repo.start_run(task['id'],1)
    repo.set_task_status(task['id'],'paused')
    repo.set_task_status(task['id'],'queued')
    asyncio.run(client.app.state.agent_service.execute_approved_task(task['id']))
    assert workflows(client,cid)[0]['status']=='waiting_execution'
    assert calls==[]
    repo.finish_run(old['id'],'interrupted',0,0)
    asyncio.run(client.app.state.agent_executor.run_next())
    assert workflows(client,cid)[0]['status']=='completed'
    assert workflows(client,cid)[0]['outcome']['status']=='completed'
    assert calls==['github']


def test_pause_and_resume_continue_parent_and_child(tmp_path):
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    app=client.app
    async def pause(config):
        calls.append(config['platform'])
        app.state.agent_service.repository.set_task_status(task['id'],'paused')
        return []
    app.state.agent_executor.source_service.collector=pause
    assert client.post(f"/api/agent/tasks/{task['id']}/approve",json={'version':1}).status_code==200
    assert workflows(client,cid)[0]['status']=='waiting_resume'
    assert client.post(f"/api/agent/tasks/{task['id']}/resume").status_code==200
    assert workflows(client,cid)[0]['status']=='completed'
    assert calls==['github']


def test_stale_send_receipt_after_durable_interrupt_recovers(tmp_path):
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    service=client.app.state.agent_service
    with service.repository._connect() as conn:
        conn.execute("UPDATE agent_workflows SET status='running',updated_at='2020-01-01 00:00:00'")
    assert client.post(f"/api/agent/tasks/{task['id']}/approve",json={'version':1}).status_code==200
    assert workflows(client,cid)[0]['status']=='completed'
    assert send(client,cid,'你能做什么')['mode']=='qa'
    assert calls==['github']


def test_early_approval_does_not_race_active_send_checkpoint(tmp_path):
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    service=client.app.state.agent_service
    turn=workflows(client,cid)[0]
    with service.repository._connect() as conn:
        conn.execute("UPDATE agent_workflows SET status='running' WHERE id=?",(turn['id'],))
    assert client.post(f"/api/agent/tasks/{task['id']}/approve",json={'version':1}).status_code==200
    assert calls==[]
    assert service.repository.get_task(task['id'])['status']=='queued'
    service.repository.finish_workflow(turn['id'],'waiting_confirmation')
    asyncio.run(client.app.state.agent_executor.run_next())
    assert calls==['github']
    assert workflows(client,cid)[0]['status']=='completed'


@pytest.mark.parametrize('action',['cancel','revise'])
def test_waiting_resume_is_invalidated_atomically(tmp_path,action):
    client,cid,calls=setup(tmp_path)
    task=send(client,cid,'收集 Redis 面试题，只看 GitHub')['task']
    repo=client.app.state.agent_service.repository
    with repo._connect() as conn:
        conn.execute("UPDATE agent_workflows SET status='waiting_resume'")
    if action=='cancel':
        repo.set_task_status(task['id'],'cancelled')
        assert workflows(client,cid)[0]['status']=='cancelled'
    else:
        repo.revise_task(task['id'],'修改计划',TaskPlan.model_validate(task['plan']))
        assert workflows(client,cid)[0]['status']=='superseded'
    assert calls==[]


def test_cancel_between_reply_and_confirmation_checkpoint_does_not_leave_wait(tmp_path,monkeypatch):
    from app.agent.conversation_coordinator import ConversationCoordinator as ConversationWorkflow
    client,cid,calls=setup(tmp_path)
    respond=ConversationWorkflow.respond
    async def cancel(self,state):
        self.repo.set_task_status(state['response']['task']['id'],'cancelled')
        return await respond(self,state)
    monkeypatch.setattr(ConversationWorkflow,'respond',cancel)
    send(client,cid,'收集 Redis 面试题，只看 GitHub')
    assert workflows(client,cid)[0]['status']=='cancelled'
    assert calls==[]


def test_approval_before_reply_binding_waits_for_checkpoint(tmp_path,monkeypatch):
    from app.agent.conversation_coordinator import ConversationCoordinator as ConversationWorkflow
    client,cid,calls=setup(tmp_path)
    respond=ConversationWorkflow.respond
    async def approve_early(self,state):
        task=state['response']['task']
        self.repo.approve_task(task['id'],1)
        await self.service.execute_approved_task(task['id'])
        assert calls==[], 'Unbound active reply must finish its checkpoint before execution'
        return await respond(self,state)
    monkeypatch.setattr(ConversationWorkflow,'respond',approve_early)
    send(client,cid,'收集 Redis 面试题，只看 GitHub')
    asyncio.run(client.app.state.agent_executor.run_next())
    assert workflows(client,cid)[0]['status']=='completed'
    assert calls==['github']
