import asyncio
from datetime import datetime, timezone

from app.jobs import worker
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def test_worker_backfills_pending_questions_without_a_manual_action(tmp_path, monkeypatch):
    repo = QuestionRepository(tmp_path / "questions.db")
    repo.add_candidate(SourcePost(
        platform="nowcoder", source_id="old", body_text="什么是 RAG？",
        fetched_at=datetime.now(timezone.utc),
    ), "什么是 RAG？", source_answer="检索增强生成。")
    monkeypatch.setattr(QuestionRepository, "ensure_default_sources", lambda self: None)
    monkeypatch.setattr(worker, "configured_model", lambda: None)

    asyncio.run(worker.run_worker(tmp_path, interval_seconds=1, once=True))

    assert repo.list_candidates() == []
    assert repo.list_questions()[0]["answer_status"] == "source_original"
    backups = list(tmp_path.glob("questions.db.before-publication-*.bak"))
    assert len(backups) == 1
    assert QuestionRepository(backups[0]).list_candidates("pending")


def test_worker_generates_answers_for_published_backlog(tmp_path, monkeypatch):
    class Model:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            return "简洁答案"

    repo = QuestionRepository(tmp_path / "questions.db")
    for index in range(3):
        candidate = repo.add_candidate(SourcePost(
            platform="github", source_id=str(index), body_text="",
            fetched_at=datetime.now(timezone.utc),
        ), f"什么是工具{index}？")
        repo.publish_candidate(candidate, "Tool Calling、MCP、Skills、A2A", ["工具调用"])
    model = Model()
    monkeypatch.setattr(QuestionRepository, "ensure_default_sources", lambda self: None)
    monkeypatch.setattr(worker, "configured_model", lambda: model)

    asyncio.run(worker.run_worker(tmp_path, interval_seconds=1, once=True))

    assert model.calls == 3
    assert all(question["answer"] == "简洁答案" for question in repo.list_questions())


def test_worker_keeps_daily_answer_budget_across_runs(tmp_path, monkeypatch):
    class Model:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            return "简洁答案"

    repo = QuestionRepository(tmp_path / "questions.db")
    for index in range(3):
        candidate = repo.add_candidate(SourcePost(
            platform="github", source_id=str(index), body_text="",
            fetched_at=datetime.now(timezone.utc),
        ), f"什么是工具{index}？")
        repo.publish_candidate(candidate, "Tool Calling、MCP、Skills、A2A", ["工具调用"])
    model = Model()
    monkeypatch.setattr(QuestionRepository, "ensure_default_sources", lambda self: None)
    monkeypatch.setattr(worker, "configured_model", lambda: model)

    asyncio.run(worker.run_worker(tmp_path, interval_seconds=1, once=True, daily_answer_limit=2))
    asyncio.run(worker.run_worker(tmp_path, interval_seconds=1, once=True, daily_answer_limit=2))

    assert model.calls == 2
    assert sum(question["answer"] is None for question in repo.list_questions()) == 1


def test_worker_builds_search_index_after_publication(tmp_path, monkeypatch):
    class Model:
        model_id = "worker-index"

        def embed(self, text):
            return [1.0, 0.0]

        def embed_batch(self, texts):
            return [self.embed(text) for text in texts]

    repo = QuestionRepository(tmp_path / "questions.db")
    candidate = repo.add_candidate(SourcePost(
        platform="github", source_id="indexed", body_text="什么是 RAG？",
        fetched_at=datetime.now(timezone.utc),
    ), "什么是 RAG？", source_answer="RAG 先检索，再生成答案。")
    monkeypatch.setattr(QuestionRepository, "ensure_default_sources", lambda self: None)
    monkeypatch.setattr(worker, "configured_model", Model)

    asyncio.run(worker.run_worker(tmp_path, interval_seconds=1, once=True))

    assert repo.get_candidate(candidate)["status"] == "approved"
    assert repo.load_search_embeddings("worker-index")


def test_worker_updates_local_search_index_without_chat_model(tmp_path, monkeypatch):
    repo = QuestionRepository(tmp_path / "questions.db")
    repo.add_document_chunk("pdf", "page 1", "FastAPI 路由")
    calls = []
    monkeypatch.setattr(QuestionRepository, "ensure_default_sources", lambda self: None)
    monkeypatch.setattr(worker, "configured_model", lambda: None)
    monkeypatch.setattr(worker.SearchService, "build_index", lambda self: calls.append(True))

    asyncio.run(worker.run_worker(tmp_path, interval_seconds=1, once=True))

    assert calls == [True]
