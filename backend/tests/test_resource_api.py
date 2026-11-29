from pathlib import Path

from fastapi.testclient import TestClient

from app.agent.schemas import TaskPlan
from app.main import create_app


def test_explicit_resource_configuration_does_not_start_task_or_require_model(tmp_path):
    app=create_app(tmp_path,seed_defaults=False);repo=app.state.agent_service.repository
    task=repo.create_task(repo.create_conversation()['id'],'采集Redis面试题',TaskPlan(topic='Redis',query='Redis面试题',sources=['web']))
    url=f"/api/agent/tasks/{task['id']}/resources"
    data={'version':1,'request_id':'set','input_limit':20000,'output_limit':4096}
    with TestClient(app) as client:
        assert client.post(url,json=data).status_code==409
        repo.approve_task(task['id'],1)
        response=client.post(url,json=data)
        assert response.status_code==200,response.text
        assert response.json()['input_tokens']['limit']==20000
        assert client.post(url,json=data).status_code==200
        assert client.post(url,json={**data,'input_limit':30000}).status_code==409
        runtime=client.get(f"/api/agent/tasks/{task['id']}/runtime").json()
        assert runtime['resources']['output_tokens']['limit']==4096
        assert runtime['resources']['requests']==0
        assert not repo.list_runs(task['id']) and repo.get_task(task['id'])['status']=='queued'
        # Token configuration may prepare identity before call-count account exists.
        extra=client.post(f"/api/agent/tasks/{task['id']}/budget",json={
            'version':1,'request_id':'count','model_calls':1,'tool_calls':0})
        assert extra.status_code==409


def test_resource_schema_and_stale_approval_reject(tmp_path):
    app=create_app(tmp_path,seed_defaults=False);repo=app.state.agent_service.repository
    task=repo.create_task(repo.create_conversation()['id'],'采集Redis面试题',TaskPlan(topic='Redis',query='Redis面试题',sources=['web']))
    repo.approve_task(task['id'],1)
    with TestClient(app) as client:
        url=f"/api/agent/tasks/{task['id']}/resources"
        for data in ({'version':0,'request_id':'x','input_limit':2},
                     {'version':1,'request_id':'x','input_limit':True},
                     {'version':1,'request_id':'x','input_limit':-1}):
            assert client.post(url,json=data).status_code==422
        assert client.post(url,json={'version':2,'request_id':'x','input_limit':5}).status_code==409
        assert client.post(url,json={'version':1,'request_id':'x','cost_limit':5}).status_code==409
