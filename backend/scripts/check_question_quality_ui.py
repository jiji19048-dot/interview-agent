"""Exercise the real UI against temporary API data; never write to the user's bank."""

import json
import gc
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright


def main():
    output = Path("local-data/ui-preview")
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="interview-quality-ui-") as temporary:
        os.environ["INTERVIEW_BANK_DATA"] = temporary
        from app.main import create_app
        from app.processing.documents import DocumentProcessor
        from app.processing.publication import AutoPublicationService
        from app.processing.storage import MediaStore
        from app.questions.repository import QuestionRepository
        from app.sources.contracts import SourcePost

        class Model:
            def answer(self, prompt):
                raise AssertionError("UI verification must not call a model")

        root = Path(temporary)
        repo = QuestionRepository(root / "questions.db")
        processor = DocumentProcessor(repo, MediaStore(root / "media"))
        publication = AutoPublicationService(repo, processor)
        for text in ("FastAPI 的依赖注入有什么作用？", "RDB 与 AOF 有什么区别？",
                     "如何定位 Python 服务高并发下的延迟升高？", "这个怎么实现？"):
            post = SourcePost(platform="web", source_id=text, body_text=text,
                              fetched_at=datetime.now(timezone.utc))
            cid=repo.add_candidate(post,text,source_answer="原帖简洁答案")
            if text.startswith('如何定位'):
                # Reproduce an older question with no persisted difficulty.
                repo.approve(cid,'历史分类',[])
            else:
                publication.publish_candidates([cid])
        assert len(repo.list_questions()) == 3
        client = TestClient(create_app(root, model=Model(),seed_defaults=True))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
            for label, viewport in (("desktop", {"width": 1440, "height": 1000}),
                                    ("mobile", {"width": 390, "height": 844})):
                page = browser.new_page(viewport=viewport)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))

                def api(route):
                    request = route.request
                    url = urlsplit(request.url)
                    response = client.request(request.method, url.path + (f"?{url.query}" if url.query else ""),
                                              content=request.post_data, headers={"Content-Type": "application/json"})
                    route.fulfill(status=response.status_code, body=response.content,
                                  content_type="application/json")

                page.route("**/api/**", api)
                page.goto("http://127.0.0.1:8765/#questions")
                page.locator("[data-question]").first.wait_for()
                for difficulty in ("basic", "advanced", "expert", "unknown"):
                    page.locator("#difficulty-filter").select_option(difficulty)
                    expected = len(repo.list_questions(difficulty=difficulty))
                    page.wait_for_function("count => document.querySelectorAll('[data-question]').length === count", arg=expected)
                    assert expected == (0 if difficulty == "unknown" else 1)
                page.locator("#difficulty-filter").select_option("basic")
                page.locator("[data-question]").first.click()
                page.locator("#question-difficulty").wait_for()
                assert "检查通过" in page.locator("#question-detail").inner_text()
                page.screenshot(path=str(output / f"question-quality-{label}.png"), full_page=True)
                if label == "desktop":
                    page.locator("#question-difficulty").select_option("expert")
                    page.locator("#question-difficulty-reason").fill("人工确认工程场景难度")
                    page.locator("#save-difficulty").click()
                    page.wait_for_function("document.querySelector('#question-detail').textContent.includes('人工修正')")
                    # Reset only the isolated fixture for the next viewport.
                    qid = next(q["id"] for q in repo.list_questions() if "依赖注入" in q["title"])
                    repo.update_question_difficulty(qid, "basic", "恢复界面验证样例")
                page.locator('.nav button[data-view="inbox"]').click()
                page.locator("[data-candidate]").first.click()
                page.locator("#candidate-recheck").wait_for()
                assert "自动入库已拦截" in page.locator("#candidate-detail").inner_text()
                page.screenshot(path=str(output / f"candidate-quality-{label}.png"), full_page=True)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert not errors, errors
                print(json.dumps({"viewport": label, "difficulty_filters": "passed", "quality_reason": "visible",
                                  "js_errors": errors, "overflow": False}, ensure_ascii=False))
                page.close()
            browser.close()
        client.close()
        gc.collect()


if __name__ == "__main__":
    main()
