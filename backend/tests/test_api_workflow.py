import asyncio
from threading import Event

from fastapi.testclient import TestClient

from app.main import create_app as _create_app


def create_app(*args, **kwargs):
    kwargs.setdefault("automatic_publication", False)
    return _create_app(*args, **kwargs)


def approve_change(client,question_id,action,**params):
    from uuid import uuid4
    preview=client.post(f'/api/questions/{question_id}/change-requests',
        json={'action':action,'request_id':uuid4().hex,**params})
    assert preview.status_code==200,preview.text
    p=preview.json()
    result=client.post(f"/api/question-changes/{p['id']}/decision",json={
        'decision':'approve','scope_hash':p['scope_hash'],'request_id':uuid4().hex})
    assert result.status_code==200,result.text
    return {'X-Question-Approval':p['id']}


def test_upload_review_answer_and_media_preview(tmp_path):
    client = TestClient(create_app(tmp_path, ocr=lambda _: "1. 什么是 RAG？"))

    uploaded = client.post(
        "/api/uploads",
        files={"file": ("interview.png", b"image bytes", "image/png")},
    )
    assert uploaded.status_code == 200
    candidate_id = uploaded.json()["candidate_ids"][0]

    candidate = client.get(f"/api/candidates/{candidate_id}").json()
    assert candidate["original_text"] == "什么是 RAG？"
    assert client.get(f"/api/media/{uploaded.json()['sha256']}").content == b"image bytes"

    approved = client.post(
        f"/api/candidates/{candidate_id}/approve",
        json={"category": "RAG、检索与知识库", "tags": ["RAG", "检索"]},
    )
    assert approved.status_code == 200
    question_id = approved.json()["question_id"]
    assert len(client.get("/api/questions", params={"query": "RAG"}).json()) == 1

    edited = client.put(
        f"/api/questions/{question_id}/answer",
        json={"text": "检索增强生成。", "status": "reviewed"},
        headers=approve_change(client,question_id,'answer_overwrite',text='检索增强生成。',status='reviewed'),
    )
    assert edited.status_code == 200
    assert client.get(f"/api/questions/{question_id}").json()["answer"] == "检索增强生成。"


def test_search_and_answer_generation_use_configured_model(tmp_path):
    class Model:
        def answer(self, prompt):
            return "模型回答 [1]" if "证据：" in prompt else "答案草稿"

    client = TestClient(create_app(tmp_path, ocr=lambda _: "什么是 RAG？", model=Model()))
    candidate_id = client.post(
        "/api/uploads", files={"file": ("notes.png", b"image", "image/png")}
    ).json()["candidate_ids"][0]
    question_id = client.post(
        f"/api/candidates/{candidate_id}/approve",
        json={"category": "RAG", "tags": ["RAG"]},
    ).json()["question_id"]

    assert client.post(f"/api/questions/{question_id}/generate-answer").json()["status"] == "ai_draft"
    assert client.get("/api/search", params={"query": "RAG"}).json()[0]["kind"] == "question"
    asked = client.post("/api/ask", json={"query": "RAG 是什么"}).json()
    assert asked["answer"] == "模型回答 [1]"
    assert asked["citations"]


def test_question_delete_removes_it_from_library_and_rag(tmp_path):
    client = TestClient(create_app(tmp_path, ocr=lambda _: "什么是 RAG？"))
    candidate_id = client.post(
        "/api/uploads", files={"file": ("notes.png", b"image", "image/png")}
    ).json()["candidate_ids"][0]
    question_id = client.post(
        f"/api/candidates/{candidate_id}/approve",
        json={"category": "RAG", "tags": ["RAG"]},
    ).json()["question_id"]

    approval=approve_change(client,question_id,'delete')
    deleted = client.delete(f"/api/questions/{question_id}",headers=approval)

    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}
    assert client.get(f"/api/questions/{question_id}").status_code == 404
    assert client.get("/api/questions").json() == []
    assert all(
        result["kind"] != "question"
        for result in client.get("/api/search", params={"query": "RAG"}).json()
    )
    assert client.delete(f"/api/questions/{question_id}",headers=approval).json()=={'deleted':True}


def test_homepage_serves_the_web_app(tmp_path):
    client = TestClient(create_app(tmp_path))

    response = client.get("/")

    assert response.status_code == 200
    assert "面试题库" in response.text


