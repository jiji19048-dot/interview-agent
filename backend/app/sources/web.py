import hashlib
import asyncio
import ipaddress
import json
import re
import socket
from contextlib import contextmanager
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Callable, Iterator
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from app.sources.contracts import SourcePost
from app.sources.browser_import import validate_feishu_url
from app.sources.relevance import focused_term, post_matches_focus, post_matches_interview_intent


MAX_PAGE_BYTES = 3 * 1024 * 1024
BLOCK_TAGS = {"article", "br", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "main", "p", "section", "tr"}
SKIP_TAGS = {"aside", "footer", "form", "head", "header", "nav", "noscript", "script", "style", "svg"}


def _resolve(host: str) -> list[str]:
    return list({item[4][0] for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)})


def _public_url(url: str, resolve: Callable[[str], list[str]]) -> tuple[str, str]:
    parsed = urlsplit(url.strip())
    host = parsed.hostname
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        raise ValueError("Use a public HTTP or HTTPS page URL")
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        raise ValueError("Only public page URLs are supported")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not literal.is_global:
        raise ValueError("Only public page URLs are supported")
    try:
        addresses = resolve(host)
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise ValueError("Only public page URLs are supported")
    except (OSError, ValueError) as exc:
        raise ValueError("Only public page URLs are supported") from exc
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, "")), sorted(addresses)[0]


def _pinned_url(url: str, address: str) -> str:
    parsed = urlsplit(url)
    authority = f"[{address}]" if ":" in address else address
    if parsed.port is not None:
        authority += f":{parsed.port}"
    return urlunsplit((parsed.scheme, authority, parsed.path, parsed.query, ""))


def _login_redirect(url: str) -> bool:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return (host == "feishu.cn" or host.endswith(".feishu.cn")) and "/accounts/page/login" in parsed.path


class _ReadablePage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.all_parts: list[str] = []
        self.main_parts: list[str] = []
        self.article_parts: list[str] = []
        self.skip_depth = 0
        self.main_depth = 0
        self.article_depth = 0
        self.in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title":
            self.in_title = True
        if self.skip_depth:
            if tag not in {"br", "img", "input", "meta", "link"}:
                self.skip_depth += 1
            return
        if tag in SKIP_TAGS:
            self.skip_depth = 1
            return
        if tag == "main":
            self.main_depth += 1
        if tag == "article":
            self.article_depth += 1
        if tag in BLOCK_TAGS:
            self._append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        if self.skip_depth:
            self.skip_depth -= 1
            return
        if tag in BLOCK_TAGS:
            self._append("\n")
        if tag == "main" and self.main_depth:
            self.main_depth -= 1
        if tag == "article" and self.article_depth:
            self.article_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        elif not self.skip_depth:
            self._append(data)

    def _append(self, data: str) -> None:
        self.all_parts.append(data)
        if self.main_depth:
            self.main_parts.append(data)
        if self.article_depth:
            self.article_parts.append(data)


def _clean(parts: list[str]) -> str:
    lines = [re.sub(r"\s+", " ", line).strip() for line in "".join(parts).splitlines()]
    return "\n".join(line for line in lines if line)


def extract_page_text(html: str) -> tuple[str, str]:
    parser = _ReadablePage()
    parser.feed(html)
    title = " ".join("".join(parser.title_parts).split())
    body = _clean(parser.article_parts or parser.main_parts or parser.all_parts)
    return title, body


def extract_feishu_ssr(html: str) -> tuple[str, str] | None:
    marker = re.search(r"clientVars\s*:\s*Object\s*\(", html)
    if marker is None:
        return None
    try:
        payload, _ = json.JSONDecoder().raw_decode(html[marker.end():])
        blocks = payload["data"]["block_map"]
        page = next(block["data"] for block in blocks.values() if block["data"]["type"] == "page")
    except (ValueError, KeyError, StopIteration, TypeError):
        return None

    def block_text(block_id: str) -> str:
        data = blocks.get(block_id, {}).get("data", {})
        texts = data.get("text", {}).get("initialAttributedTexts", {}).get("text", {})
        return "".join(texts.values())

    lines = []
    for block_id in page.get("children", []):
        data = blocks.get(block_id, {}).get("data", {})
        if data.get("type") == "text":
            first_line = block_text(block_id).splitlines()[0].strip() if block_text(block_id) else ""
            if re.match(r"^\d+[.、)]\s*", first_line):
                lines.append(first_line)
        elif data.get("type") == "quote_container" and lines:
            answer = "\n".join(block_text(child) for child in data.get("children", []))
            answer_lines = [line.strip().replace("\u200b", "") for line in answer.splitlines() if line.strip()]
            if answer_lines and answer_lines[0] == "问题讨论":
                answer_lines.pop(0)
            if answer_lines:
                lines.append("答案：" + "\n".join(answer_lines))
    if not lines:
        return None
    title, _ = extract_page_text(html)
    return title, "\n".join(lines)


