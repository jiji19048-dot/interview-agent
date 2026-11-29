import os
import subprocess
import sys


def test_new_chat_approval_and_collection_work_when_legacy_imports_are_forbidden():
    code='''
import importlib.abc,sys,asyncio,tempfile
from pathlib import Path
class BlockLegacy(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname=='langgraph' or fullname.startswith('langgraph.'):
            raise ImportError('Legacy runtime is not installed')
sys.meta_path.insert(0,BlockLegacy())
from fastapi.testclient import TestClient
from app.main import create_app
from app.agent.schemas import TaskPlan
async def collect(config):return []
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
    root=Path(folder);app=create_app(root,source_collector=collect,source_search=lambda q:[])
    with TestClient(app) as client:
        cid=client.post('/api/agent/conversations').json()['id']
        response=client.post(f'/api/agent/conversations/{cid}/messages',json={'mode':'auto','content':'你能做什么'})
        assert response.status_code==200,response.text
        repo=app.state.agent_service.repository
        task=repo.create_task(cid,'Redis',TaskPlan(topic='Redis',query='Redis 面试题',sources=['github']))
        response=client.post(f"/api/agent/tasks/{task['id']}/approve",json={'version':1})
        assert response.status_code==200,response.text
        assert repo.get_task(task['id'])['status']=='completed'
        assert not (root/'agent-checkpoints.sqlite').exists()
'''
    result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True,encoding='utf-8',errors='replace')
    assert result.returncode==0,result.stderr
