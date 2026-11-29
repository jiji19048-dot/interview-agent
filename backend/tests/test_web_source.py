import json
from contextlib import contextmanager

import httpx
import pytest

from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.web import extract_feishu_ssr, extract_page_text, fetch_web_post, post_from_feishu_page
from backend.scripts.probe_browser import profile_for_url


def _public_host(_host):
    return ["93.184.215.14"]


def test_extracts_question_content_from_article_without_navigation():
    title, body = extract_page_text("""
        <html><head><title>Agent 面试题</title><script>secret()</script></head>
        <body><nav>推荐问题：导航里的无关题？</nav>
        <article><h1>Agent 面试题</h1><p>1. 什么是 RAG？</p>
        <p>答案：检索增强生成。</p></article>
        <footer>页脚里的问题？</footer></body></html>
    """)

    assert title == "Agent 面试题"
    assert "什么是 RAG？\n答案：检索增强生成。" in body
    assert "导航" not in body
    assert "页脚" not in body
    assert "secret" not in body


def test_public_page_returns_source_post_with_stable_url_identity():
    def respond(request):
        assert str(request.url) == "https://example.com/interview?id=42"
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text=(
            "<html><title>面经</title><main><h2>Agent</h2><p>什么是 Agent？</p></main></html>"
        ))

    post = fetch_web_post(
        "https://example.com/interview?id=42",
        transport=httpx.MockTransport(respond), resolve=_public_host,
    )

    assert post.platform == "web"
    assert post.canonical_url == "https://example.com/interview?id=42"
    assert post.title == "面经"
    assert "什么是 Agent？" in post.body_text
    assert post.source_id == fetch_web_post(
        "https://example.com/interview?id=42",
        transport=httpx.MockTransport(respond), resolve=_public_host,
    ).source_id


def test_feishu_login_redirect_is_reported_instead_of_ingesting_login_page():
    wiki_url = "https://example.feishu.cn/wiki/example"
    requested = []

    def respond(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={
            "location": "https://accounts.feishu.cn/accounts/page/login?redirect_uri=" + wiki_url,
        })

    with pytest.raises(RuntimeError, match="login"):
        fetch_web_post(wiki_url, transport=httpx.MockTransport(respond), resolve=_public_host)

    assert requested == [wiki_url]


def test_feishu_http_200_login_page_uses_browser_fallback():
    wiki_url = "https://example.feishu.cn/wiki/example"

    with pytest.raises(RuntimeError, match="login"):
        fetch_web_post(
            wiki_url, transport=httpx.MockTransport(lambda _: httpx.Response(
                200, headers={"content-type": "text/html"},
                text="<title>登录飞书</title><main>请登录飞书后继续访问</main>",
            )), resolve=_public_host,
        )


def test_redirect_to_private_network_is_rejected_before_request():
    requested = []

    def respond(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})

    with pytest.raises(ValueError, match="public"):
        fetch_web_post(
            "https://example.com/page", transport=httpx.MockTransport(respond),
            resolve=_public_host,
        )

    assert requested == ["https://example.com/page"]


def test_public_request_uses_the_validated_ip_without_resolving_again(monkeypatch):
    calls = []
    requests = []
    clients = []

    def resolve(host):
        calls.append(host)
        return ["93.184.215.14"] if len(calls) == 1 else ["127.0.0.1"]

    class Client:
        def __init__(self, **kwargs):
            clients.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        @contextmanager
        def stream(self, method, url, **kwargs):
            requests.append((url, kwargs))
            yield httpx.Response(
                200, headers={"content-type": "text/html"},
                text="<article>什么是 Agent？</article>", request=httpx.Request(method, url),
            )

    monkeypatch.setattr("app.sources.web.httpx.Client", Client)

    post = fetch_web_post("https://example.com/questions", resolve=resolve)

    assert calls == ["example.com"]
    assert requests[0][0] == "https://93.184.215.14/questions"
    assert requests[0][1]["headers"]["Host"] == "example.com"
    assert requests[0][1]["extensions"]["sni_hostname"] == "example.com"
    assert clients[0]["trust_env"] is False
    assert post.canonical_url == "https://example.com/questions"


def test_non_html_response_is_rejected():
    with pytest.raises(ValueError, match="HTML or text"):
        fetch_web_post(
            "https://example.com/file.pdf",
            transport=httpx.MockTransport(lambda _: httpx.Response(
                200, headers={"content-type": "application/pdf"}, content=b"%PDF")),
            resolve=_public_host,
        )


def test_missing_page_reports_clean_validation_error():
    with pytest.raises(ValueError, match="HTTP 404"):
        fetch_web_post(
            "https://example.com/missing",
            transport=httpx.MockTransport(lambda _: httpx.Response(404)),
            resolve=_public_host,
        )


