"""Revision UI verification using disposable records and a model that cannot be called."""
import json
import os
from datetime import datetime,timedelta,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright


def main():
    static=Path(__file__).resolve().parents[1]/'app'/'web'
    output=Path('local-data/ui-preview');output.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix='practice-review-ui-',ignore_cleanup_errors=True) as folder:
        os.environ['INTERVIEW_BANK_DATA']=folder
        from app.main import create_app
        from app.sources.contracts import SourcePost
        class NoModel:
            def answer(self,prompt):raise AssertionError('Review must not call a model')
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='msedge',headless=True)
            for name,viewport in [('desktop',{'width':1440,'height':1000}),('mobile',{'width':390,'height':844})]:
                app=create_app(Path(folder)/name,model=NoModel())
                with TestClient(app) as client:
                    page=browser.new_page(viewport=viewport);errors=[]
                    page.on('pageerror',lambda e:errors.append(str(e)))
                    def route(r):
                        url=urlsplit(r.request.url)
                        if url.path.startswith('/api/'):
                            response=client.request(r.request.method,url.path+('?' +url.query if url.query else ''),
                                content=r.request.post_data,headers={'Content-Type':'application/json'})
                            r.fulfill(status=response.status_code,body=response.content,content_type='application/json')
                        else:r.fulfill(path=str(static/(url.path.removeprefix('/static/') if url.path.startswith('/static/') else 'index.html')))
                    page.route('**/*',route)
                    page.goto('http://review.test/#practice')
                    page.locator('#practice-review-start').wait_for()
                    assert page.locator('#practice-review-start').is_disabled()
                    assert '先完成' in page.locator('#practice-review').inner_text()
                    service=app.state.agent_service.executor.practice;repo=service.repo
                    titles=['FastAPI 的依赖注入如何工作？','FastAPI 的依赖注入如何释放连接？','FastAPI 的依赖注入如何覆盖测试依赖？']
                    for title,rating in zip(titles,['again','partial','confident']):
                        post=SourcePost(platform='web',source_id=title,body_text=title,fetched_at=datetime.now(timezone.utc))
                        qid=repo.approve(repo.add_candidate(post,title,source_answer='通过 Depends 声明依赖，由框架解析并注入接口。'),'Python、FastAPI 与异步编程',['FastAPI'])
                        session=service.create_session({'question_ids':[qid]});item=session['items'][0]
                        attempt=service.submit(session['id'],item['id'],'把公共逻辑作为依赖。')['attempt']
                        service.reflect(attempt['id'],rating)
                        with repo._connect() as conn:
                            conn.execute('UPDATE practice_attempts SET created_at=? WHERE id=?',((datetime.now(timezone.utc)-timedelta(days=4)).strftime('%Y-%m-%d %H:%M:%S'),attempt['id']))
                    page.reload()
                    page.locator('.practice-review-hint').wait_for()
                    assert client.get('/api/practice/review').json()['due_count']==2
                    assert client.get('/api/practice/summary').json()['sessions']==3
                    page.locator('.practice-review-details > summary').click()
                    assert '建议重点复习' in page.locator('.practice-review-groups').inner_text()
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    page.screenshot(path=str(output/f'practice-review-evidence-{name}.png'),full_page=True)
                    page.locator('.practice-review-priorities [data-review-session]').first.click()
                    page.locator('.practice-question-title').filter(has_text=titles[0]).wait_for()
                    page.locator('[data-practice-rating="confident"]').click()
                    page.wait_for_function("document.querySelector('.practice-review-heading p')?.textContent.includes('1 道到期')")
                    page.locator('#practice-review-start').click()
                    page.locator('#practice-answer').wait_for()
                    assert page.locator('.practice-question-title').inner_text()==titles[1]
                    assert page.locator('.practice-reference').count()==0
                    assert client.get('/api/practice/summary').json()['sessions']==4
                    page.locator('#practice-answer').fill('复习后的草稿')
                    page.reload();page.locator('#practice-answer').wait_for()
                    assert page.locator('#practice-answer').input_value()=='复习后的草稿'
                    page.locator('#practice-submit').click()
                    page.locator('.practice-reference').wait_for()
                    page.locator('[data-practice-rating="again"]').click()
                    page.wait_for_function("document.querySelector('.practice-review-heading p')?.textContent.includes('0 道到期')")
                    assert page.locator('#practice-review-start').is_disabled()
                    cid=client.post('/api/agent/conversations',json={}).json()['id']
                    result=client.post(f'/api/agent/conversations/{cid}/messages',json={'mode':'auto','content':'今天该复习什么'}).json()
                    assert result['mode']=='qa' and '记录' in result['answer']['answer']
                    assert not app.state.agent_service.repository.list_tasks(cid)
                    assert not errors,errors
                    page.screenshot(path=str(output/f'practice-review-done-{name}.png'),full_page=True)
                    print(json.dumps({'viewport':name,'evidence_self_assessment_due_revision_draft_agent':'passed','js_errors':errors}))
                    page.close()
            browser.close()


if __name__=='__main__':main()
