"""Consistent SQLite/media backup and read-only verification; never restores data."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3


DATABASES = ('questions.db', 'agent-runtime.sqlite', 'agent-checkpoints.sqlite', 'agent-memory.sqlite')
CRITICAL = {'questions', 'candidates', 'agent_tasks', 'agent_messages'}


def file_hash(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def table_fingerprint(db, table, columns=None):
    quote = lambda name: '"' + name.replace('"', '""') + '"'
    columns = columns or [row[1] for row in db.execute(f'PRAGMA table_info({quote(table)})')]
    digest = hashlib.sha256()
    count = 0
    for row in db.execute('SELECT ' + ','.join(map(quote, columns)) + ' FROM ' + quote(table) + ' ORDER BY rowid'):
        digest.update(json.dumps(list(row), ensure_ascii=False, separators=(',', ':'),
            default=lambda value: {'bytes': value.hex()}).encode('utf-8') + b'\n')
        count += 1
    return {'columns': columns, 'count': count, 'sha256': digest.hexdigest()}


def inspect_database(path):
    with sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True) as db:
        integrity = db.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            raise RuntimeError(f'Integrity check failed: {Path(path).name}')
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {'integrity': integrity, 'sha256': file_hash(path),
                'tables': {table: table_fingerprint(db, table) for table in sorted(tables & CRITICAL)}}


def create_snapshot(source, destination):
    source, destination = Path(source).resolve(strict=True), Path(destination).resolve()
    if not (source / 'questions.db').is_file():
        raise FileNotFoundError('questions.db')
    if source == destination or source in destination.parents:
        raise ValueError('Snapshot must be outside the business data directory')
    if destination.exists():
        raise FileExistsError(str(destination))
    existing = [name for name in DATABASES if (source / name).is_file()]
    # Stop services first. Hold write reservations across all four databases
    # while backup connections read committed data including WAL contents.
    with ExitStack() as stack:
        locked = {}
        for name in existing:
            db = sqlite3.connect(source / name, timeout=10, isolation_level=None)
            stack.callback(db.close)
            db.execute('BEGIN IMMEDIATE')
            locked[name] = db
        db = locked['questions.db']
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_runs'").fetchone():
            if db.execute("SELECT 1 FROM agent_runs WHERE status='running'").fetchone():
                raise RuntimeError('Cannot snapshot while agent runs are running')
        destination.mkdir(parents=True, exist_ok=False)
        report = {'created_at': datetime.now(timezone.utc).isoformat(), 'source': str(source),
                  'databases': {}, 'media': {}}
        for name in existing:
            with sqlite3.connect((source / name).as_uri() + '?mode=ro', uri=True) as reader:
                with sqlite3.connect(destination / name) as target:
                    reader.backup(target)
            report['databases'][name] = inspect_database(destination / name)
        media = source / 'media'
        if media.is_dir():
            shutil.copytree(media, destination / 'media')
            report['media'] = {str(path.relative_to(media)): file_hash(path)
                for path in media.rglob('*') if path.is_file()}
        (destination / 'manifest.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def verify_snapshot(destination):
    destination = Path(destination)
    report = json.loads((destination / 'manifest.json').read_text(encoding='utf-8'))
    for name, expected in report['databases'].items():
        if inspect_database(destination / name) != expected:
            raise RuntimeError(f'Snapshot verification failed: {name}')
    for name, expected in report['media'].items():
        if file_hash(destination / 'media' / name) != expected:
            raise RuntimeError(f'Media verification failed: {name}')
    return {'ok': True, 'databases': len(report['databases']), 'media_files': len(report['media'])}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path, nargs='?')
    args = parser.parse_args()
    if args.destination:
        create_snapshot(args.source, args.destination)
        print(json.dumps(verify_snapshot(args.destination)))
    else:
        print(json.dumps(verify_snapshot(args.source)))
