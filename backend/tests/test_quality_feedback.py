import asyncio
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.agent.feedback import FeedbackService
from app.jobs.service import SourceService
from app.main import create_app
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def test_question_feedback_reduces_source_score_without_rewriting_question(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("nowcoder", "Redis 面试题", 5, "Redis")

    async def collector(_config):
        return [SourcePost(platform="nowcoder", source_id="redis-1",
                           title="Redis 面试题", body_text="什么是 Redis RDB？\n答案：快照。",
                           fetched_at=datetime.now(timezone.utc))]

    service = SourceService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector,
    )
    asyncio.run(service.run(source["id"]))
    candidate = repo.list_candidates("approved")[0]
    question = repo.list_questions()[0]
    before = repo.get_source(source["id"])["quality_score"]

    feedback = FeedbackService(repo).record_question(question["id"], "irrelevant_question", "这不是我要的题")

    assert candidate["source_config_id"] == source["id"]
    assert feedback["source_config_id"] == source["id"]
    assert repo.get_source(source["id"])["quality_score"] < before
    assert repo.get_question(question["id"])["answer"] == question["answer"]


def test_ai_answer_feedback_does_not_penalize_original_source(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "FastAPI 面试题", 5, "FastAPI")
    post = SourcePost(platform="github", source_id="fastapi-1",
                      title="FastAPI 面试题", body_text="FastAPI 如何处理异步请求？",
                      fetched_at=datetime.now(timezone.utc))
    candidate = repo.add_candidate(post, "FastAPI 如何处理异步请求？", source_config_id=source["id"])
    question_id, _ = repo.publish_candidate(candidate, "Python、FastAPI 与异步编程", ["FastAPI"])
    repo.save_answer(question_id, "AI 生成草稿", "ai_draft")

    feedback = FeedbackService(repo).record_question(question_id, "poor_answer", "答案不准确")

    assert feedback["source_config_id"] is None
    assert repo.get_question(question_id)["answer"] == "AI 生成草稿"


