from app.questions.repository import QuestionRepository
from app.main import create_app
from fastapi.testclient import TestClient


def test_keyword_source_can_be_edited_and_archived_without_losing_history(tmp_path):
    repository = QuestionRepository(tmp_path / "bank.db")
    source = repository.create_source("nowcoder", "Agent 面经", 10, topic="AI Agent")
    repository.start_run(source["id"], "2026-10-26")

    updated = repository.update_source(
        source["id"], keywords="Agent 开发面经", daily_limit=8, topic="Agent 开发",
    )
    repository.archive_source(source["id"])

    assert updated["keywords"] == "Agent 开发面经"
    assert updated["daily_limit"] == 8
    assert updated["topic"] == "Agent 开发"
    assert repository.list_sources() == []
    assert repository.list_source_runs()[0]["source_config_id"] == source["id"]


def test_default_keyword_library_is_seeded_only_once(tmp_path):
    repository = QuestionRepository(tmp_path / "bank.db")

    repository.ensure_default_sources()
    first = repository.list_sources()
    repository.archive_source(first[0]["id"])
    repository.ensure_default_sources()

    assert {item["platform"] for item in first} == {"douyin", "xhs", "nowcoder", "github"}
    assert any("Agent" in item["keywords"] for item in first)
    assert len(repository.list_sources()) == len(first) - 1


def test_default_keywords_are_added_beside_existing_user_source(tmp_path):
    repository = QuestionRepository(tmp_path / "bank.db")
    custom = repository.create_source("douyin", "用户自己的题目", 3)

    repository.ensure_default_sources()

    sources = repository.list_sources()
    assert any(item["id"] == custom["id"] and item["daily_limit"] == 3 for item in sources)
    assert any(item["platform"] == "nowcoder" for item in sources)
    assert any(item["platform"] == "github" for item in sources)


def test_keyword_source_api_supports_edit_and_archive(tmp_path):
    client = TestClient(create_app(tmp_path))
    source = client.post("/api/sources", json={
        "platform": "nowcoder", "keywords": "Agent 面经",
        "topic": "AI Agent", "daily_limit": 10,
    }).json()

    response = client.patch(f"/api/sources/{source['id']}", json={
        "keywords": "Agent 开发面经", "topic": "Agent 开发", "daily_limit": 8,
    })
    preview = client.post(f"/api/sources/{source['id']}/change-requests", params={"request_id":"source-test"}).json()
    decision = client.post(f"/api/source-changes/{preview['id']}/decision", json={
        "decision":"approve", "scope_hash":preview["scope_hash"], "request_id":"source-test-approve"})
    deleted = client.delete(f"/api/sources/{source['id']}", headers={"X-Source-Approval":preview["id"]})

    assert response.status_code == 200
    assert response.json()["keywords"] == "Agent 开发面经"
    assert response.json()["topic"] == "Agent 开发"
    assert decision.status_code == 200
    assert deleted.status_code == 200
    assert client.get("/api/sources").json() == []
