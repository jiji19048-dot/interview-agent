import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from urllib.error import HTTPError

from fastapi.testclient import TestClient

from app.jobs.service import SourceService
from app.main import create_app
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from app.sources.media_crawler import Capture


def make_service(tmp_path, collector):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    return repo, SourceService(
        repo, DocumentProcessor(repo, store, ocr=lambda _: ""), collector,
        automatic_publication=False,
    )


def test_daily_run_is_idempotent_and_stores_candidates(tmp_path):
    calls = []

    async def collector(config):
        calls.append(config["keywords"])
        return [SourcePost(
            platform="douyin", source_id="123", body_text="Agent 如何调用工具？",
            fetched_at=datetime.now(timezone.utc),
        )]

    repo, service = make_service(tmp_path, collector)
    config = repo.create_source("douyin", "Agent 面试题", 10)

    first = asyncio.run(service.run(config["id"], local_date="2026-10-25"))
    second = asyncio.run(service.run(config["id"], local_date="2026-10-25"))

    assert first["status"] == "done"
    assert first["candidate_count"] == 1
    assert second["id"] == first["id"]
    assert calls == ["Agent 面试题"]
    assert len(repo.list_candidates()) == 1


def test_worker_enriches_unanswered_candidate_after_ingestion(tmp_path):
    class Model:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            return "Worker draft"

    async def collector(config):
        return [SourcePost(
            platform="douyin", source_id="worker-answer", body_text="什么是 MCP？",
            fetched_at=datetime.now(timezone.utc),
        )]

    repo = QuestionRepository(tmp_path / "bank.db")
    model = Model()
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: "", model=model)
    service = SourceService(repo, processor, collector, automatic_publication=False)
    source_id = repo.create_source("douyin", "MCP 面试题", 1)["id"]

    run = asyncio.run(service.run(source_id, local_date="2026-10-25"))

    assert run["status"] == "done"
    assert repo.list_candidates()[0]["answer_draft"] == "Worker draft"
    assert model.calls == 1


def test_failed_source_does_not_stop_other_daily_sources(tmp_path):
    async def collector(config):
        if config["platform"] == "xhs":
            raise RuntimeError("小红书登录已失效")
        return [SourcePost(
            platform="douyin", source_id="456", body_text="什么是 RAG？",
            fetched_at=datetime.now(timezone.utc),
        )]

    repo, service = make_service(tmp_path, collector)
    repo.create_source("xhs", "RAG 面试题", 10)
    repo.create_source("douyin", "RAG 面试题", 10)

    runs = asyncio.run(service.run_due(local_date="2026-10-25"))

    assert [run["status"] for run in runs] == ["login_required", "done"]
    assert runs[0]["error"] == "小红书登录已失效"
    assert len(repo.list_candidates()) == 1
    assert asyncio.run(service.run_due(local_date="2026-10-25")) == []


def test_manual_retry_reuses_daily_run_after_failure(tmp_path):
    attempts = 0

    async def collector(config):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("验证码")
        return []

    repo, service = make_service(tmp_path, collector)
    config = repo.create_source("douyin", "FastAPI 面试题", 5)

    first = asyncio.run(service.run(config["id"], local_date="2026-10-25"))
    retried = asyncio.run(service.run(config["id"], local_date="2026-10-25", force=True))

    assert first["status"] == "blocked"
    assert retried["status"] == "no_results"
    assert retried["id"] == first["id"]
    assert attempts == 2


def test_douyin_account_block_message_is_reported_as_access_limited(tmp_path):
    async def collector(config):
        raise RuntimeError("douyin 采集失败：Error occurred: account blocked, ")

    repo, service = make_service(tmp_path, collector)
    source = repo.create_source("douyin", "Agent 面试题", 2)

    run = asyncio.run(service.run(source["id"], local_date="2026-10-28"))

    assert run["status"] == "blocked"


def test_source_run_records_browser_capture_reasons(tmp_path):
    async def collector(config):
        return [
            Capture("wrong-author", "lead", None, "作品作者无法确认或与博主账号不符"),
            Capture("image-error", "captured", SourcePost(
                platform="douyin", source_id="image-error", body_text="什么是 RAG？",
                fetched_at=datetime.now(timezone.utc),
            ), "1 张图片读取失败：图片链接已过期"),
        ]

    repo, service = make_service(tmp_path, collector)
    source = repo.create_source("douyin", "Agent 面试题", 2)

    run = asyncio.run(service.run(source["id"], local_date="2026-10-28"))

    assert run["status"] == "done"
    assert run["lead_count"] == 1
    assert "作品作者无法确认" in run["error"]
    assert "图片链接已过期" in run["error"]


