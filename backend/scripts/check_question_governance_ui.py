"""Exercise audit preview/apply/undo in a disposable DB, with no network or LLM."""

import gc
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright


def main():
    output = Path('local-data/ui-preview')
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='governance-ui-',ignore_cleanup_errors=True) as folder:
        os.environ['INTERVIEW_BANK_DATA'] = folder
        from app.main import create_app
        from app.questions.repository import QuestionRepository
        from app.sources.contracts import SourcePost

        class Model:
            def answer(self, prompt):
                raise AssertionError('UI validation must not call a model')

        root = Path(folder)
        repo = QuestionRepository(root / 'questions.db')
        ids = []
        for text in ('什么是依赖注入？', '请解释一下依赖注入的概念？', '这个怎么实现？',
                     '如何定位 FastAPI 服务高并发下的延迟升高？',
                     '什么是 <img src=x onerror=window.auditInjected=1> FastAPI？'):
            post = SourcePost(platform='web', source_id=text, body_text=text, fetched_at=datetime.now(timezone.utc))
            cid = repo.add_candidate(post, text, source_answer='原始答案，需要保留。')
            ids.append(repo.approve(cid, '待分类', []))
        repo.save_answer(ids[0], '人工整理的简洁答案', 'reviewed')
        static = Path(__file__).resolve().parents[1] / 'app' / 'web'
        with TestClient(create_app(root, model=Model())) as client:
            with sync_playwright() as p:
                browser = p.chromium.launch(channel='msedge', headless=True)
                for name, viewport in [('desktop', {'width':1440,'height':1000}), ('mobile', {'width':390,'height':844})]:
                    page = browser.new_page(viewport=viewport)
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('dialog', lambda d: d.accept('确认隔离与合并') if d.type == 'prompt' else d.accept())
                    auto_pause = [False]

                    def route(request_route):
                        request = request_route.request
                        url = urlsplit(request.url)
                        if url.path.startswith('/api/'):
                            if url.path.endswith('/continue') and auto_pause[0]:
                                auto_pause[0] = False
                                page.locator('#governance-pause').click()
                            response = client.request(request.method, url.path+('?' +url.query if url.query else ''),
                                                      content=request.post_data, headers={'Content-Type':'application/json'})
                            request_route.fulfill(status=response.status_code,body=response.content,content_type='application/json')
                        else:
                            relative = url.path.removeprefix('/static/') if url.path.startswith('/static/') else 'index.html'
                            target = static / relative
                            request_route.fulfill(path=str(target))

                    page.route('**/*', route)
                    page.goto('http://interview.test/#questions')
                    page.locator('[data-question]').first.wait_for()
                    page.locator('#question-governance').click()
                    assert page.locator('.governance-advanced').get_attribute('open') is None
                    if name == 'desktop':
                        page.locator('#governance-start').click()
                        page.wait_for_function("document.querySelector('#governance-progress-text').textContent.startsWith('检查完成')")
                        assert repo.get_question(ids[0])['assessment']['verdict']=='pass'
                        assert repo.get_question(ids[0])['answer']=='人工整理的简洁答案'
                        assert not page.locator(f'[data-audit-select="{ids[0]}"]').count()
                        page.locator(f'[data-audit-select="{ids[1]}"]').wait_for()
                        page.locator('.governance-details summary').first.click()
                        assert page.locator('.governance-comparison').count()==1
                        page.locator(f'[data-quality-action="keep"][data-quality-id="{ids[2]}"]').click()
                        page.wait_for_function("!document.querySelector('[data-audit-select=\"%s\"]')" % ids[2])
                        assert client.get('/api/quality/overview').json()['counts']['pending']==1
                        page.locator('#governance-select-all').click()
                        page.locator('#governance-apply').click()
                        page.wait_for_function("document.querySelector('#governance-progress-text').textContent.startsWith('处理完成')")
                        assert repo.get_question(ids[1]) is None
                        assert len(repo.get_question(ids[0])['sources'])==2
                        # Undo is tucked away under the advanced disclosure.
                        page.locator('.governance-advanced > summary').click()
                        page.locator('.governance-advanced details > summary').click()
                        page.locator('[data-audit-restore]').first.click()
                        page.wait_for_function("document.querySelectorAll('.governance-item').length===1")
                        assert repo.get_question(ids[1]) is not None
                        page.locator('.governance-advanced > summary').click()
                        # Cross-page selection keeps exclusions while navigating all results.
                        extras=[]
                        for number in range(55):
                            text=f'关注我领取第 {number} 份面试资料？'
                            post=SourcePost(platform='web',source_id=text,body_text=text,fetched_at=datetime.now(timezone.utc))
                            extras.append(repo.approve(repo.add_candidate(post,text,source_answer='原帖答案'),'待分类',[]))
                        auto_pause[0]=True
                        page.locator('#governance-start').click()
                        page.wait_for_function("document.querySelector('#governance-progress-text').textContent.includes('已暂停')")
                        page.locator('#governance-close').click()
                        page.locator('#question-governance').click()
                        page.locator('#governance-continue').click()
                        page.wait_for_function("document.querySelector('#governance-progress-text').textContent.startsWith('检查完成')")
                        page.locator('#governance-verdict').select_option('reject')
                        page.locator('#governance-select-all').click()
                        page.locator(f'[data-audit-select="{extras[0]}"]').uncheck()
                        page.locator('#governance-next').click()
                        page.wait_for_function("document.querySelector('#governance-page').textContent.includes('51')")
                        assert page.locator('#governance-selection').inner_text().startswith('已选择全部结果 54')
                        assert page.locator('[data-audit-select]:checked').count()==5
                        page.locator('#governance-keep').click()
                        page.wait_for_function("document.querySelector('#governance-progress-text').textContent.startsWith('处理完成')")
                        assert client.get('/api/quality/overview?verdict=reject').json()['filtered_total']==1
                        # A legacy report exposes one bulk pass action, without mixing in issues.
                        text='什么是 Redis？'
                        post=SourcePost(platform='web',source_id=text,body_text=text,fetched_at=datetime.now(timezone.utc))
                        legacy=repo.approve(repo.add_candidate(post,text,source_answer='原帖答案'),'待分类',[])
                        run=client.post('/api/quality/audits',json={'question_ids':[legacy],'auto_pass':False}).json()
                        client.post(f"/api/quality/audits/{run['id']}/continue",json={'limit':25})
                        page.locator('#governance-close').click()
                        page.locator('#question-governance').click()
                        page.locator('#governance-legacy-pass').click()
                        page.wait_for_function("document.querySelector('#governance-progress-text').textContent.startsWith('处理完成')")
                        assert repo.get_question(legacy)['assessment']['verdict']=='pass'
                        page.locator('#governance-verdict').select_option('issues')
                    assert page.evaluate('window.auditInjected') is None
                    assert page.locator('#governance-items img').count()==0
                    assert page.locator('#governance-dialog').evaluate('(d) => d.scrollWidth <= d.clientWidth')
                    page.screenshot(path=str(output/f'governance-{name}.png'),full_page=True)
                    assert not errors, errors
                    print(json.dumps({'viewport':name,'scan':'passed','apply_undo':'passed' if name=='desktop' else 'desktop-covered',
                                      'escaped_source':'passed','js_errors':errors,'overflow':False}))
                    page.close()
                browser.close()
        gc.collect()


if __name__ == '__main__':
    main()
