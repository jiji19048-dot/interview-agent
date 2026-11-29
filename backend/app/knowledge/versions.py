import json
from datetime import datetime, timezone


def _now():
    return datetime.now(timezone.utc).isoformat()


class KnowledgeGraphVersionService:
    """Versioned publish layer for formal knowledge points and relations."""

    def __init__(self, knowledge):
        self.knowledge = knowledge
        self.repo = knowledge.repo
        with self.repo._connect() as conn:
            conn.executescript('''
            CREATE TABLE IF NOT EXISTS knowledge_graph_versions (
                version INTEGER PRIMARY KEY, parent_version INTEGER,
                status TEXT NOT NULL, change_json TEXT NOT NULL,
                snapshot_json TEXT NOT NULL, created_at TEXT NOT NULL,
                published_at TEXT
            );
            CREATE TABLE IF NOT EXISTS knowledge_graph_state (
                id INTEGER PRIMARY KEY CHECK(id=1), current_version INTEGER NOT NULL
            );
            ''')
            if conn.execute('SELECT 1 FROM knowledge_graph_versions LIMIT 1').fetchone() is None:
                snapshot = self._snapshot(conn)
                conn.execute('''INSERT INTO knowledge_graph_versions
                    (version,parent_version,status,change_json,snapshot_json,created_at,published_at)
                    VALUES (1,NULL,'published',?,?,?,?)''',
                    (json.dumps({'kind': 'baseline'}, ensure_ascii=False), json.dumps(snapshot, ensure_ascii=False), _now(), _now()))
                conn.execute('INSERT OR REPLACE INTO knowledge_graph_state (id,current_version) VALUES (1,1)')
            elif conn.execute('SELECT 1 FROM knowledge_graph_state WHERE id=1').fetchone() is None:
                version = conn.execute('SELECT MAX(version) FROM knowledge_graph_versions').fetchone()[0] or 1
                conn.execute('INSERT INTO knowledge_graph_state (id,current_version) VALUES (1,?)', (version,))

    @staticmethod
    def _snapshot(conn):
        points = [dict(row) for row in conn.execute('SELECT * FROM knowledge_points ORDER BY id')]
        relations = [dict(row) for row in conn.execute('SELECT * FROM knowledge_relations ORDER BY source,target,kind')]
        return {'points': points, 'relations': relations}

    def _row(self, conn, version):
        row = conn.execute('SELECT * FROM knowledge_graph_versions WHERE version=?', (version,)).fetchone()
        if row is None:
            raise LookupError('图谱版本不存在')
        result = dict(row)
        result['change'] = json.loads(result.pop('change_json'))
        result['snapshot'] = json.loads(result.pop('snapshot_json'))
        return result

    def current(self):
        with self.repo._connect() as conn:
            current = conn.execute('SELECT current_version FROM knowledge_graph_state WHERE id=1').fetchone()
            return self._row(conn, current['current_version'])

    def list(self, limit=50):
        with self.repo._connect() as conn:
            rows = [dict(row) for row in conn.execute(
                'SELECT version,parent_version,status,change_json,created_at,published_at FROM knowledge_graph_versions ORDER BY version DESC LIMIT ?',
                (max(1, min(int(limit), 200)),))]
        for row in rows:
            row['change'] = json.loads(row.pop('change_json'))
        return rows

    def publish(self, change):
        with self.repo._connect() as conn:
            current = conn.execute('SELECT current_version FROM knowledge_graph_state WHERE id=1').fetchone()['current_version']
            version = conn.execute('SELECT COALESCE(MAX(version),0)+1 FROM knowledge_graph_versions').fetchone()[0]
            snapshot = self._snapshot(conn)
            now = _now()
            conn.execute('''INSERT INTO knowledge_graph_versions
                (version,parent_version,status,change_json,snapshot_json,created_at,published_at)
                VALUES (?,?,?,?,?,?,?)''',
                (version, current, 'published', json.dumps(change, ensure_ascii=False),
                 json.dumps(snapshot, ensure_ascii=False), now, now))
            conn.execute('UPDATE knowledge_graph_state SET current_version=? WHERE id=1', (version,))
            return self._row(conn, version)

    def diff(self, left_version, right_version):
        with self.repo._connect() as conn:
            left = self._row(conn, int(left_version))
            right = self._row(conn, int(right_version))
        left_points = {row['id']: row for row in left['snapshot']['points']}
        right_points = {row['id']: row for row in right['snapshot']['points']}
        left_relations = {(row['source'], row['target'], row['kind']): row for row in left['snapshot']['relations']}
        right_relations = {(row['source'], row['target'], row['kind']): row for row in right['snapshot']['relations']}
        return {
            'from_version': left['version'], 'to_version': right['version'],
            'added_points': [right_points[key] for key in right_points.keys() - left_points.keys()],
            'removed_points': [left_points[key] for key in left_points.keys() - right_points.keys()],
            'changed_points': [right_points[key] for key in right_points.keys() & left_points.keys() if right_points[key] != left_points[key]],
            'added_relations': [right_relations[key] for key in right_relations.keys() - left_relations.keys()],
            'removed_relations': [left_relations[key] for key in left_relations.keys() - right_relations.keys()],
        }

    def rollback(self, version, *, confirmation):
        version = int(version)
        expected = f'回滚到版本 {version}'
        if confirmation != expected:
            raise ValueError(f'请输入“{expected}”确认回滚')
        with self.repo._connect() as conn:
            target = self._row(conn, version)
            current = conn.execute('SELECT current_version FROM knowledge_graph_state WHERE id=1').fetchone()['current_version']
            if current == version:
                return {'version': version, 'rolled_back_from': current, 'changed': False}
            target_ids = {row['id'] for row in target['snapshot']['points']}
            if 'knowledge_collection_goals' in {row['name'] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'") }:
                dangling = conn.execute(
                    'SELECT 1 FROM knowledge_collection_goals WHERE point_id NOT IN (%s) LIMIT 1' % ','.join('?' * max(1, len(target_ids))),
                    tuple(target_ids) if target_ids else ('__none__',),
                ).fetchone()
                if dangling:
                    raise ValueError('目标版本会移除仍被补题目标引用的知识点')
            conn.execute('PRAGMA foreign_keys=OFF')
            conn.execute('DELETE FROM knowledge_relations')
            conn.execute('DELETE FROM knowledge_points')
            point_rows = target['snapshot']['points']
            if point_rows:
                columns = list(point_rows[0])
                conn.executemany(
                    f"INSERT INTO knowledge_points ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})",
                    [tuple(row[column] for column in columns) for row in point_rows],
                )
            relation_rows = target['snapshot']['relations']
            if relation_rows:
                columns = list(relation_rows[0])
                conn.executemany(
                    f"INSERT INTO knowledge_relations ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})",
                    [tuple(row[column] for column in columns) for row in relation_rows],
                )
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute("UPDATE knowledge_graph_versions SET status='rolled_back' WHERE version>? AND status='published'", (version,))
            conn.execute("UPDATE knowledge_graph_versions SET status='published' WHERE version=?", (version,))
            conn.execute('UPDATE knowledge_graph_state SET current_version=? WHERE id=1', (version,))
            return {'version': version, 'rolled_back_from': current, 'changed': True}