def test_link_import_uses_browser_page_and_creates_candidate(tmp_path):
    async def browser_probe(url):
        return {
            "title": "Agent 面试题 - 抖音", "url": url,
            "text": "面试原题：Agent 如何调用工具？", "images": [],
        }

    client = TestClient(create_app(tmp_path, browser_probe=browser_probe))

    response = client.post("/api/import-link", json={"url": "https://www.douyin.com/note/123"})

    assert response.status_code == 200
    assert response.json()["candidate_count"] == 1
    assert client.get("/api/candidates").json()[0]["platform"] == "douyin"


def test_link_import_rejects_private_address(tmp_path):
    client = TestClient(create_app(tmp_path))

    response = client.post("/api/import-link", json={"url": "http://127.0.0.1/page"})

    assert response.status_code == 422


def test_batch_link_import_reports_each_result_without_stopping(tmp_path):
    async def browser_probe(url):
        if url.endswith("/broken"):
            raise RuntimeError("抖音要求重新登录")
        return {
            "title": "Agent 面试题", "url": url,
            "text": "Agent 如何调用工具？", "images": [],
        }

    client = TestClient(create_app(tmp_path, browser_probe=browser_probe))
    response = client.post("/api/import-links", json={"urls": [
        "https://www.douyin.com/note/123",
        "https://www.douyin.com/note/broken",
        "http://127.0.0.1/page",
    ]})

    assert response.status_code == 200
    results = response.json()["results"]
    assert [item["status"] for item in results] == ["captured", "failed", "failed"]
    assert results[0]["candidate_count"] == 1
    assert results[1]["reason"] == "抖音要求重新登录"
    assert "public" in results[2]["reason"]
    assert len(client.get("/api/candidates").json()) == 1


def test_link_import_reports_blocked_and_empty_page_reasons(tmp_path):
    async def browser_probe(url):
        if url.endswith("/blocked"):
            return {"title": "安全验证", "url": url, "text": "", "images": []}
        return {"title": "分享页", "url": url, "text": "只有简介", "images": []}

    client = TestClient(create_app(tmp_path, browser_probe=browser_probe))
    blocked = client.post("/api/import-link", json={"url": "https://www.douyin.com/note/blocked"})
    lead = client.post("/api/import-link", json={"url": "https://www.douyin.com/note/empty"})

    assert blocked.json()["status"] == "blocked"
    assert blocked.json()["reason"] == "安全验证"
    assert lead.json()["status"] == "lead"
    assert lead.json()["reason"]
    assert client.get("/api/candidates").json() == []


def test_repeated_link_import_reports_existing_question(tmp_path):
    async def browser_probe(url):
        return {"title": "Agent 真题", "url": url, "text": "什么是 Agent？", "images": []}

    client = TestClient(create_app(tmp_path, browser_probe=browser_probe))
    url = "https://www.douyin.com/note/123"
    first = client.post("/api/import-link", json={"url": url}).json()
    repeated = client.post("/api/import-link", json={"url": url}).json()

    assert first["candidate_count"] == 1
    assert repeated["status"] == "duplicate"
    assert repeated["candidate_count"] == 0
    assert repeated["skipped_count"] == 1


def test_homepage_has_link_import_form(tmp_path):
    client = TestClient(create_app(tmp_path))

    page = client.get("/").text

    assert 'id="link-form"' in page
    assert 'id="link-input"' in page
    assert 'id="link-results"' in page


def test_rejected_candidate_leaves_inbox_but_keeps_audit_record(tmp_path):
    client = TestClient(create_app(tmp_path, ocr=lambda _: "错误识别的问题？"))
    candidate_id = client.post(
        "/api/uploads", files={"file": ("image.png", b"image bytes", "image/png")}
    ).json()["candidate_ids"][0]

    response = client.post(f"/api/candidates/{candidate_id}/reject")

    assert response.status_code == 200
    assert client.get("/api/candidates").json() == []
    assert client.get(f"/api/candidates/{candidate_id}").json()["status"] == "rejected"

    repeated = client.post(
        "/api/uploads", files={"file": ("image.png", b"image bytes", "image/png")}
    ).json()
    assert repeated["candidate_count"] == 0
    assert repeated["skipped_count"] == 1

    restored = client.post(f"/api/candidates/{candidate_id}/restore")
    assert restored.status_code == 200
    assert client.get("/api/candidates").json()[0]["id"] == candidate_id


