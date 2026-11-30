"""Real loopback SSE/process restart acceptance, isolated data and no network/model."""
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import httpx

from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.questions.repository import QuestionRepository


SERVER = '''import asyncio,os
from pathlib import Path
from datetime import datetime,timezone
import uvicorn
from app.main import create_app
from app.sources.contracts import SourcePost
root=Path(os.environ['RECOVERY_SMOKE_ROOT'])
class NoModel:
 def answer(self,prompt):raise RuntimeError('No external model allowed')
async def collect(config):
 with (root/'collector-calls.txt').open('a') as stream:stream.write('called\\n')
 return [SourcePost(platform='github',source_id='process-recovery',title='Redis 面试题',body_text='Redis RDB 是什么？\\n答案：快照持久化。',fetched_at=datetime.now(timezone.utc))]
app=create_app(root,model=NoModel(),source_collector=collect,seed_defaults=False)
original=app.state.agent_executor.source_service.run
async def interrupted(*args,**kwargs):
 result=await original(*args,**kwargs)
 marker=root/'committed-marker'
 if not marker.exists():
  marker.write_text('committed')
  await asyncio.sleep(3600)
 return result
app.state.agent_executor.source_service.run=interrupted
(root/'server-pid.txt').write_text(str(os.getpid()))
uvicorn.run(app,host='127.0.0.1',port=int(os.environ['RECOVERY_SMOKE_PORT']),log_level='error')
'''


def until(check, seconds=30):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        try:
            value=check()
            if value:
                return value
        except (OSError,httpx.HTTPError,sqlite3.Error,ValueError):
            pass
        time.sleep(.1)
    raise TimeoutError('Condition did not become true')


def main():
    with TemporaryDirectory(prefix='interview-process-recovery-',ignore_cleanup_errors=True) as folder:
        root=Path(folder);data=root/'app';data.mkdir()
        helper=root/'server.py';helper.write_text(SERVER,encoding='utf-8')
        questions=QuestionRepository(data/'questions.db');tasks=AgentRepository(data/'questions.db')
        cid=tasks.create_conversation()['id']
        task=tasks.create_task(cid,'采集2道Redis面试题',TaskPlan(topic='Redis',query='Redis 面试题',sources=['github'],limit=2))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        base=f'http://127.0.0.1:{port}'
        env=dict(os.environ,RECOVERY_SMOKE_ROOT=str(data),RECOVERY_SMOKE_PORT=str(port),
                 PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        output=(root/'server.log').open('w');process=None
        def start():
            return subprocess.Popen([sys.executable,str(helper)],env=env,stdout=output,stderr=output,
                creationflags=0x08000000 if os.name=='nt' else 0)
        def ready():
            until(lambda:httpx.get(base+'/api/health',timeout=1).status_code==200)
        def stop_owned(proc):
            if os.name=='nt' and (data/'server-pid.txt').exists():
                pid=int((data/'server-pid.txt').read_text())
                subprocess.run(['taskkill','/PID',str(pid),'/T','/F'],capture_output=True,check=False)
            else:
                proc.terminate()
            proc.wait(timeout=10)
        try:
            process=start();ready()
            with httpx.stream('POST',base+f"/api/agent/tasks/{task['id']}/approve/stream",
                json={'version':1,'request_id':'one-confirmation'},timeout=8) as response:
                assert response.status_code==200
                for line in response.iter_lines():
                    if line.startswith('data:'):
                        break
            until(lambda:(data/'committed-marker').exists())
            assert questions.count_questions()==1
            stop_owned(process);process=None
            process=start();ready()
            recovered=httpx.get(base+f'/api/agent/conversations/{cid}',timeout=5).json()
            summary=recovered['summaries'][-1]['result']
            assert tasks.get_task(task['id'])['status']=='needs_attention'
            assert summary['new_questions']==1
            # Unknown writes cannot be bypassed by clicking Continue. The host
            # first resolves persisted source receipts without reissuing tools.
            blocked=httpx.post(base+f"/api/agent/tasks/{task['id']}/resume",timeout=20)
            assert blocked.status_code==409
            assert blocked.json()['detail']['reason_code']=='WRITE_RECONCILIATION_REQUIRED'
            effects=httpx.get(base+f"/api/agent/tasks/{task['id']}/unknown-effects",timeout=5).json()
            assert effects
            for effect in effects:
                resolution=httpx.post(base+f"/api/agent/tasks/{task['id']}/unknown-effects/{effect['reservation_id']}/reconcile",timeout=10)
                assert resolution.status_code==200,resolution.text
            state=httpx.get(base+f"/api/agent/tasks/{task['id']}/runtime",timeout=5).json()
            assert not state['root']['slot_owned']
            assert httpx.post(base+f"/api/agent/tasks/{task['id']}/resume",timeout=20).status_code==200
            final=until(lambda:(lambda t:t if t['status'] not in {'queued','running'} else None)(tasks.get_task(task['id'])))
            assert questions.count_questions()==1
            calls=len((data/'collector-calls.txt').read_text().splitlines())
            assert calls==1, 'Committed source must not be fetched again'
            report={'real_loopback_sse':True,'disconnect_keeps_execution':True,'killed_process_recovered':True,'unknown_write_requires_reconciliation':True,
                'committed_questions_preserved':1,'collector_calls_after_explicit_resume':calls,
                'router_summary_after_restart':summary,'final_status':final['status'],'final_result':final['result']}
            destination=Path('local-data/process-recovery-smoke.json')
            destination.parent.mkdir(parents=True,exist_ok=True)
            destination.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps(report,ensure_ascii=False))
        finally:
            if process is not None:
                stop_owned(process)
            output.close()


if __name__=='__main__':
    main()
