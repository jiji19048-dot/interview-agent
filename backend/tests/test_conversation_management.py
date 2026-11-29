from fastapi.testclient import TestClient

from app.main import create_app
from app.agent.schemas import TaskPlan
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from datetime import datetime, timezone
import pytest


def test_deleted_conversation_cleanup_finishes_after_its_execution_process_dies(tmp_path):
    app=create_app(tmp_path, seed_defaults=False)
    repo=app.state.agent_service.repository
    cid=repo.create_conversation()['id']
    task=repo.create_task(cid,'Redis',TaskPlan(topic='Redis',query='Redis',sources=['github']))
    repo.approve_task(task['id'],1);repo.claim_task(task['id'])
    run=repo.start_run(task['id'],1)
    repo.add_message(cid,'user','task','private deleted text',task['id'])
    events=app.state.agent_service.event_store
    operation,_=events.begin(cid,'execution',{'task_id':task['id']})
    events.append(operation['id'],'turn_started',{'task_id':task['id'],'run_id':run['id']})
    assert repo.delete_conversation(cid,stop_active=True)['deleted'] is False
    events.recover_interrupted(process_alive=lambda pid:False)
    assert repo.is_run_active(run['id']) is False
    with TestClient(create_app(tmp_path,seed_defaults=False)):
        with repo._connect() as db:
            assert db.execute('SELECT cleanup_complete FROM agent_conversations WHERE id=?',(cid,)).fetchone()[0]==1
            assert db.execute('SELECT content FROM agent_messages WHERE conversation_id=?',(cid,)).fetchone()[0]==''


def test_conversation_can_be_renamed_and_deleted_without_deleting_questions(tmp_path):
    client = TestClient(create_app(tmp_path, seed_defaults=False))
    conversation = client.post("/api/agent/conversations").json()
    renamed = client.patch(
        f"/api/agent/conversations/{conversation['id']}",
        json={"title": "Redis 采集"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Redis 采集"

    questions = QuestionRepository(tmp_path / "questions.db")
    candidate = questions.add_candidate(
        SourcePost(platform="github", source_id="keep", body_text="Redis RDB 是什么？",
                   fetched_at=datetime.now(timezone.utc)),
        "Redis RDB 是什么？", source_answer="快照持久化。",
    )
    questions.publish_candidate(candidate, "Redis", ["RDB"])

    deleted = client.delete(f"/api/agent/conversations/{conversation['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.delete(f"/api/agent/conversations/{conversation['id']}").json()["deleted"] is True
    assert all(item["id"] != conversation["id"] for item in client.get("/api/agent/conversations").json())
    assert questions.count_questions() == 1
    with pytest.raises(ValueError):
        client.app.state.agent_service.repository.add_message(conversation['id'],'assistant','chat','迟到的回复')


def test_active_conversation_is_not_deleted_mid_write(tmp_path):
    client = TestClient(create_app(tmp_path))
    repo = client.app.state.agent_service.repository
    conversation = repo.create_conversation()
    task = repo.create_task(conversation['id'], 'Redis', TaskPlan(topic='Redis',query='Redis',sources=['web']))
    repo.approve_task(task['id'],1)
    repo.claim_task(task['id'])
    repo.start_run(task['id'],1)
    response = client.delete(f"/api/agent/conversations/{conversation['id']}")
    assert response.status_code == 409
    assert repo.get_conversation(conversation['id']) is not None


def test_explicit_stop_and_delete_fences_late_messages_before_waiting(tmp_path):
    client=TestClient(create_app(tmp_path));repo=client.app.state.agent_service.repository
    cid=repo.create_conversation()['id']
    task=repo.create_task(cid,'Redis',TaskPlan(topic='Redis',query='Redis',sources=['web']))
    repo.approve_task(task['id'],1);repo.claim_task(task['id']);run=repo.start_run(task['id'],1)
    response=client.delete(f'/api/agent/conversations/{cid}?stop_active=true')
    assert response.status_code==202
    assert repo.get_task(task['id'])['status']=='cancelled'
    with pytest.raises(ValueError):repo.add_message(cid,'assistant','chat','late')
    repo.finish_run(run['id'],'cancelled',0,0)
    assert client.delete(f'/api/agent/conversations/{cid}?stop_active=true').json()['deleted'] is True


def test_deleting_conversation_purges_its_events_and_private_memory_only(tmp_path):
    from app.agent.event_store import AgentEventStore
    client=TestClient(create_app(tmp_path));repo=client.app.state.agent_service.repository
    cid=repo.create_conversation()['id'];memory=client.app.state.agent_executor.memory
    memory.append_context('local_user',str(cid),'root','A','message','user','PRIVATE CHAT TEXT')
    memory.remember_preference('local_user','answer.style',{'verbosity':'concise'},source_message_id='1',conversation_id=str(cid))
    memory.remember_preference('local_user','preferred_difficulty',{'value':'basic'},source_message_id='global')
    events=AgentEventStore(repo);operation,_=events.begin(cid,'request',{})
    events.append(operation['id'],'answer_delta',{'text':'PRIVATE CHAT TEXT'})
    response=client.delete(f'/api/agent/conversations/{cid}')
    assert response.status_code==200
    assert 'PRIVATE CHAT TEXT' not in str(events.events(cid))
    assert memory.group_context('local_user','root','A')==[]
    assert any(m['key']=='preferred_difficulty' for m in memory.recall_preferences('local_user'))
    with pytest.raises(ValueError):memory.append_context('local_user',str(cid),'root','A','late','assistant','late')


def test_deleting_conversation_cancels_its_queued_task(tmp_path):
    client = TestClient(create_app(tmp_path, seed_defaults=False))
    conversation = client.post("/api/agent/conversations").json()
    repository = client.app.state.agent_service.repository
    task = repository.create_task(conversation["id"], "采集 Redis", TaskPlan(
        topic="Redis", query="Redis 面试题", sources=["web"],
    ))
    repository.approve_task(task["id"], 1)

    deleted = client.delete(f"/api/agent/conversations/{conversation['id']}")
    assert deleted.status_code == 200
    assert repository.get_task(task["id"])["status"] == "cancelled"
