"""Disposable end-to-end practice, no live model or site requests."""
import json
import os
from datetime import datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright


def main():
    static=Path(__file__).resolve().parents[1]/'app'/'web'
    output=Path('local-data/ui-preview');output.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix='practice-ui-',ignore_cleanup_errors=True) as folder:
        os.environ['INTERVIEW_BANK_DATA']=folder
        from app.main import create_app
        from app.questions.repository import QuestionRepository
        from app.sources.contracts import SourcePost
        class Model:
            calls=0
            def answer(self,prompt):
                self.calls+=1
                assert '简洁易懂' in prompt
                return json.dumps({'summary':'基本方向正确。','covered':['公共逻辑复用'],'missing':['资源释放'],'suggestion':'再补充依赖释放时机。'},ensure_ascii=False)
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='msedge',headless=True)
            for name,viewport in [('desktop',{'width':1440,'height':1000}),('mobile',{'width':390,'height':844})]:
                root=Path(folder)/name;repo=QuestionRepository(root/'questions.db');model=Model()
                for title in ('FastAPI 的依赖注入是什么？','FastAPI 的依赖缓存如何工作？'):
                    post=SourcePost(platform='web',source_id=title,body_text=title,fetched_at=datetime.now(timezone.utc))
                    repo.approve(repo.add_candidate(post,title,source_answer='通过 Depends 声明依赖，由框架解析并注入接口。'),'Python、FastAPI 与异步编程',['FastAPI'])
                with TestClient(create_app(root,model=model)) as client:
                    page=browser.new_page(viewport=viewport);errors=[]
                    page.on('pageerror',lambda error:errors.append(str(error)))
                    def route(r):
                        url=urlsplit(r.request.url)
                        if url.path.startswith('/api/'):
                            result=client.request(r.request.method,url.path+('?' +url.query if url.query else ''),
                                content=r.request.post_data,headers={'Content-Type':'application/json'})
                            r.fulfill(status=result.status_code,body=result.content,content_type='application/json')
                        else:r.fulfill(path=str(static/(url.path.removeprefix('/static/') if url.path.startswith('/static/') else 'index.html')))
                    page.route('**/*',route)
                    page.goto('http://practice.test/#practice')
                    page.locator('#practice-point option[value="dependency-injection"]').wait_for(state='attached')
                    page.locator('#practice-point').select_option('dependency-injection')
                    page.locator('#practice-create').click()
                    page.locator('#practice-answer').wait_for()
                    assert page.locator('.practice-reference').count()==0
                    page.locator('#practice-answer').fill('把公共逻辑声明成依赖，让接口复用。')
                    page.reload()
                    page.locator('#practice-answer').wait_for()
                    assert page.locator('#practice-answer').input_value()=='把公共逻辑声明成依赖，让接口复用。'
                    assert model.calls==0
                    page.screenshot(path=str(output/f'practice-answer-{name}.png'),full_page=True)
                    page.locator('#practice-submit').click()
                    page.locator('.practice-reference').wait_for()
                    assert model.calls==0
                    page.locator('[data-practice-rating="partial"]').click()
                    page.locator('[data-practice-rating="partial"][aria-pressed="true"]').wait_for()
                    page.locator('#practice-evaluate').click()
                    page.wait_for_function("document.querySelector('#practice-feedback')?.textContent.includes('基本方向正确')")
                    assert model.calls==1
                    page.screenshot(path=str(output/f'practice-feedback-{name}.png'),full_page=True)
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    page.locator('#practice-continue').click()
                    page.locator('#practice-answer').fill('第二题的草稿')
                    second_title=page.locator('.practice-question-title').inner_text()
                    page.reload();page.locator('#practice-answer').wait_for()
                    assert page.locator('.practice-question-title').inner_text()==second_title
                    assert page.locator('#practice-answer').input_value()=='第二题的草稿'
                    page.locator('#practice-reveal').click()
                    page.locator('.practice-reference').wait_for()
                    page.locator('#practice-give-up').click()
                    page.wait_for_function("document.querySelector('.practice-answer-saved')?.textContent.includes('暂时不会')")
                    summary=client.get('/api/practice/summary').json()
                    assert summary['answers']==2 and summary['blind_answers']==1 and summary['reference_first']==1
                    page.locator('.practice-history > summary').click()
                    page.locator('[data-practice-session]').first.click()
                    page.locator('.practice-answer-saved').wait_for()
                    assert client.get('/api/practice/summary').json()['answers']==2
                    page.locator('[data-view="questions"]').click()
                    page.locator('[data-question]').first.click()
                    page.locator('#practice-question').click()
                    page.locator('#practice-answer').wait_for()
                    assert page.locator('.practice-reference').count()==0
                    page.locator('[data-view="knowledge"]').click()
                    page.locator('[data-knowledge="dependency-injection"]').click()
                    page.locator('#knowledge-practice').click()
                    page.locator('#practice-answer').wait_for()
                    assert page.locator('.practice-reference').count()==0
                    assert model.calls==1 and not errors,errors
                    print(json.dumps({'viewport':name,'draft_submit_reflect_feedback_history_entrypoints':'passed','mock_model_calls':model.calls,'js_errors':errors}))
                    page.close()
            browser.close()


if __name__=='__main__':main()
