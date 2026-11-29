from datetime import datetime, timezone
import sqlite3

from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def post(source_id: str, text: str) -> SourcePost:
    return SourcePost(
        platform="nowcoder",
        source_id=source_id,
        canonical_url=f"https://m.nowcoder.com/discuss/{source_id}",
        title="Backend interview",
        body_text=text,
        fetched_at=datetime.now(timezone.utc),
        content_kind="interview",
    )


def test_repeated_source_does_not_create_another_candidate(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")

    first = repo.add_candidate(post("123", "What is RAG?"), "What is RAG?")
    second = repo.add_candidate(post("123", "What is RAG?"), "What is RAG?")

    assert first == second
    assert len(repo.list_candidates()) == 1


def test_same_question_from_two_sources_preserves_both_links(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    first = repo.add_candidate(post("123", "What is RAG?"), "What is RAG?")
    second = repo.add_candidate(post("456", "Explain RAG"), "Explain RAG")

    question_id = repo.approve(first, "RAG、检索与知识库", ["RAG", "检索"])
    repo.merge_candidate(second, question_id)

    question = repo.get_question(question_id)
    assert question["category"] == "RAG、检索与知识库"
    assert question["tags"] == ["RAG", "检索"]
    assert {source["source_id"] for source in question["sources"]} == {"123", "456"}
    assert len(question["original_phrasings"]) == 2


def test_deleted_question_is_hidden_and_not_recreated_by_later_collection(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    first = repo.add_candidate(post("first", "什么是 RAG？"), "什么是 RAG？")
    question_id, _ = repo.publish_candidate(first, "RAG", ["RAG"])

    assert repo.delete_question(question_id) is True
    assert repo.delete_question(question_id) is False
    assert repo.get_question(question_id) is None
    assert repo.list_questions() == []
    assert question_id not in repo.list_unanswered_question_ids()
    assert repo.get_candidate(first)["question_id"] == question_id

    second = repo.add_candidate(post("second", "什么是 RAG？"), "什么是 RAG？")
    matched_id, created = repo.publish_candidate(second, "RAG", ["RAG"])
    assert (matched_id, created) == (question_id, False)
    assert repo.list_questions() == []


def test_automatic_publication_merges_equivalent_questions_and_keeps_reviewed_answer(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    first = repo.add_candidate(post("first", "什么是 RAG？"), "什么是 RAG？", source_answer="原帖答案")
    first_question, first_created = repo.publish_candidate(first, "RAG", ["RAG"])
    repo.save_answer(first_question, "人工修订答案", "reviewed")
    second = repo.add_candidate(post("second", "什么是RAG?"), "什么是RAG?", source_answer="第二来源答案")

    second_question, second_created = repo.publish_candidate(second, "RAG", ["RAG", "检索"])

    assert first_created is True
    assert second_created is False
    assert second_question == first_question
    question = repo.get_question(first_question)
    assert question["answer"] == "人工修订答案"
    assert question["answer_status"] == "reviewed"
    assert len(question["sources"]) == 2
    assert repo.get_candidate(second)["status"] == "merged"


def test_manual_classification_survives_later_automatic_source_merge(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    first = repo.add_candidate(post("first", "什么是 RAG？"), "什么是 RAG？")
    question_id, _ = repo.publish_candidate(first, "待分类", [])

    repo.update_question_classification(question_id, "RAG、检索与知识库", ["RAG", "检索"])
    second = repo.add_candidate(post("second", "什么是RAG?"), "什么是RAG?")
    repo.publish_candidate(second, "Agent 基础、框架与架构", ["Agent"])

    question = repo.get_question(question_id)
    assert question["category"] == "RAG、检索与知识库"
    assert question["tags"] == ["RAG", "检索"]


def test_ai_answer_does_not_replace_reviewed_answer(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    candidate = repo.add_candidate(post("123", "What is RAG?"), "What is RAG?")
    question_id = repo.approve(candidate, "RAG、检索与知识库", ["RAG"])
    repo.save_answer(question_id, "Reviewed answer", "reviewed")

    changed = repo.save_answer(question_id, "Generated answer", "ai_draft")

    assert changed is False
    assert repo.get_question(question_id)["answer"] == "Reviewed answer"


def test_later_source_answer_replaces_unreviewed_draft_for_same_post(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    source = post("late-answer", "What is RAG?")
    candidate_id = repo.add_candidate(source, "What is RAG?")
    question_id = repo.approve(candidate_id, "RAG", [])
    repo.save_answer(question_id, "AI draft", "ai_draft")

    assert repo.add_candidate(source, "What is RAG?", source_answer="Retrieval augmented generation.") == candidate_id

    question = repo.get_question(question_id)
    assert question["answer"] == "Retrieval augmented generation."
    assert question["answer_status"] == "source_original"


def test_merging_source_answer_preserves_formatted_answer(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    first = repo.add_candidate(post("first", "What is RAG?"), "What is RAG?", source_answer="Raw original")
    question_id = repo.approve(first, "RAG", [])
    repo.save_answer(question_id, "Formatted original", "source_formatted")
    second = repo.add_candidate(post("second", "What is RAG?"), "What is RAG?", source_answer="Another source")

    repo.merge_candidate(second, question_id)

    question = repo.get_question(question_id)
    assert question["answer"] == "Formatted original"
    assert question["answer_status"] == "source_formatted"
    assert {source["source_answer"] for source in question["sources"]} == {"Raw original", "Another source"}


def test_existing_database_gets_answer_columns_without_losing_questions(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE questions (id INTEGER PRIMARY KEY, title TEXT, category TEXT, tags_json TEXT, answer TEXT, answer_status TEXT, review_status TEXT, created_at TEXT)")
        connection.execute("CREATE TABLE candidates (id INTEGER PRIMARY KEY, platform TEXT, source_id TEXT, source_url TEXT, source_title TEXT, source_body TEXT, published_at TEXT, interview_at TEXT, fetched_at TEXT, content_kind TEXT, original_text TEXT, normalized_text TEXT, evidence_asset_sha256 TEXT, evidence_location TEXT, ocr_text TEXT, status TEXT, question_id INTEGER)")
        connection.execute("INSERT INTO questions VALUES (1, 'What is RAG?', 'RAG', '[]', NULL, NULL, 'new', '2026-10-25')")

    repo = QuestionRepository(path)

    assert repo.get_question(1)["title"] == "What is RAG?"
    assert repo.get_question(1)["source_answer_raw"] is None
    with repo._connect() as connection:
        assert "source_answer" in {row["name"] for row in connection.execute("PRAGMA table_info(candidates)")}
