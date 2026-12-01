"""Browser acceptance of cancelled blocker -> reconciliation -> real new receipt."""
import asyncio
import json
from datetime import datetime,timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from app.main import create_app
from app.agent.schemas import TaskPlan
from app.agent.router_summary import RouterSummary
from app.sources.contracts import SourcePost
sys.path.insert(0,str(Path(__file__).parents[1]/'tests'))
from test_collection_reconciliation import legacy_stopped_task


def main():
    destination=Path('local-data/collection-reliability-ui');destination.mkdir(parents=True,exist_ok=True)
    async def collect(config):
        return [SourcePost(platform='github',source_id='ui-fresh',title='Docker 面试题',body_text='Docker镜像分层有什么作用？\n答案：通过复用只读层减少重复存储。',fetched_at=datetime.now(timezone.utc))]
    with TemporaryDirectory(prefix='reliability-ui-',ignore_cleanup_errors=True) as folder:
        app=create_app(Path(folder),source_collector=collect,source_search=lambda _:[])
        task,reservation=legacy_stopped_task(app);tasks=app.state.agent_service.repository;executor=app.state.agent_executor
        cid=task['conversation_id']
        tasks.add_message(cid,'user','task','采集Docker题',task['id'])
        asyncio.run(RouterSummary(tasks,executor.questions).summarize(task['id']))
        next_task=tasks.create_task(cid,'采集Docker题',TaskPlan(topic='docker',query='Docker 面试题',sources=['github'],limit=1))
        tasks.add_message(cid,'assistant','task','已确认Docker采集范围。',next_task['id'])
        tasks.approve_task(next_task['id'],1)
        asyncio.run(executor.run_task(next_task['id']))
        assert tasks.list_runs(next_task['id'])==[]
        with TestClient(app) as client,sync_playwright() as api:
            browser=api.chromium.launch(channel='msedge',headless=True)
            page=browser.new_page(viewport={'width':1440,'height':1000});errors=[]
            page.on('pageerror',lambda error:errors.append(str(error)))
            def route(request):
                url=urlsplit(request.request.url)
                result=client.request(request.request.method,url.path+('?' + url.query if url.query else ''),content=request.request.post_data,headers={'Content-Type':'application/json'})
                request.fulfill(status=result.status_code,body=result.content,content_type=result.headers.get('content-type','application/octet-stream'))
            page.route('**/*',route);page.goto('http://reliability.test/#agent')
            page.locator(f'[data-action-reason="{next_task["id"]}"]').wait_for(timeout=10000)
            page.locator(f'button[data-task-id="{next_task["id"]}"][data-execution-action="runtime"]').first.click()
            page.get_by_role('button',name='查看阻挡任务：docker',exact=True).click()
            page.locator(f'button[data-reconcile="{reservation.reservation_id}"]').wait_for(timeout=5000)
            assert page.locator(f'[data-execution-details="{task["id"]}"]').count()==1
            page.screenshot(path=str(destination/'cancelled-blocker.png'),full_page=True)
            page.locator(f'button[data-reconcile="{reservation.reservation_id}"]').click()
            resume=page.locator(f'button[data-task-id="{next_task["id"]}"][data-execution-action="resume"]')
            resume.wait_for(timeout=10000);resume.click()
            page.wait_for_function("document.querySelector('#agent-messages').textContent.includes('本轮已为你入库 1 道')",timeout=15000)
            assert executor.questions.count_questions()==1
            assert tasks.get_task(task['id'])['status']=='cancelled'
            assert len(tasks.list_runs(next_task['id']))==1
            page.reload();page.wait_for_function("document.querySelector('#agent-messages').textContent.includes('本轮已为你入库 1 道')",timeout=10000)
            page.screenshot(path=str(destination/'completed-desktop.png'),full_page=True)
            page.set_viewport_size({'width':390,'height':844})
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.screenshot(path=str(destination/'completed-mobile.png'),full_page=True)
            assert not errors,errors
            browser.close()
    print(json.dumps({'cancelled_diagnostics_visible':True,'reconciled_without_restart':True,'next_task_published':1,
                      'new_task_runs':1,'history_consistent':True,'mobile':True,'external_calls':0,'page_errors':errors}))


if __name__=='__main__':main()
