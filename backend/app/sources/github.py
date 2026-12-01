import asyncio
import base64
import json
import posixpath
import re
from collections.abc import Callable
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode, quote, unquote, urlsplit

import httpx

from app.config import setting
from app.sources.contracts import SourcePost
from app.sources.relevance import focused_term, mentions_term, TOPIC_SUPPORT


def _fetch_json(url: str) -> dict:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "InterviewBank/0.1"}
    token = setting("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with httpx.stream("GET", url, headers=headers, timeout=20, follow_redirects=True) as response:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise HTTPError(url, response.status_code, response.reason_phrase, dict(response.headers), None) from exc
        content = bytearray()
        for chunk in response.iter_bytes():
            content.extend(chunk)
            if len(content) > 3 * 1024 * 1024:
                raise RuntimeError("GitHub response is too large")
    return json.loads(content)


def _published(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


class GitHubCollector:
    def __init__(self, fetch_json: Callable[[str], dict] = _fetch_json):
        self.fetch_json = fetch_json

    def _topic_document(self, name, keyword, readme, remaining):
        """Read at most one directly linked Markdown file in the same repo.

        A repository landing page is often only navigation. Do not turn that
        directory into questions or follow arbitrary external links.
        """
        if remaining <= 0:
            return None
        body = base64.b64decode(readme['content']).decode('utf-8', errors='replace')
        from app.processing.documents import split_questions
        focus = focused_term(keyword)
        terms=(focus,*TOPIC_SUPPORT.get(focus,())) if focus else ()
        def relevant(value):return any(mentions_term(value,term) for term in terms)
        questions=[q for q in split_questions(body) if not re.search(r'\.(?:md|markdown)[)\]）]*$',q,re.I)]
        if any(relevant(question) for question in questions):return None
        if not focus and questions:return None
        ranked = []
        for label, target in re.findall(r'\[([^\]\n]+)\]\(([^)\s]+)\)', body):
            parsed = urlsplit(target)
            path = unquote(parsed.path)
            if parsed.scheme or parsed.netloc:
                prefix = f'/{name}/blob/'
                if parsed.netloc != 'github.com' or not path.startswith(prefix):
                    continue
                parts = path[len(prefix):].split('/', 1)
                if len(parts) != 2:
                    continue
                path = parts[1]
            else:
                path = posixpath.join(posixpath.dirname(readme.get('path', 'README.md')), path.lstrip('/'))
            path = posixpath.normpath(path)
            if path.startswith('../') or not path.lower().endswith(('.md', '.markdown')) or path.lower().endswith('readme.md'):
                continue
            text = f'{label} {path}'
            if focus and not relevant(text):
                continue
            score = 2 * bool(re.search(r'面试|真题|interview|question', text, re.I)) + bool(focus and relevant(label))
            ranked.append((score, path))
        if not ranked:
            return None
        path = sorted(ranked, key=lambda item: -item[0])[0][1]
        try:
            document = self.fetch_json(f'https://api.github.com/repos/{name}/contents/{quote(path, safe="/")}')
            if document.get('encoding') != 'base64':
                return None
            text = base64.b64decode(document['content']).decode('utf-8', errors='replace')
            url = document.get('html_url')
            if not isinstance(url, str) or not url.startswith(f'https://github.com/{name}/blob/'):
                return None
            return path, text, url
        except HTTPError as error:
            if error.code == 404:
                return None
            raise
        except (ValueError, KeyError):
            return None

    def _collect(self, config: dict) -> list[SourcePost]:
        limit = max(1, min(int(config["daily_limit"]), 50))
        posts: dict[str, SourcePost] = {}
        overflow_repositories: dict[str, SourcePost] = {}
        repository_count = 0
        documents_remaining = 2
        for keyword in config["keywords"].split(","):
            keyword = keyword.strip()
            if not keyword:
                continue
            count = min(limit, 30)
            repository_query = urlencode({"q": keyword, "per_page": count})
            repositories = self.fetch_json(f"https://api.github.com/search/repositories?{repository_query}")
            for item in repositories.get("items", []):
                name = item["full_name"]
                source_id = f"repo:{name}"
                if source_id in posts or source_id in overflow_repositories:
                    continue
                try:
                    readme = self.fetch_json(f"https://api.github.com/repos/{name}/readme")
                    if readme.get("encoding") != "base64":
                        continue
                    body = base64.b64decode(readme["content"]).decode("utf-8", errors="replace")
                except HTTPError as exc:
                    if exc.code == 404:
                        continue
                    raise
                except (ValueError, KeyError):
                    continue
                post = SourcePost(
                    platform="github", source_id=source_id, canonical_url=item["html_url"],
                    title=item.get("name"), body_text=body,
                    published_at=_published(item.get("created_at")),
                    fetched_at=datetime.now(timezone.utc), content_kind="question_list",
                )
                document = self._topic_document(name, keyword, readme, documents_remaining)
                documents_remaining = max(0, documents_remaining - 1)
                if document is not None:
                    path, text, url = document
                    post = post.model_copy(update={'source_id':f'repo:{name}:{path}',
                        'canonical_url':url,'body_text':text,'title':f'{item.get("name") or name} · {path}'})
                if repository_count < max(1, limit // 2):
                    posts[source_id] = post
                    repository_count += 1
                else:
                    overflow_repositories[source_id] = post

            if len(posts) >= limit:
                return list(posts.values())[:limit]
            issue_query = urlencode({"q": f"{keyword} is:issue in:title,body", "per_page": count})
            issues = self.fetch_json(f"https://api.github.com/search/issues?{issue_query}")
            for item in issues.get("items", []):
                if item.get("pull_request") or not item.get("body"):
                    continue
                source_id = f"issue:{item['id']}"
                posts[source_id] = SourcePost(
                    platform="github", source_id=source_id, canonical_url=item["html_url"],
                    title=item.get("title"), body_text=item["body"],
                    published_at=_published(item.get("created_at")),
                    fetched_at=datetime.now(timezone.utc), content_kind="interview",
                )
                if len(posts) >= limit:
                    return list(posts.values())[:limit]
        for source_id, post in overflow_repositories.items():
            if len(posts) >= limit:
                break
            posts[source_id] = post
        return list(posts.values())[:limit]

    async def __call__(self, config: dict) -> list[SourcePost]:
        return await asyncio.to_thread(self._collect, config)