def test_server_error_reports_clean_runtime_error():
    with pytest.raises(RuntimeError, match="HTTP 500"):
        fetch_web_post(
            "https://example.com/unavailable",
            transport=httpx.MockTransport(lambda _: httpx.Response(500)),
            resolve=_public_host,
        )


def test_connection_failure_reports_clean_runtime_error():
    def fail(request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(RuntimeError, match="Could not fetch page"):
        fetch_web_post(
            "https://example.com/page",
            transport=httpx.MockTransport(fail), resolve=_public_host,
        )


def test_logged_in_feishu_page_becomes_web_source(tmp_path):
    url = "https://example.feishu.cn/wiki/example"
    post = post_from_feishu_page({
        "url": url,
        "title": "多 Agent、Workflow 与规划",
        "text": "1. 什么是多 Agent 协作？\n答案：多个智能体分工协作。",
    }, url)

    assert post.platform == "web"
    assert post.canonical_url == url
    assert "什么是多 Agent 协作？" in post.body_text
    assert profile_for_url(url, tmp_path) == tmp_path / "MediaCrawler_MCP_Server" / "browser_data" / "cdp_feishu_user_data_dir"


def test_feishu_browser_page_reports_login_redirect():
    url = "https://example.feishu.cn/wiki/example"
    with pytest.raises(RuntimeError, match="login"):
        post_from_feishu_page({
            "url": "https://accounts.feishu.cn/accounts/page/login",
            "title": "登录飞书", "text": "请登录", "images": [],
        }, url)


def test_public_web_post_enters_question_review_with_source_link(tmp_path):
    url = "https://example.com/agent-interview"
    post = fetch_web_post(
        url,
        transport=httpx.MockTransport(lambda _: httpx.Response(
            200, headers={"content-type": "text/html"},
            text="<article><p>什么是 RAG？</p><p>答案：检索增强生成。</p></article>",
        )),
        resolve=_public_host,
    )
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")

    result = DocumentProcessor(repo, store, ocr=lambda _: "").ingest_post(post)

    assert result["candidate_count"] == 1
    candidate = repo.list_candidates()[0]
    assert candidate["source_url"] == url
    assert candidate["source_answer"] == "检索增强生成。"


def test_feishu_ssr_uses_ordered_blocks_instead_of_visible_html():
    blocks = {
        "page": {"data": {"type": "page", "children": ["q1", "a1", "q2", "a2"]}},
        "q1": {"data": {"type": "text", "text": {"initialAttributedTexts": {
            "text": {"0": "1. 什么是 Agent？\n来源：链接1"},
        }}}},
        "a1": {"data": {"type": "quote_container", "children": ["a1_text"]}},
        "a1_text": {"data": {"type": "text", "text": {"initialAttributedTexts": {
            "text": {"0": "问题讨论\n\nAgent 可以调用工具。"},
        }}}},
        "q2": {"data": {"type": "text", "text": {"initialAttributedTexts": {
            "text": {"0": "2. 什么是 RAG？"},
        }}}},
        "a2": {"data": {"type": "quote_container", "children": ["a2_text"]}},
        "a2_text": {"data": {"type": "text", "text": {"initialAttributedTexts": {
            "text": {"0": "问题讨论\n\n检索增强生成。"},
        }}}},
    }
    payload = json.dumps({"data": {"block_map": blocks}}, ensure_ascii=False)
    html = (
        "<title>飞书文档</title><body>1. 什么是 Agent？</body>"
        f"<script>window.DATA = Object.assign({{}}, window.DATA, {{ clientVars: Object({payload}) }});</script>"
    )

    title, body = extract_feishu_ssr(html)

    assert title == "飞书文档"
    assert "2. 什么是 RAG？" in body
    assert "答案：Agent 可以调用工具。" in body
    assert "答案：检索增强生成。" in body
    assert "来源：链接1" not in body


def test_feishu_fetch_prefers_ssr_and_requests_public_crawler_representation():
    url = "https://example.feishu.cn/wiki/example"
    payload = json.dumps({"data": {"block_map": {
        "page": {"data": {"type": "page", "children": ["question"]}},
        "question": {"data": {"type": "text", "text": {"initialAttributedTexts": {
            "text": {"0": "1. 什么是 Workflow？"},
        }}}},
    }}}, ensure_ascii=False)

    def respond(request):
        assert "Googlebot" in request.headers["User-Agent"]
        return httpx.Response(200, headers={"content-type": "text/html"}, text=(
            "<title>Workflow</title><body>页面片段"
            f"<script>window.DATA = Object.assign({{}}, window.DATA, {{ clientVars: Object({payload}) }});</script>"
            "</body>"
        ))

    post = fetch_web_post(url, transport=httpx.MockTransport(respond), resolve=_public_host)

    assert "什么是 Workflow？" in post.body_text
    assert "页面片段" not in post.body_text
