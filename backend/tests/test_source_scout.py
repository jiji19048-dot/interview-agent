import asyncio
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.agent.scout import SearchHit, SourceScout, WebSearch
from app.jobs.service import SourceService
from app.main import create_app
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from app.sources.web import WebPageCollector


def test_web_search_parses_results_and_unwraps_redirects():
    page = """<a rel='nofollow' href='//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Ffastapi-questions&amp;rut=x' class='result-link'>FastAPI 面试题及答案</a>
    <a class='result-link' href='//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Ffastapi-questions'>重复结果</a>"""
    search = WebSearch(fetch=lambda query: page)

    assert search("FastAPI 面试题") == [
        SearchHit("https://example.com/fastapi-questions", "FastAPI 面试题及答案"),
    ]


def test_scout_discovers_trials_and_archives_used_page(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    seed = repo.create_source("nowcoder", "FastAPI 面试题", 5, "后端")
    page_url = "https://example.com/fastapi-interview"
    calls = []

    async def collector(config):
        calls.append(config["keywords"])
        return [SourcePost(
            platform="web", source_id="page-1", canonical_url=page_url,
            title="FastAPI 面试题", body_text="什么是 FastAPI？\n答案：一个 Python Web 框架。",
            fetched_at=datetime.now(timezone.utc), content_kind="question_list",
        )]

    service = SourceService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""),
        collector,
    )
    scout = SourceScout(repo, service, search=lambda query: [
        SearchHit(page_url, "FastAPI 面试题及答案"),
        SearchHit("https://example.com/agent-interview", "Agent 面试题"),
    ])

    first = asyncio.run(scout.run_due(local_date="2026-10-30"))
    second = asyncio.run(scout.run_due(local_date="2026-10-30"))

    assert len(first) == 1
    assert second == []
    assert calls == [page_url]
    assert first[0]["candidate_count"] == 1
    assert all(source["source_type"] != "agent_page" for source in repo.list_sources())
    events = repo.list_agent_decisions()
    assert any(event["action"] == "discovered" and event["source_config_id"] != seed["id"] for event in events)
    assert any(event["action"] == "archived" and "已采集" in event["reason"] for event in events)
    assert len(repo.list_questions()) == 1


def test_scout_does_not_revisit_previously_captured_url(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    repo.create_source("nowcoder", "FastAPI 面试题", 5, "后端")
    url = "https://example.com/fastapi-interview"
    repo.add_candidate(SourcePost(
        platform="web", source_id="old", canonical_url=url,
        body_text="什么是 FastAPI？", fetched_at=datetime.now(timezone.utc),
    ), "什么是 FastAPI？")

    async def collector(config):
        raise AssertionError("Previously captured page must not be fetched again")

    service = SourceService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""),
        collector,
    )
    scout = SourceScout(repo, service, search=lambda query: [SearchHit(url, "FastAPI 面试题")])

    assert asyncio.run(scout.run_due(local_date="2026-10-30")) == []


def test_scout_rejects_model_keyword_outside_topic(tmp_path):
    class Model:
        def answer(self, prompt):
            return '{"query":"Agent 面试题"}'

    repo = QuestionRepository(tmp_path / "bank.db")
    repo.create_source("nowcoder", "FastAPI 面试题", 5, "后端")
    queries = []

    def search(query):
        queries.append(query)
        return []

    scout = SourceScout(repo, None, search=search, model=Model())
    asyncio.run(scout.run_due(local_date="2026-10-30"))

    assert queries
    assert all("FastAPI" in query for query in queries)


def test_agent_page_with_no_new_questions_is_archived(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    source, created = repo.create_agent_page(
        "https://example.com/empty", "FastAPI 面试题", "后端", 1, "FastAPI 面试题",
    )
    assert created

    async def collector(config):
        return []

    service = SourceService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""),
        collector,
    )
    result = asyncio.run(service.run(source["id"], local_date="2026-10-30"))

    assert result["status"] == "no_results"
    assert repo.get_source(source["id"]) is None
    archived = repo.list_agent_sources()[0]
    assert archived["quality_score"] == 0
    assert archived["archived_reason"]


