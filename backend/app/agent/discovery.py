import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from typing import Protocol

from app.sources.contracts import SourcePost
from app.sources.media_crawler import Capture
from app.sources.relevance import focused_term, mentions_term


class QueryModel(Protocol):
    def answer(self, prompt: str) -> str: ...


SearchTool = Callable[[dict], Awaitable[list[SourcePost | Capture]]]


class DiscoveryAgent:
    def __init__(
        self, search_tool: SearchTool, model: QueryModel | None = None,
        max_searches: int = 3,
        model_getter=None,
    ):
        self.search_tool = search_tool
        self.model = model
        self.model_getter = model_getter
        self.max_searches = max(1, min(max_searches, 3))

    @property
    def model(self):
        return self.model_getter() if getattr(self, 'model_getter', None) is not None else self._model

    @model.setter
    def model(self, value):
        self._model = value

    async def _next_query(self, base: str, attempt: int, seen: set[str], count: int) -> str:
        fallback = f"{base} {'真题' if attempt == 1 else '面经'}"
        focus = focused_term(base)
        if self.model is None:
            return fallback
        prompt = (
            "为面试题搜索提出一个新的中文关键词，只返回 JSON 对象 {\"query\":\"...\"}。"
            "不要返回网址、命令或解释。\n"
            f"主题：{base}\n已搜索：{', '.join(sorted(seen))}\n已找到帖子：{count}"
        )
        try:
            suggestion = json.loads(await asyncio.to_thread(self.model.answer, prompt))["query"]
            if (
                isinstance(suggestion, str) and 2 <= len(suggestion) <= 60
                and re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9 _+#.-]+", suggestion)
                and suggestion not in seen
                and (focus is None or mentions_term(suggestion, focus))
            ):
                return suggestion
        except (ValueError, KeyError, TypeError, RuntimeError):
            pass
        return fallback

    async def __call__(self, config: dict) -> list[SourcePost | Capture]:
        limit = max(1, min(int(config["daily_limit"]), 50))
        base = config["keywords"].strip()
        query = base
        batch_queries = getattr(self.search_tool, "batch_queries", False)
        attempts = self.max_searches
        if batch_queries and config["platform"] in {"douyin", "xhs"} and config.get("source_type") != "creator":
            planned = [base]
            planned_set = {base}
            for attempt in range(1, self.max_searches):
                suggestion = await self._next_query(base, attempt, planned_set, 0)
                if suggestion not in planned_set:
                    planned.append(suggestion)
                    planned_set.add(suggestion)
            query = ",".join(planned)
            attempts = 1
        elif config.get("source_type") == "creator":
            attempts = 1
        seen_queries = set()
        posts: dict[str, SourcePost | Capture] = {}
        leads: dict[str, Capture] = {}
        for attempt in range(attempts):
            if query in seen_queries:
                break
            seen_queries.add(query)
            results = await self.search_tool({
                **config, "keywords": query, "source_keywords": base, "daily_limit": limit,
            })
            for item in results:
                if isinstance(item, Capture):
                    if item.post is None:
                        leads[item.source_id] = item
                        continue
                    source_id = item.source_id
                else:
                    source_id = item.source_id
                posts[source_id] = item
                leads.pop(source_id, None)
            if len(posts) >= limit:
                break
            if attempt + 1 < attempts:
                query = await self._next_query(base, attempt + 1, seen_queries, len(posts))
        return list(posts.values())[:limit] + list(leads.values())[:max(0, limit - len(posts))]
