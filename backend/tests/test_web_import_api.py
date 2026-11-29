from datetime import datetime, timezone

from fastapi.testclient import TestClient

import app.main as main_module
from app.main import create_app
from app.sources.contracts import SourcePost


def test_feishu_wiki_link_imports_questions_and_source_answers(tmp_path, monkeypatch):
    url = "https://example.feishu.cn/wiki/example"

    def fetch(address):
        assert address == url
        return SourcePost(
            platform="web", source_id="feishu-page", canonical_url=url,
            title="多 Agent、Workflow 与规划（46 题）",
            body_text="1. 什么是多 Agent？\n答案：多个 Agent 协作。\n2. Workflow 如何编排？\n答案：按步骤连接任务。",
            fetched_at=datetime.now(timezone.utc), content_kind="question_list",
        )

    monkeypatch.setattr(main_module, "fetch_web_post", fetch, raising=False)
    client = TestClient(create_app(tmp_path))

    response = client.post("/api/import-link", json={"url": url})

    assert response.status_code == 200
    assert response.json()["candidate_count"] == 2
    questions = client.get("/api/questions").json()
    assert len(questions) == 2
    assert all(question["answer_status"] == "source_original" for question in questions)
    assert all(question["sources"][0]["source_url"] == url for question in questions)


def test_public_article_link_uses_general_web_import(tmp_path, monkeypatch):
    url = "https://example.com/interview-questions"

    def fetch(address):
        return SourcePost(
            platform="web", source_id="article-one", canonical_url=address,
            title="面试题", body_text="什么是 RAG？",
            fetched_at=datetime.now(timezone.utc), content_kind="question_list",
        )

    monkeypatch.setattr(main_module, "fetch_web_post", fetch, raising=False)
    client = TestClient(create_app(tmp_path))

    response = client.post("/api/import-link", json={"url": url})

    assert response.status_code == 200
    assert response.json()["candidate_count"] == 1
    assert client.get("/api/questions").json()[0]["sources"][0]["platform"] == "web"
