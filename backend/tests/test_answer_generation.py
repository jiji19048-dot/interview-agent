from datetime import datetime, timezone

from app.answers.service import AnswerService
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


class FakeModel:
    prompts = []

    def answer(self, prompt: str) -> str:
        self.prompts.append(prompt)
        assert "What is RAG?" in prompt
        assert "https://m.nowcoder.com/discuss/123" in prompt
        return "RAG combines retrieval and generation."


def test_generates_draft_for_unanswered_question(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    post = SourcePost(
        platform="nowcoder",
        source_id="123",
        canonical_url="https://m.nowcoder.com/discuss/123",
        body_text="What is RAG?",
        fetched_at=datetime.now(timezone.utc),
        content_kind="interview",
    )
    question_id = repo.approve(repo.add_candidate(post, "What is RAG?"), "RAG", ["RAG"])

    answer = AnswerService(repo, FakeModel()).generate(question_id)

    assert answer.startswith("RAG combines")
    assert repo.get_question(question_id)["answer_status"] == "ai_draft"


def test_generated_answer_prompt_requires_short_answer_for_one_question(tmp_path):
    class PromptModel:
        def __init__(self):
            self.prompt = ""

        def answer(self, prompt):
            self.prompt = prompt
            return "简短答案"

    repo = QuestionRepository(tmp_path / "bank.db")
    model = PromptModel()
    source = SourcePost(
        platform="nowcoder", source_id="prompt", body_text="什么是负载因子？",
        fetched_at=datetime.now(timezone.utc),
    )
    question_id = repo.approve(
        repo.add_candidate(source, "什么是负载因子？"),
        "Java", [],
    )

    AnswerService(repo, model).generate(question_id)

    assert "只回答当前这一道题" in model.prompt
    assert "简洁易懂" in model.prompt
    assert "300 字以内" in model.prompt


def test_source_answer_is_kept_and_cannot_be_replaced_by_generation(tmp_path):
    class NeverCallModel:
        def answer(self, prompt):
            raise AssertionError("Source answer must not call the model")

    repo = QuestionRepository(tmp_path / "bank.db")
    post = SourcePost(
        platform="nowcoder", source_id="with-answer",
        body_text="什么是 RAG？\n答案：检索增强生成。",
        fetched_at=datetime.now(timezone.utc),
    )
    candidate_id = repo.add_candidate(post, "什么是 RAG？", source_answer="检索增强生成。")
    question_id = repo.approve(candidate_id, "RAG", ["RAG"])

    question = repo.get_question(question_id)
    assert question["answer"] == "检索增强生成。"
    assert question["answer_status"] == "source_original"
    assert question["source_answer_raw"] == "检索增强生成。"
    try:
        AnswerService(repo, NeverCallModel()).generate(question_id)
    except ValueError as exc:
        assert "source" in str(exc).lower()
    else:
        raise AssertionError("Generation should reject source answers")


def test_format_source_answer_preserves_raw_evidence(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    post = SourcePost(
        platform="upload", source_id="formatted-answer",
        body_text="什么是 RAG？\n答案：先检索。  1. 召回  2. 生成",
        fetched_at=datetime.now(timezone.utc),
    )
    raw = "先检索。  1. 召回  2. 生成"
    question_id = repo.approve(repo.add_candidate(post, "什么是 RAG？", source_answer=raw), "RAG", [])

    formatted = AnswerService(repo, FakeModel()).format_source(question_id)

    assert formatted == "先检索。\n1. 召回\n2. 生成"
    assert repo.get_question(question_id)["answer_status"] == "source_formatted"
    assert repo.get_question(question_id)["source_answer_raw"] == raw
