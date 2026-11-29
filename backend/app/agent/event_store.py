"""Durable ordered events; HTTP subscription lifetime never owns execution."""
import asyncio
import hashlib
import json
import os
from uuid import uuid4


TYPES = {
    'turn_started':'message.started','answer_started':'message.started','answer_delta':'message.delta',
    'turn_completed':'message.completed','turn_failed':'message.failed','error':'message.error',
    'plan_ready':'plan.proposed','task_approved':'plan.approved',
    'task_completed':'execution.stopped','task_stopped':'execution.stopped',
    'node_started':'step.started','node_completed':'step.completed',
    'collection_node_started':'step.started','collection_node_completed':'step.completed',
    'tool_started':'tool.started','tool_progress':'tool.updated','tool_completed':'tool.completed','tool_error':'tool.failed',
    'summary_started':'summary.started','summary_delta':'summary.delta','summary_completed':'summary.completed',
    'execution_updated':'execution.updated',
}


def _process_alive(process_id):
    if not process_id:return True  # No proof of ownership for older records.
    if process_id==os.getpid():return True
    if os.name=='nt':
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes=(wintypes.DWORD,wintypes.BOOL,wintypes.DWORD)
        kernel.OpenProcess.restype=wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes=(wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD))
        kernel.CloseHandle.argtypes=(wintypes.HANDLE,)
        handle=kernel.OpenProcess(0x1000,False,process_id)
        if not handle:return ctypes.get_last_error()==5
        try:
            code=wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle,ctypes.byref(code)) or code.value==259
        finally:kernel.CloseHandle(handle)
    try:os.kill(process_id,0)
    except ProcessLookupError:return False
    except PermissionError:return True
    return True


