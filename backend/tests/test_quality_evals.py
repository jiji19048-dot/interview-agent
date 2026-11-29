from pathlib import Path

from app.agent.evals import evaluate_fixture


FIXTURE = Path(__file__).parent / "fixtures" / "agent_eval" / "v1.json"


def test_fixed_quality_fixture_reports_counts_and_unavailable_metrics():
    report = evaluate_fixture(FIXTURE)

    assert report["fixture_version"] == 1
    assert report["sample_count"] == 8
    assert report["formats"] == {"web": 5, "pdf_text": 1, "image_ocr": 2}
    assert report["metrics"]["question_recall"]["denominator"] == 7
    assert report["metrics"]["source_answer_coverage"]["denominator"] == 7
    assert report["metrics"]["token_cost_per_accepted_question"]["value"] is None
    assert report["metrics"]["rag_retrieval_top1_accuracy"] == {
        "numerator": 3, "denominator": 3, "value": 1.0,
    }
    assert report["metrics"]["rag_citation_accuracy"]["value"] is None
    assert report["connector_availability"] == "offline fixture; live connectors not tested"


def test_fixed_quality_fixture_catches_topic_drift_and_near_duplicate():
    report = evaluate_fixture(FIXTURE)

    assert report["metrics"]["topic_rejection_rate"]["numerator"] == 1
    assert report["metrics"]["duplicate_recall"]["denominator"] == 1
    assert report["metrics"]["duplicate_recall"]["numerator"] == 1
