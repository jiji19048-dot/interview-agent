import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from urllib.error import HTTPError

from app.agent.evaluation import SourceEvaluator
from app.processing.documents import DocumentProcessor
from app.processing.publication import AutoPublicationService
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from app.sources.media_crawler import Capture
from app.sources.relevance import focused_term, post_matches_focus, collection_context
from app.knowledge.service import KnowledgeService, mentions
from app.agent.runtime.collection_handoff import publish_scoped, GovernanceRelayError, governance_active
from app.agent.runtime.guards import GuardError


Collector = Callable[[dict], Awaitable[list[SourcePost | Capture]]]


class SourceService:
    def __init__(
        self, repository: QuestionRepository, processor: DocumentProcessor, collector: Collector,
        automatic_publication: bool = True,
    ):
        self.repository = repository
        self.processor = processor
        self.collector = collector
        self.automatic_publication = automatic_publication
        self.publication = AutoPublicationService(repository, processor, answer_limit=0)
        self.evaluator = SourceEvaluator(repository, use_questions=automatic_publication)

    async def run(
        self, source_id: int, *, local_date: str | None = None, force: bool = False,
        after: datetime | None = None, require_source_answer: bool = False,
        max_questions: int | None = None, topic_filter: str | None = None,
        difficulty: str = "any",
        knowledge_point: str | None = None,
    ) -> dict:
        target=KnowledgeService(self.repository).detail(knowledge_point) if knowledge_point else None
        config = self.repository.get_source(source_id)
        if config is None:
            raise ValueError("Source does not exist")
        if config["source_type"] == "agent_keyword":
            config = {**config, "keywords": config["discovery_query"]}
        source_context = collection_context(config, topic_filter)
        local_date = local_date or datetime.now().astimezone().date().isoformat()
        run, claimed = self.repository.start_run(source_id, local_date, force)
        if not claimed:
            return run
        before = self.repository.count_candidates()
        questions_before = self.repository.count_questions()
        post_count = 0
        lead_count = 0
        source_answer_count = 0
        skipped_count = 0
        off_topic_count = 0
        topic_checked_count = 0
        capture_reasons = []
        target_accepted=0
        relay_accepted=0
        try:
            captures = await self.collector(config)
            for capture in captures[:config["daily_limit"]]:
                remaining = None if max_questions is None else max_questions - (target_accepted if target else
                    relay_accepted if governance_active() else self.repository.count_candidates() - before)
                if remaining is not None and remaining <= 0:
                    break
                if isinstance(capture, Capture):
                    if capture.reason:
                        capture_reasons.append(capture.reason)
                    if capture.post is None:
                        lead_count += 1
                        continue
                    post = capture.post
                else:
                    post = capture
                published_at = post.published_at
                if after is not None and (
                    published_at is None or
                    (published_at.replace(tzinfo=timezone.utc) if published_at.tzinfo is None else published_at) < after
                ):
                    continue
                if topic_filter:
                    topic_checked_count += 1
                if topic_filter and not post_matches_focus(
                    post.title or "", post.body_text, focused_term(topic_filter) or topic_filter,
                ):
                    off_topic_count += 1
                    continue
                result = await asyncio.to_thread(
                    self.processor.ingest_post, post,
                    require_source_answer=require_source_answer, limit=None if target else remaining,
                    difficulty=difficulty, source_config_id=source_id,
                    source_context=source_context,
                )
                if target:
                    accepted=[]
                    for candidate_id in result['candidate_ids']:
                        candidate=self.repository.get_candidate(candidate_id)
                        matches=any(mentions(candidate['normalized_text'],term) for term in [target['name'],*target['aliases']])
                        if matches and (self.automatic_publication or remaining is None or len(accepted)<remaining):
                            accepted.append(candidate_id)
                        elif candidate['status']=='pending':
                            self.repository.reject_candidate(candidate_id,reason=f"补题目标过滤：{target['name']}" if not matches else '补题本轮数量上限')
                    result={**result,'candidate_ids':accepted}
                skipped_count += result["skipped_count"]
                source_answer_count += sum(
                    bool(self.repository.get_candidate(candidate_id)["source_answer"])
                    for candidate_id in result["candidate_ids"]
                )
                if self.automatic_publication:
                    context=config.get('discovery_query') if config['source_type']=='agent_page' else None
                    pending=list(result['candidate_ids'])
                    while pending:
                        slots=max_questions-target_accepted if target and max_questions is not None else len(pending)
                        if slots<=0:
                            for candidate_id in pending:
                                if self.repository.get_candidate(candidate_id)['status']=='pending':
                                    self.repository.reject_candidate(candidate_id,reason='补题本轮数量上限')
                            break
                        batch,pending=pending[:slots],pending[slots:]
                        publication=await asyncio.to_thread(publish_scoped,self.publication,batch,context)
                        relay_accepted+=publication['published']
                        if target:target_accepted+=publication['published']
                else:
                    await asyncio.to_thread(self.processor.enrich_candidates, result["candidate_ids"])
                    if target:target_accepted+=len(result['candidate_ids'])
                post_count += 1
            status = "done" if post_count else "leads_only" if lead_count else "no_results"
            finished = self.repository.finish_run(
                run["id"], status, post_count=post_count,
                candidate_count=self.repository.count_candidates() - before,
                question_count=self.repository.count_questions() - questions_before,
                source_answer_count=source_answer_count, skipped_count=skipped_count,
                off_topic_count=off_topic_count,
                topic_checked_count=topic_checked_count,
                lead_count=lead_count,
                error="; ".join(dict.fromkeys(capture_reasons))[:500] or None,
            )
            self.evaluator.evaluate(config, finished)
            return finished
        except GuardError as exc:
            # The awaited collector/publication has stopped. All local write
            # transactions have committed or rolled back before this boundary.
            self.repository.finish_run(
                run['id'], 'paused', post_count=post_count,
                candidate_count=self.repository.count_candidates() - before,
                question_count=self.repository.count_questions() - questions_before,
                error=exc.code,
            )
            exc.effect_complete = True
            raise
        except GovernanceRelayError as exc:
            # Preserve in-flight/unknown state for root reconciliation. A failed
            # governance relay is not a completed/no-result source collection.
            self.repository.finish_run(run['id'],'failed',post_count=post_count,
                candidate_count=self.repository.count_candidates()-before,
                question_count=self.repository.count_questions()-questions_before,
                error=exc.code if exc.effect_complete else '治理接力未完成，候选已保留，恢复后核对重用。')
            raise
        except Exception as exc:
            message = str(exc)
            if any(marker in message for marker in ("登录", "扫码", "login", "Login")):
                status = "login_required"
            elif (isinstance(exc, HTTPError) and exc.code in {403, 429}) or any(
                marker in message.lower() for marker in (
                    "访问受限", "验证码", "风控", "access denied", "account blocked", "argussecurityplugin",
                )
            ):
                status = "blocked"
            else:
                status = "failed"
            finished = self.repository.finish_run(
                run["id"], status, post_count=post_count,
                candidate_count=self.repository.count_candidates() - before,
                question_count=self.repository.count_questions() - questions_before,
                source_answer_count=source_answer_count, skipped_count=skipped_count,
                off_topic_count=off_topic_count,
                topic_checked_count=topic_checked_count,
                lead_count=lead_count, error=str(exc),
            )
            self.evaluator.evaluate(config, finished)
            return finished

    async def run_due(self, *, local_date: str | None = None) -> list[dict]:
        local_date = local_date or datetime.now().astimezone().date().isoformat()
        existing = self.repository.source_ids_run_on(local_date)
        runs = []
        for config in self.repository.list_sources(enabled_only=True):
            if config["id"] not in existing and (
                not config["cooldown_until"] or config["cooldown_until"] <= local_date
            ):
                runs.append(await self.run(config["id"], local_date=local_date))
        return runs
