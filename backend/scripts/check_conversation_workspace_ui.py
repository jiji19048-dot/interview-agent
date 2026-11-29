"""Browser acceptance against real routes and temporary business databases."""
import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from app.main import create_app
from app.agent.schemas import TaskPlan
from app.sources.contracts import SourcePost


def main():
    output=Path('local-data/repair-ui');output.mkdir(parents=True,exist_ok=True)
    async def collector(config):
        return [SourcePost(platform='github',source_id='ui-redis',title='Redis 面试题',
            canonical_url='https://github.com/example/redis',
            body_text='Redis RDB 持久化是什么？\n答案：RDB 通过快照保存内存中的数据。',
            fetched_at=datetime.now(timezone.utc))]
    with TemporaryDirectory(prefix='repair-workspace-',ignore_cleanup_errors=True) as folder:
        app=create_app(Path(folder),source_collector=collector,source_search=lambda query:[])
        repo=app.state.agent_service.repository;cid=repo.create_conversation()['id']
        task=repo.create_task(cid,'采集1道 Redis 面试题',TaskPlan(topic='Redis',query='Redis 面试题',limit=1,sources=['github']))
        repo.add_message(cid,'user','task','帮我采集 1 道 Redis 面试题，只用 GitHub，保留原帖答案。',task['id'])
        repo.add_message(cid,'assistant','task','我会采集 Redis 面试题，核对题干、答案和来源后入库。请确认执行范围。',task['id'])
        with TestClient(app) as client,sync_playwright() as api:
            browser=api.chromium.launch(channel='msedge',headless=True)
            page=browser.new_page(viewport={'width':1440,'height':1000});errors=[]
            page.on('pageerror',lambda error:errors.append(str(error)))
            def route(request):
                target=urlsplit(request.request.url)
                response=client.request(request.request.method,target.path+('?' + target.query if target.query else ''),
                    content=request.request.post_data,headers={'Content-Type':'application/json'})
                request.fulfill(status=response.status_code,body=response.content,
                                content_type=response.headers.get('content-type','application/octet-stream'))
            page.route('**/*',route)
            page.goto('http://workspace.test/#agent')
            page.locator('#model-settings-open').wait_for(timeout=5000)
            page.get_by_role('button',name='确认执行',exact=True).click()
            page.locator('[data-summary-message]').first.wait_for(timeout=15000)
            assert '已为你入库 1 道' in page.locator('#agent-messages').inner_text()
            assert page.locator('.agent-task-panel,.agent-task-slot,.agent-card').count()==0
            page.locator('[data-question-preview]').first.wait_for(timeout=10000)
            assert page.locator('[data-question-preview]').count()==1
            before=page.locator('[data-summary-message]').inner_text()
            page.reload();page.locator('[data-summary-message]').first.wait_for(timeout=10000)
            assert page.locator('[data-summary-message]').inner_text()==before
            assert app.state.agent_executor.questions.count_questions()==1
            page.screenshot(path=str(output/'conversation-desktop.png'),full_page=True)
            page.locator('#model-settings-open').click()
            page.locator('#model-settings-key').fill('sk-ui-dummy-secret')
            page.locator('#model-settings-save').click()
            page.get_by_text('设置已保存').wait_for(timeout=5000)
            assert 'sk-ui-dummy-secret' not in page.evaluate('JSON.stringify(localStorage)')
            page.screenshot(path=str(output/'model-settings.png'),full_page=True)
            page.locator('#model-settings-close').click()
            assert page.locator('#model-settings-key').input_value()==''
            page.set_viewport_size({'width':390,'height':844})
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
            page.screenshot(path=str(output/'conversation-mobile.png'),full_page=True)
            page.locator('#agent-delete').click()
            page.locator('#conversation-delete-confirm').click()
            page.wait_for_function("!document.querySelector('[data-summary-message]')")
            assert app.state.agent_executor.questions.count_questions()==1
            assert repo.get_conversation(cid) is None
            assert not errors,errors
            browser.close()
    print(json.dumps({'real_routes':'passed','stream_and_history':'passed','no_task_cards':'passed',
        'model_settings':'passed','delete_keeps_questions':'passed','mobile':'passed','page_errors':errors},ensure_ascii=False))


if __name__=='__main__':main()
