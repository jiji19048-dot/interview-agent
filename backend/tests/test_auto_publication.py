from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import create_app
from app.jobs.service import SourceService
from app.processing.documents import DocumentProcessor
from app.processing.publication import AutoPublicationService
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def test_upload_publishes_source_answer_without_calling_model(tmp_path):
    class NeverCallModel:
        def answer(self, prompt):
            raise AssertionError("A source answer must not be regenerated")

    client = TestClient(create_app(
        tmp_path, ocr=lambda _: "什么是 RAG？\n答案：先检索，再生成。", model=NeverCallModel(),
    ))

    uploaded = client.post("/api/uploads", files={"file": ("questions.png", b"first image", "image/png")})

    assert uploaded.status_code == 200
    assert client.get("/api/candidates").json() == []
    questions = client.get("/api/questions").json()
    assert len(questions) == 1
    assert questions[0]["answer"] == "先检索，再生成。"
    assert questions[0]["answer_status"] == "source_original"
    assert questions[0]["sources"][0]["evidence_asset_sha256"] == uploaded.json()["sha256"]


def test_upload_generates_answer_and_publishes_without_manual_approval(tmp_path):
    class Model:
        def answer(self, prompt):
            return "MCP 是模型调用外部工具的协议。"

    client = TestClient(create_app(tmp_path, ocr=lambda _: "什么是 MCP？", model=Model()))

    response = client.post("/api/uploads", files={"file": ("mcp.png", b"mcp image", "image/png")})

    assert response.status_code == 200
    assert client.get("/api/candidates").json() == []
    question = client.get("/api/questions").json()[0]
    assert question["answer_status"] == "ai_draft"
    assert question["answer"] == "MCP 是模型调用外部工具的协议。"
    assert question["category"]
    assert question["tags"]


def test_same_question_from_two_uploads_merges_sources(tmp_path):
    client = TestClient(create_app(tmp_path, ocr=lambda _: "什么是 RAG？"))

    client.post("/api/uploads", files={"file": ("a.png", b"first image", "image/png")})
    client.post("/api/uploads", files={"file": ("b.png", b"second image", "image/png")})

    questions = client.get("/api/questions").json()
    assert len(questions) == 1
    assert len(questions[0]["sources"]) == 2


def test_model_failure_still_publishes_question_for_later_retry(tmp_path):
    class FailingModel:
        def answer(self, prompt):
            raise RuntimeError("Model API rate limit (429)")

    client = TestClient(create_app(tmp_path, ocr=lambda _: "什么是 RAG？", model=FailingModel()))

    response = client.post("/api/uploads", files={"file": ("rag.png", b"image", "image/png")})

    assert response.status_code == 200
    assert client.get("/api/candidates").json() == []
    question = client.get("/api/questions").json()[0]
    assert question["answer"] is None
    assert "rate limit" in question["answer_error"]


def test_backfill_publishes_pending_but_not_rejected_candidate(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    post = SourcePost(
        platform="nowcoder", source_id="one", body_text="",
        fetched_at=datetime.now(timezone.utc),
    )
    pending = repo.add_candidate(post, "什么是 RAG？", source_answer="检索增强生成。")
    rejected = repo.add_candidate(post, "什么是 MCP？")
    repo.reject_candidate(rejected)
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"))

    result = AutoPublicationService(repo, processor).publish_pending()

    assert result["published"] == 1
    assert repo.get_candidate(pending)["status"] == "approved"
    assert repo.get_candidate(rejected)["status"] == "rejected"
    assert len(repo.list_questions()) == 1


def test_background_backfill_does_not_publish_task_scoped_candidates(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    task_source = repo.create_agent_keyword("github", "Redis 面试题", "Redis", 1, 10)
    task_candidate = repo.add_candidate(SourcePost(
        platform="github", source_id="paused-task", body_text="Redis RDB 是什么？",
        fetched_at=datetime.now(timezone.utc),
    ), "Redis RDB 是什么？", source_answer="RDB 是 Redis 的快照持久化方式。",
       source_config_id=task_source["id"])
    background_candidate = repo.add_candidate(SourcePost(
        platform="nowcoder", source_id="daily", body_text="什么是 RAG？",
        fetched_at=datetime.now(timezone.utc),
    ), "什么是 RAG？", source_answer="检索增强生成。")

    result = AutoPublicationService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media")),
    ).publish_pending()

    assert result["published"] == 1
    assert repo.get_candidate(background_candidate)["status"] == "approved"
    assert repo.get_candidate(task_candidate)["status"] == "pending"


def test_daily_source_run_publishes_discovered_question(tmp_path):
    import asyncio

    async def collector(config):
        return [SourcePost(
            platform="github", source_id="issue-1", body_text="什么是 RAG？",
            fetched_at=datetime.now(timezone.utc),
        )]

    repo = QuestionRepository(tmp_path / "questions.db")
    source_id = repo.create_source("github", "RAG 面试题", 10)["id"]
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: "")
    service = SourceService(repo, processor, collector)

    run = asyncio.run(service.run(source_id, local_date="2026-10-27"))

    assert run["status"] == "done"
    assert len(repo.list_questions()) == 1
    assert repo.list_candidates() == []


