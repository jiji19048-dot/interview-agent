import asyncio
import base64
import json
from urllib.error import HTTPError

from app.sources.github import GitHubCollector
from app.sources.nowcoder import NowcoderCollector
from app.sources.router import SourceCollector
from app.questions.repository import QuestionRepository


def test_nowcoder_search_fetches_full_post_instead_of_search_summary():
    search = '<a href="/discuss/123">搜索摘要没有题目</a>'
    detail = (
        '<script>window.__INITIAL_STATE__='
        + json.dumps({"prefetchData": {"2": {"ssrCommonData": {"contentData": {
            "id": "123", "title": "Agent 面经", "content": "<p>什么是 MCP？</p><p>答：工具协议。</p>",
            "createTime": 1720000000000,
        }}}}}, ensure_ascii=False)
        + ';</script>'
    )
    requested = []

    def fetch(url):
        requested.append(url)
        return detail if "/discuss/123" in url else search

    posts = asyncio.run(NowcoderCollector(fetch=fetch)({
        "platform": "nowcoder", "keywords": "Agent 面试题", "daily_limit": 5,
    }))

    assert len(posts) == 1
    assert posts[0].canonical_url == "https://www.nowcoder.com/discuss/123"
    assert "什么是 MCP？" in posts[0].body_text
    assert "搜索摘要" not in posts[0].body_text
    assert posts[0].published_at.year == 2024
    assert len(requested) == 2


def test_nowcoder_skips_deleted_post_and_keeps_reading_other_posts():
    search = '<a href="/discuss/123">已删除</a><a href="/discuss/456">可访问</a>'
    detail = (
        '<script>window.__INITIAL_STATE__='
        + json.dumps({"prefetchData": {"2": {"ssrCommonData": {"contentData": {
            "id": "456", "content": "<p>什么是 RAG？</p>",
        }}}}}, ensure_ascii=False)
        + ';</script>'
    )

    def fetch(url):
        if "/discuss/123" in url:
            raise HTTPError(url, 404, "Not Found", {}, None)
        return detail if "/discuss/456" in url else search

    posts = asyncio.run(NowcoderCollector(fetch=fetch)({
        "platform": "nowcoder", "keywords": "RAG 面试题", "daily_limit": 5,
    }))

    assert [post.source_id for post in posts] == ["456"]


def test_nowcoder_fastapi_search_rejects_incidental_agent_articles():
    search = '<a href="/discuss/123">Agent article</a><a href="/discuss/456">FastAPI questions</a>'

    def detail(source_id, title, content):
        return '<script>window.__INITIAL_STATE__=' + json.dumps({
            "prefetchData": {"2": {"ssrCommonData": {"contentData": {
                "id": source_id, "title": title, "content": content,
            }}}},
        }, ensure_ascii=False) + ';</script>'

    pages = {
        "123": detail("123", "Agent 项目怎么准备？", (
            "<p>后端可以用 FastAPI。</p><p>什么是 Agent？</p>"
            "<p>Agent 如何调用工具？</p>"
        )),
        "456": detail("456", "FastAPI 面试题", "<p>依赖注入有什么作用？</p>"),
    }

    def fetch(url):
        return pages[url.rsplit("/", 1)[-1]] if "/discuss/" in url else search

    posts = asyncio.run(NowcoderCollector(fetch=fetch)({
        "platform": "nowcoder", "keywords": "fastapi面试题", "daily_limit": 2,
    }))

    assert [post.source_id for post in posts] == ["456"]


def test_nowcoder_other_technical_title_keeps_direct_fastapi_question():
    detail = '<script>window.__INITIAL_STATE__=' + json.dumps({
        "prefetchData": {"2": {"ssrCommonData": {"contentData": {
            "id": "456", "title": "Python 后端面经",
            "content": "<p>FastAPI 的依赖注入怎么用？</p>",
        }}}},
    }, ensure_ascii=False) + ';</script>'
    def fetch(url):
        return detail if '/discuss/456' in url else '<a href="/discuss/456">后端</a>'
    posts = asyncio.run(NowcoderCollector(fetch=fetch)({
        'platform': 'nowcoder', 'keywords': 'FastAPI面试题', 'daily_limit': 2}))
    assert [post.source_id for post in posts] == ['456']


