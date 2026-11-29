import json
from pathlib import Path

from app.agent.intent_evals import evaluate_file, summarize_predictions


def test_intent_fixture_covers_all_routes_with_at_least_120_cases():
    path = Path(__file__).parent / "fixtures" / "agent_intent_cases.json"
    cases = json.loads(path.read_text(encoding="utf-8"))

    assert set(cases) == {
        "chat", "product_help", "knowledge_qa", "task_create", "task_modify",
        "task_run", "task_control", "task_status", "clarify",
    }
    assert sum(map(len, cases.values())) >= 120
    assert len({text for group in cases.values() for text in group}) == sum(map(len, cases.values()))


def test_intent_metrics_count_false_task_cards_and_macro_f1():
    rows = [
        ("chat", "chat"), ("knowledge_qa", "task_create"),
        ("task_create", "task_create"), ("task_status", "task_status"),
    ]

    result = summarize_predictions(rows)

    assert result["total"] == 4
    assert result["task_card_false_positives"] == 1
    assert result["task_create_recall"] == 1.0
    assert 0 < result["macro_f1"] < 1


def test_rule_fallback_never_creates_task_card_for_non_task_intents():
    path = Path(__file__).parent / "fixtures" / "agent_intent_cases.json"

    result = evaluate_file(path)

    assert result["metrics"]["task_card_false_positives"] == 0


def test_evaluation_can_sample_each_intent_evenly():
    path = Path(__file__).parent / "fixtures" / "agent_intent_cases.json"

    result = evaluate_file(path, per_intent=2)

    assert result["metrics"]["total"] == 18
