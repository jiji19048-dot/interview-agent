from datetime import datetime, timezone
import asyncio

from app.questions.repository import QuestionRepository
from app.search.service import SearchService
from app.sources.contracts import SourcePost
from fastapi.testclient import TestClient
from app.main import create_app


class FakeModel:
    def __init__(self):
        self.prompts = []

    def answer(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return "RAG 会先检索证据，再生成回答。[1]"


class StreamingModel(FakeModel):
    async def answer_stream(self, prompt: str):
        yield "RAG 会先检索"
        yield "证据再回答。[1]"


def test_search_finds_question_and_pdf_page(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    post = SourcePost(
        platform="nowcoder",
        source_id="123",
        canonical_url="https://m.nowcoder.com/discuss/123",
        body_text="What is RAG?",
        fetched_at=datetime.now(timezone.utc),
        content_kind="interview",
    )
    candidate = repo.add_candidate(post, "What is RAG?")
    repo.approve(candidate, "RAG、检索与知识库", ["RAG"])
    repo.add_document_chunk("pdf-sha", "page 2", "RAG retrieves evidence before generation.")

    results = SearchService(repo).search("RAG retrieval")

    assert {result["kind"] for result in results} == {"question", "document"}
    assert any(result.get("location") == "page 2" for result in results)


def test_rag_answer_contains_retrieved_citations(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("pdf-sha", "page 2", "RAG retrieves evidence before generation.")
    model = FakeModel()

    result = SearchService(repo, model).ask("What does RAG retrieve?")

    assert result["answer"].endswith("[1]")
    assert result["citations"][0]["location"] == "page 2"
    assert "page 2" in model.prompts[0]
    assert "只回答当前问题" in model.prompts[0]
    assert "简洁易懂" in model.prompts[0]


def test_rag_stream_yields_citations_and_answer_deltas(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("pdf-sha", "page 2", "RAG retrieves evidence before generation.")
    service = SearchService(repo, StreamingModel())

    events = asyncio.run(_collect(service.ask_stream("What does RAG retrieve?")))

    assert events[0]["type"] == "meta"
    assert events[0]["citations"][0]["location"] == "page 2"
    assert [event["text"] for event in events if event["type"] == "delta"] == [
        "RAG 会先检索", "证据再回答。[1]",
    ]
    assert events[-1]["type"] == "complete"


async def _collect(iterator):
    return [item async for item in iterator]


def test_rag_does_not_ask_model_when_no_evidence(tmp_path):
    model = FakeModel()

    result = SearchService(QuestionRepository(tmp_path / "bank.db"), model).ask("unknown question")

    assert result["citations"] == []
    assert model.prompts == []


def test_semantic_search_finds_related_question_without_shared_words(tmp_path):
    class EmbeddingModel:
        def embed(self, text):
            if "向量" in text or "vector" in text:
                return [1.0, 0.0]
            return [0.0, 1.0]

    repo = QuestionRepository(tmp_path / "bank.db")
    post = SourcePost(
        platform="nowcoder", source_id="vector-1", body_text="向量索引为什么有效？",
        fetched_at=datetime.now(timezone.utc), content_kind="interview",
    )
    candidate = repo.add_candidate(post, "向量索引为什么有效？")
    question_id = repo.approve(candidate, "RAG、检索与知识库", ["向量数据库"])

    results = SearchService(repo, EmbeddingModel()).search("vector indexing")

    assert results[0]["question_id"] == question_id
    assert results[0]["score"] > 0


def test_search_uses_keywords_when_embedding_is_not_configured(tmp_path):
    class ChatOnlyModel:
        def embed(self, text):
            raise ValueError("Embedding model is not configured")

    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("pdf-sha", "page 3", "FastAPI 异步请求处理")

    results = SearchService(repo, ChatOnlyModel()).search("FastAPI")

    assert len(results) == 1
    assert results[0]["location"] == "page 3"


def test_search_uses_keywords_when_embedding_api_fails(tmp_path):
    class UnavailableEmbeddingModel:
        def embed(self, text):
            raise RuntimeError("Model API rate limit (429)")

    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("pdf-sha", "page 1", "MCP 工具调用")

    assert SearchService(repo, UnavailableEmbeddingModel()).search("MCP")[0]["location"] == "page 1"


def test_hybrid_search_recalls_semantic_match_without_shared_terms(tmp_path):
    class Embeddings:
        model_id = "test-semantic"

        def embed(self, text):
            return [1.0, 0.0] if "并发" in text or "竞争" in text else [0.0, 1.0]

        def embed_batch(self, texts):
            return [self.embed(text) for text in texts]

    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("race", "page 1", "多个任务并发修改文件时如何避免冲突？")
    repo.add_document_chunk("other", "page 2", "FastAPI 如何定义路由？")

    results = SearchService(repo, embedder=Embeddings()).search("如何解决竞争条件？")

    assert results[0]["asset_sha256"] == "race"
    assert results[0]["score"] > 0


def test_hybrid_search_caches_documents_and_refreshes_changed_content(tmp_path):
    class Embeddings:
        model_id = "test-cache"

        def __init__(self):
            self.document_batches = []

        def embed(self, text):
            return [1.0, 0.0]

        def embed_batch(self, texts):
            self.document_batches.append(list(texts))
            return [[1.0, 0.0] for _ in texts]

    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("pdf", "page 1", "FastAPI 路由")
    embeddings = Embeddings()

    SearchService(repo, embedder=embeddings).search("FastAPI")
    SearchService(repo, embedder=embeddings).search("FastAPI")
    assert embeddings.document_batches == [["FastAPI 路由"]]

    repo.add_document_chunk("pdf", "page 1", "FastAPI 异步路由")
    SearchService(repo, embedder=embeddings).search("FastAPI")
    assert embeddings.document_batches[-1] == ["FastAPI 异步路由"]
    assert len(embeddings.document_batches) == 2


def test_bm25_prefers_specific_title_over_generic_mentions(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("generic", "page 1", "Agent Agent Agent Agent 基础概念。")
    repo.add_document_chunk("specific", "page 2", "Agent 中的工具调用和 MCP 协议是什么？")

    results = SearchService(repo, embedder=False).search("Agent MCP 工具调用")

    assert results[0]["asset_sha256"] == "specific"


def test_bm25_does_not_return_unrelated_documents(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("pdf", "page 1", "FastAPI 如何定义路由？")
    repo.add_document_chunk("other", "page 2", "Redis 持久化策略")

    results = SearchService(repo, embedder=False).search("FastAPI")

    assert [item["asset_sha256"] for item in results] == ["pdf"]


def test_short_topic_query_requires_keyword_evidence(tmp_path):
    class WeakEmbeddings:
        model_id = "weak-semantic"

        def embed(self, text):
            return [1.0, 0.0]

        def embed_batch(self, texts):
            return [[0.6, 0.8] for _ in texts]

    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("unrelated", "page 1", "MCP 工具调用协议")

    assert SearchService(repo, embedder=WeakEmbeddings()).search("FastAPI") == []


def test_category_label_alone_is_not_search_evidence(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    post = SourcePost(
        platform="nowcoder", source_id="python-dict", body_text="Python 字典如何实现？",
        fetched_at=datetime.now(timezone.utc), content_kind="interview",
    )
    repo.approve(repo.add_candidate(post, "Python 字典如何实现？"), "Python/FastAPI", ["Python"])

    assert SearchService(repo, embedder=False).search("FastAPI") == []


def test_rag_does_not_cite_partial_evidence_for_two_distinct_topics(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("fastapi", "page 1", "FastAPI 使用 Depends 实现依赖注入。")
    model = FakeModel()

    result = SearchService(repo, model, embedder=False).ask("FastAPI 和 Redis 有什么区别？")

    assert result["citations"] == []
    assert model.prompts == []


def test_read_only_rag_does_not_encode_uncached_documents(tmp_path):
    class Embeddings:
        model_id = "readonly-test"

        def __init__(self):
            self.calls = []

        def embed(self, text):
            self.calls.append(("query", text))
            return [1.0, 0.0]

        def embed_batch(self, texts):
            self.calls.append(("documents", texts))
            return [[1.0, 0.0] for _ in texts]

    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("pdf", "page 1", "FastAPI 路由定义")
    embeddings = Embeddings()

    result = SearchService(repo, embedder=embeddings).search("FastAPI", read_only=True)

    assert result[0]["location"] == "page 1"
    assert not any(kind == "documents" for kind, _ in embeddings.calls)


def test_background_index_makes_semantic_evidence_available_to_read_only_queries(tmp_path):
    class Embeddings:
        model_id = "background-index-test"

        def embed(self, text):
            return [1.0, 0.0] if "向量" in text or "vector" in text else [0.0, 1.0]

        def embed_batch(self, texts):
            return [self.embed(text) for text in texts]

    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("pdf", "page 1", "向量索引为何有效？")
    service = SearchService(repo, embedder=Embeddings())

    assert service.search("vector indexing", read_only=True) == []
    assert service.build_index() == 1
    assert service.search("vector indexing", read_only=True)[0]["location"] == "page 1"
    assert service.build_index() == 0


def test_rag_requires_all_explicit_technical_acronyms(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    repo.add_document_chunk("python", "page 1", "Python 字典如何实现？")
    model = FakeModel()

    result = SearchService(repo, model, embedder=False).ask("Python GIL 如何工作？")

    assert result["citations"] == []
    assert model.prompts == []


def test_public_search_and_ask_do_not_build_missing_vectors_during_request(tmp_path):
    class Model:
        embedding_model = "fake"

        def __init__(self):
            self.document_batches = []

        def embed(self, text):
            return [1.0, 0.0]

        def embed_batch(self, texts):
            self.document_batches.append(texts)
            return [[1.0, 0.0] for _ in texts]

        def answer(self, prompt):
            return "FastAPI 使用路由定义接口。[1]"

    model = Model()
    app = create_app(tmp_path, model=model, seed_defaults=False)
    QuestionRepository(tmp_path / "questions.db").add_document_chunk(
        "pdf", "page 1", "FastAPI 使用路由定义接口。",
    )
    client = TestClient(app)

    assert client.get("/api/search", params={"query": "FastAPI"}).status_code == 200
    assert client.post("/api/ask", json={"query": "FastAPI 如何定义路由？"}).status_code == 200
    assert model.document_batches == []