def test_nowcoder_retries_core_topic_when_phrase_search_only_finds_agent_posts():
    search_pages = {
        "fastapi面试题": '<a href="/discuss/123">Agent</a>',
        "FastAPI": '<a href="/discuss/456">FastAPI</a>',
    }

    def detail(source_id, title, content):
        return '<script>window.__INITIAL_STATE__=' + json.dumps({
            "prefetchData": {"2": {"ssrCommonData": {"contentData": {
                "id": source_id, "title": title, "content": content,
            }}}},
        }, ensure_ascii=False) + ';</script>'

    pages = {
        "123": detail("123", "Agent 项目", "<p>后端可以用 FastAPI。</p><p>什么是 Agent？</p>"),
        "456": detail("456", "FastAPI 面试题", "<p>FastAPI 的依赖注入怎么用？</p>"),
    }
    requested = []

    def fetch(url):
        requested.append(url)
        if "/discuss/" in url:
            return pages[url.rsplit("/", 1)[-1]]
        return search_pages["FastAPI" if "query=FastAPI" == url.rsplit("?", 1)[-1] else "fastapi面试题"]

    posts = asyncio.run(NowcoderCollector(fetch=fetch)({
        "platform": "nowcoder", "keywords": "fastapi面试题", "daily_limit": 10,
    }))

    assert [post.source_id for post in posts] == ["456"]
    assert any(url.endswith("query=FastAPI") for url in requested)


def test_nowcoder_interview_source_rejects_long_fastapi_tutorial():
    search = '<a href="/discuss/123">FastAPI tutorial</a>'
    detail = '<script>window.__INITIAL_STATE__=' + json.dumps({
        "prefetchData": {"2": {"ssrCommonData": {"contentData": {
            "id": "123", "title": "FastAPI 并发请求：新手指南",
            "content": "<p>FastAPI 的工作原理。</p>" * 40
                       + "<p>FastAPI 中怎么进行文件上传？</p>",
        }}}},
    }, ensure_ascii=False) + ';</script>'

    def fetch(url):
        return detail if "/discuss/123" in url else search

    posts = asyncio.run(NowcoderCollector(fetch=fetch)({
        "platform": "nowcoder", "keywords": "FastAPI",
        "source_keywords": "fastapi面试题", "daily_limit": 10,
    }))

    assert posts == []


def test_github_search_fetches_public_readme_and_issue_body():
    readme = base64.b64encode("什么是 Agent？\n".encode()).decode()
    calls = []

    def fetch(url):
        calls.append(url)
        if "/search/repositories" in url:
            return {"items": [{
                "full_name": "demo/interview", "html_url": "https://github.com/demo/interview",
                "name": "interview", "updated_at": "2026-10-20T00:00:00Z",
            }]}
        if "/repos/demo/interview/readme" in url:
            return {"content": readme, "encoding": "base64"}
        return {"items": [{
            "id": 55, "title": "RAG 面试题", "body": "如何评估 RAG？",
            "html_url": "https://github.com/demo/interview/issues/1",
            "created_at": "2026-10-19T00:00:00Z",
        }]}

    posts = asyncio.run(GitHubCollector(fetch_json=fetch)({
        "platform": "github", "keywords": "AI Agent 面试题", "daily_limit": 5,
    }))

    assert len(posts) == 2
    assert {post.source_id for post in posts} == {"repo:demo/interview", "issue:55"}
    assert any("什么是 Agent？" in post.body_text for post in posts)
    assert any("如何评估 RAG？" in post.body_text for post in posts)
    assert any("/repos/demo/interview/readme" in url for url in calls)


def test_github_skips_repository_without_readme_and_keeps_searching():
    def fetch(url):
        if "/search/repositories" in url:
            return {"items": [{
                "full_name": "demo/no-readme", "html_url": "https://github.com/demo/no-readme",
                "name": "no-readme",
            }]}
        if "/readme" in url:
            raise HTTPError(url, 404, "Not Found", {}, None)
        return {"items": [{
            "id": 77, "title": "Agent 面试题", "body": "Agent 如何调用工具？",
            "html_url": "https://github.com/demo/questions/issues/1",
        }]}

    posts = asyncio.run(GitHubCollector(fetch_json=fetch)({
        "platform": "github", "keywords": "Agent 面试题", "daily_limit": 5,
    }))

    assert [post.source_id for post in posts] == ["issue:77"]


def test_source_router_dispatches_each_platform_and_batches_queries():
    calls = []

    async def social(config):
        calls.append("social")
        return []

    async def nowcoder(config):
        calls.append("nowcoder")
        return []

    async def github(config):
        calls.append("github")
        return []

    collector = SourceCollector(social, nowcoder, github)
    for platform in ("douyin", "xhs", "nowcoder", "github"):
        asyncio.run(collector({"platform": platform, "keywords": "Agent", "daily_limit": 1}))

    assert collector.batch_queries is True
    assert calls == ["social", "social", "nowcoder", "github"]


def test_public_platforms_can_be_saved_as_daily_sources(tmp_path):
    repository = QuestionRepository(tmp_path / "bank.db")

    nowcoder = repository.create_source("nowcoder", "Agent 面经", 10)
    github = repository.create_source("github", "FastAPI interview", 10)

    assert {item["platform"] for item in repository.list_sources()} == {"nowcoder", "github"}
    assert nowcoder["enabled"] == github["enabled"] == 1
