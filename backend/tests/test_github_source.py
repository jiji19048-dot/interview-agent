from contextlib import contextmanager
from urllib.error import HTTPError, URLError

import httpx
import pytest

from app.sources import github


def test_github_fetch_uses_http_client_when_urllib_tls_fails(monkeypatch):
    requested = []

    @contextmanager
    def stream(method, url, **kwargs):
        requested.append((method, url, kwargs))
        yield httpx.Response(
            200, json={"items": [{"id": 1}]}, request=httpx.Request(method, url),
        )

    def fail_urlopen(*args, **kwargs):
        raise URLError("certificate verify failed")

    monkeypatch.setattr(github, "urlopen", fail_urlopen, raising=False)
    monkeypatch.setattr(httpx, "stream", stream)
    monkeypatch.setattr(github, "setting", lambda name: "test-token")

    result = github._fetch_json("https://api.github.com/search/issues?q=agent")

    assert result == {"items": [{"id": 1}]}
    assert requested[0][0:2] == ("GET", "https://api.github.com/search/issues?q=agent")
    assert requested[0][2]["headers"]["Authorization"] == "Bearer test-token"


def test_github_fetch_preserves_http_error_for_run_status(monkeypatch):
    @contextmanager
    def stream(method, url, **kwargs):
        yield httpx.Response(
            403, json={"message": "API rate limit exceeded"},
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(httpx, "stream", stream)
    monkeypatch.setattr(github, "setting", lambda name: "")

    with pytest.raises(HTTPError) as error:
        github._fetch_json("https://api.github.com/search/issues?q=agent")

    assert error.value.code == 403


def test_github_search_keeps_issue_slots_when_repositories_fill_limit():
    import base64

    requested = []

    def fetch(url):
        requested.append(url)
        if "/search/repositories?" in url:
            return {"items": [
                {"full_name": f"owner/repo-{i}", "html_url": f"https://github.com/owner/repo-{i}"}
                for i in range(4)
            ]}
        if "/readme" in url:
            return {"encoding": "base64", "content": base64.b64encode(b"What is RAG?").decode()}
        if "/search/issues?" in url:
            return {"items": [
                {"id": i, "html_url": f"https://github.com/issues/{i}", "body": "What is MCP?"}
                for i in range(2)
            ]}
        raise AssertionError(url)

    posts = github.GitHubCollector(fetch)._collect({"keywords": "Agent interview", "daily_limit": 4})

    assert any("/search/issues?" in url for url in requested)
    assert len(posts) == 4
    assert len([post for post in posts if post.source_id.startswith("issue:")]) == 2


def test_github_single_post_limit_does_not_overflow_with_an_issue():
    import base64
    def fetch(url):
        if '/search/repositories?' in url:
            return {'items':[{'full_name':'owner/questions','html_url':'https://github.com/owner/questions'}]}
        if '/readme' in url:
            return {'encoding':'base64','content':base64.b64encode('Redis RDB 是什么？'.encode()).decode()}
        return {'items':[{'id':1,'html_url':'https://github.com/owner/questions/issues/1','body':'Redis AOF 是什么？'}]}
    posts=github.GitHubCollector(fetch)._collect({'keywords':'Redis 面试题','daily_limit':1})
    assert len(posts)==1


def test_github_follows_one_topic_document_instead_of_only_collecting_readme_navigation():
    import base64
    requested=[]
    def encoded(text,**extra):
        return {'encoding':'base64','content':base64.b64encode(text.encode()).decode(),**extra}
    def fetch(url):
        requested.append(url)
        if '/search/repositories?' in url:
            return {'items':[{'full_name':'owner/interview','html_url':'https://github.com/owner/interview','default_branch':'main'}]}
        if '/readme' in url:
            return encoded('# 面试题目录\n[Redis 面试题](docs/redis.md)\n[外部广告](https://outside.test/ad.md)',path='README.md')
        if '/contents/docs/redis.md' in url:
            return encoded('## Redis RDB 是什么？\n答案：快照持久化。',
                           html_url='https://github.com/owner/interview/blob/main/docs/redis.md')
        return {'items':[]}
    posts=github.GitHubCollector(fetch)._collect({'keywords':'Redis 面试题','daily_limit':1})
    assert len(posts)==1
    assert 'Redis RDB 是什么' in posts[0].body_text
    assert posts[0].canonical_url.endswith('/docs/redis.md')
    assert len(requested)<=4
    assert not any('outside.test' in url for url in requested)
