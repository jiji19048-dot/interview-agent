import json
import re
import sqlite3
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.agent.schemas import TaskPlan
from app.agent.results import execution_result
from app.agent.conversation_repository import ConversationRepository, WORKFLOW_SCHEMA


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS agent_resume_requests (
  task_id INTEGER NOT NULL, request_id TEXT NOT NULL, version INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(task_id,request_id)
);
CREATE TABLE IF NOT EXISTS agent_approval_audit (
  approval_id TEXT PRIMARY KEY,
  task_id INTEGER NOT NULL,
  task_revision INTEGER NOT NULL,
  kind TEXT NOT NULL,
  actor TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(task_id,task_revision,kind)
);
CREATE TABLE IF NOT EXISTS agent_conversations (
  id INTEGER PRIMARY KEY,
  title TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS agent_messages (
  id INTEGER PRIMARY KEY,
  conversation_id INTEGER NOT NULL REFERENCES agent_conversations(id),
  role TEXT NOT NULL,
  mode TEXT NOT NULL,
  content TEXT NOT NULL,
  task_id INTEGER,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS agent_conversation_events (
  id INTEGER PRIMARY KEY,
  conversation_id INTEGER NOT NULL REFERENCES agent_conversations(id),
  user_message_id INTEGER REFERENCES agent_messages(id),
  tool_name TEXT NOT NULL,
  args_json TEXT NOT NULL,
  result_json TEXT,
  error TEXT,
  duration_ms INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS agent_route_events (
  id INTEGER PRIMARY KEY,
  conversation_id INTEGER NOT NULL REFERENCES agent_conversations(id),
  user_message_id INTEGER NOT NULL UNIQUE REFERENCES agent_messages(id),
  intent TEXT NOT NULL,
  reason TEXT NOT NULL,
  prompt_version TEXT NOT NULL,
  duration_ms INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS agent_route_feedback (
  id INTEGER PRIMARY KEY,
  user_message_id INTEGER NOT NULL UNIQUE REFERENCES agent_messages(id),
  corrected_intent TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS agent_tasks (
  id INTEGER PRIMARY KEY,
  conversation_id INTEGER NOT NULL REFERENCES agent_conversations(id),
  instruction TEXT NOT NULL,
  plan_json TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  approved_version INTEGER,
  status TEXT NOT NULL DEFAULT 'awaiting_approval',
  summary_json TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS agent_tasks_status ON agent_tasks(status, id);
CREATE TABLE IF NOT EXISTS agent_runs (
  id TEXT PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES agent_tasks(id),
  plan_version INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'running',
  started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  finished_at TEXT,
  duration_ms INTEGER,
  tool_calls INTEGER NOT NULL DEFAULT 0,
  failure_kind TEXT,
  prompt_tokens INTEGER,
  completion_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS agent_runs_task ON agent_runs(task_id, started_at);
CREATE TABLE IF NOT EXISTS agent_events (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES agent_tasks(id),
  run_id TEXT REFERENCES agent_runs(id),
  kind TEXT NOT NULL,
  tool_name TEXT,
  args_json TEXT,
  result_json TEXT,
  reason TEXT,
  idempotency_key TEXT,
  duration_ms INTEGER,
  prompt_version TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(task_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS agent_templates (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  plan_json TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS agent_schedules (
  id INTEGER PRIMARY KEY,
  source_task_id INTEGER NOT NULL UNIQUE REFERENCES agent_tasks(id),
  conversation_id INTEGER NOT NULL REFERENCES agent_conversations(id),
  plan_json TEXT NOT NULL,
  frequency TEXT NOT NULL,
  run_at TEXT NOT NULL,
  weekday INTEGER,
  next_run_at TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS agent_schedule_runs (
  schedule_id INTEGER NOT NULL REFERENCES agent_schedules(id),
  due_at TEXT NOT NULL,
  task_id INTEGER NOT NULL REFERENCES agent_tasks(id),
  PRIMARY KEY(schedule_id, due_at)
);
"""


TRANSITIONS = {
    "awaiting_approval": {"queued", "cancelled"},
    "queued": {"running", "paused", "needs_attention", "cancelled"},
    "running": {"paused", "needs_attention", "completed", "failed", "cancelled"},
    "paused": {"queued", "cancelled", "awaiting_approval"},
    "needs_attention": {"queued", "cancelled", "awaiting_approval"},
    "failed": {"queued", "cancelled"},
    "completed": set(),
    "cancelled": set(),
}


def conversation_title(content: str) -> str | None:
    greetings = {"你好", "您好", "嗨", "hi", "hello", "在吗", "你是谁", "你能做什么"}
    clauses = re.split(r"[，,。！？?；;\n]", " ".join(content.split()))
    first_clause = next((clause.strip() for clause in clauses
                         if clause.strip() and clause.strip().casefold() not in greetings), "")
    if not first_clause:
        return None
    title = re.sub(r"^(?:请|麻烦)?\s*(?:帮我|给我|为我)?\s*", "", first_clause)
    title = re.sub(r"^(?:搜索|搜集|收集|寻找|查找|整理|获取|找)(?=\s|[A-Za-z0-9])\s*", "", title)
    title = title.strip(" :：，,。！？? ")
    return title[:22].rstrip() + ("…" if len(title) > 22 else "") if title else None


def task_conversation_title(topic: str) -> str:
    topic = topic.strip()
    title = f"{topic}采集" if ("面试题" in topic or "面经" in topic) else f"{topic} 面试题采集"
    return title[:22].rstrip() + ("…" if len(title) > 22 else "")


class AgentRepository(ConversationRepository):
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(SCHEMA + WORKFLOW_SCHEMA)
            task_columns={r['name'] for r in connection.execute('PRAGMA table_info(agent_tasks)')}
            if 'execution_budget_json' not in task_columns:
                connection.execute('ALTER TABLE agent_tasks ADD COLUMN execution_budget_json TEXT')
            conversation_columns = {row["name"] for row in connection.execute("PRAGMA table_info(agent_conversations)")}
            if "title" not in conversation_columns:
                connection.execute("ALTER TABLE agent_conversations ADD COLUMN title TEXT")
            if "deleted_at" not in conversation_columns:
                connection.execute("ALTER TABLE agent_conversations ADD COLUMN deleted_at TEXT")
            if "cleanup_complete" not in conversation_columns:
                connection.execute("ALTER TABLE agent_conversations ADD COLUMN cleanup_complete INTEGER NOT NULL DEFAULT 0")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(agent_schedules)")}
            if "archived" not in columns:
                connection.execute("ALTER TABLE agent_schedules ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            event_columns = {row["name"] for row in connection.execute("PRAGMA table_info(agent_conversation_events)")}
            if "user_message_id" not in event_columns:
                connection.execute("ALTER TABLE agent_conversation_events ADD COLUMN user_message_id INTEGER REFERENCES agent_messages(id)")
            task_event_columns = {row["name"] for row in connection.execute("PRAGMA table_info(agent_events)")}
            if "run_id" not in task_event_columns:
                connection.execute("ALTER TABLE agent_events ADD COLUMN run_id TEXT REFERENCES agent_runs(id)")
            if "duration_ms" not in task_event_columns:
                connection.execute("ALTER TABLE agent_events ADD COLUMN duration_ms INTEGER")
            if "prompt_version" not in task_event_columns:
                connection.execute("ALTER TABLE agent_events ADD COLUMN prompt_version TEXT")
            for row in connection.execute("SELECT id FROM agent_conversations WHERE title IS NULL"):
                messages = connection.execute(
                    "SELECT mode, content FROM agent_messages WHERE conversation_id=? AND role='user' ORDER BY id",
                    (row["id"],),
                )
                first = next(((message, name) for message in messages
                              if (name := conversation_title(message["content"]))), None)
                title = first[1] if first else None
                if first and first[0]["mode"] == "task":
                    task = connection.execute(
                        "SELECT plan_json FROM agent_tasks WHERE conversation_id=? ORDER BY id LIMIT 1",
                        (row["id"],),
                    ).fetchone()
                    if task:
                        title = task_conversation_title(json.loads(task["plan_json"])["topic"])
                if title:
                    connection.execute("UPDATE agent_conversations SET title=? WHERE id=?", (title, row["id"]))

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @staticmethod
    def _task(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        task = dict(row)
        task["plan"] = json.loads(task.pop("plan_json"))
        task["summary"] = json.loads(task.pop("summary_json")) if task["summary_json"] else None
        task['execution_budget']=json.loads(task.pop('execution_budget_json') or 'null') if 'execution_budget_json' in task else None
        task["result"] = execution_result(task)
        return task

    def create_conversation(self) -> dict:
        with self._connect() as connection:
            cursor = connection.execute("INSERT INTO agent_conversations DEFAULT VALUES")
            return dict(connection.execute(
                "SELECT * FROM agent_conversations WHERE id=?", (cursor.lastrowid,),
            ).fetchone())

    def list_conversations(self, limit: int = 30) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM agent_conversations WHERE deleted_at IS NULL ORDER BY id DESC LIMIT ?", (limit,),
            )]

    def get_conversation(self, conversation_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_conversations WHERE id=? AND deleted_at IS NULL", (conversation_id,),
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _require_live_conversation(connection, conversation_id):
        if not connection.execute("SELECT 1 FROM agent_conversations WHERE id=? AND deleted_at IS NULL", (conversation_id,)).fetchone():
            raise ValueError("Conversation does not exist")

    def rename_conversation(self, conversation_id: int, title: str) -> dict:
        title = title.strip()
        if not title or len(title) > 80:
            raise ValueError("会话名称需为 1–80 个字符")
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            self._require_live_conversation(connection, conversation_id)
            connection.execute("UPDATE agent_conversations SET title=? WHERE id=?", (title, conversation_id))
        return self.get_conversation(conversation_id)

    def delete_conversation(self, conversation_id: int, *, stop_active: bool = False) -> dict:
        """Tombstone first, revoke dispatch atomically, then await safe stop."""
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row=connection.execute("SELECT * FROM agent_conversations WHERE id=?",(conversation_id,)).fetchone()
            if row is None:return {'deleted':True,'status':'absent'}
            active=connection.execute("SELECT 1 FROM agent_runs r JOIN agent_tasks t ON t.id=r.task_id WHERE t.conversation_id=? AND r.status='running'",(conversation_id,)).fetchone()
            reply=connection.execute("SELECT 1 FROM agent_workflows WHERE conversation_id=? AND status IN ('running','confirming')",(conversation_id,)).fetchone()
            if row['deleted_at'] is None and (active or reply) and not stop_active:
                raise ValueError('会话仍在执行或回复，请先取消执行并等待停止后删除')
            connection.execute("UPDATE agent_conversations SET title=NULL,deleted_at=COALESCE(deleted_at,CURRENT_TIMESTAMP) WHERE id=?",(conversation_id,))
            connection.execute("UPDATE agent_tasks SET status='cancelled',updated_at=CURRENT_TIMESTAMP WHERE conversation_id=? AND status NOT IN ('completed','cancelled')",(conversation_id,))
            connection.execute("UPDATE agent_schedules SET archived=1,enabled=0 WHERE conversation_id=?",(conversation_id,))
            connection.execute("UPDATE agent_workflows SET status='cancelled',outcome_json=NULL WHERE conversation_id=?",(conversation_id,))
            task_ids=[item[0] for item in connection.execute('SELECT id FROM agent_tasks WHERE conversation_id=?',(conversation_id,))]
        for task_id in task_ids:self._sync_runtime_control(self.get_task(task_id))
        return {'deleted':not bool(active),'status':'stopping' if active else 'deleted'}

    def add_message(self, conversation_id: int, role: str, mode: str, content: str,
                    task_id: int | None = None) -> dict:
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            self._require_live_conversation(connection, conversation_id)
            cursor = connection.execute(
                """INSERT INTO agent_messages (conversation_id, role, mode, content, task_id)
                   VALUES (?, ?, ?, ?, ?)""",
                (conversation_id, role, mode, content, task_id),
            )
            if role == "user" and (title := conversation_title(content)):
                connection.execute(
                    "UPDATE agent_conversations SET title=? WHERE id=? AND title IS NULL",
                    (title, conversation_id),
                )
            return dict(connection.execute(
                "SELECT * FROM agent_messages WHERE id=?", (cursor.lastrowid,),
            ).fetchone())

    def list_messages(self, conversation_id: int) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM agent_messages WHERE conversation_id=? ORDER BY id",
                (conversation_id,),
            )]

    def record_route_event(self, conversation_id: int, user_message_id: int,
                          intent: str, reason: str, duration_ms: int, *, prompt_version: str = 'intent-v2') -> None:
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            self._require_live_conversation(connection,conversation_id)
            connection.execute(
                """INSERT INTO agent_route_events
                   (conversation_id, user_message_id, intent, reason, prompt_version, duration_ms)
                     VALUES (?, ?, ?, ?, ?, ?)""",
                (conversation_id, user_message_id, intent, reason[:160], prompt_version, duration_ms),
            )

    def list_route_events(self, conversation_id: int) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM agent_route_events WHERE conversation_id=? ORDER BY id",
                (conversation_id,),
            )]

    def save_route_feedback(self, user_message_id: int, corrected_intent: str) -> dict:
        with self._connect() as connection:
            message = connection.execute(
                """SELECT m.id FROM agent_messages m JOIN agent_route_events r
                   ON r.user_message_id=m.id WHERE m.id=? AND m.role='user'""",
                (user_message_id,),
            ).fetchone()
            if message is None:
                raise ValueError("Routed user message does not exist")
            connection.execute(
                """INSERT INTO agent_route_feedback (user_message_id, corrected_intent)
                   VALUES (?, ?) ON CONFLICT(user_message_id)
                   DO UPDATE SET corrected_intent=excluded.corrected_intent""",
                (user_message_id, corrected_intent),
            )
            return dict(connection.execute(
                "SELECT * FROM agent_route_feedback WHERE user_message_id=?",
                (user_message_id,),
            ).fetchone())

    def list_route_feedback(self, conversation_id: int) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                """SELECT f.* FROM agent_route_feedback f
                   JOIN agent_messages m ON m.id=f.user_message_id
                   WHERE m.conversation_id=? ORDER BY f.id""",
                (conversation_id,),
            )]

    def record_conversation_tool_event(
        self, conversation_id: int, tool_name: str, args: dict,
        *, result: dict | None = None, error: str | None = None, duration_ms: int = 0,
        user_message_id: int | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            self._require_live_conversation(connection,conversation_id)
            connection.execute(
                """INSERT INTO agent_conversation_events
                   (conversation_id, user_message_id, tool_name, args_json, result_json, error, duration_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (conversation_id, user_message_id, tool_name, json.dumps(args, ensure_ascii=False),
                 json.dumps(result, ensure_ascii=False) if result is not None else None,
                 error, duration_ms),
            )

    def list_conversation_tool_events(self, conversation_id: int) -> list[dict]:
        with self._connect() as connection:
            events = []
            for row in connection.execute(
                "SELECT * FROM agent_conversation_events WHERE conversation_id=? ORDER BY id",
                (conversation_id,),
            ):
                event = dict(row)
                event["args"] = json.loads(event.pop("args_json"))
                event["result"] = json.loads(event.pop("result_json")) if event["result_json"] else None
                events.append(event)
            return events

    def create_task(self, conversation_id: int, instruction: str, plan: TaskPlan) -> dict:
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            self._require_live_conversation(connection, conversation_id)
            earlier_task = connection.execute(
                "SELECT 1 FROM agent_tasks WHERE conversation_id=? LIMIT 1", (conversation_id,),
            ).fetchone()
            user_messages = connection.execute(
                "SELECT mode, content FROM agent_messages WHERE conversation_id=? AND role='user' ORDER BY id",
                (conversation_id,),
            )
            first = next((message for message in user_messages
                          if conversation_title(message["content"])), None)
            cursor = connection.execute(
                """INSERT INTO agent_tasks (conversation_id, instruction, plan_json)
                   VALUES (?, ?, ?)""",
                (conversation_id, instruction, plan.model_dump_json()),
            )
            from app.agent.runtime.budget_policy import recommend_budget
            connection.execute('UPDATE agent_tasks SET execution_budget_json=? WHERE id=?',
                               (json.dumps(recommend_budget(plan.model_dump())),cursor.lastrowid))
            if not earlier_task and (first is None or first["mode"] == "task"):
                connection.execute(
                    "UPDATE agent_conversations SET title=? WHERE id=?",
                    (task_conversation_title(plan.topic), conversation_id),
                )
            return self._task(connection.execute(
                "SELECT * FROM agent_tasks WHERE id=?", (cursor.lastrowid,),
            ).fetchone())

    def get_task(self, task_id: int) -> dict | None:
        with self._connect() as connection:
            return self._task(connection.execute(
                "SELECT * FROM agent_tasks WHERE id=?", (task_id,),
            ).fetchone())

    def list_tasks(self, conversation_id: int | None = None, limit: int = 30) -> list[dict]:
        with self._connect() as connection:
            if conversation_id is None:
                rows = connection.execute("SELECT * FROM agent_tasks ORDER BY id DESC LIMIT ?", (limit,))
            else:
                rows = connection.execute(
                    "SELECT * FROM agent_tasks WHERE conversation_id=? ORDER BY id DESC LIMIT ?",
                    (conversation_id, limit),
                )
            return [self._task(row) for row in rows]

    def revise_task(self, task_id: int, instruction: str, plan: TaskPlan) -> dict:
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if not row or row["status"] not in {"awaiting_approval", "paused", "needs_attention"}:
                raise ValueError("Task cannot be revised in its current state")
            connection.execute(
                """UPDATE agent_tasks SET instruction=?, plan_json=?, version=version+1,
                   approved_version=NULL, status='awaiting_approval', updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (instruction, plan.model_dump_json(), task_id),
            )
            # Existing roots retain their ledger. Only the displayed new-scope
            # recommendation changes; execution never recreates an old budget.
            from app.agent.runtime.budget_policy import recommend_budget
            from app.agent.runtime.execution_control import ExecutionControl
            proposed=recommend_budget(plan.model_dump())
            snapshot=ExecutionControl.read_snapshot(self.path.parent/'agent-runtime.sqlite',task_id)
            if snapshot and snapshot.get('budget'):
                ledger=snapshot['budget']
                proposed.update(model_calls=ledger['model_calls']['limit'],tool_calls=ledger['tool_calls']['limit'],
                    budget_carried_forward=True,used_model_calls=ledger['model_calls']['used'],
                    used_tool_calls=ledger['tool_calls']['used'])
            connection.execute('UPDATE agent_tasks SET execution_budget_json=? WHERE id=?',
                                 (json.dumps(proposed),task_id))
            connection.execute("""UPDATE agent_workflows SET status='superseded',updated_at=CURRENT_TIMESTAMP
                                  WHERE task_id=? AND (status IN ('waiting_confirmation','confirming','execution_interrupted','waiting_execution','waiting_resume') OR (status='running' AND awaits_approval=1))""", (task_id,))
            result = self._task(connection.execute(
                "SELECT * FROM agent_tasks WHERE id=?", (task_id,),
            ).fetchone())
        self._sync_runtime_control(result)
        return result

    def _sync_runtime_control(self, task):
        path = self.path.parent / 'agent-runtime.sqlite'
        if not path.exists():
            return
        from app.agent.runtime.execution_control import ExecutionControl
        if ExecutionControl.read_snapshot(path, task['id']) is not None:
            ExecutionControl(path).synchronize(task)

    def approve_task(self, task_id: int, version: int) -> dict:
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            task_row=connection.execute('SELECT conversation_id FROM agent_tasks WHERE id=?',(task_id,)).fetchone()
            if task_row:self._require_live_conversation(connection,task_row['conversation_id'])
            cursor = connection.execute(
                """UPDATE agent_tasks SET approved_version=version, status='queued',
                   updated_at=CURRENT_TIMESTAMP WHERE id=? AND version=?
                   AND status='awaiting_approval'""",
                (task_id, version),
            )
            if cursor.rowcount != 1:
                raise ValueError("Task plan version is stale or task cannot be approved")
            connection.execute('''INSERT INTO agent_approval_audit
                (approval_id,task_id,task_revision,kind,actor) VALUES (?,?,?,'task_scope','local_user')''',
                (uuid4().hex, task_id, version))
            task = connection.execute('SELECT * FROM agent_tasks WHERE id=?', (task_id,)).fetchone()
            busy = connection.execute("""SELECT 1 FROM agent_tasks WHERE conversation_id=? AND id<>?
                AND (status IN ('queued','running') OR EXISTS
                     (SELECT 1 FROM agent_runs WHERE agent_runs.task_id=agent_tasks.id AND agent_runs.status='running'))
                AND approved_version=version LIMIT 1""",
                (task['conversation_id'],task_id)).fetchone()
            if busy:
                connection.execute("UPDATE agent_tasks SET status='needs_attention',summary_json=? WHERE id=?",
                    (json.dumps({'new_questions':0,'tool_calls':0,'queue_confirmation_required':True,
                        'reason':'当前会话已有执行任务。此计划已保存，前一任务结束后请点击恢复确认启动。'},ensure_ascii=False),task_id))
            return self._task(connection.execute(
                "SELECT * FROM agent_tasks WHERE id=?", (task_id,),
            ).fetchone())

    def claim_next_task(self) -> dict | None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT id FROM agent_tasks WHERE status='queued'
                   AND approved_version=version
                   AND NOT EXISTS (SELECT 1 FROM agent_runs WHERE agent_runs.task_id=agent_tasks.id
                                   AND agent_runs.status='running')
                   ORDER BY id LIMIT 1""",
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE agent_tasks SET status='running', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (row["id"],),
            )
            return self._task(connection.execute(
                "SELECT * FROM agent_tasks WHERE id=?", (row["id"],),
            ).fetchone())

    def claim_task(self, task_id: int, expected_version: int | None = None) -> dict | None:
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            cursor = connection.execute(
                """UPDATE agent_tasks SET status='running',updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='queued' AND approved_version=version
                   AND (? IS NULL OR version=?)
                   AND NOT EXISTS (SELECT 1 FROM agent_runs WHERE task_id=agent_tasks.id AND status='running')""",
                (task_id,expected_version,expected_version),
            )
            if cursor.rowcount != 1:
                return None
            return self._task(connection.execute('SELECT * FROM agent_tasks WHERE id=?',(task_id,)).fetchone())

    def request_resume(self,task_id,*,version=None,request_id=None):
        """Idempotent user intent; never changes budgets or replays an old request."""
        def replay(db):
            row=db.execute('SELECT version FROM agent_resume_requests WHERE task_id=? AND request_id=?',
                           (task_id,request_id)).fetchone() if request_id else None
            if row:
                current=self._task(db.execute('SELECT * FROM agent_tasks WHERE id=?',(task_id,)).fetchone())
                if not current or row['version']!=version or current['version']!=version:
                    raise ValueError('恢复请求版本已变化，请重新确认')
                return current
        with self._connect() as db:
            previous=replay(db)
            if previous:return previous,False
        from app.agent.task_actions import TaskActionService
        TaskActionService(self).require_resume(task_id)
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous=replay(db)
            if previous:return previous,False
            row=db.execute('SELECT * FROM agent_tasks WHERE id=?',(task_id,)).fetchone()
            if row:self._require_live_conversation(db,row['conversation_id'])
            if not row or version is not None and row['version']!=version:
                raise ValueError('任务版本已变化，请重新确认')
            if 'queued' not in TRANSITIONS.get(row['status'],set()):
                raise ValueError('任务状态已变化，请重新读取')
            db.execute("UPDATE agent_tasks SET status='queued',updated_at=CURRENT_TIMESTAMP WHERE id=? AND status=?",(task_id,row['status']))
            if request_id:db.execute('INSERT INTO agent_resume_requests(task_id,request_id,version) VALUES (?,?,?)',
                                     (task_id,request_id,row['version']))
            result=self._task(db.execute('SELECT * FROM agent_tasks WHERE id=?',(task_id,)).fetchone())
        self._sync_runtime_control(result)
        return result,True

    def set_task_status(self, task_id: int, status: str, summary: dict | None = None) -> dict:
        if status=='queued':
            from app.agent.task_actions import TaskActionService
            TaskActionService(self).require_resume(task_id)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if row:self._require_live_conversation(connection,row['conversation_id'])
            if row is None or status not in TRANSITIONS.get(row["status"], set()):
                raise ValueError("Invalid task state transition")
            cursor = connection.execute(
                """UPDATE agent_tasks SET status=?, summary_json=COALESCE(?, summary_json),
                   updated_at=CURRENT_TIMESTAMP WHERE id=? AND status=?""",
                (status, json.dumps(summary, ensure_ascii=False) if summary is not None else None,
                 task_id, row["status"]),
            )
            if cursor.rowcount != 1:
                raise ValueError("Invalid task state transition")
            if status == 'cancelled':
                connection.execute("""UPDATE agent_workflows SET status='cancelled',updated_at=CURRENT_TIMESTAMP
                                      WHERE task_id=? AND (status IN ('waiting_confirmation','confirming','execution_interrupted','waiting_execution','waiting_resume') OR (status='running' AND awaits_approval=1))""", (task_id,))
            result = self._task(connection.execute(
                "SELECT * FROM agent_tasks WHERE id=?", (task_id,),
            ).fetchone())
        self._sync_runtime_control(result)
        return result

    def recover_interrupted(self) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task_ids = [row["id"] for row in connection.execute(
                """SELECT id FROM agent_tasks WHERE updated_at<? AND (
                   (status='running' AND approved_version=version) OR
                   EXISTS (SELECT 1 FROM agent_runs WHERE agent_runs.task_id=agent_tasks.id
                           AND agent_runs.status='running'))""", (cutoff,),
            )]
            for task_id in task_ids:
                connection.execute(
                    """UPDATE agent_runs SET status='interrupted', finished_at=CURRENT_TIMESTAMP,
                       duration_ms=MAX(0, CAST((julianday('now') - julianday(started_at)) * 86400000 AS INTEGER)),
                       tool_calls=COALESCE(
                           NULLIF((SELECT COUNT(*) FROM agent_events
                                   WHERE agent_events.run_id=agent_runs.id AND kind='tool_start'), 0),
                           (SELECT COUNT(*) FROM agent_events
                            WHERE agent_events.run_id=agent_runs.id
                            AND kind IN ('tool', 'tool_error')))
                       WHERE task_id=? AND status='running'""", (task_id,),
                )
            return connection.execute(
                """UPDATE agent_tasks SET status='queued', updated_at=CURRENT_TIMESTAMP
                   WHERE status='running' AND approved_version=version AND updated_at<?""",
                (cutoff,),
            ).rowcount

    def start_run(self, task_id: int, plan_version: int, *, run_id: str | None = None) -> dict:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = connection.execute(
                "SELECT status, version, approved_version FROM agent_tasks WHERE id=?", (task_id,),
            ).fetchone()
            if (task is None or task["status"] != "running" or task["version"] != plan_version
                    or task["approved_version"] != plan_version):
                raise ValueError("Only a claimed task can start a run")
            if connection.execute("SELECT 1 FROM agent_runs WHERE task_id=? AND status='running'", (task_id,)).fetchone():
                raise ValueError("Task already has an active run")
            run_id = run_id or uuid4().hex
            connection.execute(
                "INSERT INTO agent_runs (id, task_id, plan_version) VALUES (?, ?, ?)",
                (run_id, task_id, plan_version),
            )
            return dict(connection.execute("SELECT * FROM agent_runs WHERE id=?", (run_id,)).fetchone())

    def finish_run(self, run_id: str, status: str, duration_ms: int, tool_calls: int,
                   failure_kind: str | None = None,
                   prompt_tokens: int | None = None,
                   completion_tokens: int | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                """UPDATE agent_runs SET status=?, finished_at=CURRENT_TIMESTAMP, duration_ms=?,
                   tool_calls=?, failure_kind=?, prompt_tokens=?, completion_tokens=?
                   WHERE id=? AND status='running'""",
                (status, duration_ms, tool_calls, failure_kind,
                 prompt_tokens, completion_tokens, run_id),
            )

    def list_runs(self, task_id: int) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM agent_runs WHERE task_id=? ORDER BY rowid", (task_id,),
            )]

    def is_run_stopped(self,run_id):
        """An interrupted record alone is not proof that its producer exited."""
        with self._connect() as db:
            run=db.execute('SELECT status,finished_at FROM agent_runs WHERE id=?',(run_id,)).fetchone()
            if not run or not run['finished_at'] or run['status'] in {'running','queued'}:return False
            if run['status']!='interrupted':return True
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_stream_operations'").fetchone():return False
            owners=db.execute('SELECT owner_pid FROM agent_stream_operations WHERE run_id=?',(run_id,)).fetchall()
        from app.agent.event_store import _process_alive
        return bool(owners) and all(row['owner_pid'] and not _process_alive(row['owner_pid']) for row in owners)

    def is_run_active(self, run_id: str) -> bool:
        with self._connect() as connection:
            return connection.execute("SELECT 1 FROM agent_runs WHERE id=? AND status='running'", (run_id,)).fetchone() is not None

    def finish_task_run(self, task_id: int, run_id: str, plan_version: int, status: str, summary: dict) -> dict:
        if status not in {"completed", "failed", "needs_attention"}:
            raise ValueError("Invalid execution outcome")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """UPDATE agent_tasks SET status=?,summary_json=?,updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND version=? AND approved_version=? AND status='running'
                   AND EXISTS (SELECT 1 FROM agent_runs WHERE id=? AND task_id=?
                               AND plan_version=? AND status='running')""",
                (status,json.dumps(summary,ensure_ascii=False),task_id,plan_version,plan_version,
                 run_id,task_id,plan_version),
            )
            return self._task(connection.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone())

    def export_trace(self, task_id: int) -> dict | None:
        if self.get_task(task_id) is None:
            return None
        events = []
        for event in self.list_events(task_id):
            result = event["result"] or {}
            summary = {}
            if event["kind"] == "graph_node" and result.get("node") in {
                "prepare_source", "search", "refine", "collect_web", "collect_keyword", "advance", "finish",
            }:
                summary.update(node=result["node"], engine="langgraph")
            if (event['kind']=='group_role' and result.get('engine')=='autogen_groupchat'
                    and result.get('speaker') in {'C_Planner','C_SourceFinder','C_Collector','C_Verifier'}
                    and result.get('node') in {'prepare_source','search','refine','collect_web','collect_keyword','advance','finish','verify'}):
                summary.update(node=result['node'],engine='autogen_groupchat',speaker=result['speaker'])
            for key in ("new_questions", "citation_count"):
                if isinstance(result.get(key), int):
                    summary[key] = result[key]
            for key, label in (("hits", "hit_count"), ("sources", "source_count")):
                if isinstance(result.get(key), list):
                    summary[label] = len(result[key])
            events.append({
                "id": event["id"], "run_id": event["run_id"],
                "kind": event["kind"], "tool_name": event["tool_name"],
                "duration_ms": event["duration_ms"],
                "prompt_version": event["prompt_version"],
                "outcome": "failed" if event["kind"] in {"error", "tool_error"} else "ok",
                "result_summary": summary,
            })
        return {"task_id": task_id, "runs": self.list_runs(task_id), "events": events}

    def touch_task(self, task_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE agent_tasks SET updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='running'",
                (task_id,),
            )

    def record_event(self, task_id: int, kind: str, *, tool_name: str | None = None,
                     args: dict | None = None, result: dict | None = None,
                     reason: str | None = None, key: str | None = None,
                     run_id: str | None = None, duration_ms: int | None = None,
                     prompt_version: str | None = None) -> dict:
        with self._connect() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO agent_events
                   (task_id, run_id, kind, tool_name, args_json, result_json, reason, idempotency_key, duration_ms, prompt_version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (task_id, run_id, kind, tool_name, json.dumps(args, ensure_ascii=False) if args is not None else None,
                 json.dumps(result, ensure_ascii=False) if result is not None else None,
                 reason, key, duration_ms, prompt_version),
            )
            row = connection.execute(
                "SELECT * FROM agent_events WHERE task_id=? AND idempotency_key=?" if key else
                "SELECT * FROM agent_events WHERE task_id=? ORDER BY id DESC LIMIT 1",
                (task_id, key) if key else (task_id,),
            ).fetchone()
            return dict(row)

    def list_events(self, task_id: int) -> list[dict]:
        with self._connect() as connection:
            events = []
            for row in connection.execute(
                "SELECT * FROM agent_events WHERE task_id=? ORDER BY id", (task_id,),
            ):
                event = dict(row)
                event["args"] = json.loads(event.pop("args_json")) if event["args_json"] else None
                event["result"] = json.loads(event.pop("result_json")) if event["result_json"] else None
                events.append(event)
            return events

    def save_template(self, name: str, plan: TaskPlan) -> dict:
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO agent_templates (name, plan_json) VALUES (?, ?)
                   ON CONFLICT(name) DO UPDATE SET plan_json=excluded.plan_json""",
                (name.strip(), plan.model_dump_json()),
            )
            row = connection.execute("SELECT * FROM agent_templates WHERE name=?", (name.strip(),)).fetchone()
            return {**dict(row), "plan": json.loads(row["plan_json"])}

    def list_templates(self) -> list[dict]:
        with self._connect() as connection:
            return [{**dict(row), "plan": json.loads(row["plan_json"])} for row in connection.execute(
                "SELECT * FROM agent_templates ORDER BY id DESC",
            )]

    def get_template(self, template_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_templates WHERE id=?", (template_id,),
            ).fetchone()
            return {**dict(row), "plan": json.loads(row["plan_json"])} if row else None

    @staticmethod
    def _next_schedule_time(plan: TaskPlan, now: datetime) -> datetime:
        hour, minute = map(int, plan.run_at.split(":"))
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if plan.schedule == "weekly":
            day = now.weekday() if plan.weekday is None else plan.weekday
            candidate += timedelta(days=(day - candidate.weekday()) % 7)
            if candidate <= now:
                candidate += timedelta(days=7)
        elif candidate <= now:
            candidate += timedelta(days=1)
        return candidate

    def ensure_schedule(self, task_id: int, *, now: datetime | None = None) -> dict:
        now = now or datetime.now().astimezone()
        task = self.get_task(task_id)
        if task is None or task["approved_version"] != task["version"]:
            raise ValueError("Only an approved task can create a schedule")
        plan = TaskPlan.model_validate(task["plan"])
        if plan.schedule == "once":
            raise ValueError("One-time task does not need a schedule")
        next_run = self._next_schedule_time(plan, now)
        with self._connect() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO agent_schedules
                   (source_task_id, conversation_id, plan_json, frequency, run_at, weekday, next_run_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (task_id, task["conversation_id"], plan.model_dump_json(), plan.schedule,
                 plan.run_at, plan.weekday, next_run.isoformat()),
            )
            row = connection.execute(
                "SELECT * FROM agent_schedules WHERE source_task_id=?", (task_id,),
            ).fetchone()
            return {**dict(row), "plan": json.loads(row["plan_json"])}

    def list_schedules(self) -> list[dict]:
        with self._connect() as connection:
            return [{**dict(row), "plan": json.loads(row["plan_json"])} for row in connection.execute(
                "SELECT * FROM agent_schedules WHERE archived=0 ORDER BY id DESC",
            )]

    def set_schedule_enabled(self, schedule_id: int, enabled: bool) -> dict:
        return self.update_schedule(schedule_id, enabled=enabled)

    def update_schedule(
        self, schedule_id: int, *, enabled: bool | None = None,
        run_at: str | None = None, weekday: int | None = None,
        now: datetime | None = None,
    ) -> dict:
        now = now or datetime.now().astimezone()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_schedules WHERE id=? AND archived=0", (schedule_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Schedule does not exist")
            plan = TaskPlan.model_validate({
                **json.loads(row["plan_json"]),
                "run_at": run_at if run_at is not None else row["run_at"],
                "weekday": weekday if weekday is not None else row["weekday"],
            })
            next_run = (
                self._next_schedule_time(plan, now).isoformat()
                if run_at is not None or weekday is not None else row["next_run_at"]
            )
            connection.execute(
                """UPDATE agent_schedules SET enabled=?, run_at=?, weekday=?,
                   next_run_at=?, plan_json=? WHERE id=?""",
                (row["enabled"] if enabled is None else int(enabled), plan.run_at,
                 plan.weekday, next_run, plan.model_dump_json(), schedule_id),
            )
            row = connection.execute(
                "SELECT * FROM agent_schedules WHERE id=?", (schedule_id,),
            ).fetchone()
            return {**dict(row), "plan": json.loads(row["plan_json"])}

    def archive_schedule(self, schedule_id: int) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE agent_schedules SET archived=1, enabled=0
                   WHERE id=? AND archived=0""",
                (schedule_id,),
            )
            if cursor.rowcount != 1:
                raise ValueError("Schedule does not exist")

    def materialize_due_schedules(self, *, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now().astimezone()
        created = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            schedules = connection.execute(
                "SELECT * FROM agent_schedules WHERE enabled=1 AND archived=0 ORDER BY id",
            ).fetchall()
            for schedule in schedules:
                due = datetime.fromisoformat(schedule["next_run_at"])
                if due > now:
                    continue
                plan = TaskPlan.model_validate_json(schedule["plan_json"])
                next_run = self._next_schedule_time(plan, now)
                cursor = connection.execute(
                    """INSERT INTO agent_tasks
                       (conversation_id, instruction, plan_json, approved_version, status)
                       VALUES (?, ?, ?, 1, 'queued')""",
                    (schedule["conversation_id"], f"定时采集：{plan.query}", schedule["plan_json"]),
                )
                connection.execute(
                    "INSERT INTO agent_schedule_runs (schedule_id, due_at, task_id) VALUES (?, ?, ?)",
                    (schedule["id"], schedule["next_run_at"], cursor.lastrowid),
                )
                connection.execute(
                    "UPDATE agent_schedules SET next_run_at=? WHERE id=?",
                    (next_run.isoformat(), schedule["id"]),
                )
                created.append(self._task(connection.execute(
                    "SELECT * FROM agent_tasks WHERE id=?", (cursor.lastrowid,),
                ).fetchone()))
        return created
