"""A fresh distribution keeps taxonomy, never a previous user's runtime data."""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.questions.repository import QuestionRepository


SEED = Path(__file__).parents[1] / 'app/questions/data/categories.json'


def test_fresh_install_preserves_the_complete_published_category_tree(tmp_path):
    expected = json.loads(SEED.read_text(encoding='utf-8'))['categories']
    repo = QuestionRepository(tmp_path / 'questions.db')
    actual = repo.list_categories(include_inactive=True)
    assert len(actual) == len(expected) == 22
    by_id = {row['id']: row for row in actual}
    for row in expected:
        category = by_id[row['id']]
        for field in ('name', 'parent_id', 'sort_order', 'active', 'aliases', 'keywords'):
            assert category[field] == row[field]
        assert category['direct_count'] == category['question_count'] == 0
    assert not repo.list_questions()


def test_reopening_an_existing_database_does_not_reset_user_categories(tmp_path):
    repo = QuestionRepository(tmp_path / 'questions.db')
    with repo._connect() as db:
        db.execute("UPDATE categories SET name='本地自定义名称',active=0 WHERE id=22")
    reopened = QuestionRepository(tmp_path / 'questions.db')
    rows = {row['id']: row for row in reopened.list_categories(include_inactive=True)}
    assert len(rows) == 22
    assert rows[22]['name'] == '本地自定义名称'
    assert not rows[22]['active']


def test_new_application_has_no_questions_history_or_model_secret(tmp_path, monkeypatch):
    for key in ('DEEPSEEK_API_KEY', 'INTERVIEW_BANK_API_KEY', 'INTERVIEW_BANK_API_BASE',
                'INTERVIEW_BANK_CHAT_MODEL'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('INTERVIEW_BANK_ENV_FILE', str(tmp_path / 'absent.env'))
    app = create_app(tmp_path, seed_defaults=True)
    with TestClient(app) as client:
        assert client.get('/api/questions').json() == []
        assert client.get('/api/agent/conversations').json() == []
        assert not client.get('/api/settings/model').json()['configured']
        assert len(client.get('/api/categories').json()) == 22
    with app.state.agent_service.repository._connect() as db:
        for table in ('questions', 'candidates', 'document_chunks', 'search_embeddings',
                      'crawl_runs', 'agent_conversations', 'agent_messages', 'agent_tasks',
                      'agent_events', 'agent_templates', 'agent_schedules', 'agent_workflows',
                      'practice_sessions', 'practice_attempts', 'interview_sessions',
                      'category_changes', 'publication_receipts'):
            assert db.execute('SELECT count(*) FROM ' + table).fetchone()[0] == 0, table
    assert not (tmp_path / 'model-settings.json').exists()
    assert not list((tmp_path / 'media').rglob('*.*'))
