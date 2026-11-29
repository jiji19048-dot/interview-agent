import asyncio
from datetime import datetime, timezone

from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.questions.repository import QuestionRepository
from app.questions.publication_receipts import publication_scope
from app.sources.contracts import SourcePost


def test_router_summary_uses_committed_questions_and_is_saved_once(tmp_path):
    from app.agent.router_summary import RouterSummary
    questions = QuestionRepository(tmp_path/'questions.db')
    tasks = AgentRepository(tmp_path/'questions.db')
    conversation = tasks.create_conversation()
    task = tasks.create_task(conversation['id'],'采集 Redis 10题',TaskPlan(topic='Redis',query='Redis',sources=['github'],limit=10))
    tasks.approve_task(task['id'],1)
    tasks.claim_task(task['id'])
    run = tasks.start_run(task['id'],1)
    text='Redis RDB 是什么？'
    cid=questions.add_candidate(SourcePost(platform='github',source_id='summary',body_text=text,
        fetched_at=datetime.now(timezone.utc)),text,source_answer='RDB 是快照持久化。')
    with publication_scope(task_id=task['id'],revision=1,run_id=run['id']):
        qid,_=questions.publish_candidate(cid,'Redis',[])
    tasks.finish_task_run(task['id'],run['id'],1,'needs_attention',{'new_questions':0,'control_error':'BUDGET_EXHAUSTED','reason':'模型预算已耗尽'})
    service=RouterSummary(tasks,questions)
    first=asyncio.run(service.summarize(task['id']))
    second=asyncio.run(service.summarize(task['id']))
    assert first['message_id']==second['message_id']
    assert first['result']['new_questions']==1
    assert first['result']['question_ids']==[qid]
    assert tasks.get_task(task['id'])['summary']['new_questions']==1
    assert '1 道' in first['content'] and '暂停' in first['content']
    assert len([m for m in tasks.list_messages(conversation['id']) if m['mode']=='summary'])==1
    assert AgentRepository(tmp_path/'questions.db').list_messages(conversation['id'])[-1]['content']==first['content']
    with questions._connect() as db:
        db.execute("UPDATE questions SET answer='后来独立修改的答案',answer_status='reviewed' WHERE id=?",(qid,))
    after_edit=asyncio.run(service.summarize(task['id']))
    assert after_edit['message_id']==first['message_id']
    assert after_edit['result']['source_answers']==1
    assert tasks.get_task(task['id'])['summary']['source_answers']==1


def test_router_summary_does_not_add_a_fake_question_link(tmp_path):
    from app.agent.router_summary import RouterSummary
    questions=QuestionRepository(tmp_path/'questions.db')
    tasks=AgentRepository(tmp_path/'questions.db')
    conversation=tasks.create_conversation()
    task=tasks.create_task(conversation['id'],'Redis',TaskPlan(topic='Redis',query='Redis',sources=['github']))
    tasks.approve_task(task['id'],1); tasks.claim_task(task['id'])
    run=tasks.start_run(task['id'],1)
    tasks.finish_task_run(task['id'],run['id'],1,'failed',{'new_questions':0,'reason':'来源连接失败'})
    result=asyncio.run(RouterSummary(tasks,questions).summarize(task['id']))
    assert result['result']['question_ids']==[]
    assert '查看本轮' not in result['content']
    assert '来源连接失败' in result['content']


def test_direct_control_of_idle_task_saves_router_stop_summary(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    app = create_app(tmp_path, seed_defaults=False)
    tasks = app.state.agent_service.repository
    cid = tasks.create_conversation()['id']
    task = tasks.create_task(cid, 'Redis', TaskPlan(topic='Redis', query='Redis', sources=['github']))
    tasks.approve_task(task['id'], 1)
    with TestClient(app) as client:
        assert client.post(f"/api/agent/tasks/{task['id']}/pause").status_code == 200
        messages = client.get(f'/api/agent/conversations/{cid}').json()['messages']
        assert any(m['mode'] == 'summary' and '暂停' in m['content'] for m in messages)
        assert client.post(f"/api/agent/tasks/{task['id']}/cancel").status_code == 200
        messages = client.get(f'/api/agent/conversations/{cid}').json()['messages']
        assert any(m['mode'] == 'summary' and '取消' in m['content'] for m in messages)