def test_source_collection_does_not_wait_for_model_answers(tmp_path):
    import asyncio

    class Model:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            return "简洁答案"

    async def collector(config):
        return [SourcePost(
            platform="github", source_id="long-list",
            body_text="\n".join(f"{index}. 什么是工具{index}？" for index in range(1, 21)),
            fetched_at=datetime.now(timezone.utc),
        )]

    repo = QuestionRepository(tmp_path / "questions.db")
    source_id = repo.create_source("github", "Agent 面试题", 10)["id"]
    model = Model()
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=model)

    run = asyncio.run(SourceService(repo, processor, collector).run(source_id, local_date="2026-10-27"))

    assert run["status"] == "done"
    assert len(repo.list_questions()) == 20
    assert model.calls == 0


def test_published_question_classification_can_be_corrected(tmp_path):
    client = TestClient(create_app(tmp_path, ocr=lambda _: "什么是 RAG？"))
    client.post("/api/uploads", files={"file": ("rag.png", b"image", "image/png")})
    question_id = client.get("/api/questions").json()[0]["id"]

    response = client.patch(
        f"/api/questions/{question_id}/classification",
        json={"category": "RAG、检索与知识库", "tags": ["RAG", "检索"]},
    )

    assert response.status_code == 200
    question = client.get(f"/api/questions/{question_id}").json()
    assert question["category"] == "RAG、检索与知识库"
    assert question["tags"] == ["RAG", "检索"]


def test_categories_expose_builtin_agent_hierarchy(tmp_path):
    categories = TestClient(create_app(tmp_path)).get("/api/categories").json()

    assert len([category for category in categories if category["parent"] == "Agent 核心题库"]) == 10
    tool_category=next(category for category in categories if category['name']=='Tool Calling、MCP、Skills、A2A')
    assert tool_category['origin']=='builtin'
    assert tool_category['parent_id'] is not None and tool_category['id']
    assert any(category["name"] == "Python、FastAPI 与异步编程" and category["parent"] == '后端开发'
               for category in categories)


def test_large_source_publishes_every_question_with_bounded_initial_model_calls(tmp_path):
    class Model:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            return "简洁答案"

    repo = QuestionRepository(tmp_path / "questions.db")
    model = Model()
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=model)
    text = "\n".join(f"{number}. 什么是工具{number}？" for number in range(1, 16))
    post = SourcePost(
        platform="github", source_id="large-list", body_text=text,
        fetched_at=datetime.now(timezone.utc),
    )
    candidate_ids = processor.ingest_post(post)["candidate_ids"]
    publication = AutoPublicationService(repo, processor)

    result = publication.publish_candidates(candidate_ids)

    assert result["published"] == 15
    assert model.calls == 10
    assert len(repo.list_questions()) == 15
    assert sum(question["answer"] is None for question in repo.list_questions()) == 5

    publication.enrich_unanswered_questions(limit=5)

    assert model.calls == 15
    assert all(question["answer"] == "简洁答案" for question in repo.list_questions())


def test_background_answer_failure_has_retry_backoff(tmp_path):
    class RateLimitedModel:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            raise RuntimeError("Model API rate limit (429)")

    repo = QuestionRepository(tmp_path / "questions.db")
    candidate = repo.add_candidate(SourcePost(
        platform="github", source_id="rate-limit", body_text="什么是 MCP？",
        fetched_at=datetime.now(timezone.utc),
    ), "什么是 MCP？")
    question_id, _ = repo.publish_candidate(candidate, "Tool Calling、MCP、Skills、A2A", ["MCP"])
    model = RateLimitedModel()
    publication = AutoPublicationService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=model),
    )

    publication.enrich_unanswered_questions(limit=1)
    publication.enrich_unanswered_questions(limit=1)

    assert model.calls == 1
    assert repo.get_question(question_id)["answer_retry_after"] is not None
