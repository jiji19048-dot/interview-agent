import re

from app.questions.repository import QuestionRepository
from app.search.service import AnswerModel


ANSWER_PROMPT_RULES = (
    "你是面试题答案助手。只回答当前这一道题，不回答原文中的其他问题。"
    "答案要简洁易懂：先给一句直接结论，再用不超过 3 个要点解释；总长度控制在 300 字以内。"
    "不要复述题目，不要编造项目经历、数据或来源；不确定时明确说不确定。"
)


class AnswerService:
    def __init__(self, repository: QuestionRepository, model: AnswerModel):
        self.repository = repository
        self.model = model

    def generate(self, question_id: int, *, before_save=None) -> str:
        if before_save is not None:before_save()
        question = self.repository.get_question(question_id)
        if question is None:
            raise ValueError("Question not found")
        if question["answer_status"] not in {None, "ai_draft"}:
            raise ValueError("Reviewed or source answer cannot be overwritten")
        sources = "\n".join(
            source["source_url"] or source["source_title"] or source["original_text"]
            for source in question["sources"]
        )
        prompt = (
            f"{ANSWER_PROMPT_RULES}\n"
            f"题目：{question['title']}\n原始来源：\n{sources}"
        )
        try:
            answer = self.model.answer(prompt).strip()
            if not answer:
                raise RuntimeError("Model API returned an empty answer")
        except RuntimeError as exc:
            if before_save is not None:before_save()
            self.repository.set_question_answer_error(question_id, str(exc))
            raise
        if before_save is not None:
            self.repository.save_answer(question_id,answer,'ai_draft',before_save=before_save)
        else:
            self.repository.save_answer(question_id, answer, "ai_draft")
        return answer

    def generate_candidate(self, candidate_id: int) -> str:
        candidate = self.repository.get_candidate(candidate_id)
        if candidate is None or candidate["status"] != "pending":
            raise ValueError("Candidate is missing or already reviewed")
        if candidate["source_answer"]:
            raise ValueError("Source answer exists; AI generation is unnecessary")
        prompt = (
            f"{ANSWER_PROMPT_RULES}\n"
            f"题目：{candidate['normalized_text']}\n"
            f"原始来源：{candidate['source_url'] or candidate['source_title'] or candidate['source_id']}"
        )
        try:
            answer = self.model.answer(prompt).strip()
            if not answer:
                raise RuntimeError("Model API returned an empty answer")
        except RuntimeError as exc:
            self.repository.set_candidate_answer_error(candidate_id, str(exc))
            raise
        self.repository.save_candidate_draft(candidate_id, answer)
        return answer

    def format_source(self, question_id: int) -> str:
        question = self.repository.get_question(question_id)
        if question is None:
            raise ValueError("Question not found")
        if not question["source_answer_raw"]:
            raise ValueError("No source answer to format")
        if question["answer_status"] == "reviewed":
            raise ValueError("Reviewed answer cannot be overwritten")
        raw = question["source_answer_raw"].replace("\r\n", "\n")
        formatted = re.sub(r"[ \t]{2,}(?=\d+[.、]\s)", "\n", raw)
        formatted = "\n".join(line.strip() for line in formatted.splitlines() if line.strip())
        self.repository.save_answer(question_id, formatted, "source_formatted")
        return formatted
