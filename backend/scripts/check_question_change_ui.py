"""Offline single-question approval flow; no model/site access or formal data."""
import json
import os
from datetime import datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright


def main():
    static=Path(__file__).resolve().parents[1]/'app/web'
    output=Path('local-data/ui-preview');output.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix='question-changes-',ignore_cleanup_errors=True) as folder:
        os.environ['INTERVIEW_BANK_DATA']=folder
        os.environ['DEEPSEEK_API_KEY']='';os.environ['INTERVIEW_BANK_API_KEY']=''
        from app.main import create_app
        from app.sources.contracts import SourcePost
        with sync_playwright() as pw:
            browser=pw.chromium.launch(channel='msedge',headless=True)
            for name,width,height in [('desktop',1440,1000),('mobile',390,844)]:
                app=create_app(Path(folder)/name,seed_defaults=False);repo=app.state.agent_executor.questions
                post=SourcePost(platform='web',source_id='fixture',body_text='Redis RDB是什么？',fetched_at=datetime.now(timezone.utc))
                qid=repo.approve(repo.add_candidate(post,'Redis RDB是什么？',source_answer='原始答案：通过快照保存数据。'),'数据库、缓存与搜索',['Redis'])
                other=repo.approve(repo.add_candidate(post,'Redis AOF是什么？',source_answer='记录写操作。'),'数据库、缓存与搜索',['Redis'])
                with TestClient(app) as client:
                    page=browser.new_page(viewport={'width':width,'height':height})
                    errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
                    delayed=[];delay_answer=[False]
                    def route(r):
                        url=urlsplit(r.request.url)
                        if url.path.startswith('/api/'):
                            if delay_answer[0] and url.path==f'/api/questions/{qid}/answer':
                                delayed.append(r);return
                            response=client.request(r.request.method,url.path+('?' +url.query if url.query else ''),
                                content=r.request.post_data,headers={k:v for k,v in r.request.headers.items() if k.lower() in {'content-type','x-question-approval'}})
                            r.fulfill(status=response.status_code,body=response.content,content_type='application/json')
                        else:
                            relative=url.path.removeprefix('/static/') if url.path.startswith('/static/') else 'index.html'
                            r.fulfill(path=str(static/relative))
                    page.route('**/*',route);page.goto('http://changes.test/#questions')
                    page.locator(f'[data-question="{qid}"]').click()
                    page.locator('#answer-editor').fill('新的简洁答案。')
                    page.locator('#save-answer').click()
                    preview=page.locator('#question-change-preview');preview.wait_for()
                    assert repo.get_question(qid)['answer']!='新的简洁答案。'
                    assert '新的简洁答案。' in preview.inner_text()
                    page.locator('#answer-editor').fill('又改了一下。')
                    assert preview.locator('[data-change-confirm]').is_disabled()
                    preview.locator('[data-change-cancel]').click();preview.wait_for(state='detached')
                    assert repo.get_question(qid)['answer']!='又改了一下。'
                    page.locator('#save-answer').click();preview.wait_for()
                    page.screenshot(path=str(output/f'question-change-{name}.png'),full_page=True)
                    with page.expect_response(f'**/questions/{qid}/answer') as response:
                        preview.locator('[data-change-confirm]').click()
                    assert response.value.status==200,response.value.text()
                    page.wait_for_function("!document.getElementById('question-change-preview')")
                    assert repo.get_question(qid)['answer']=='又改了一下。'
                    # A late successful save must not erase another question's draft.
                    page.locator('#answer-editor').fill('迟到的保存。')
                    page.locator('#save-answer').click();preview.wait_for()
                    delay_answer[0]=True
                    preview.locator('[data-change-confirm]').click()
                    page.wait_for_timeout(100)
                    assert delayed
                    page.locator(f'[data-question="{other}"]').click()
                    page.locator('#answer-editor').fill('另一道题的未保存编辑')
                    held=delayed.pop()
                    response=client.put(f'/api/questions/{qid}/answer',content=held.request.post_data,
                        headers={k:v for k,v in held.request.headers.items() if k.lower() in {'content-type','x-question-approval'}})
                    held.fulfill(status=response.status_code,body=response.content,content_type='application/json')
                    page.wait_for_timeout(150)
                    assert page.locator('#answer-editor').input_value()=='另一道题的未保存编辑'
                    delay_answer[0]=False
                    page.locator(f'[data-question="{qid}"]').click()
                    # Expired previews can still be dismissed to prepare a new one.
                    page.locator('#delete-question').click();preview.wait_for()
                    with repo._connect() as db:
                        db.execute("UPDATE question_change_requests SET expires_at=0 WHERE status='pending'")
                    preview.locator('[data-change-cancel]').click();preview.wait_for(state='detached')
                    assert repo.get_question(qid)
                    page.locator('#delete-question').click();preview.wait_for()
                    with page.expect_response(f'**/questions/{qid}') as response:
                        preview.locator('[data-change-confirm]').click()
                    assert response.value.status==200,response.value.text()
                    page.wait_for_function("document.getElementById('question-detail')?.textContent==='选择一道题目'")
                    assert repo.get_question(qid) is None
                    with repo._connect() as db:
                        assert db.execute("SELECT COUNT(*) FROM question_change_audit WHERE kind='applied'").fetchone()[0]==3
                    assert not errors,errors
                    print(json.dumps({'viewport':name,'preview_cancel_edit_save_delete':'passed','js_errors':errors}))
                    page.close()
            browser.close()


if __name__=='__main__':main()