def test_source_api_lists_and_runs_configured_source(tmp_path):
    async def collector(config):
        return [SourcePost(
            platform="douyin", source_id="789", body_text="什么是 MCP？",
            fetched_at=datetime.now(timezone.utc),
        )]

    client = TestClient(create_app(tmp_path, ocr=lambda _: "", source_collector=collector))
    created = client.post("/api/sources", json={
        "platform": "douyin", "keywords": "MCP 面试题", "daily_limit": 5,
    })

    assert created.status_code == 200
    source_id = created.json()["id"]
    assert client.get("/api/sources").json()[0]["keywords"] == "MCP 面试题"
    run = client.post(f"/api/sources/{source_id}/run")
    assert run.status_code == 200
    assert run.json()["status"] == "done"
    assert client.get("/api/source-runs").json()[0]["candidate_count"] == 1


def test_disabled_source_is_skipped_by_daily_worker(tmp_path):
    async def collector(config):
        raise AssertionError("Disabled source must not be collected")

    repo, service = make_service(tmp_path, collector)
    config = repo.create_source("xhs", "RAG 面试题", 5)
    repo.set_source_enabled(config["id"], False)

    assert asyncio.run(service.run_due(local_date="2026-10-25")) == []
    assert repo.list_source_runs() == []


def test_homepage_has_source_controls(tmp_path):
    page = TestClient(create_app(tmp_path)).get("/").text

    assert 'id="source-form"' in page
    assert 'id="source-list"' in page
    assert 'id="source-runs"' in page
    assert 'id="schedule-form"' in page


def test_concurrent_daily_claims_start_only_one_run(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    source_id = repo.create_source("douyin", "Agent 面试题", 10)["id"]
    barrier = Barrier(8)

    def claim(_):
        barrier.wait()
        return repo.start_run(source_id, "2026-10-25")

    with ThreadPoolExecutor(max_workers=8) as executor:
        claims = list(executor.map(claim, range(8)))

    assert sum(claimed for _, claimed in claims) == 1
    assert len({run["id"] for run, _ in claims}) == 1


def test_daily_check_skips_all_sources_after_fifty_runs(tmp_path):
    calls = 0

    async def collector(config):
        nonlocal calls
        calls += 1
        return []

    repo, service = make_service(tmp_path, collector)
    for index in range(55):
        repo.create_source("douyin", f"topic {index}", 1)

    assert len(asyncio.run(service.run_due(local_date="2026-10-25"))) == 55
    assert asyncio.run(service.run_due(local_date="2026-10-25")) == []
    assert calls == 55


def test_stale_running_source_is_recovered_by_daily_check(tmp_path):
    calls = 0

    async def collector(config):
        nonlocal calls
        calls += 1
        return []

    repo, service = make_service(tmp_path, collector)
    source_id = repo.create_source("xhs", "Agent 面试题", 10)["id"]
    first, claimed = repo.start_run(source_id, "2026-10-25")
    assert claimed
    old = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    with sqlite3.connect(repo.database) as connection:
        connection.execute("UPDATE crawl_runs SET started_at=? WHERE id=?", (old, first["id"]))

    runs = asyncio.run(service.run_due(local_date="2026-10-25"))

    assert len(runs) == 1
    assert runs[0]["id"] == first["id"]
    assert runs[0]["status"] == "no_results"
    assert calls == 1


def test_manual_run_does_not_take_over_fresh_running_source(tmp_path):
    async def collector(config):
        raise AssertionError("A live run must not be taken over")

    repo, service = make_service(tmp_path, collector)
    source_id = repo.create_source("douyin", "Agent 面试题", 10)["id"]
    first, _ = repo.start_run(source_id, "2026-10-25")

    result = asyncio.run(service.run(source_id, local_date="2026-10-25", force=True))

    assert result["id"] == first["id"]
    assert result["status"] == "running"


def test_empty_search_is_reported_as_no_results(tmp_path):
    async def collector(config):
        return []

    repo, service = make_service(tmp_path, collector)
    source_id = repo.create_source("douyin", "AI Agent 面试题", 10)["id"]

    run = asyncio.run(service.run(source_id, local_date="2026-10-26"))

    assert run["status"] == "no_results"
    assert run["post_count"] == 0


def test_login_and_access_errors_are_distinguished(tmp_path):
    async def collector(config):
        if config["platform"] == "xhs":
            raise RuntimeError("登录已失效，请重新扫码")
        raise RuntimeError("平台访问受限：验证码中间页")

    repo, service = make_service(tmp_path, collector)
    xhs = repo.create_source("xhs", "Agent", 10)
    douyin = repo.create_source("douyin", "Agent", 10)

    login = asyncio.run(service.run(xhs["id"], local_date="2026-10-26"))
    blocked = asyncio.run(service.run(douyin["id"], local_date="2026-10-26"))

    assert login["status"] == "login_required"
    assert blocked["status"] == "blocked"


def test_public_source_rate_limit_is_reported_as_blocked(tmp_path):
    async def collector(config):
        raise HTTPError("https://api.github.com/search/issues", 429, "Too Many Requests", {}, None)

    repo, service = make_service(tmp_path, collector)
    source_id = repo.create_source("github", "Agent 面试题", 5)["id"]

    run = asyncio.run(service.run(source_id, local_date="2026-10-26"))

    assert run["status"] == "blocked"
    assert "429" in run["error"]
