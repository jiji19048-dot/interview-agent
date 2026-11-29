from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import create_app
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def _question(repo, source_id, title):
    post = SourcePost(platform="upload", source_id=source_id, body_text=title,
                      fetched_at=datetime.now(timezone.utc))
    candidate_id = repo.add_candidate(post, title)
    return repo.publish_candidate(candidate_id, "RAG", ["RAG"])[0]


def test_batch_tagging_requires_exact_preview_and_confirmation(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    first = _question(repo, "one", "什么是 RAG？")
    second = _question(repo, "two", "如何评估 RAG？")
    client = TestClient(create_app(tmp_path, seed_defaults=False))

    preview = client.post("/api/quality/batch-tags/preview", json={
        "question_ids": [first, second], "add_tags": ["检索评测"],
    }).json()

    assert [item["id"] for item in preview["changes"]] == [first, second]
    assert preview["changes"][0]["before"] == ["RAG"]
    assert preview["changes"][0]["after"] == ["RAG", "检索评测"]
    assert client.post("/api/quality/batch-tags/apply", json={
        "preview_id": preview["preview_id"], "confirm": "wrong",
    }).status_code == 422
    assert repo.get_question(first)["tags"] == ["RAG"]

    repo.update_question_classification(second, "RAG", ["changed"])
    assert client.post("/api/quality/batch-tags/apply", json={
        "preview_id": preview["preview_id"], "confirm": "确认修改",
    }).status_code == 409
    assert repo.get_question(first)["tags"] == ["RAG"]

    fresh = client.post("/api/quality/batch-tags/preview", json={
        "question_ids": [first, second], "add_tags": ["检索评测"],
    }).json()
    applied = client.post("/api/quality/batch-tags/apply", json={
        "preview_id": fresh["preview_id"], "confirm": "确认修改",
    })
    assert applied.status_code == 200
    assert applied.json()["updated"] == 2
    assert repo.get_question(first)["tags"] == ["RAG", "检索评测"]
    assert client.post("/api/quality/batch-tags/apply", json={
        "preview_id": fresh["preview_id"], "confirm": "确认修改",
    }).status_code == 409


def test_candidate_cleanup_archives_only_previewed_rejected_items(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    post = SourcePost(platform="upload", source_id="cleanup", body_text="OCR content",
                      fetched_at=datetime.now(timezone.utc))
    rejected = repo.add_candidate(post, "什么是垃圾内容？")
    pending = repo.add_candidate(post, "什么是有效题？")
    repo.reject_candidate(rejected)
    client = TestClient(create_app(tmp_path, seed_defaults=False))

    assert client.post("/api/quality/candidates/cleanup/preview", json={
        "candidate_ids": [rejected, pending],
    }).status_code == 422
    preview = client.post("/api/quality/candidates/cleanup/preview", json={
        "candidate_ids": [rejected],
    }).json()
    assert preview["candidates"][0]["id"] == rejected
    assert client.post("/api/quality/batch-tags/apply", json={
        "preview_id": preview["preview_id"], "confirm": "确认清理",
    }).status_code == 409
    assert client.post("/api/quality/candidates/cleanup/apply", json={
        "preview_id": preview["preview_id"], "confirm": "确认清理",
    }).json()["archived"] == 1
    assert repo.get_candidate(rejected)["status"] == "archived"
    assert repo.get_candidate(pending)["status"] == "pending"
