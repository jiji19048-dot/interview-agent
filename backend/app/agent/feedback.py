from app.agent.evaluation import SourceEvaluator
from app.questions.repository import QuestionRepository


class FeedbackService:
    def __init__(self, repository: QuestionRepository):
        self.repository = repository

    def record_question(self, question_id: int, kind: str, reason: str) -> dict:
        feedback = self.repository.record_question_feedback(question_id, kind, reason)
        source_id = feedback["source_config_id"]
        if source_id is not None:
            source = self.repository.get_source_record(source_id)
            recent = self.repository.recent_source_runs(source_id, limit=1)
            if source and recent:
                SourceEvaluator(self.repository).evaluate(source, recent[0])
        return feedback

    def reject_candidate(self, candidate_id: int, reason: str | None = None) -> None:
        source_id = self.repository.reject_candidate(candidate_id, reason)
        if source_id is not None and reason is not None:
            source = self.repository.get_source_record(source_id)
            recent = self.repository.recent_source_runs(source_id, limit=1)
            if source and recent:
                SourceEvaluator(self.repository).evaluate(source, recent[0])

    def restore_candidate(self, candidate_id: int) -> None:
        source_id = self.repository.restore_candidate(candidate_id)
        if source_id is not None:
            source = self.repository.get_source_record(source_id)
            recent = self.repository.recent_source_runs(source_id, limit=1)
            if source and recent:
                SourceEvaluator(self.repository).evaluate(source, recent[0])