def test_blocked_source_enters_cooldown_but_manual_run_still_works(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    source = repo.create_source("douyin", "Agent 面试题", 5)
    calls = 0

    async def collector(config):
        nonlocal calls
        calls += 1
        raise RuntimeError("account blocked")

    service = SourceService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""),
        collector,
    )
    asyncio.run(service.run(source["id"], local_date="2026-10-30"))

    assert asyncio.run(service.run_due(local_date="2026-10-31")) == []
    assert calls == 1
    asyncio.run(service.run(source["id"], local_date="2026-10-31", force=True))
    assert calls == 2


def test_web_page_collector_rejects_unrelated_page():
    post = SourcePost(
        platform="web", source_id="wrong", canonical_url="https://example.com/agent",
        title="Agent 面试题", body_text="什么是 Agent？",
        fetched_at=datetime.now(timezone.utc),
    )
    collector = WebPageCollector(fetch=lambda url: post)

    assert asyncio.run(collector({
        "keywords": "https://example.com/agent", "topic": "后端",
        "discovery_query": "FastAPI 面试题",
    })) == []


def test_agent_source_api_shows_decisions_and_restores_archived_page(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    seed = repo.create_source("nowcoder", "FastAPI 面试题", 5, "后端")
    page, _ = repo.create_agent_page(
        "https://example.com/questions", "FastAPI 面试题", "后端", seed["id"], "FastAPI 面试题",
    )
    repo.assess_source(page["id"], 0, archived_reason="没有有效新题")
    repo.record_agent_decision(page["id"], "archived", "没有有效新题", score=0)
    client = TestClient(create_app(tmp_path, seed_defaults=False))

    assert client.get("/api/agent/sources").json()[0]["archived"] == 1
    assert client.get("/api/agent/decisions").json()[0]["action"] == "archived"
    restored = client.post(f"/api/agent/sources/{page['id']}/restore")
    assert restored.status_code == 200
    assert restored.json()["archived"] == 0
    assert 'id="agent-source-list"' in client.get("/").text


def test_scout_rotates_fallback_keywords_on_later_days(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    repo.create_source("nowcoder", "FastAPI 面试题", 5, "后端")
    queries = []
    scout = SourceScout(repo, None, search=lambda query: queries.append(query) or [])

    asyncio.run(scout.run_due(local_date="2026-10-30"))
    asyncio.run(scout.run_due(local_date="2026-10-31"))

    assert queries[0] == queries[2] == "FastAPI 面试题"
    assert queries[1] != queries[3]
    assert all("FastAPI" in query for query in queries)


def test_scout_keeps_productive_keyword_instead_of_rotating(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    source = repo.create_source("nowcoder", "FastAPI 面试题", 5, "后端")
    repo.record_agent_decision(source["id"], "searched", "搜索公开网页", query="FastAPI 面试题")
    repo.record_agent_decision(source["id"], "searched", "搜索公开网页", query="FastAPI 面经 真题")
    assert repo.claim_scout_run(source["id"], "2026-10-30")
    repo.finish_scout_run(source["id"], "2026-10-30", 2, 1)

    queries = asyncio.run(SourceScout(repo, None, search=lambda query: [])._queries(source))

    assert queries == ["FastAPI 面试题", "FastAPI 面经 真题"]


def test_manual_domain_override_remains_active_after_old_assessment_expires(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    page, _ = repo.create_agent_page(
        "https://example.com/redis", "Redis 面试题", "Redis", 0, "Redis 面试题",
    )
    repo.assess_source(page["id"], 0, archived_reason="无有效新题")
    repo.set_source_quality_override(page["id"], 90)
    with repo._connect() as connection:
        connection.execute(
            "UPDATE source_configs SET assessed_at='2020-01-01T00:00:00+00:00' WHERE id=?",
            (page["id"],),
        )

    scores = SourceScout(repo, None, search=lambda query: [])._domain_scores()

    assert scores["example.com"] == (1, 90)


def test_scout_prioritizes_higher_quality_keyword_when_search_budget_is_tight(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    low = repo.create_source("nowcoder", "Agent 面试题", 5, "Agent")
    high = repo.create_source("github", "FastAPI 面试题", 5, "FastAPI")
    repo.assess_source(low["id"], 10)
    repo.assess_source(high["id"], 90)
    searched = []
    scout = SourceScout(repo, None, search=lambda query: searched.append(query) or [], max_searches=2)

    asyncio.run(scout.run_due(local_date="2026-10-30"))

    assert searched and all("FastAPI" in query for query in searched)


def test_scout_skips_domain_after_three_failed_trials(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    seed = repo.create_source("nowcoder", "FastAPI 面试题", 5, "后端")
    for number in range(3):
        page, _ = repo.create_agent_page(
            f"https://bad.example/old-{number}", "FastAPI 面试题", "后端",
            seed["id"], "FastAPI 面试题",
        )
        repo.assess_source(page["id"], 0, archived_reason="无有效新题")
    called = []

    async def collector(config):
        called.append(config["keywords"])
        return []

    service = SourceService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""),
        collector,
    )
    scout = SourceScout(repo, service, search=lambda query: [
        SearchHit("https://bad.example/new", "FastAPI 面试题"),
        SearchHit("https://good.example/new", "FastAPI 面试题"),
    ])

    asyncio.run(scout.run_due(local_date="2026-10-30"))

    assert called == ["https://good.example/new"]


def test_blocked_platform_still_contributes_topic_to_web_discovery(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    seed = repo.create_source("douyin", "FastAPI 面试题", 5, "后端")
    repo.assess_source(seed["id"], 0, cooldown_until="2026-11-03")
    queries = []
    scout = SourceScout(repo, None, search=lambda query: queries.append(query) or [])

    asyncio.run(scout.run_due(local_date="2026-10-30"))

    assert queries[0] == "FastAPI 面试题"


def test_duplicate_page_is_not_scored_as_new_question(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    old = SourcePost(
        platform="nowcoder", source_id="existing", body_text="什么是 FastAPI？",
        fetched_at=datetime.now(timezone.utc),
    )
    repo.approve(repo.add_candidate(old, "什么是 FastAPI？"), "Python", ["FastAPI"])
    page, _ = repo.create_agent_page(
        "https://example.com/duplicate", "FastAPI 面试题", "后端", 1, "FastAPI 面试题",
    )

    async def collector(config):
        return [SourcePost(
            platform="web", source_id="duplicate", canonical_url=config["keywords"],
            body_text="什么是 FastAPI？", title="FastAPI 面试题",
            fetched_at=datetime.now(timezone.utc),
        )]

    service = SourceService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""),
        collector,
    )
    run = asyncio.run(service.run(page["id"], local_date="2026-10-30"))

    assert run["candidate_count"] == 1
    assert run["question_count"] == 0
    assert repo.list_agent_sources()[0]["quality_score"] == 0


def test_discovery_api_collects_new_page_and_is_idempotent(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    repo.create_source("nowcoder", "FastAPI 面试题", 5, "后端")
    url = "https://example.com/fastapi-questions"

    async def collector(config):
        return [SourcePost(
            platform="web", source_id="api-page", canonical_url=url,
            title="FastAPI 面试题", body_text="什么是 FastAPI？\n答案：Python Web 框架。",
            fetched_at=datetime.now(timezone.utc),
        )]

    class Model:
        def answer(self, prompt):
            return '{"query":"FastAPI 高频面试题"}'

    client = TestClient(create_app(
        tmp_path, source_collector=collector, source_search=lambda query: [
            SearchHit(url, "FastAPI 面试题及答案"),
        ], model=Model(),
    ))

    first = client.post("/api/agent/discover")
    second = client.post("/api/agent/discover")

    assert first.status_code == 200
    assert first.json() == {"source_count": 1, "new_questions": 1}
    assert second.json() == {"source_count": 0, "new_questions": 0}
    assert len(client.get("/api/questions").json()) == 1
    assert any(row["action"] == "archived" for row in client.get("/api/agent/decisions").json())


def test_agent_page_context_classifies_question_without_topic_word(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    page, _ = repo.create_agent_page(
        "https://example.com/fastapi", "FastAPI 面试题", "后端", 1, "FastAPI 面试题",
    )

    async def collector(config):
        return [SourcePost(
            platform="web", source_id="generic-fastapi", canonical_url=config["keywords"],
            title="FastAPI 面试题", body_text="路径参数和查询参数有什么区别？",
            fetched_at=datetime.now(timezone.utc),
        )]

    service = SourceService(
        repo, DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: ""),
        collector,
    )
    asyncio.run(service.run(page["id"], local_date="2026-10-30"))

    question = repo.list_questions()[0]
    assert question["category"] == "Python、FastAPI 与异步编程"
    assert "FastAPI" in question["tags"]