class AgentEventStore:
    def __init__(self, repository):
        self.repository = repository
        self.recovered_task_ids=[]
        with repository._connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS agent_stream_operations (
                id TEXT PRIMARY KEY, conversation_id INTEGER NOT NULL REFERENCES agent_conversations(id),
                request_key TEXT NOT NULL, request_hash TEXT NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(conversation_id,request_key));
                CREATE TABLE IF NOT EXISTS agent_stream_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL REFERENCES agent_stream_operations(id),
                conversation_id INTEGER NOT NULL REFERENCES agent_conversations(id), kind TEXT NOT NULL,
                payload_json TEXT NOT NULL, event_key TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(operation_id,event_key));
                CREATE INDEX IF NOT EXISTS agent_stream_events_conversation ON agent_stream_events(conversation_id,seq);''')
            columns={row[1] for row in db.execute('PRAGMA table_info(agent_stream_operations)')}
            if 'owner_pid' not in columns:db.execute('ALTER TABLE agent_stream_operations ADD COLUMN owner_pid INTEGER NOT NULL DEFAULT 0')
            for name,definition in (('task_id','INTEGER'),('task_revision','INTEGER'),('run_id','TEXT')):
                if name not in columns:db.execute(f'ALTER TABLE agent_stream_operations ADD COLUMN {name} {definition}')

    def begin(self, conversation_id, request_key, payload):
        digest = hashlib.sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()
        with self.repository._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.repository._require_live_conversation(db,conversation_id)
            existing = db.execute('SELECT * FROM agent_stream_operations WHERE conversation_id=? AND request_key=?',
                                  (conversation_id,request_key)).fetchone()
            if existing:
                if existing['request_hash']!=digest:
                    raise ValueError('请求标识已被其他内容使用')
                return dict(existing),False
            operation_id=uuid4().hex
            db.execute("INSERT INTO agent_stream_operations(id,conversation_id,request_key,request_hash,status,owner_pid) VALUES (?,?,?,?,'running',?)",
                       (operation_id,conversation_id,request_key,digest,os.getpid()))
            db.execute('UPDATE agent_stream_operations SET task_id=?,task_revision=? WHERE id=?',
                       (payload.get('task_id'),payload.get('version'),operation_id))
        return self.operation(operation_id),True

    def operation(self, operation_id):
        with self.repository._connect() as db:
            row=db.execute('SELECT * FROM agent_stream_operations WHERE id=?',(operation_id,)).fetchone()
            return dict(row) if row else None

    def append(self, operation_id, kind, payload, *, event_key=None):
        with self.repository._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            operation=db.execute('SELECT * FROM agent_stream_operations WHERE id=?',(operation_id,)).fetchone()
            self.repository._require_live_conversation(db,operation['conversation_id'])
            payload=dict(payload)
            task_id=payload.get('task_id') or (payload.get('id') if kind in {'task_approved','task_stopped','task_completed'} else None) or operation['task_id']
            revision=payload.get('version') or operation['task_revision']
            run_id=payload.get('run_id') or operation['run_id']
            if task_id:payload.setdefault('task_id',task_id)
            if revision:payload.setdefault('version',revision)
            if run_id:payload.setdefault('run_id',run_id)
            db.execute('UPDATE agent_stream_operations SET task_id=?,task_revision=?,run_id=? WHERE id=?',
                       (task_id,revision,run_id,operation_id))
            if event_key:
                old=db.execute('SELECT * FROM agent_stream_events WHERE operation_id=? AND event_key=?',(operation_id,event_key)).fetchone()
                if old:return self._event(old)
            identity=payload.get('tool') if kind.startswith('tool_') else payload.get('node')
            field='tool_call_id' if kind.startswith('tool_') else 'step_id'
            if identity and not payload.get(field):
                if kind.endswith('_started'):payload[field]=uuid4().hex
                else:
                    start_kind='tool_started' if field=='tool_call_id' else 'collection_node_started' if kind.startswith('collection_') else 'node_started'
                    path='$.tool' if field=='tool_call_id' else '$.node'
                    started=db.execute('SELECT payload_json FROM agent_stream_events WHERE operation_id=? AND kind=? AND json_extract(payload_json,?)=? ORDER BY seq DESC LIMIT 1',
                                       (operation_id,start_kind,path,identity)).fetchone()
                    if started:payload[field]=json.loads(started[0]).get(field)
            cursor=db.execute('INSERT INTO agent_stream_events(operation_id,conversation_id,kind,payload_json,event_key) VALUES (?,?,?,?,?)',
                              (operation_id,operation['conversation_id'],kind,json.dumps(payload,ensure_ascii=False),event_key))
            db.execute('UPDATE agent_stream_operations SET updated_at=CURRENT_TIMESTAMP WHERE id=?',(operation_id,))
            row=db.execute('SELECT * FROM agent_stream_events WHERE seq=?',(cursor.lastrowid,)).fetchone()
            return self._event(row)

    @staticmethod
    def _event(row):
        payload=json.loads(row['payload_json']); operation_id=row['operation_id']
        return {'event_id':f"{operation_id}:{row['seq']}",'seq':row['seq'],'stream_id':operation_id,
                'operation_id':operation_id,'conversation_id':row['conversation_id'],
                'execution_id':payload.get('task_id'),'task_revision':payload.get('version'),
                'run_id':payload.get('run_id'),'message_id':payload.get('message_id') if row['kind'].startswith('summary_') else 'reply:'+operation_id,
                'step_id':payload.get('step_id'),'tool_call_id':payload.get('tool_call_id'),
                'type':TYPES.get(row['kind'],row['kind']),'event':row['kind'],
                'data':payload,'created_at':row['created_at']}

    def events(self, conversation_id, after=0, *, operation_id=None, limit=2000):
        with self.repository._connect() as db:
            rows=db.execute('''SELECT * FROM agent_stream_events WHERE conversation_id=? AND seq>?
                AND (? IS NULL OR operation_id=?) ORDER BY seq LIMIT ?''',
                (conversation_id,after,operation_id,operation_id,limit)).fetchall()
            return [self._event(row) for row in rows]

    def finish(self, operation_id, status):
        with self.repository._connect() as db:
            db.execute('UPDATE agent_stream_operations SET status=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(status,operation_id))

    def recover_interrupted(self,process_alive=_process_alive):
        with self.repository._connect() as db:
            rows=[dict(row) for row in db.execute("SELECT * FROM agent_stream_operations WHERE status='running'")]
        recovered=0
        for row in rows:
            if process_alive(row['owner_pid']):continue
            with self.repository._connect() as db:
                db.execute('BEGIN IMMEDIATE')
                changed=db.execute("UPDATE agent_stream_operations SET status='interrupted' WHERE id=? AND status='running'",(row['id'],)).rowcount
                if not changed:continue
                events=[json.loads(e[0]) for e in db.execute('SELECT payload_json FROM agent_stream_events WHERE operation_id=?',(row['id'],))]
                for payload in events:
                    if payload.get('turn_id'):
                        db.execute("UPDATE agent_workflows SET status='failed',error_kind='ProcessInterrupted' WHERE id=? AND status='running' AND task_id IS NULL",(payload['turn_id'],))
                task_ids={int(p['task_id']) for p in events if p.get('task_id')}
                for task_id in task_ids:
                    task=db.execute('SELECT * FROM agent_tasks WHERE id=?',(task_id,)).fetchone()
                    run_ids={p['run_id'] for p in events if p.get('task_id')==task_id and p.get('run_id')}
                    if row['task_id']==task_id and row['run_id']:run_ids.add(row['run_id'])
                    interrupted=0
                    for run_id in run_ids:
                        interrupted+=db.execute("UPDATE agent_runs SET status='interrupted',finished_at=CURRENT_TIMESTAMP WHERE id=? AND task_id=? AND status='running'",(run_id,task_id)).rowcount
                    if task and task['status']=='running' and interrupted:
                        summary=json.loads(task['summary_json']) if task['summary_json'] else {}
                        summary.update(control_error='PROCESS_INTERRUPTED',reason='执行进程已中断，成果保留；请先核对再继续。')
                        db.execute("UPDATE agent_tasks SET status='needs_attention',summary_json=? WHERE id=?",(json.dumps(summary,ensure_ascii=False),task_id))
                        db.execute("UPDATE agent_workflows SET status='execution_interrupted' WHERE task_id=? AND status IN ('running','confirming')",(task_id,))
                        self.recovered_task_ids.append(task_id)
            try:self.append(row['id'],'turn_failed',{'message':'执行进程已中断，已保存成果与记录；不会自动重复模型或工具调用。'},event_key='process_interrupted')
            except ValueError:pass
            recovered+=1
        return recovered

    def close_stopped_task_operations(self,task_id,except_operation=None):
        with self.repository._connect() as db:
            db.execute('''UPDATE agent_stream_operations SET status='superseded'
                WHERE status='running' AND id!=? AND id IN (SELECT operation_id FROM agent_stream_events
                WHERE kind='turn_started' AND json_extract(payload_json,'$.task_id')=?)''',
                (except_operation or '',task_id))


class AgentEventBroker:
    def __init__(self, store):
        self.store=store
        self.jobs=set()

    def start(self, conversation_id, request_key, payload, action):
        operation,created=self.store.begin(conversation_id,request_key,payload)
        if created:
            self.store.append(operation['id'],'turn_started',{key:payload[key] for key in ('mode','task_id') if key in payload})
            task=asyncio.create_task(self._run(operation,action))
            self.jobs.add(task); task.add_done_callback(self.jobs.discard)
        return operation

    async def _run(self, operation, action):
        current={}; counter=0
        async def sink(kind,data):
            nonlocal counter
            data=dict(data)
            identity=data.get('tool') if kind.startswith('tool_') else data.get('node')
            field='tool_call_id' if kind.startswith('tool_') else 'step_id'
            if identity and field not in data:
                if kind.endswith('_started'):
                    counter+=1;current[(field,identity)]=f"{operation['id']}:{counter}"
                data[field]=current.get((field,identity),f"{operation['id']}:{identity}")
            self.store.append(operation['id'],kind,data)
        try:
            result=await action(sink)
            self.store.append(operation['id'],'turn_completed',result or {})
            self.store.finish(operation['id'],'completed')
        except asyncio.CancelledError:
            self.store.finish(operation['id'],'interrupted')
            raise
        except Exception as error:
            # Exception strings may contain provider URLs/headers. Only expose
            # bounded business-safe errors, never a raw request representation.
            message='执行未完成，请检查模型、来源或任务状态后重试。'
            if isinstance(error,ValueError):message=str(error)[:250]
            try:
                await sink('turn_failed',{'message':message,'error_kind':type(error).__name__})
            except ValueError:
                pass  # A deleted conversation cannot be resurrected by late output.
            self.store.finish(operation['id'],'failed')

    async def subscribe(self, conversation_id, operation_id, after=0):
        while True:
            rows=self.store.events(conversation_id,after,operation_id=operation_id)
            for row in rows:
                after=row['seq']; yield row
            operation=self.store.operation(operation_id)
            if operation is None or operation['status']!='running':
                if not rows:return
                continue
            await asyncio.sleep(.08)


def sse_event(event):
    return f"id: {event['event_id']}\nevent: {event['event']}\ndata: {json.dumps(event,ensure_ascii=False)}\n\n"
