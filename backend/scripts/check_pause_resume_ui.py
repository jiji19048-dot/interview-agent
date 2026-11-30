"""Browser acceptance with real routes and synthetic paused tasks; no paid calls."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from app.main import create_app
from app.agent.schemas import TaskPlan
from app.agent.router_summary import RouterSummary


def main():
    output=Path('local-data/pause-ui');output.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix='pause-ui-',ignore_cleanup_errors=True) as folder:
        app=create_app(Path(folder),source_search=lambda _:(_ for _ in ()).throw(AssertionError('unexpected search')))
        tasks=app.state.agent_service.repository;executor=app.state.agent_executor
        cid=tasks.create_conversation()['id']
        task=tasks.create_task(cid,'采集 Redis',TaskPlan(topic='Redis',query='Redis 面试题',limit=1,sources=['web']))
        tasks.add_message(cid,'user','task','帮我采集 Redis 面试题',task['id'])
        tasks.approve_task(task['id'],1);tasks.claim_task(task['id'])
        run=tasks.start_run(task['id'],1)
        session=executor.execution_control.begin(task,run['id'],model_limit=1)
        with executor.execution_control.model_call(session):pass
        tasks.finish_task_run(task['id'],run['id'],1,'needs_attention',{'control_error':'BUDGET_EXHAUSTED'})
        executor.execution_control.finish(session,'needs_attention',{})
        tasks.finish_run(run['id'],'needs_attention',0,0)
        executor.execution_control.acknowledge_stopped(tasks,task,session,run['id'])
        asyncio.run(RouterSummary(tasks,executor.questions).summarize(task['id']))
        dispatched=[]
        async def execute(task_id):dispatched.append(task_id);return tasks.get_task(task_id)
        app.state.agent_service.execute_approved_task=execute
        with TestClient(app) as client,sync_playwright() as api:
            browser=api.chromium.launch(channel='msedge',headless=True)
            page=browser.new_page(viewport={'width':1440,'height':1000});errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            lose_resume_response=[True]
            def route(request):
                url=urlsplit(request.request.url)
                result=client.request(request.request.method,url.path+('?' + url.query if url.query else ''),
                    content=request.request.post_data,headers={'Content-Type':'application/json'})
                if url.path.endswith('/resume') and lose_resume_response[0]:
                    lose_resume_response[0]=False
                    request.abort('failed')
                    return
                request.fulfill(status=result.status_code,body=result.content,
                    content_type=result.headers.get('content-type','application/octet-stream'))
            page.route('**/*',route);page.goto('http://pause.test/#agent')
            button=page.get_by_role('button',name='设置追加额度',exact=True)
            button.wait_for(timeout=10000)
            assert page.get_by_role('button',name='继续执行',exact=True).count()==0
            assert '模型调用额度已用完' in page.locator('#agent-messages').inner_text()
            page.reload();button.wait_for(timeout=10000)
            assert page.get_by_role('button',name='继续执行',exact=True).count()==0
            button.click()
            amount=page.locator('[data-budget-form] input[name="model_calls"]')
            amount.fill('9')
            page.wait_for_timeout(3000)
            assert amount.input_value()=='9','Polling must preserve the draft budget'
            amount.fill('5')
            page.get_by_role('button',name='仅保存额度',exact=True).click()
            page.get_by_text('预算已保存，未自动恢复执行。',exact=True).wait_for(timeout=5000)
            assert not dispatched
            assert executor.execution_control.inspect(task['id'])['budget']['model_calls']['limit']==6
            page.screenshot(path=str(output/'budget-desktop.png'),full_page=True)
            page.get_by_role('button',name='确认追加并继续',exact=True).click()
            page.wait_for_function("document.querySelector('#toast').textContent.includes('额度已保存，未重复追加')")
            assert dispatched==[task['id']]
            assert executor.execution_control.inspect(task['id'])['budget']['model_calls']['limit']==11
            # The first resume reached the server but its response was lost.
            # Retry must reuse both intents without another extension/dispatch.
            page.get_by_role('button',name='确认追加并继续',exact=True).click()
            page.wait_for_function("document.querySelector('#toast').textContent.includes('任务已提交执行')")
            assert dispatched==[task['id']]
            assert executor.execution_control.inspect(task['id'])['budget']['model_calls']['limit']==11
            assert len(tasks.list_runs(task['id']))==1
            page.set_viewport_size({'width':390,'height':844})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.screenshot(path=str(output/'budget-mobile.png'),full_page=True)
            assert not errors,errors
            browser.close()
    print(json.dumps({'pause_reason':True,'history_consistent':True,'save_does_not_resume':True,
        'explicit_continue_once':True,'lost_resume_response_is_idempotent':True,'no_real_calls':True,'mobile':True,'page_errors':errors},ensure_ascii=False))


if __name__=='__main__':main()
