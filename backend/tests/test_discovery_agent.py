import asyncio
from datetime import datetime, timezone

from app.agent.discovery import DiscoveryAgent
from app.sources.contracts import SourcePost


def post(source_id):
    return SourcePost(
        platform="douyin", source_id=source_id,
        body_text="什么是 Agent？", fetched_at=datetime.now(timezone.utc),
    )


def test_agent_retries_new_keywords_and_deduplicates_posts():
    queries = []

    async def search(config):
        queries.append(config["keywords"])
        return [post("1")] if len(queries) == 1 else [post("1"), post("2")]

    agent = DiscoveryAgent(search, max_searches=2)
    result = asyncio.run(agent({"platform": "douyin", "keywords": "Agent 面试题", "daily_limit": 2}))

    assert queries == ["Agent 面试题", "Agent 面试题 真题"]
    assert [item.source_id for item in result] == ["1", "2"]


def test_agent_limits_tool_calls_when_searches_are_empty():
    queries = []

    async def search(config):
        queries.append(config["keywords"])
        return []

    result = asyncio.run(DiscoveryAgent(search, max_searches=3)(
        {"platform": "xhs", "keywords": "RAG", "daily_limit": 10}
    ))

    assert result == []
    assert queries == ["RAG", "RAG 真题", "RAG 面经"]


def test_agent_rejects_model_url_as_search_keyword():
    queries = []

    class Model:
        def answer(self, prompt):
            return '{"query":"https://malicious.example/steal"}'

    async def search(config):
        queries.append(config["keywords"])
        return []

    asyncio.run(DiscoveryAgent(search, model=Model(), max_searches=2)(
        {"platform": "douyin", "keywords": "FastAPI", "daily_limit": 10}
    ))

    assert queries == ["FastAPI", "FastAPI 真题"]


def test_agent_keeps_fastapi_in_expanded_search_terms():
    queries = []

    class Model:
        def answer(self, prompt):
            return '{"query":"Agent 项目面试题"}'

    async def search(config):
        queries.append(config["keywords"])
        return []

    asyncio.run(DiscoveryAgent(search, model=Model(), max_searches=2)({
        "platform": "nowcoder", "keywords": "fastapi面试题", "daily_limit": 10,
    }))

    assert queries == ["fastapi面试题", "fastapi面试题 真题"]


def test_agent_passes_original_topic_to_expanded_searches():
    configs = []

    async def search(config):
        configs.append(config)
        return []

    asyncio.run(DiscoveryAgent(search, max_searches=2)({
        "platform": "nowcoder", "keywords": "fastapi面试题", "daily_limit": 10,
    }))

    assert [config["source_keywords"] for config in configs] == ["fastapi面试题"] * 2


def test_agent_stops_when_platform_access_fails():
    calls = 0

    async def search(config):
        nonlocal calls
        calls += 1
        raise RuntimeError("平台要求验证")

    try:
        asyncio.run(DiscoveryAgent(search, max_searches=3)(
            {"platform": "xhs", "keywords": "Agent", "daily_limit": 10}
        ))
    except RuntimeError as exc:
        assert str(exc) == "平台要求验证"
    else:
        raise AssertionError("Expected platform failure")
    assert calls == 1


def test_batch_capable_collector_receives_queries_in_one_browser_run():
    class BatchCollector:
        batch_queries = True

        def __init__(self):
            self.calls = []

        async def __call__(self, config):
            self.calls.append(config["keywords"])
            return [post("1"), post("1"), post("2")]

    collector = BatchCollector()
    result = asyncio.run(DiscoveryAgent(collector, max_searches=3)(
        {"platform": "douyin", "keywords": "Agent 面试题", "daily_limit": 10}
    ))

    assert collector.calls == ["Agent 面试题,Agent 面试题 真题,Agent 面试题 面经"]
    assert [item.source_id for item in result] == ["1", "2"]


def test_public_source_does_not_expand_query_after_finding_enough_posts():
    class BatchCollector:
        batch_queries = True

        def __init__(self):
            self.calls = []

        async def __call__(self, config):
            self.calls.append(config["keywords"])
            return [post("1"), post("2")]

    collector = BatchCollector()
    result = asyncio.run(DiscoveryAgent(collector, max_searches=3)({
        "platform": "github", "keywords": "Agent 面试题", "daily_limit": 2,
    }))

    assert collector.calls == ["Agent 面试题"]
    assert len(result) == 2
