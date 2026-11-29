import asyncio

import pytest
from fastapi.testclient import TestClient

from app.agent.discovery import DiscoveryAgent
from app.jobs.collector import MediaCrawlerCollector
from app.main import create_app
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.creator import creator_id_from_url
from backend.scripts.probe_browser import creator_post_links


def test_creator_profile_urls_extract_stable_platform_ids():
    assert creator_id_from_url("douyin", "https://www.douyin.com/user/MS4wLjABxyz") == "MS4wLjABxyz"
    assert creator_id_from_url("xhs", "https://www.xiaohongshu.com/user/profile/abc123?xsec_token=token") == "abc123"


def test_browser_creator_links_keep_unique_douyin_posts_only():
    links = creator_post_links([
        {"href": "https://www.douyin.com/note/123?from=profile", "region": "scroll-list"},
        {"href": "https://www.douyin.com/note/123?from=other", "region": "scroll-list"},
        {"href": "https://www.douyin.com/video/456", "region": "scroll-list"},
        {"href": "https://www.douyin.com/video/999", "region": "page-footer"},
        {"href": "https://evil.example/note/999", "region": "scroll-list"},
        {"href": "https://www.douyin.com/user/abc", "region": "scroll-list"},
    ], limit=2)

    assert links == ["https://www.douyin.com/note/123", "https://www.douyin.com/video/456"]


@pytest.mark.parametrize("platform,url", [
    ("douyin", "https://evil.example/user/abc"),
    ("github", "https://www.douyin.com/user/abc"),
])
def test_creator_profile_url_rejects_wrong_platform(platform, url):
    with pytest.raises(ValueError):
        creator_id_from_url(platform, url)


def test_creator_source_is_fetched_once_without_keyword_expansion():
    calls = []

    async def search(config):
        calls.append(config["keywords"])
        return []

    asyncio.run(DiscoveryAgent(search, max_searches=3)({
        "platform": "douyin", "source_type": "creator",
        "keywords": "https://www.douyin.com/user/abc", "daily_limit": 10,
    }))

    assert calls == ["https://www.douyin.com/user/abc"]


def test_creator_profile_is_saved_without_tracking_token(tmp_path):
    repository = QuestionRepository(tmp_path / "bank.db")

    source = repository.create_creator(
        "xhs", "https://www.xiaohongshu.com/user/profile/abc123?xsec_token=private",
        "面试题博主", 10,
    )

    assert source["source_type"] == "creator"
    assert source["display_name"] == "面试题博主"
    assert source["keywords"] == "https://www.xiaohongshu.com/user/profile/abc123"
    assert "private" not in str(source)


def test_creator_can_be_added_from_web_api(tmp_path):
    client = TestClient(create_app(tmp_path))

    response = client.post("/api/creators", json={
        "platform": "douyin", "profile_url": "https://www.douyin.com/user/abc",
        "display_name": "AI 求职老杨", "daily_limit": 10,
    })

    assert response.status_code == 200
    assert response.json()["source_type"] == "creator"
    assert client.get("/api/sources").json()[0]["display_name"] == "AI 求职老杨"


def test_blocked_douyin_creator_uses_browser_pages(tmp_path, monkeypatch):
    async def blocked_crawler(config):
        raise RuntimeError("douyin 采集失败：Error occurred: account blocked, ")

    async def browser_pages(url, limit):
        assert url == "https://www.douyin.com/user/abc"
        assert limit == 2
        return [{
            "title": "Agent 面试题", "url": "https://www.douyin.com/note/123",
            "author_url": "https://www.douyin.com/user/abc",
            "text": "什么是 MCP？", "images": [],
        }]

    collector = MediaCrawlerCollector(
        tmp_path, MediaStore(tmp_path / "media"), browser_creator_probe=browser_pages,
        ocr=lambda _: "",
    )
    monkeypatch.setattr(collector, "_crawl_mcp", blocked_crawler)

    captures = asyncio.run(collector({
        "platform": "douyin", "source_type": "creator",
        "keywords": "https://www.douyin.com/user/abc", "daily_limit": 2,
    }))

    assert len(captures) == 1
    assert captures[0].post.source_id == "123"
    assert captures[0].post.body_text == "什么是 MCP？"


@pytest.mark.parametrize("author_url", [
    "https://www.douyin.com/user/another",
    "",
])
def test_browser_creator_rejects_unverified_post_author(tmp_path, monkeypatch, author_url):
    async def blocked_crawler(config):
        raise RuntimeError("account blocked")

    async def browser_pages(url, limit):
        return [{
            "title": "Agent 面试题", "url": "https://www.douyin.com/note/123",
            "author_url": author_url, "text": "什么是 MCP？",
            "images": [{"src": "https://p3.douyinpic.com/question.webp"}],
        }]

    def download(_):
        raise AssertionError("Unverified post media must not be downloaded")

    collector = MediaCrawlerCollector(
        tmp_path, MediaStore(tmp_path / "media"), browser_creator_probe=browser_pages,
        download=download,
    )
    monkeypatch.setattr(collector, "_crawl_mcp", blocked_crawler)

    captures = asyncio.run(collector({
        "platform": "douyin", "source_type": "creator",
        "keywords": "https://www.douyin.com/user/abc", "daily_limit": 2,
    }))

    assert len(captures) == 1
    assert captures[0].post is None
    assert captures[0].status == "lead"
    assert "作者" in captures[0].reason
