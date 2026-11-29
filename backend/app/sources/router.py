from collections.abc import Awaitable, Callable

from app.sources.contracts import SourcePost
from app.sources.media_crawler import Capture


Collector = Callable[[dict], Awaitable[list[SourcePost | Capture]]]


class SourceCollector:
    batch_queries = True

    def __init__(self, social: Collector, nowcoder: Collector, github: Collector, web: Collector | None = None):
        self.collectors = {
            "douyin": social,
            "xhs": social,
            "nowcoder": nowcoder,
            "github": github,
        }
        if web is not None:
            self.collectors["web"] = web

    async def __call__(self, config: dict) -> list[SourcePost | Capture]:
        try:
            collector = self.collectors[config["platform"]]
        except KeyError as exc:
            raise ValueError("Unsupported source platform") from exc
        return await collector(config)