def test_question_feedback_api_records_explicit_decision(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    post = SourcePost(platform="upload", source_id="manual", body_text="什么是 RAG？",
                      fetched_at=datetime.now(timezone.utc))
    candidate_id = repo.add_candidate(post, "什么是 RAG？")
    question_id, _ = repo.publish_candidate(candidate_id, "RAG", ["RAG"])
    client = TestClient(create_app(tmp_path, seed_defaults=False))

    result = client.post(f"/api/questions/{question_id}/feedback", json={
        "kind": "irrelevant_question", "reason": "不适合当前复习计划",
    })

    assert result.status_code == 200
    assert result.json()["kind"] == "irrelevant_question"
    assert client.post(f"/api/questions/{question_id}/feedback", json={
        "kind": "delete_all", "reason": "bad",
    }).status_code == 422


def test_near_duplicate_question_merges_without_losing_source_answer(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    first = SourcePost(platform="web", source_id="one", body_text="什么是 RAG？",
                       fetched_at=datetime.now(timezone.utc))
    second = SourcePost(platform="web", source_id="two", body_text="RAG 是什么？\n答案：检索增强生成。",
                        fetched_at=datetime.now(timezone.utc))
    original_id, created = repo.publish_candidate(repo.add_candidate(first, "什么是 RAG？"), "RAG", ["RAG"])

    merged_id, created_again = repo.publish_candidate(
        repo.add_candidate(second, "RAG 是什么？", source_answer="检索增强生成。"), "RAG", ["RAG"]
    )

    assert created and not created_again
    assert merged_id == original_id
    assert repo.get_question(original_id)["answer"] == "检索增强生成。"


def test_source_quality_report_explains_relevance_yield_and_answer_coverage(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "FastAPI 面试题", 5, "FastAPI")

    async def collector(_config):
        return [
            SourcePost(platform="github", source_id="wrong", title="Agent 面试题",
                       body_text="什么是 Agent？", fetched_at=datetime.now(timezone.utc)),
            SourcePost(platform="github", source_id="right", title="FastAPI 面试题",
                       body_text="FastAPI 如何处理异步请求？\n答案：使用 async def。",
                       fetched_at=datetime.now(timezone.utc)),
        ]

    service = SourceService(repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""), collector)
    asyncio.run(service.run(source["id"], topic_filter="FastAPI"))
    report = TestClient(create_app(tmp_path, seed_defaults=False)).get("/api/quality/sources").json()

    item = next(item for item in report if item["id"] == source["id"])
    assert item["metrics"]["topic_relevance"] == {"numerator": 1, "denominator": 2, "value": 0.5}
    assert item["metrics"]["source_answer_coverage"]["value"] == 1.0
    assert item["metrics"]["new_question_yield"]["numerator"] == 1
    assert item["score"] == repo.get_source(source["id"])["quality_score"]


def test_quality_override_is_explicit_and_does_not_erase_measured_score(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "Redis 面试题", 5, "Redis")
    repo.assess_source(source["id"], 30)
    client = TestClient(create_app(tmp_path, seed_defaults=False))

    response = client.patch(f"/api/quality/sources/{source['id']}/override", json={"score": 85})

    assert response.status_code == 200
    assert response.json()["score"] == 30
    assert response.json()["effective_score"] == 85
    assert client.patch(f"/api/quality/sources/{source['id']}/override", json={"score": None}).json()["effective_score"] == 30


def test_rejected_candidate_feedback_penalizes_source_with_reason(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "Redis 面试题", 5, "Redis")
    post = SourcePost(platform="github", source_id="bad", body_text="什么是 Redis？",
                      fetched_at=datetime.now(timezone.utc))
    candidate_id = repo.add_candidate(post, "什么是 Redis？", source_config_id=source["id"])
    run, _ = repo.start_run(source["id"], "2026-11-01")
    repo.finish_run(run["id"], "done", post_count=1, candidate_count=1)
    client = TestClient(create_app(tmp_path, seed_defaults=False))

    response = client.post(f"/api/candidates/{candidate_id}/reject", json={"reason": "不是面试题"})

    assert response.status_code == 200
    report = client.get("/api/quality/sources").json()[0]
    assert report["feedback"]["irrelevant_question"] == 1
    assert repo.get_candidate(candidate_id)["status"] == "rejected"


def test_quality_report_recalculates_historical_keyword_score(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "Redis 面试题", 5, "Redis")
    run, _ = repo.start_run(source["id"], datetime.now().date().isoformat())
    repo.finish_run(run["id"], "done", post_count=1, candidate_count=1, question_count=1)
    repo.assess_source(source["id"], 100)

    report = TestClient(create_app(tmp_path, seed_defaults=False)).get("/api/quality/sources").json()[0]

    assert report["score"] == report["measured_score"]
    assert report["score"] < 100


def test_archived_page_quality_override_is_visible_for_domain_ranking(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    page, _ = repo.create_agent_page("https://example.com/redis", "Redis 题库", "Redis", 0, "Redis 面试题")
    repo.assess_source(page["id"], 10, archived_reason="已采集")
    client = TestClient(create_app(tmp_path, seed_defaults=False))

    result = client.patch(f"/api/quality/sources/{page['id']}/override", json={"score": 90})

    assert result.status_code == 200
    assert result.json()["effective_score"] == 90
    assert any(item["id"] == page["id"] for item in client.get("/api/quality/sources").json())


def test_topic_relevance_is_unknown_when_run_did_not_check_topic(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "FastAPI 面试题", 5, "FastAPI")
    run, _ = repo.start_run(source["id"], datetime.now().date().isoformat())
    repo.finish_run(run["id"], "done", post_count=2, candidate_count=1)

    report = TestClient(create_app(tmp_path, seed_defaults=False)).get("/api/quality/sources").json()[0]

    assert report["metrics"]["topic_relevance"]["value"] is None
    assert report["score"] == 36


def test_source_freshness_uses_publication_dates_not_crawl_date(tmp_path):
    from datetime import timedelta

    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "Redis 面试题", 5, "Redis")
    for index, published_at in enumerate((datetime.now(timezone.utc),
                                         datetime.now(timezone.utc) - timedelta(days=180))):
        post = SourcePost(platform="github", source_id=f"post-{index}",
                          body_text=f"什么是 Redis {index}？", published_at=published_at,
                          fetched_at=datetime.now(timezone.utc))
        repo.add_candidate(post, f"什么是 Redis {index}？", source_config_id=source["id"])

    report = TestClient(create_app(tmp_path, seed_defaults=False)).get("/api/quality/sources").json()[0]

    assert report["metrics"]["content_freshness"] == {"numerator": 1, "denominator": 2, "value": 0.5}


def test_restored_candidate_reverses_source_penalty_but_keeps_audit(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "Redis 面试题", 5, "Redis")
    post = SourcePost(platform="github", source_id="restore", body_text="什么是 Redis？",
                      fetched_at=datetime.now(timezone.utc))
    candidate_id = repo.add_candidate(post, "什么是 Redis？", source_config_id=source["id"])
    run, _ = repo.start_run(source["id"], datetime.now().date().isoformat())
    repo.finish_run(run["id"], "done", post_count=1, candidate_count=1)
    client = TestClient(create_app(tmp_path, seed_defaults=False))
    client.post(f"/api/candidates/{candidate_id}/reject", json={"reason": "误判"})

    restored = client.post(f"/api/candidates/{candidate_id}/restore")

    assert restored.status_code == 200
    assert client.get("/api/quality/sources").json()[0]["feedback"].get("irrelevant_question", 0) == 0
    with repo._connect() as connection:
        audit = connection.execute("SELECT reverted_at FROM candidate_quality_feedback").fetchone()
    assert audit["reverted_at"] is not None
