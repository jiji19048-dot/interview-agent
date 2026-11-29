"""Host-owned ToolRegistry gate; no model can create an execution authority.

This bridge does not retry, reserve a second budget or replace business receipts.
Its audit is deliberately metadata-only. E publication and F API transactions
retain their own guards; this is not a universal transaction coordinator.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4


# Static capabilities, never populated from model output or an MCP description.
POLICIES = {
    'search_public_sources': ('read', frozenset({'C'})),
    'collect_web_pages': ('write', frozenset({'C'})),
    'collect_keyword_source': ('write', frozenset({'C'})),
    'discover_knowledge_candidates': ('write', frozenset({'D'})),
}
READ_TOOLS = frozenset({
    'practice_summary', 'practice_review', 'list_practice_sessions',
    'recommend_knowledge_collection', 'analyze_collection_sources',
    'collection_feedback_history', 'list_category_tree', 'suggest_taxonomy_changes',
    'knowledge_graph_versions', 'knowledge_candidate_summary',
    'answer_question', 'search_question_bank',
    'query_knowledge', 'query_prerequisites', 'knowledge_coverage_gaps',
})

GROUP_ACTIONS = {
    'E': frozenset({'governance.publish', 'governance.review', 'governance.propose_edit'}),
    'F': frozenset({'practice.summary', 'practice.review', 'practice.list', 'practice.create',
                    'practice.create_review', 'practice.get', 'practice.reveal', 'practice.submit',
                    'practice.reflect', 'practice.evaluate', 'interview.list', 'interview.start',
                    'practice.dispute', 'interview.summary',
                    'interview.get', 'interview.answer', 'interview.finish', 'learning.inspect'}),
}


class GroupOperationProxy:
    """Metadata-only host gate for E/F business ports.

    The underlying service remains the business transaction authority. This
    layer makes group/action boundaries and lifecycle auditable without giving
    a model a callback or database capability.
    """
    def __init__(self, path, group, *, root_id=None, revision=None, run_id=None, trace_id=None):
        self.path = str(path); self.group = group
        self.root_id, self.revision, self.run_id, self.trace_id = root_id, revision, run_id, trace_id
        if group not in GROUP_ACTIONS: raise ValueError('未注册业务组')
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_group_operations(
                operation_id TEXT PRIMARY KEY, group_name TEXT NOT NULL, action TEXT NOT NULL,
                root_id TEXT, revision INTEGER, run_id TEXT, trace_id TEXT,
                subject_hash TEXT, status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_group_grants(
                grant_id TEXT PRIMARY KEY, group_name TEXT NOT NULL, action TEXT NOT NULL,
                root_id TEXT, revision INTEGER, run_id TEXT, trace_id TEXT,
                subject_hash TEXT NOT NULL, expires_at TEXT, status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, claimed_at TEXT)''')

    def grant(self, action, *, subject=None, expires_at=None):
        """Create a host-owned, narrow grant; model output cannot mint one."""
        if action not in GROUP_ACTIONS[self.group]:
            raise PermissionError('组动作未注册')
        subject_hash = self._subject_hash(subject)
        grant_id = uuid4().hex
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute('''INSERT INTO runtime_group_grants
                (grant_id,group_name,action,root_id,revision,run_id,trace_id,subject_hash,expires_at,status)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', (grant_id,self.group,action,self.root_id,self.revision,
                    self.run_id,self.trace_id,subject_hash,expires_at,'issued'))
        return grant_id

    def revoke(self, grant_id):
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute("UPDATE runtime_group_grants SET status='revoked' WHERE grant_id=? AND group_name=?",
                       (grant_id,self.group))

    def _claim(self, grant_id, action, subject):
        if not grant_id:
            return
        subject_hash = self._subject_hash(subject)
        expired_grant = False
        with sqlite3.connect(self.path, timeout=10) as db:
            row = db.execute('SELECT * FROM runtime_group_grants WHERE grant_id=? AND group_name=?',
                             (grant_id,self.group)).fetchone()
            if row is None or row[2] != action or row[7] != subject_hash or row[9] != 'issued':
                raise PermissionError('授权不存在、已使用、已撤销或对象范围不一致')
            if row[8]:
                try:
                    expired = datetime.fromisoformat(row[8].replace('Z', '+00:00')) <= datetime.now(timezone.utc)
                except ValueError:
                    expired = True
                if expired:
                    db.execute("UPDATE runtime_group_grants SET status='expired' WHERE grant_id=?", (grant_id,))
                    expired_grant = True
            if self.root_id is not None and row[3] != self.root_id or self.revision is not None and row[4] != self.revision:
                raise PermissionError('授权不属于当前根任务或版本')
            if not expired_grant:
                db.execute("UPDATE runtime_group_grants SET status='claimed',claimed_at=CURRENT_TIMESTAMP WHERE grant_id=? AND status='issued'",
                           (grant_id,))
        if expired_grant:
            raise PermissionError('授权已过期')

    @staticmethod
    def _subject_hash(subject):
        return hashlib.sha256(json.dumps(subject or {}, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()

    @contextmanager
    def operation(self, action, *, subject=None, grant_id=None):
        if action not in GROUP_ACTIONS[self.group]: raise PermissionError('组动作未注册')
        if not grant_id:
            raise PermissionError('业务动作必须先由宿主签发一次性授权')
        self._claim(grant_id, action, subject)
        subject_hash = self._subject_hash(subject)
        operation_id = uuid4().hex
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute('''INSERT INTO runtime_group_operations
                (operation_id,group_name,action,root_id,revision,run_id,trace_id,subject_hash,status)
                VALUES (?,?,?,?,?,?,?,?,?)''',(operation_id,self.group,action,self.root_id,self.revision,
                    self.run_id,self.trace_id,subject_hash,'running'))
        try:
            yield operation_id
        except BaseException:
            self._finish(operation_id,'unknown' if self.group=='E' else 'failed'); raise
        else: self._finish(operation_id,'completed')

    def _finish(self, operation_id, status):
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute('UPDATE runtime_group_operations SET status=?,finished_at=CURRENT_TIMESTAMP WHERE operation_id=?',(status,operation_id))


@dataclass(frozen=True)
class ToolAuthority:
    group: str
    task_id: int
    revision: int
    run_id: str
    root_id: str
    trace_id: str
    sources: tuple[str, ...] = ()
    question_limit: int = 0
    discovery_scope: tuple = ()


class UserProxy:
    """Human request entry point. Never registered as an LLM callable tool."""
    def __init__(self, tasks):
        self.tasks = tasks

    def approve_task(self, task_id, version):
        return self.tasks.approve_task(task_id, version)


class TaskToolProxy:
    def __init__(self, path, authority_getter):
        self.path = str(path)
        self.authority_getter = authority_getter
        self._initialized = False

    def _ensure_schema(self):
        if self._initialized:
            return
        with self._connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_tool_calls (
                execution_id TEXT PRIMARY KEY, tool_name TEXT NOT NULL,
                tool_version TEXT NOT NULL, actor_group TEXT NOT NULL,
                root_id TEXT, revision INTEGER, run_id TEXT, trace_id TEXT,
                input_hash TEXT NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT)''')
        self._initialized = True

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def _authorize(self, tool, args, mode):
        expected = POLICIES.get(tool.name)
        if expected is None and tool.name in READ_TOOLS:
            expected = ('read', frozenset({'C', 'D'}))
        if expected is None or tool.access != expected[0]:
            raise PermissionError('工具未发布到受控代理，或其权限定义已变化')
        authority = self.authority_getter()
        if authority is None:
            if tool.access != 'read' or mode != 'qa' or tool.name not in READ_TOOLS:
                raise PermissionError('工具执行需要有效任务上下文；approved 参数不能授予权限')
        elif authority.group not in expected[1]:
            raise PermissionError('当前组无权执行此工具')
        if authority is not None:
            for field, value in (('task_id', authority.task_id),
                                 ('plan_version', authority.revision), ('run_id', authority.run_id)):
                if field in args and args[field] != value:
                    raise PermissionError('工具参数不属于当前任务、版本或运行')
            if tool.name in {'collect_web_pages', 'collect_keyword_source'}:
                if any(args.get(field) != value for field, value in (
                        ('task_id', authority.task_id), ('plan_version', authority.revision),
                        ('run_id', authority.run_id))):
                    raise PermissionError('采集工具必须绑定当前任务、版本及运行')
                source = args.get('platform') if tool.name == 'collect_keyword_source' else 'web'
                if source not in authority.sources or args.get('remaining', 0) > authority.question_limit:
                    raise PermissionError('采集来源或数量超出已批准任务范围')
            if tool.name == 'search_public_sources' and 'web' not in authority.sources:
                raise PermissionError('任务未授权公开网页搜索')
            if tool.name == 'discover_knowledge_candidates':
                if tuple(args.get(k) for k in ('topic','limit','only_unprocessed','scan_all')) != authority.discovery_scope:
                    raise PermissionError('知识扫描范围与已批准指令不一致')
        return authority

    @contextmanager
    def invocation(self, tool, args, *, mode):
        # Registry freezes and validates input before the proxy sees it.
        encoded = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str,
                             separators=(',', ':'), allow_nan=False)
        from app.agent.runtime.guards import GuardError
        try:
            authority = self._authorize(tool, args, mode)
        except (PermissionError, GuardError):
            self._record(tool, encoded, None, 'rejected')
            raise
        execution_id = self._record(tool, encoded, authority, 'prepared')
        try:
            # Recheck after the audit writer lock has been released.
            if self._authorize(tool, args, mode) != authority:
                raise PermissionError('工具上下文已变化')
        except BaseException:
            self._finish(execution_id, 'cancelled')
            raise
        self._finish(execution_id, 'dispatched')
        # All SQLite audit writes finish before the last live authority check.
        # Existing business transaction guards still fence later actual writes.
        try:
            if self._authorize(tool, args, mode) != authority:
                raise PermissionError('工具上下文已变化')
        except BaseException:
            self._finish(execution_id, 'cancelled')
            raise
        try:
            yield
        except BaseException:
            self._finish(execution_id, 'unknown' if tool.access != 'read' else 'failed')
            raise
        else:
            self._finish(execution_id, 'succeeded')

    def _record(self, tool, encoded, authority, status):
        self._ensure_schema()
        execution_id = uuid4().hex
        with self._connect() as db:
            db.execute('''INSERT INTO runtime_tool_calls
                (execution_id,tool_name,tool_version,actor_group,root_id,revision,run_id,trace_id,input_hash,status)
                VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (execution_id, tool.name, '1', authority.group if authority else 'host_read',
                 authority.root_id if authority else None, authority.revision if authority else None,
                 authority.run_id if authority else None, authority.trace_id if authority else None,
                 hashlib.sha256(encoded.encode()).hexdigest(), status))
        return execution_id

    def _finish(self, execution_id, status):
        with self._connect() as db:
            db.execute('''UPDATE runtime_tool_calls SET status=?,
                          finished_at=CASE WHEN ?='dispatched' THEN NULL ELSE CURRENT_TIMESTAMP END
                          WHERE execution_id=?''', (status, status, execution_id))
