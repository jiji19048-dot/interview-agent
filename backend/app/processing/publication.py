from datetime import datetime

from app.answers.service import AnswerService
from app.processing.documents import DocumentProcessor
from app.questions.repository import QuestionRepository
from app.agent.runtime.collection_handoff import check_scoped_governance


class AutoPublicationService:
    def __init__(self, repository: QuestionRepository, processor: DocumentProcessor, answer_limit: int = 10):
        self.repository = repository
        self.processor = processor
        self.answer_limit = max(0, answer_limit)

    def publish_candidates(
        self, candidate_ids: list[int], source_context: str | None = None,
    ) -> dict[str, int]:
        from app.agent.runtime.group_teams import current_runner
        from app.agent.runtime.collection_handoff import governance_active
        runner=current_runner()
        if runner is not None and governance_active():
            from app.agent.runtime.governance_groupchat import GovernanceGroupChat
            from app.agent.runtime.tool_proxy import GroupOperationProxy
            proxy=GroupOperationProxy(runner.control.path,'E',root_id=runner.session.root['root_task_id'],
                revision=runner.session.root['task_revision'],run_id=runner.session.run_id,trace_id=runner.session.root['trace_id'])
            subject={'candidate_ids':tuple(sorted(set(candidate_ids)))}
            grant=proxy.grant('governance.publish',subject=subject)
            with proxy.operation('governance.publish',subject=subject,grant_id=grant):
                return GovernanceGroupChat(runner,publication=self,candidate_ids=candidate_ids,
                                           source_context=source_context).run_sync()
        ids = list(dict.fromkeys(candidate_ids))
        result = {"published": 0, "merged": 0, "skipped": 0}
        self.processor.quality_gate.review_calls = 0
        answer_attempts = 0
        for candidate_id in ids:
            check_scoped_governance()
            candidate = self.repository.get_candidate(candidate_id)
            if candidate is None or candidate["status"] != "pending":
                result["skipped"] += 1
                continue
            if source_context and not candidate.get("source_context"):
                self.repository.set_candidate_context(candidate_id, source_context)
            assessment = self.processor.quality_gate.assess(candidate_id)
            if assessment["verdict"] not in {"pass", "duplicate"}:
                result["skipped"] += 1
                continue
            if (assessment["verdict"] == "pass" and not candidate["source_answer"]
                    and not candidate["answer_draft"] and answer_attempts < self.answer_limit):
                self.processor.enrich_candidates([candidate_id])
                answer_attempts += 1
            suggestion = self.repository.suggest_category(candidate["normalized_text"],source_context or candidate.get("source_context"))
            check_scoped_governance()
            try:
                _, created = self.repository.publish_candidate(
                    candidate_id, suggestion["category"], suggestion["tags"],
                    duplicate_of=assessment["duplicate_of"], category_id=suggestion["category_id"],
                )
            except ValueError:
                result["skipped"] += 1
            else:
                result["published" if created else "merged"] += 1
        return result

    def publish_assessed_candidate(self,candidate_id,assessment,source_context=None,*,allow_answer=True):
        """Narrow commit port; E supplies validated assessment, never write authority."""
        check_scoped_governance()
        candidate=self.repository.get_candidate(candidate_id)
        if candidate is None or candidate['status']!='pending' or assessment['verdict'] not in {'pass','duplicate'}:
            return 'skipped',False
        from app.agent.runtime.group_teams import current_runner
        runner=current_runner()
        require=bool(((runner.task_getter() or {}).get('plan') or {}).get('require_source_answer')) if runner else False
        if require and not candidate['source_answer']:return 'skipped',False
        missing=(assessment['verdict']=='pass' and not candidate['source_answer'] and not candidate['answer_draft'] and allow_answer)
        attempted=False
        suggestion=self.repository.suggest_category(candidate['normalized_text'],source_context or candidate.get('source_context'))
        check_scoped_governance()
        try:
            qid,created=self.repository.publish_candidate(candidate_id,suggestion['category'],suggestion['tags'],
                duplicate_of=assessment['duplicate_of'],category_id=suggestion['category_id'])
        except ValueError:
            return 'skipped',attempted
        if created and missing and self.processor.model is not None:
            from contextlib import nullcontext
            from app.agent.runtime.group_teams import current_runner
            from app.agent.runtime.guards import GuardError
            from app.llm.client import capture_model_gate
            runner=current_runner()
            check_scoped_governance()
            attempted=True
            try:
                with (runner.control.model_call(runner.session) if runner else nullcontext()):
                    with (capture_model_gate(lambda:nullcontext()) if runner else nullcontext()):
                        AnswerService(self.repository,self.processor.model).generate(qid,before_save=check_scoped_governance)
            except GuardError:
                raise
            except RuntimeError:
                # The new question is already committed; retain it with its
                # retry metadata rather than mutate the frozen candidate.
                pass
        return ('published' if created else 'merged'),attempted

    def publish_pending(self, limit: int = 1000) -> dict[str, int]:
        candidate_ids = [
            candidate["id"] for candidate in self.repository.list_background_pending_candidates(limit)
        ]
        return self.publish_candidates(candidate_ids)

    def enrich_unanswered_questions(
        self, limit: int = 10, *, local_date: str | None = None, daily_limit: int | None = None,
    ) -> tuple[int, int]:
        if self.processor.model is None:
            return 0, 0
        service = AnswerService(self.repository, self.processor.model)
        completed = 0
        attempted = 0
        local_date = local_date or datetime.now().astimezone().date().isoformat()
        for question_id in self.repository.list_unanswered_question_ids(limit):
            if daily_limit is not None and not self.repository.claim_daily_answer_attempt(
                question_id, local_date, daily_limit,
            ):
                break
            attempted += 1
            try:
                service.generate(question_id)
            except RuntimeError:
                continue
            completed += 1
        return attempted, completed
