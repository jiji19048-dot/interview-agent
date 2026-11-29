import importlib.util
import sqlite3
from pathlib import Path

import pytest


def snapshot_module():
    path = Path(__file__).parents[1] / 'scripts' / 'repair_snapshot.py'
    spec = importlib.util.spec_from_file_location('repair_snapshot', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_snapshot_preserves_wal_rows_and_produces_verifiable_manifest(tmp_path):
    source = tmp_path / 'app'
    source.mkdir()
    with sqlite3.connect(source / 'questions.db') as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE questions(id INTEGER PRIMARY KEY,question TEXT)')
        db.execute("INSERT INTO questions VALUES(1,'Redis RDB?')")
        db.commit()
        module = snapshot_module()
        destination = tmp_path / 'backup'
        report = module.create_snapshot(source, destination)
        assert report['databases']['questions.db']['integrity'] == 'ok'
        assert report['databases']['questions.db']['tables']['questions']['count'] == 1
        assert module.verify_snapshot(destination)['ok'] is True
        with sqlite3.connect(destination / 'questions.db') as copy:
            assert copy.execute('SELECT question FROM questions').fetchone()[0] == 'Redis RDB?'
        with pytest.raises(FileExistsError):
            module.create_snapshot(source, destination)


def test_snapshot_refuses_a_running_task(tmp_path):
    source = tmp_path / 'app'
    source.mkdir()
    with sqlite3.connect(source / 'questions.db') as db:
        db.execute('CREATE TABLE agent_runs(status TEXT)')
        db.execute("INSERT INTO agent_runs VALUES('running')")
    with pytest.raises(RuntimeError, match='running'):
        snapshot_module().create_snapshot(source, tmp_path / 'backup')
