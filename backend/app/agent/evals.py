import argparse
import json
from collections import Counter
from pathlib import Path

from app.processing.documents import _extract_segments
from app.questions.repository import _question_key
from app.search.service import SearchService
from app.sources.relevance import focused_term, post_matches_focus


def _metric(numerator: int, denominator: int) -> dict:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": round(numerator / denominator, 4) if denominator else None,
    }


def _evaluate_rag(rag_eval: dict) -> dict:
    class FixtureRepository:
        def list_search_entries(self):
            return ([
                {"id": index, "title": document["title"], "category": "评测",
                 "tags": [], "answer": document["answer"], "source_url": None}
                for index, document in enumerate(rag_eval["documents"], start=1)
            ], [])

    document_ids = {
        document["id"]: index for index, document in enumerate(rag_eval["documents"], start=1)
    }
    search = SearchService(FixtureRepository(), embedder=False)
    correct = 0
    for case in rag_eval["queries"]:
        results = search.search(case["query"], limit=1, read_only=True)
        correct += int(bool(results) and results[0]["question_id"] == document_ids[case["expected_document_id"]])
    return _metric(correct, len(rag_eval["queries"]))


def evaluate_fixture(path: Path) -> dict:
    fixture = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = fixture["cases"]
    formats = Counter(case["format"] for case in cases)
    expected_questions = {
        case["id"]: case["expected"][0]["question"]
        for case in cases if case["expected"]
    }
    expected_total = predicted_total = matched_total = paired_total = correct_pairs = 0
    answered_total = found_answers = duplicate_total = caught_duplicates = 0
    rejected_total = correct_rejections = 0
    for case in cases:
        segments = [(item["text"], None, item["location"]) for item in case["segments"]]
        body = "\n".join(item["text"] for item in case["segments"])
        rejected = not post_matches_focus(case["title"], body, focused_term(case["topic"]))
        if case.get("reject_source"):
            rejected_total += 1
            correct_rejections += int(rejected)
        predicted = [] if rejected else _extract_segments(segments)
        expected_total += len(case["expected"])
        predicted_total += len(predicted)
        by_question = {item.question: item for item in predicted}
        for expected in case["expected"]:
            actual = by_question.get(expected["question"])
            if actual is not None:
                matched_total += 1
            if expected["answer"] is not None:
                answered_total += 1
                if actual is not None:
                    paired_total += 1
                    found_answers += int(actual.answer is not None)
                    correct_pairs += int(actual.answer == expected["answer"])
            if expected.get("duplicate_of"):
                duplicate_total += 1
                original = expected_questions[expected["duplicate_of"]]
                caught_duplicates += int(
                    actual is not None and _question_key(actual.question) == _question_key(original)
                )

    unavailable = lambda reason: {"value": None, "reason": reason}
    return {
        "fixture_version": fixture["version"],
        "sample_count": len(cases),
        "formats": dict(formats),
        "connector_availability": "offline fixture; live connectors not tested",
        "metrics": {
            "question_precision": _metric(matched_total, predicted_total),
            "question_recall": _metric(matched_total, expected_total),
            "answer_pair_accuracy": _metric(correct_pairs, paired_total),
            "source_answer_coverage": _metric(found_answers, expected_total),
            "topic_rejection_rate": _metric(correct_rejections, rejected_total),
            "duplicate_recall": _metric(caught_duplicates, duplicate_total),
            "rag_retrieval_top1_accuracy": _evaluate_rag(fixture["rag_eval"]),
            "task_completion_rate": unavailable("No live task labels in the fixture"),
            "rag_citation_accuracy": unavailable("No manually checked citation cases yet"),
            "invalid_tool_call_rate": unavailable("Offline extraction does not call tools"),
            "median_duration_ms": unavailable("Fixture does not measure connector latency"),
            "token_cost_per_accepted_question": unavailable("Token usage is not recorded by the current model client"),
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Evaluate the fixed interview question fixture")
    parser.add_argument("fixture", type=Path)
    args = parser.parse_args()
    print(json.dumps(evaluate_fixture(args.fixture), ensure_ascii=False, indent=2))
