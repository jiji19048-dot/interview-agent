import argparse
import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path

from app.agent.discovery import DiscoveryAgent
from app.agent.executor import TaskExecutor
from app.agent.service import AgentService
from app.agent.repository import AgentRepository
from app.agent.scout import SourceScout
from app.config import setting
from app.jobs.collector import MediaCrawlerCollector
from app.jobs.service import SourceService
from app.llm.client import configured_model
from app.processing.documents import DocumentProcessor
from app.processing.publication import AutoPublicationService
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.search.service import SearchService
from app.sources.github import GitHubCollector
from app.sources.nowcoder import NowcoderCollector
from app.sources.router import SourceCollector
from app.sources.web import WebPageCollector


logger = logging.getLogger(__name__)


async def run_worker(
    data_root: Path, interval_seconds: int, once: bool, daily_answer_limit: int = 100,
) -> None:
    from app.llm.settings import model_data_scope
    with model_data_scope(data_root):
        await _run_worker(data_root, interval_seconds, once, daily_answer_limit)


async def _run_worker(
    data_root: Path, interval_seconds: int, once: bool, daily_answer_limit: int = 100,
) -> None:
    data_root = Path(data_root)
    repository = QuestionRepository(data_root / "questions.db")
    agent_repository = AgentRepository(data_root / "questions.db")
    repository.ensure_default_sources()
    media_store = MediaStore(data_root / "media")
    model = configured_model()
    processor = DocumentProcessor(repository, media_store, model=model, model_getter=configured_model)
    service = SourceService(
        repository, processor,
        DiscoveryAgent(SourceCollector(
            MediaCrawlerCollector(data_root, media_store), NowcoderCollector(), GitHubCollector(),
            WebPageCollector(),
        ), model, model_getter=configured_model),
    )
    scout = SourceScout(repository, service, model=model)
    agent_executor = TaskExecutor(agent_repository, repository, service, model_getter=configured_model)
    AgentService(agent_repository, SearchService(repository, model), configured_model,
                 agent_executor.tools, agent_executor)
    publication = AutoPublicationService(repository, processor, answer_limit=0)
    while True:
        model = configured_model()
        scout.model = model
        agent_repository.recover_interrupted()
        runs = await service.run_due()
        runs.extend(await scout.run_due())
        agent_repository.materialize_due_schedules()
        for _ in range(10):
            if await agent_executor.run_next() is None:
                break
        if repository.list_candidates("pending"):
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            await asyncio.to_thread(
                repository.backup, data_root / f"questions.db.before-publication-{timestamp}.bak",
            )
        await asyncio.to_thread(publication.publish_pending)
        local_date = datetime.now().astimezone().date().isoformat()
        while True:
            attempted, completed = await asyncio.to_thread(
                publication.enrich_unanswered_questions, 10,
                local_date=local_date, daily_limit=daily_answer_limit,
            )
            if not once or attempted < 10 or completed == 0:
                break
        try:
            await asyncio.to_thread(SearchService(repository, model).build_index)
        except Exception as exc:
            logger.warning("Search index update failed: %s", exc)
        for run in runs:
            print(json.dumps({
                "source_config_id": run["source_config_id"], "status": run["status"],
                "candidate_count": run["candidate_count"], "error": run["error"],
            }, ensure_ascii=False), flush=True)
        if once:
            return
        await asyncio.sleep(interval_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run daily interview source collection")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval-seconds", type=int, default=300)
    args = parser.parse_args()
    asyncio.run(run_worker(
        Path(setting("INTERVIEW_BANK_DATA", "local-data/app")),
        args.interval_seconds, args.once,
    ))


if __name__ == "__main__":
    main()
