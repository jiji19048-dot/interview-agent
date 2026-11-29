"""Host-owned, scope-checked memory primitives for agent groups.

This module deliberately exposes no model tool. Callers must provide the
authenticated local owner and a user-message reference for durable memories.
Group working context is private to one root and one group.
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


_PREFERENCE_KEYS = {
    'answer.style': {'verbosity': {'concise', 'balanced', 'detailed'}},
    'preferred_sources': None,
    'preferred_difficulty': {'value': {'basic', 'advanced', 'expert', 'any'}},
}
_GROUPS = {'A', 'B', 'C', 'D', 'E', 'F'}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class MemoryService:
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS agent_memory_deleted_conversations (
                owner TEXT NOT NULL, conversation_id TEXT NOT NULL, PRIMARY KEY(owner,conversation_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS agent_memories (
                memory_id TEXT NOT NULL, version INTEGER NOT NULL, owner TEXT NOT NULL,
                kind TEXT NOT NULL, scope_json TEXT NOT NULL, key TEXT NOT NULL,
                value_json TEXT NOT NULL, source_message_id TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(memory_id,version))''')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS agent_memory_active_key
                ON agent_memories(owner,kind,scope_json,key) WHERE status='active' ''')
            db.execute('''CREATE TABLE IF NOT EXISTS agent_group_context (
                context_id TEXT PRIMARY KEY, owner TEXT NOT NULL, conversation_id TEXT NOT NULL,
                root_id TEXT NOT NULL, group_key TEXT NOT NULL, source_event_id TEXT NOT NULL,
                role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL,
                UNIQUE(owner,root_id,group_key,source_event_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS agent_memory_audit (
                event_id TEXT PRIMARY KEY, memory_id TEXT, version INTEGER, owner TEXT NOT NULL,
                action TEXT NOT NULL, source_message_id TEXT, created_at TEXT NOT NULL)''')

    @staticmethod
    def _validate_value(key, value):
        if key not in _PREFERENCE_KEYS or not isinstance(value, (dict, list, str)):
            raise ValueError('不支持的偏好键或值')
        if len(_json(value)) > 2000:
            raise ValueError('记忆内容过长')
        schema = _PREFERENCE_KEYS[key]
        if schema is not None:
            if not isinstance(value, dict) or set(value) != set(schema):
                raise ValueError('偏好值格式不正确')
            field, allowed = next(iter(schema.items()))
            if value[field] not in allowed:
                raise ValueError('偏好值超出允许范围')
        elif (not isinstance(value, list) or len(value) > 10
              or any(not isinstance(item, str) or not 1 <= len(item) <= 80 for item in value)):
            raise ValueError('来源偏好必须是最多10个短名称')

    @staticmethod
    def _scope(conversation_id=None, capability=None):
        if conversation_id is not None and (not isinstance(conversation_id, str) or not conversation_id):
            raise ValueError('会话范围无效')
        if capability is not None and capability not in {'qa', 'collection', 'governance', 'graph', 'learning'}:
            raise ValueError('能力范围无效')
        return {'conversation_id': conversation_id, 'capability': capability}

    def remember_preference(self, owner, key, value, *, source_message_id,
                            conversation_id=None, capability=None, expected_version=None):
        if not isinstance(owner, str) or not owner or not isinstance(source_message_id, str) or not source_message_id:
            raise ValueError('必须提供服务端用户和明确的用户消息引用')
        self._validate_value(key, value)
        scope = self._scope(conversation_id, capability)
        scope_json, value_json, now = _json(scope), _json(value), _now()
        with sqlite3.connect(self.path, timeout=10, isolation_level=None) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            if conversation_id is not None and db.execute('SELECT 1 FROM agent_memory_deleted_conversations WHERE owner=? AND conversation_id=?',(owner,conversation_id)).fetchone():
                raise ValueError('会话已删除')
            active = db.execute('''SELECT * FROM agent_memories WHERE owner=? AND kind='user_preference'
                AND scope_json=? AND key=? AND status='active' ''', (owner, scope_json, key)).fetchone()
            if active and json.loads(active['value_json']) == value:
                db.commit()
                return self._view(active)
            if active:
                if expected_version != active['version']:
                    db.rollback()
                    raise ValueError('记忆版本已变化，请重新读取后修改')
                version = active['version'] + 1
                memory_id = active['memory_id']
                db.execute("UPDATE agent_memories SET status='superseded',updated_at=? WHERE memory_id=? AND version=?",
                           (now, memory_id, active['version']))
            else:
                if expected_version not in (None, 0):
                    db.rollback()
                    raise ValueError('记忆版本已变化，请重新读取后修改')
                version, memory_id = 1, uuid4().hex
            db.execute('''INSERT INTO agent_memories VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                (memory_id, version, owner, 'user_preference', scope_json, key, value_json,
                 source_message_id, 'active', now, now))
            db.execute('INSERT INTO agent_memory_audit VALUES (?,?,?,?,?,?,?)',
                (uuid4().hex, memory_id, version, owner, 'remembered' if version == 1 else 'updated', source_message_id, now))
            row = db.execute('SELECT * FROM agent_memories WHERE memory_id=? AND version=?', (memory_id, version)).fetchone()
            db.commit()
            return self._view(row)

    def update(self, memory_id, value, *, expected_version, source_message_id):
        with sqlite3.connect(self.path) as db:
            row = db.execute('''SELECT owner,key,scope_json FROM agent_memories
                WHERE memory_id=? AND version=? AND status='active' ''', (memory_id, expected_version)).fetchone()
        if row is None:
            raise ValueError('记忆版本不存在或已失效')
        owner, key, scope_json = row
        return self.remember_preference(owner, key, value, source_message_id=source_message_id,
            **json.loads(scope_json), expected_version=expected_version)

    def forget(self, memory_id, *, source_message_id):
        now = _now()
        with sqlite3.connect(self.path, timeout=10, isolation_level=None) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM agent_memories WHERE memory_id=? AND status='active' ORDER BY version DESC LIMIT 1",
                             (memory_id,)).fetchone()
            if row is None:
                db.commit()
                return None
            db.execute("UPDATE agent_memories SET status='revoked',value_json='null',updated_at=? WHERE memory_id=?",
                       (now, memory_id))
            db.execute('INSERT INTO agent_memory_audit VALUES (?,?,?,?,?,?,?)',
                (uuid4().hex, memory_id, row['version'], row['owner'], 'forgotten', source_message_id, now))
            result = dict(row)
            result.update(status='revoked', value_json='null', updated_at=now)
            db.commit()
            return self._view(result)

    def recall_preferences(self, owner, conversation_id=None, capability=None, keys=()):
        scopes = [self._scope(conversation_id, capability),
                  self._scope(conversation_id, None), self._scope(None, capability), self._scope(None, None)]
        clauses = ','.join('?' for _ in scopes)
        args = [owner, *(_json(scope) for scope in scopes)]
        query = f"SELECT * FROM agent_memories WHERE owner=? AND status='active' AND scope_json IN ({clauses})"
        if keys:
            query += ' AND key IN (' + ','.join('?' for _ in keys) + ')'
            args.extend(keys)
        query += ' ORDER BY version DESC'
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query, args).fetchall()
        result, seen = [], set()
        for row in rows:
            if row['key'] not in seen:
                seen.add(row['key'])
                result.append(self._view(row))
        return result

    def get_preference(self, owner, memory_id):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('''SELECT * FROM agent_memories WHERE owner=? AND memory_id=?
                AND status='active' ORDER BY version DESC LIMIT 1''', (owner, memory_id)).fetchone()
        return self._view(row) if row else None

    def append_context(self, owner, conversation_id, root_id, group, source_event_id, role, content):
        if group not in _GROUPS or not all(isinstance(value, str) and value for value in
                (owner, conversation_id, root_id, source_event_id, role)):
            raise ValueError('组上下文范围无效')
        if not isinstance(content, str) or len(content) > 4000:
            raise ValueError('组上下文内容无效')
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM agent_memory_deleted_conversations WHERE owner=? AND conversation_id=?',(owner,conversation_id)).fetchone():
                raise ValueError('会话已删除，不再写入私有上下文')
            db.execute('''INSERT OR IGNORE INTO agent_group_context
                VALUES (?,?,?,?,?,?,?,?,?)''',
                (uuid4().hex, owner, conversation_id, root_id, group, source_event_id, role, content, _now()))

    def purge_conversation(self, owner, conversation_id):
        with sqlite3.connect(self.path,timeout=10) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR IGNORE INTO agent_memory_deleted_conversations VALUES (?,?)',(owner,conversation_id))
            db.execute('DELETE FROM agent_group_context WHERE owner=? AND conversation_id=?',(owner,conversation_id))
            db.execute("DELETE FROM agent_memories WHERE owner=? AND json_extract(scope_json,'$.conversation_id')=?",(owner,conversation_id))

    def group_context(self, owner, root_id, group, *, limit=50):
        if group not in _GROUPS or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('组上下文读取范围无效')
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute('''SELECT role,content,source_event_id,created_at FROM agent_group_context
                WHERE owner=? AND root_id=? AND group_key=? ORDER BY rowid DESC LIMIT ?''',
                (owner, root_id, group, limit)).fetchall()
        return [dict(row) for row in reversed(rows)]

    @staticmethod
    def _view(row):
        return {'memory_id': row['memory_id'], 'version': row['version'], 'owner': row['owner'],
                'kind': row['kind'], 'scope': json.loads(row['scope_json']), 'key': row['key'],
                'value': json.loads(row['value_json']), 'source_message_id': row['source_message_id'],
                'status': row['status'], 'created_at': row['created_at'], 'updated_at': row['updated_at']}