def post_from_feishu_page(page: dict, requested_url: str) -> SourcePost:
    validate_feishu_url(requested_url)
    final_url = page.get("url", "")
    if _login_redirect(final_url):
        raise RuntimeError("Feishu login is required; sign in using the dedicated browser profile")
    validate_feishu_url(final_url)
    if urlsplit(final_url).path != urlsplit(requested_url).path:
        raise RuntimeError("Feishu redirected to a different wiki page")
    body = page.get("text", "").strip()
    if not body or page.get("title", "").strip() in {"登录飞书", "Feishu Login"}:
        raise RuntimeError("Feishu page has no readable content; sign in using the dedicated browser profile")
    canonical_url = urlunsplit((*urlsplit(requested_url)[:4], ""))
    return SourcePost(
        platform="web",
        source_id=hashlib.sha256(canonical_url.encode("utf-8")).hexdigest(),
        canonical_url=canonical_url,
        title=page.get("title", ""),
        body_text=body,
        fetched_at=datetime.now(timezone.utc),
        content_kind="question_list",
    )


@contextmanager
def _stream_page(
    client: httpx.Client, url: str, user_agent: str,
    host_header: str | None = None, sni_hostname: str | None = None,
) -> Iterator[httpx.Response]:
    try:
        headers = {"User-Agent": user_agent}
        if host_header is not None:
            headers["Host"] = host_header
        extensions = {"sni_hostname": sni_hostname} if sni_hostname else None
        with client.stream("GET", url, headers=headers, extensions=extensions) as response:
            yield response
    except httpx.RequestError as exc:
        raise RuntimeError(f"Could not fetch page: {exc}") from exc


def fetch_web_post(
    url: str,
    transport: httpx.BaseTransport | None = None,
    resolve: Callable[[str], list[str]] = _resolve,
) -> SourcePost:
    current, address = _public_url(url, resolve)
    with httpx.Client(timeout=20, follow_redirects=False, transport=transport, trust_env=False) as client:
        for _ in range(6):
            if _login_redirect(current):
                raise RuntimeError("Feishu login is required to read this page")
            host = urlsplit(current).hostname or ""
            feishu = host == "feishu.cn" or host.endswith(".feishu.cn")
            user_agent = (
                "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
                if feishu else "Mozilla/5.0 InterviewBank/0.1"
            )
            request_url = current if transport is not None else _pinned_url(current, address)
            with _stream_page(
                client, request_url, user_agent,
                host_header=urlsplit(current).netloc if transport is None else None,
                sni_hostname=host if transport is None else None,
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise RuntimeError("Page redirect has no destination")
                    current, address = _public_url(urljoin(current, location), resolve)
                    continue
                if response.status_code in {401, 403}:
                    raise RuntimeError("Page access denied; login may be required")
                if 400 <= response.status_code < 500:
                    raise ValueError(f"Page returned HTTP {response.status_code}")
                if response.status_code >= 500:
                    raise RuntimeError(f"Page returned HTTP {response.status_code}")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if content_type not in {"text/html", "text/plain", "text/markdown"}:
                    raise ValueError("Only HTML or text pages are supported")
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_PAGE_BYTES:
                        raise ValueError("Page exceeds the size limit")
                encoding = response.encoding or "utf-8"
                page = content.decode(encoding, errors="replace")
                title, body = (
                    (extract_feishu_ssr(page) if feishu else None) or extract_page_text(page)
                    if content_type == "text/html" else ("", page.strip())
                )
                if feishu and (
                    title.strip() in {"登录飞书", "飞书登录", "Feishu Login"}
                    or (len(body) < 500 and re.search(r"请登录飞书|登录后继续访问|扫码登录", body))
                ):
                    raise RuntimeError("Feishu login is required to read this page")
                if not body:
                    raise ValueError("Page has no readable text")
                return SourcePost(
                    platform="web",
                    source_id=hashlib.sha256(current.encode("utf-8")).hexdigest(),
                    canonical_url=current,
                    title=title,
                    body_text=body,
                    fetched_at=datetime.now(timezone.utc),
                    content_kind="question_list",
                )
    raise RuntimeError("Page has too many redirects")


class WebPageCollector:
    def __init__(self, fetch: Callable[[str], SourcePost] = fetch_web_post):
        self.fetch = fetch

    async def __call__(self, config: dict) -> list[SourcePost]:
        post = await asyncio.to_thread(self.fetch, config["keywords"])
        query = config.get("discovery_query") or config["topic"]
        if not post_matches_focus(post.title or "", post.body_text, focused_term(query)):
            return []
        if not post_matches_interview_intent(post.title or "", post.body_text, query):
            return []
        return [post]