def test_answer_generation_surfaces_model_api_failure(tmp_path):
    class Model:
        def answer(self, prompt):
            raise RuntimeError("Model API rate limit (429)")

    client = TestClient(create_app(tmp_path, ocr=lambda _: "什么是 RAG？", model=Model()))
    candidate_id = client.post(
        "/api/uploads", files={"file": ("image.png", b"image bytes", "image/png")}
    ).json()["candidate_ids"][0]
    question_id = client.post(
        f"/api/candidates/{candidate_id}/approve", json={"category": "RAG", "tags": ["RAG"]}
    ).json()["question_id"]

    response = client.post(f"/api/questions/{question_id}/generate-answer")

    assert response.status_code == 503
    assert "rate limit" in response.json()["detail"]


def test_source_answer_is_visible_and_can_be_formatted_without_generation(tmp_path):
    class NeverCallModel:
        def answer(self, prompt):
            raise AssertionError("Existing source answer should not use the model")

    client = TestClient(create_app(
        tmp_path,
        ocr=lambda _: "什么是 RAG？\n答案：先检索。  1. 召回  2. 生成",
        model=NeverCallModel(),
    ))
    candidate_id = client.post(
        "/api/uploads", files={"file": ("image.png", b"image bytes", "image/png")}
    ).json()["candidate_ids"][0]
    candidate = client.get(f"/api/candidates/{candidate_id}").json()
    assert candidate["source_answer"] == "先检索。  1. 召回  2. 生成"

    question_id = client.post(
        f"/api/candidates/{candidate_id}/approve", json={"category": "RAG", "tags": ["RAG"]}
    ).json()["question_id"]
    question = client.get(f"/api/questions/{question_id}").json()
    assert question["answer_status"] == "source_original"
    assert client.post(f"/api/questions/{question_id}/generate-answer").status_code == 409

    formatted = client.post(f"/api/questions/{question_id}/format-source-answer")
    assert formatted.status_code == 200
    assert formatted.json()["answer"] == "先检索。\n1. 召回\n2. 生成"
    assert client.get(f"/api/questions/{question_id}").json()["source_answer_raw"] == candidate["source_answer"]


def test_candidate_generation_retry_after_model_failure(tmp_path):
    class FlakyModel:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporary model failure")
            return "Retry draft"

    model = FlakyModel()
    client = TestClient(create_app(tmp_path, ocr=lambda _: "什么是 MCP？", model=model))
    candidate_id = client.post(
        "/api/uploads", files={"file": ("image.png", b"image bytes", "image/png")}
    ).json()["candidate_ids"][0]
    assert client.get(f"/api/candidates/{candidate_id}").json()["answer_error"] == "temporary model failure"

    retried = client.post(f"/api/candidates/{candidate_id}/generate-answer")
    assert retried.status_code == 200
    assert retried.json()["answer"] == "Retry draft"
    assert client.get(f"/api/candidates/{candidate_id}").json()["answer_error"] is None


def test_import_link_sends_response_before_slow_auto_draft_finishes(tmp_path):
    started = Event()
    release = Event()

    class SlowModel:
        def answer(self, prompt):
            started.set()
            assert release.wait(5)
            return "Draft after response"

    async def browser_probe(url):
        return {"title": "RAG", "url": url, "text": "什么是 RAG？", "images": []}

    app = create_app(tmp_path, model=SlowModel(), browser_probe=browser_probe)
    sent = asyncio.Event()
    messages = []

    async def receive():
        return {"type": "http.request", "body": b'{"url":"https://www.douyin.com/note/123"}', "more_body": False}

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            sent.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "method": "POST",
        "path": "/api/import-link", "raw_path": b"/api/import-link", "root_path": "",
        "query_string": b"", "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1), "server": ("testserver", 80), "scheme": "http",
    }

    async def run():
        task = asyncio.create_task(app(scope, receive, send))
        try:
            await asyncio.wait_for(sent.wait(), 2)
            assert messages[0]["status"] == 200
            assert not started.is_set() or not release.is_set()
        finally:
            release.set()
            await asyncio.wait_for(task, 5)

    asyncio.run(run())


def test_opening_pending_inbox_triggers_answer_backfill(tmp_path):
    from datetime import datetime, timezone

    from app.questions.repository import QuestionRepository
    from app.sources.contracts import SourcePost

    repository = QuestionRepository(tmp_path / "questions.db")
    repository.add_candidate(
        SourcePost(
            platform="nowcoder", source_id="old-pending", body_text="什么是 RAG？",
            fetched_at=datetime.now(timezone.utc),
        ),
        "什么是 RAG？",
    )

    class Model:
        def answer(self, prompt):
            return "简短答案"

    client = TestClient(create_app(tmp_path, model=Model()))

    response = client.get("/api/candidates")

    assert response.status_code == 200
    assert client.get("/api/candidates").json()[0]["answer_draft"] == "简短答案"
