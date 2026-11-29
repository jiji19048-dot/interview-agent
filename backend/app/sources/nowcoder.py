import asyncio
import json
import re
from collections.abc import Callable
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from app.sources.contracts import SourcePost
from app.sources.relevance import (
    TECHNICAL_TERMS, focused_term, mentions_term, post_matches_focus,
    post_matches_interview_intent, search_label,
)


class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                parsed = urlparse(href)
                path = parsed.path.rstrip('/')
                allowed_host = not parsed.netloc or parsed.hostname in {'nowcoder.com', 'www.nowcoder.com', 'm.nowcoder.com'}
                if allowed_host and re.fullmatch(r"/(?:discuss/\d+|feed/main/detail/[a-fA-F0-9]{32})", path):
                    self.links.append(path)
        if tag in {"p", "br", "div", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _fetch(url: str) -> str:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 InterviewBank/0.1"})
    with urlopen(request, timeout=20) as response:
        content = response.read(3 * 1024 * 1024 + 1)
    if len(content) > 3 * 1024 * 1024:
        raise RuntimeError("Nowcoder page is too large")
    return content.decode("utf-8", errors="replace")


def _content_data(page: str, expected_id: str) -> dict:
    match = re.search(r"window\.__INITIAL_STATE__\s*=", page)
    if match is None:
        raise ValueError("Nowcoder post has no page data")
    state, _ = json.JSONDecoder().raw_decode(page[match.end():].lstrip())
    for item in state.get("prefetchData", {}).values():
        data = item.get("ssrCommonData", {}).get("contentData", {})
        if expected_id in {str(data.get("id")), str(data.get("uuid"))}:
            return data
    raise ValueError("Nowcoder post body was not available")


class NowcoderCollector:
    def __init__(self, fetch: Callable[[str], str] = _fetch):
        self.fetch = fetch

    def _collect(self, config: dict) -> list[SourcePost]:
        limit = int(config["daily_limit"])
        source_query = config.get("source_keywords", config["keywords"])
        focus = focused_term(source_query)
        keywords = [word.strip() for word in config["keywords"].split(",") if word.strip()]
        fallback = search_label(focus) if focus else None
        queries = [*keywords]
        if fallback and all(word.casefold() != fallback.casefold() for word in keywords):
            queries.append(fallback)
        seen_paths: set[str] = set()
        seen_posts: set[str] = set()
        unreadable_posts = 0
        posts = []
        for index, keyword in enumerate(queries):
            if index >= len(keywords) and posts:
                break
            search_url = f"https://www.nowcoder.com/search?query={quote(keyword)}"
            parser = _PageParser()
            parser.feed(self.fetch(search_url))
            for path in parser.links:
                if path in seen_paths:
                    continue
                seen_paths.add(path)
                source_id = path.rsplit("/", 1)[-1]
                url = f"https://www.nowcoder.com{path}"
                try:
                    data = _content_data(self.fetch(url), source_id)
                except HTTPError as exc:
                    if exc.code == 404:
                        continue
                    raise
                except ValueError:
                    unreadable_posts += 1
                    continue
                # Both URL formats can refer to the same numeric post identity.
                source_id = str(data.get('id') or source_id)
                if source_id in seen_posts:
                    continue
                content_parser = _PageParser()
                content_parser.feed(data.get("content") or "")
                text = "\n".join(part.strip() for part in "".join(content_parser.parts).splitlines() if part.strip())
                title = data.get("title") or ""
                # Short social posts can mention a framework only as project stack.
                # Reject a competing-topic article unless an actual question targets
                # this topic; keep shared README/long-form relevance rules unchanged.
                if (focus and not mentions_term(title, focus)
                        and any(term != focus and mentions_term(title, term) for term in TECHNICAL_TERMS)
                        and not any(mentions_term(question, focus) for question in
                                    re.findall(r"[^?？\n]{2,180}[?？]", text))):
                    continue
                if not text or not post_matches_focus(title, text, focus) or not post_matches_interview_intent(
                    title, text, source_query,
                ):
                    continue
                timestamp = data.get("createTime") or data.get("createdAt")
                published = datetime.fromtimestamp(timestamp / 1000, timezone.utc) if timestamp else None
                posts.append(SourcePost(
                    platform="nowcoder", source_id=source_id, canonical_url=url,
                    title=data.get("title"), body_text=text, published_at=published,
                    fetched_at=datetime.now(timezone.utc), content_kind="interview",
                ))
                seen_posts.add(source_id)
                if len(posts) >= limit:
                    break
            if len(posts) >= limit:
                break
        if not posts and unreadable_posts:
            raise RuntimeError(f'牛客 {unreadable_posts} 个帖子正文无法解析，请稍后重试或检查页面格式')
        return posts

    async def __call__(self, config: dict) -> list[SourcePost]:
        return await asyncio.to_thread(self._collect, config)
