"""Exercise the knowledge page against a disposable DB; no external requests/model."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright


def main():
    static = Path(__file__).resolve().parents[1]/'app'/'web'
    output = Path('local-data/ui-preview'); output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='knowledge-ui-', ignore_cleanup_errors=True) as folder:
        os.environ['INTERVIEW_BANK_DATA'] = folder
        from app.main import create_app
        from app.questions.repository import QuestionRepository
        from app.sources.contracts import SourcePost
        root = Path(folder)/'app'
        repo = QuestionRepository(root/'questions.db')
        title = 'FastAPI 的 Depends 依赖注入如何工作？'
        post = SourcePost(platform='web', source_id='test', title='原始面经', canonical_url='https://example.com/evidence',
                          body_text=title, fetched_at=datetime.now(timezone.utc))
        qid = repo.approve(repo.add_candidate(post,title,source_answer='通过 Depends 声明依赖。'),
                           'Python、FastAPI 与异步编程', ['FastAPI'])
        class NoModel:
            def answer(self, prompt):
                raise AssertionError('UI check must not call any model')
        with TestClient(create_app(root, model=NoModel())) as client, sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='msedge', headless=True)
            for name, viewport in [('desktop',{'width':1440,'height':1000}), ('mobile',{'width':390,'height':844})]:
                page = browser.new_page(viewport=viewport)
                errors = []; writes = []
                page.on('pageerror', lambda error:errors.append(str(error)))
                def route(r):
                    url = urlsplit(r.request.url)
                    if url.path.startswith('/api/'):
                        if r.request.method != 'GET':
                            writes.append(url.path)
                        result = client.request(r.request.method, url.path+('?' + url.query if url.query else ''),
                                                content=r.request.post_data, headers={'Content-Type':'application/json'})
                        r.fulfill(status=result.status_code,body=result.content,content_type='application/json')
                    else:
                        r.fulfill(path=str(static/(url.path.removeprefix('/static/') if url.path.startswith('/static/') else 'index.html')))
                page.route('**/*',route)
                page.goto('http://knowledge.test/#knowledge')
                page.locator('#knowledge-topic').wait_for()
                page.locator('.knowledge-map-shell').wait_for()
                page.locator('.knowledge-directory-toggle').wait_for()
                page.locator('#knowledge-detail-drawer').wait_for()
                page.locator('#knowledge-show-questions').wait_for()
                page.locator('#knowledge-show-sources').wait_for()
                assert page.locator('#knowledge-graph .knowledge-node.question').count()==0
                assert page.locator('#knowledge-graph .knowledge-node.source').count()==0
                assert page.locator('#knowledge-topic').input_value() == 'fastapi'
                page.locator('#knowledge-commandbar').wait_for()
                page.locator('#knowledge-canvas').wait_for()
                page.locator('#knowledge-detail').wait_for()
                assert page.locator('.knowledge-mode-button[data-mode="focus"]').count()==1
                page.locator('[data-knowledge="dependency-injection"]').click()
                page.locator('#knowledge-detail h2').filter(has_text='依赖注入').wait_for()
                page.locator('#knowledge-graph svg').wait_for()
                canvas_box = page.locator('#knowledge-canvas').bounding_box()
                drawer_box = page.locator('#knowledge-detail-drawer').bounding_box()
                assert canvas_box and drawer_box
                horizontal_overlap = min(canvas_box['x'] + canvas_box['width'], drawer_box['x'] + drawer_box['width']) - max(canvas_box['x'], drawer_box['x'])
                vertical_overlap = min(canvas_box['y'] + canvas_box['height'], drawer_box['y'] + drawer_box['height']) - max(canvas_box['y'], drawer_box['y'])
                assert horizontal_overlap <= 0 or vertical_overlap <= 0, '详情面板与图谱画布发生重叠'
                assert page.locator('#knowledge-graph .knowledge-node').count() > 0
                assert page.locator('.knowledge-legend-item').count() >= 4
                page.locator('#knowledge-detail-close').click()
                assert page.locator('#knowledge-detail-drawer').get_attribute('hidden') == ''
                page.locator('[data-knowledge="dependency-injection"]').click()
                page.locator('#knowledge-detail-drawer').wait_for()
                page.locator('#knowledge-show-questions').check()
                assert page.locator('#knowledge-graph .knowledge-node.question').count() == 1
                page.locator('#knowledge-show-sources').check()
                assert page.locator('[data-knowledge-question]').count()==1
                page.locator('#knowledge-hops').select_option('2')
                page.locator('[data-graph-node="source:1"]').wait_for()
                page.locator('.knowledge-evidence > summary').click()
                assert 'title-rule-v1' in page.locator('.knowledge-evidence').inner_text()
                page.locator('.knowledge-evidence > summary').click()
                page.screenshot(path=str(output/f'knowledge-{name}.png'), full_page=True)
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'horizontal page overflow'
                page.locator('[data-knowledge-question]').click()
                page.locator('#answer-editor').wait_for()
                assert page.locator('#answer-editor').input_value()=='通过 Depends 声明依赖。'
                page.locator('[data-question-point="dependency-injection"]').click()
                page.locator('#knowledge-detail h2').filter(has_text='依赖注入').wait_for()
                page.locator('#knowledge-status').select_option('missing')
                assert page.locator('[data-knowledge="dependency-injection"]').count()==0
                page.locator('#knowledge-status').select_option('')
                page.locator('#knowledge-filter').fill('Depends')
                assert page.locator('[data-knowledge]').count()==1
                page.locator('#knowledge-topic').select_option('agent')
                page.locator('#knowledge-detail h2').filter(has_text='Agent 架构与状态').wait_for()
                assert 'AGENT' in page.locator('#knowledge-domain-label').inner_text()
                page.locator('#knowledge-topic').select_option('fastapi')
                page.locator('#knowledge-detail h2').filter(has_text='路由与请求参数').wait_for()
                assert 'FASTAPI' in page.locator('#knowledge-domain-label').inner_text()
                assert not errors, errors
                assert not writes, writes
                print(json.dumps({'viewport':name,'navigation_graph_sources_question_roundtrip':'passed','js_errors':errors,'writes':writes}))
                page.close()
            browser.close()


if __name__ == '__main__':
    main()
