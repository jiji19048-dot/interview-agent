"""Validate dynamic taxonomy on disposable databases, without model/network access."""
import gc
import json
import os
from datetime import datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright


def main():
    output=Path('local-data/ui-preview');output.mkdir(parents=True,exist_ok=True)
    static=Path(__file__).resolve().parents[1]/'app'/'web'
    with TemporaryDirectory(prefix='taxonomy-ui-',ignore_cleanup_errors=True) as folder:
        os.environ['INTERVIEW_BANK_DATA']=folder
        from app.main import create_app
        from app.questions.repository import QuestionRepository
        from app.sources.contracts import SourcePost
        class NoModel:
            def answer(self,prompt):
                raise AssertionError('UI verification must not call a model')
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='msedge',headless=True)
            for name,viewport in [('desktop',{'width':1440,'height':1000}),('mobile',{'width':390,'height':844})]:
                root=Path(folder)/name
                repo=QuestionRepository(root/'questions.db')
                text='FastAPI 的依赖注入是什么？'
                post=SourcePost(platform='web',source_id=text,body_text=text,fetched_at=datetime.now(timezone.utc))
                qid=repo.approve(repo.add_candidate(post,text,source_answer='原始答案'),'Python、FastAPI 与异步编程',['FastAPI'])
                parent=next(c for c in repo.list_categories() if c['name']=='Python、FastAPI 与异步编程')
                with TestClient(create_app(root,model=NoModel())) as client:
                    page=browser.new_page(viewport=viewport)
                    errors=[]
                    page.on('pageerror',lambda error:errors.append(str(error)))
                    page.on('dialog',lambda d:d.accept())
                    def route(r):
                        url=urlsplit(r.request.url)
                        if url.path.startswith('/api/'):
                            response=client.request(r.request.method,url.path+('?' +url.query if url.query else ''),
                                content=r.request.post_data,headers={'Content-Type':'application/json'})
                            r.fulfill(status=response.status_code,body=response.content,content_type='application/json')
                        else:
                            relative=url.path.removeprefix('/static/') if url.path.startswith('/static/') else 'index.html'
                            r.fulfill(path=str(static/relative))
                    page.route('**/*',route)
                    page.goto('http://taxonomy.test/#questions')
                    page.locator('[data-question]').first.wait_for()
                    page.locator('#category-manage').click()
                    page.locator('#category-new').click()
                    page.locator('#category-name').fill('FastAPI')
                    page.locator('#category-parent').select_option(str(parent['id']))
                    page.locator('#category-aliases').fill('Fast API')
                    page.locator('#category-keywords').fill('依赖注入')
                    page.locator('#category-save').click()
                    page.wait_for_function("document.querySelector('#category-editor-title').textContent==='编辑分类' && !document.querySelector('#category-save').disabled")
                    cat=next(c for c in repo.list_categories() if c['name']=='FastAPI')
                    assert cat['parent_id']==parent['id']
                    assert repo.suggest_category('FastAPI 异步接口是什么？')['category_id']==cat['id']
                    page.screenshot(path=str(output/f'dynamic-taxonomy-{name}.png'),full_page=True)
                    assert page.locator('#category-dialog').evaluate('(d)=>d.scrollWidth<=d.clientWidth')
                    page.locator('#category-close').click()
                    page.locator(f'[data-question="{qid}"]').click()
                    page.locator('#question-category').select_option(str(cat['id']))
                    page.locator('#question-type').select_option('concept')
                    page.locator('#save-classification').click()
                    page.wait_for_function("!document.querySelector('#save-classification').disabled")
                    page.wait_for_function('id=>document.querySelector("#question-category").value===String(id)',arg=cat['id'])
                    assert repo.get_question(qid)['category_id']==cat['id']
                    page.locator('#category-filter').select_option(str(parent['id']))
                    page.wait_for_function('document.querySelectorAll("[data-question]").length===1')
                    page.locator('#type-filter').select_option('concept')
                    page.wait_for_function('document.querySelectorAll("[data-question]").length===1')
                    page.locator('#category-filter').select_option(str(cat['id']))
                    page.wait_for_function('document.querySelectorAll("[data-question]").length===1')
                    page.locator('#category-manage').click()
                    page.locator(f'[data-category-node="{cat["id"]}"]').click()
                    page.locator('#category-name').fill('FastAPI 开发')
                    page.locator('#category-save').click()
                    page.wait_for_function("!document.querySelector('#category-save').disabled")
                    assert repo.get_question(qid)['category']=='FastAPI 开发'
                    page.locator('#category-new').click()
                    page.locator('#category-name').fill('服务端框架')
                    page.locator('#category-save').click()
                    page.wait_for_function("!document.querySelector('#category-save').disabled")
                    target=next(c for c in repo.list_categories() if c['name']=='服务端框架')
                    page.locator(f'[data-category-node="{cat["id"]}"]').click()
                    page.locator('#category-danger > summary').click()
                    page.locator('#category-target').select_option(str(target['id']))
                    page.locator('#category-merge').click()
                    page.wait_for_function('id=>!document.querySelector(`[data-category-node="${id}"]`)',arg=cat['id'])
                    assert repo.get_question(qid)['category_id']==target['id']
                    assert page.locator('#category-filter').input_value()==''
                    page.locator('.taxonomy-more > summary').click()
                    page.locator('[data-category-undo]').first.click()
                    page.wait_for_function('id=>!!document.querySelector(`[data-category-node="${id}"]`)',arg=cat['id'])
                    assert repo.get_question(qid)['category_id']==cat['id']
                    assert repo.get_question(qid)['answer']=='原始答案'
                    assert not errors,errors
                    assert page.locator('#category-dialog').evaluate('(d)=>d.scrollWidth<=d.clientWidth')
                    print(json.dumps({'viewport':name,'create_rename_merge_undo':'passed','parent_and_type_filters':'passed','js_errors':errors}))
                    page.close()
                gc.collect()
            browser.close()


if __name__=='__main__':
    main()
