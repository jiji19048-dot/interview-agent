from scripts.audit_legacy_langgraph import audit


def test_legacy_audit_missing_database_is_safe(tmp_path):
    result=audit(tmp_path/'missing.sqlite')
    assert result['safe_to_archive'] is True


def test_legacy_audit_reports_checkpoint_threads_read_only(tmp_path):
    path=tmp_path/'legacy.sqlite'
    import sqlite3
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE checkpoints(thread_id TEXT)')
        db.executemany('INSERT INTO checkpoints VALUES (?)',[('task:1:v1',),('task:1:v1',),('task:2:v1',)])
    result=audit(path)
    assert result['checkpoint_threads']==2 and result['safe_to_archive'] is False
