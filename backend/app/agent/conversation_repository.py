"""Durable conversation workflow receipts; messages/tasks remain authoritative."""

import json
from uuid import uuid4


WORKFLOW_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_workflows (
  id TEXT PRIMARY KEY,
  conversation_id INTEGER NOT NULL REFERENCES agent_conversations(id),
  thread_id TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL,
  nodes_json TEXT NOT NULL DEFAULT '[]',
  intent TEXT,
  assistant_message_id INTEGER REFERENCES agent_messages(id),
  task_id INTEGER REFERENCES agent_tasks(id),
  plan_version INTEGER,
  awaits_approval INTEGER NOT NULL DEFAULT 0,
  outcome_json TEXT,
  error_kind TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_workflows_reply_lease
  ON agent_workflows(conversation_id) WHERE status='running';
CREATE INDEX IF NOT EXISTS agent_workflows_task ON agent_workflows(task_id, plan_version);
"""


class ConversationRepository:
    def start_workflow(self, conversation_id):
        turn_id = uuid4().hex
        thread = f'conversation:{conversation_id}:turn:{turn_id}'
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not conn.execute('SELECT 1 FROM agent_conversations WHERE id=? AND deleted_at IS NULL', (conversation_id,)).fetchone():
                raise ValueError('Conversation does not exist')
            conn.execute("""UPDATE agent_workflows SET status='waiting_confirmation'
                            WHERE conversation_id=? AND status='running' AND awaits_approval=1
                            AND updated_at < datetime('now','-10 minutes')""", (conversation_id,))
            conn.execute("""UPDATE agent_workflows SET status='failed',error_kind='InterruptedReply'
                            WHERE conversation_id=? AND status='running'
                            AND updated_at < datetime('now','-10 minutes')""", (conversation_id,))
            if conn.execute("SELECT 1 FROM agent_workflows WHERE conversation_id=? AND status='running'", (conversation_id,)).fetchone():
                raise ValueError('上一条消息仍在处理，请稍后再发送')
            conn.execute('INSERT INTO agent_workflows(id,conversation_id,thread_id,status) VALUES (?,?,?,?)',
                         (turn_id, conversation_id, thread, 'running'))
        return {'id':turn_id, 'thread_id':thread, 'conversation_id':conversation_id}

    def workflow_step(self, turn_id, node, *, intent=None):
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT nodes_json FROM agent_workflows WHERE id=?',(turn_id,)).fetchone()
            nodes = json.loads(row['nodes_json'])
            nodes.append(node)
            conn.execute('UPDATE agent_workflows SET nodes_json=?,intent=COALESCE(?,intent),updated_at=CURRENT_TIMESTAMP WHERE id=?',
                         (json.dumps(nodes),intent,turn_id))

    def bind_workflow_reply(self, turn_id, response):
        task = response.get('task')
        wait = bool(response['mode']=='task' and task and task['status']=='awaiting_approval')
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            cid = conn.execute('SELECT conversation_id FROM agent_workflows WHERE id=?',(turn_id,)).fetchone()[0]
            stale_status=None
            if wait:
                live=conn.execute('SELECT version,status FROM agent_tasks WHERE id=?',(task['id'],)).fetchone()
                if not live or live['version']!=task['version']:
                    stale_status='superseded'
                elif live['status']=='cancelled':
                    stale_status='cancelled'
                wait=stale_status is None
            message = conn.execute("SELECT id FROM agent_messages WHERE conversation_id=? AND role='assistant' ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
            conn.execute('UPDATE agent_workflows SET assistant_message_id=?,task_id=?,plan_version=?,awaits_approval=? WHERE id=?',
                         (message[0] if message else None,task['id'] if task else None,task['version'] if task else None,int(wait),turn_id))
            if wait:
                conn.execute("""UPDATE agent_workflows SET status='superseded',updated_at=CURRENT_TIMESTAMP
                                WHERE task_id=? AND awaits_approval=1 AND status='waiting_confirmation' AND id!=?""",
                             (task['id'],turn_id))
            if stale_status:
                conn.execute('UPDATE agent_workflows SET status=? WHERE id=?',(stale_status,turn_id))
            return wait

    def finish_workflow(self, turn_id, status, *, outcome=None, error_kind=None, expected_status=None):
        with self._connect() as conn:
            conn.execute("""UPDATE agent_workflows SET status=?,outcome_json=?,error_kind=?,updated_at=CURRENT_TIMESTAMP
                            WHERE id=? AND status NOT IN ('cancelled','superseded')
                            AND (? IS NULL OR status=?)""",
                         (status,json.dumps(outcome) if outcome is not None else None,error_kind,turn_id,
                          expected_status,expected_status))

    def claim_confirmation_workflow(self, task_id, version):
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute("""SELECT id,conversation_id,thread_id FROM agent_workflows
                                  WHERE task_id=? AND plan_version=? AND awaits_approval=1
                                  AND (status IN ('waiting_confirmation','execution_interrupted','waiting_execution','waiting_resume') OR
                                    (status IN ('confirming','running') AND updated_at < datetime('now','-10 minutes')
                                     AND NOT EXISTS (SELECT 1 FROM agent_runs WHERE task_id=? AND status='running')))
                                  ORDER BY rowid DESC LIMIT 1""", (task_id,version,task_id)).fetchone()
            if row:
                conn.execute("UPDATE agent_workflows SET status='confirming',updated_at=CURRENT_TIMESTAMP WHERE id=?",(row['id'],))
            return dict(row) if row else None

    def has_active_confirmation(self, task_id, version):
        with self._connect() as conn:
            return conn.execute("""SELECT 1 FROM agent_workflows w JOIN agent_tasks t ON t.id=?
                                   WHERE (w.task_id=t.id AND w.plan_version=? AND w.awaits_approval=1
                                          AND w.status IN ('confirming','running'))
                                      OR (w.conversation_id=t.conversation_id AND w.task_id IS NULL AND w.status='running'
                                          AND w.updated_at >= datetime('now','-10 minutes'))""",
                                (task_id,version)).fetchone() is not None

    def next_dispatch_task(self):
        with self._connect() as conn:
            row=conn.execute("""SELECT id FROM agent_tasks WHERE status='queued' AND approved_version=version
                                AND NOT EXISTS (SELECT 1 FROM agent_runs WHERE task_id=agent_tasks.id AND status='running')
                                AND NOT EXISTS (SELECT 1 FROM agent_workflows WHERE task_id=agent_tasks.id
                                   AND plan_version=agent_tasks.version AND awaits_approval=1 AND status IN ('confirming','running')
                                   AND updated_at >= datetime('now','-10 minutes'))
                                AND NOT EXISTS (SELECT 1 FROM agent_workflows WHERE conversation_id=agent_tasks.conversation_id
                                   AND task_id IS NULL AND status='running' AND updated_at >= datetime('now','-10 minutes'))
                                ORDER BY id LIMIT 1""").fetchone()
            if row:
                return row['id']
            # Finish read-only parent feedback after the child committed a terminal result.
            row=conn.execute("""SELECT t.id FROM agent_tasks t JOIN agent_workflows w ON w.task_id=t.id
                                WHERE t.approved_version=t.version AND w.plan_version=t.version
                                  AND t.status IN ('completed','failed','needs_attention','paused')
                                  AND (w.status IN ('execution_interrupted','waiting_confirmation','waiting_execution')
                                       OR (w.status IN ('confirming','running') AND w.awaits_approval=1
                                           AND w.updated_at < datetime('now','-10 minutes')))
                                  AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.task_id=t.id AND r.status='running')
                                ORDER BY t.id LIMIT 1""").fetchone()
            return row['id'] if row else None

    def list_workflows(self, conversation_id):
        with self._connect() as conn:
            rows=conn.execute('SELECT * FROM agent_workflows WHERE conversation_id=? ORDER BY rowid',(conversation_id,))
            result=[]
            for row in rows:
                item=dict(row)
                item['nodes']=json.loads(item.pop('nodes_json'))
                outcome=item.pop('outcome_json')
                item['outcome']=json.loads(outcome) if outcome else None
                item['engine']='application_coordinator'
                result.append(item)
            return result
