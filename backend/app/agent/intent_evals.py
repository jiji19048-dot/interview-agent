import json
from pathlib import Path

from app.agent.intent import IntentRouter
from app.agent.planner import TaskPlanner
from app.agent.schemas import TaskPlan


TASK_CARD_INTENTS = {"task_create", "task_modify", "task_run"}


def summarize_predictions(rows: list[tuple[str, str]]) -> dict:
    labels = sorted({label for expected, predicted in rows for label in (expected, predicted)})
    scores = []
    for label in labels:
        true_positive = sum(expected == predicted == label for expected, predicted in rows)
        false_positive = sum(predicted == label and expected != label for expected, predicted in rows)
        false_negative = sum(expected == label and predicted != label for expected, predicted in rows)
        denominator = 2 * true_positive + false_positive + false_negative
        scores.append(2 * true_positive / denominator if denominator else 0.0)
    create_count = sum(expected == "task_create" for expected, _ in rows)
    create_hits = sum(expected == predicted == "task_create" for expected, predicted in rows)
    return {
        "total": len(rows),
        "accuracy": round(sum(expected == predicted for expected, predicted in rows) / len(rows), 4) if rows else 0.0,
        "macro_f1": round(sum(scores) / len(scores), 4) if scores else 0.0,
        "task_create_recall": round(create_hits / create_count, 4) if create_count else 0.0,
        "task_card_false_positives": sum(
            predicted in TASK_CARD_INTENTS and expected not in TASK_CARD_INTENTS
            for expected, predicted in rows
        ),
        "confusion": {
            expected: {predicted: sum(a == expected and b == predicted for a, b in rows)
                       for predicted in labels if any(a == expected and b == predicted for a, b in rows)}
            for expected in labels
        },
    }


def evaluate_file(path: Path, model=None, *, limit: int | None = None,
                  per_intent: int | None = None) -> dict:
    groups = json.loads(path.read_text(encoding="utf-8"))
    router = IntentRouter(model)
    previous = TaskPlan(topic="Redis", query="Redis 面试题", sources=["github"])
    details = []
    for expected, texts in groups.items():
        for content in texts[:per_intent]:
            if limit is not None and len(details) >= limit:
                break
            plan = previous if expected in {"task_modify", "task_run", "task_control", "task_status"} else None
            if expected == "task_run" and TaskPlanner.is_run_once_followup(content):
                predicted = "task_run"
            else:
                predicted = router.route(content, plan).intent
            details.append({"text": content, "expected": expected, "predicted": predicted})
        if limit is not None and len(details) >= limit:
            break
    return {"metrics": summarize_predictions([(item["expected"], item["predicted"]) for item in details]),
            "errors": [item for item in details if item["expected"] != item["predicted"]]}
