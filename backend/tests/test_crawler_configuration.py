from pathlib import Path
from runpy import run_path


def configured_limit():
    script = Path(__file__).resolve().parents[1] / "scripts" / "mediacrawler_server.py"
    return run_path(str(script))["configured_limit"]()


def test_crawler_limit_uses_per_source_budget(monkeypatch):
    monkeypatch.setenv("INTERVIEW_BANK_CRAWLER_LIMIT", "25")

    assert configured_limit() == 25


def test_crawler_limit_is_capped(monkeypatch):
    monkeypatch.setenv("INTERVIEW_BANK_CRAWLER_LIMIT", "1000")

    assert configured_limit() == 50
