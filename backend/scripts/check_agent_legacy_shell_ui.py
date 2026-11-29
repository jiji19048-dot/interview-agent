"""Approved legacy shell / nested Agent layout against real temporary routes."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from app.main import create_app


def main():
    output=Path('local-data/agent-legacy-ui');output.mkdir(parents=True,exist_ok=True)
    class NoNetworkModel:
        def answer(self,prompt):
            raise RuntimeError('Layout acceptance must not call an external model')
    with TemporaryDirectory(prefix='legacy-agent-ui-',ignore_cleanup_errors=True) as folder:
        app=create_app(Path(folder),model=NoNetworkModel(),seed_defaults=False)
        repo=app.state.agent_service.repository
        first=repo.create_conversation();second=repo.create_conversation()
        repo.rename_conversation(first['id'],'Redis 面试准备')
        repo.rename_conversation(second['id'],'Java 后端面试准备')
        repo.add_message(second['id'],'user','chat','我想整理 Java 后端的面试方向。')
        repo.add_message(second['id'],'assistant','chat','可以先明确主题、来源和题量，再确认采集范围。')
        with TestClient(app) as client,sync_playwright() as p:
            browser=p.chromium.launch(channel='msedge',headless=True)
            page=browser.new_page(viewport={'width':1440,'height':1000});errors=[]
            page.on('pageerror',lambda error:errors.append(str(error)))
            def route(r):
                url=urlsplit(r.request.url)
                response=client.request(r.request.method,url.path+('?' + url.query if url.query else ''),
                    content=r.request.post_data,headers={'Content-Type':'application/json'})
                r.fulfill(status=response.status_code,body=response.content,
                    content_type=response.headers.get('content-type','application/octet-stream'))
            page.route('**/*',route);page.goto('http://layout.test/#agent')
            page.locator('[data-conversation-id]').first.wait_for(timeout=10000)
            assert page.locator('.sidebar #agent-new,.sidebar #agent-conversation-list,.sidebar #agent-advanced').count()==0
            assert page.locator('#agent-view #agent-new').is_visible()
            assert page.locator('#agent-view #agent-advanced').is_visible()
            assert page.locator('#agent-view #agent-conversation-label').is_visible()
            order=['inbox','questions','knowledge','practice','interview','search','agent','uploads','sources']
            measured=[]
            for view in ['agent','questions','inbox','knowledge','agent']:
                page.locator(f'.nav [data-view="{view}"]').click()
                page.locator(f'#{view}-view').wait_for(state='visible')
                page.wait_for_timeout(200)
                frame=page.evaluate('''()=>({sidebarWidth:document.querySelector('.sidebar').getBoundingClientRect().width,
                    sidebarBackground:getComputedStyle(document.querySelector('.sidebar')).backgroundColor,
                    topbarHeight:document.querySelector('.topbar').getBoundingClientRect().height,
                    nav:[...document.querySelectorAll('.nav button')].sort((a,b)=>a.getBoundingClientRect().y-b.getBoundingClientRect().y).map(b=>b.dataset.view)})''')
                assert frame['sidebarWidth']==236 and frame['topbarHeight']==96,frame
                assert frame['nav']==order,frame
                measured.append(frame)
                assert page.locator('#agent-new').is_visible()==(view=='agent')
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            assert all(frame==measured[0] for frame in measured)
            gap=page.evaluate("document.querySelector('#agent-session-sidebar').getBoundingClientRect().left-document.querySelector('.sidebar').getBoundingClientRect().right")
            assert abs(gap)<1,gap
            assert not page.locator('#agent-mobile-menu').is_visible()
            page.screenshot(path=str(output/'desktop.png'),full_page=True)
            page.locator('#agent-advanced summary').click()
            page.get_by_text('暂无模板',exact=True).wait_for()
            page.locator('#agent-advanced summary').click()
            page.once('dialog',lambda dialog:dialog.accept('重命名后的会话'))
            page.locator('#agent-rename').click()
            page.get_by_text('重命名后的会话',exact=True).first.wait_for()
            page.locator('#model-settings-open').click()
            assert page.locator('#model-settings-key').input_value()==''
            page.locator('#model-settings-close').click()
            page.locator('#agent-new').click()
            page.locator('.conversation-empty').wait_for()
            page.locator('#agent-delete').click()
            page.locator('#conversation-delete-confirm').click()
            page.locator('#conversation-delete-dialog').wait_for(state='hidden')
            page.set_viewport_size({'width':390,'height':844})
            page.locator('#agent-mobile-menu').click()
            assert page.locator('#agent-session-sidebar').is_visible()
            page.screenshot(path=str(output/'mobile-sessions.png'),full_page=True)
            page.locator('[data-conversation-id]').first.click()
            page.locator('#agent-session-sidebar').wait_for(state='hidden')
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.screenshot(path=str(output/'mobile.png'),full_page=True)
            page.locator('.nav [data-view="questions"]').click()
            assert not page.locator('#agent-new').is_visible()
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            assert not errors,errors
            browser.close()
    report={'legacy_frame_unchanged':True,'agent_controls_nested':True,'desktop_gap_px':gap,
        'rename_new_delete_settings':'passed','mobile_sessions_and_navigation':'passed','page_errors':errors}
    (output/'verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':
    main()
