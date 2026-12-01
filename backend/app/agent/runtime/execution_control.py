"""Bridge legacy task execution to stable roots, fenced leases and call budgets.

No framework checkpoint conversion or sibling-group invocation occurs here.
Token and monetary accounting are deliberately not inferred from call counts.
"""
from contextlib import contextmanager
from dataclasses import dataclass,field
import hashlib
import json
import sqlite3
from pathlib import Path
from uuid import uuid4
from threading import Event

from app.agent.runtime.guards import BudgetExhausted, GuardError, GuardStore, IdempotencyConflict
from app.agent.runtime.root_state import RootStore
from app.llm.client import capture_model_gate


@dataclass
class ExecutionSession:
    root: dict
    lease: object
    run_id: str
    group: str = 'C'
    budget_exhausted: bool = False
    cancelled: Event = field(default_factory=Event,repr=False)


class ExecutionControl:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.roots = RootStore(path)
        self.guards = GuardStore(path)
        with self.guards._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS root_budget_extensions (
                root TEXT NOT NULL, request_id TEXT NOT NULL, params_json TEXT NOT NULL,
                actor TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(root,request_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_legacy_effects (
                reservation_id TEXT PRIMARY KEY, root TEXT NOT NULL, version INTEGER NOT NULL,
                name TEXT NOT NULL, args_json TEXT NOT NULL, state TEXT NOT NULL)''')
            db.execute('CREATE TABLE IF NOT EXISTS root_budget_imports (root TEXT PRIMARY KEY)')
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_stop_receipts (
                root TEXT NOT NULL,revision INTEGER NOT NULL,generation INTEGER NOT NULL,
                run_id TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(root,revision,generation,run_id))''')

    @staticmethod
    def root_id(task_id):
        return f'legacy-task:{int(task_id)}'

    def begin(self, task, run_id, *, tool_limit=5, model_limit=20, inactive_owner=None, historical_calls=(), reconciler=None, group='C', runtime_kind='autogen_groupchat'):
        root_id = self.root_id(task['id'])
        root = self.roots.ensure_root(root_id, str(task['conversation_id']), task['version'],runtime_kind=runtime_kind)
        # Account creation, legacy spend import and marker commit together.
        # Reopening cannot miss or double-count historical receipts after a crash.
        with self.guards._transaction() as db:
            if not db.execute('SELECT 1 FROM guard_roots WHERE root=?', (root_id,)).fetchone():
                db.execute('INSERT INTO guard_roots VALUES (?,1,?,?)', (root_id, model_limit, tool_limit))
            if not db.execute('SELECT 1 FROM root_budget_imports WHERE root=?', (root_id,)).fetchone():
                for event_id in historical_calls:
                    db.execute("INSERT OR IGNORE INTO guard_reservations VALUES (?,?,?,?,?,'settled')",
                        (uuid4().hex, root_id, 1, 'tool', 'import:' + str(event_id)))
                db.execute('INSERT INTO root_budget_imports VALUES (?)', (root_id,))
        self.guards.set_revision(root_id, task['version'])
        with self.guards._transaction() as db:
            pending = [dict(row) for row in db.execute(
                "SELECT * FROM runtime_legacy_effects WHERE root=? AND state IN ('dispatched','unknown')", (root_id,))]
        for effect in pending:
            recovered = reconciler(effect) if reconciler is not None else None
            if not recovered or not (recovered.get('complete') or recovered.get('safe_stop_evidence')):
                error = GuardError('仍有在途写入需要核对，不能派发新执行')
                error.saved_questions = (recovered or {}).get('new_questions', 0)
                error.used_tools = self.guards.budget(root_id)['tool_calls']['used']
                raise error
            self.guards.settle(effect['reservation_id'])
            with self.guards._transaction() as db:
                db.execute("UPDATE runtime_legacy_effects SET state='settled' WHERE reservation_id=?", (effect['reservation_id'],))
        if pending and root['unknown_effects']:
            self.roots.reconcile_unknown(root_id, expected_revision=task['version'], receipt_ref='source-recovery:' + run_id)
        owner = root.get('lease_owner') or root.get('owner')
        if owner and owner != run_id and inactive_owner is not None and inactive_owner(owner):
            self.roots.fence(root_id, expected_owner=owner, expected_revision=task['version'],
                             reason='已核对旧执行运行不再活跃，保留任务与预算')
        lease = self.roots.claim(root_id, task['version'], run_id, ttl=180)
        root = self.roots.get_root(root_id)
        from app.agent.runtime.handoffs import HandoffStore
        store = HandoffStore(self.path)
        store.bind_root(root_id, task['version'], root['trace_id'])
        store.register_run(root_id, task['version'], group, group_run_id='legacy:' + run_id)
        return ExecutionSession(root, lease, run_id, group=group)

    def check(self, session):
        if session.cancelled.is_set():
            raise GuardError('本次执行已中断，禁止继续派发模型或写入')
        if session.budget_exhausted:
            raise BudgetExhausted('根任务模型调用预算已耗尽，等待明确追加')
        return self.roots.assert_lease(session.lease)

    def heartbeat(self, session):
        session.lease = self.roots.heartbeat(session.lease, ttl=180)

    def reserve_tool(self, session, key):
        self.check(session)
        operation_key = 'tool:' + hashlib.sha256(f'{session.run_id}:{key}'.encode()).hexdigest()
        return self.guards.reserve(session.root['root_task_id'], kind='tool',
                                   operation_key=operation_key,
                                   task_revision=session.root['task_revision'])

    def dispatch_tool(self, session, reservation, *, name=None, args=None, effectful=False):
        self.check(session)
        with self.guards._transaction() as db:
            self.roots._assert(db, session.lease)
            result = self.guards._transition(db, reservation.reservation_id, 'dispatched')
            if effectful:
                db.execute('INSERT INTO runtime_legacy_effects VALUES (?,?,?,?,?,?)',
                    (reservation.reservation_id, session.root['root_task_id'], session.root['task_revision'],
                     name or 'write', json.dumps(args or {}, ensure_ascii=False, default=str), 'dispatched'))
        return result

    def settle_tool(self, reservation):
        with self.guards._transaction() as db:
            self.guards._transition(db, reservation.reservation_id, 'settled')
            db.execute("UPDATE runtime_legacy_effects SET state='settled' WHERE reservation_id=?", (reservation.reservation_id,))

    def synchronize(self, task, *, receipt_ref=None):
        root_id = self.root_id(task['id'])
        root = self.roots.get_root(root_id)
        if root is None:
            return
        if task['version'] > root['task_revision']:
            with self.guards._transaction() as db:
                in_flight = db.execute("SELECT 1 FROM runtime_legacy_effects WHERE root=? "
                    "AND state IN ('dispatched','unknown') LIMIT 1", (root_id,)).fetchone()
            if in_flight and root['status'] not in {'completed','partial','failed','cancelled'}:
                self.roots.control(root_id, 'paused', expected_revision=root['task_revision'],
                                   unknown_effects=True, reason='旧版本写入回执待核对')
            root = self.roots.revise(root_id, task['version'], expected_revision=root['task_revision'])
            self.guards.set_revision(root_id, task['version'])
            from app.agent.runtime.handoffs import HandoffStore
            HandoffStore(self.path).bind_root(root_id, task['version'], root['trace_id'])
        if task['version'] != root['task_revision']:
            return
        with self.guards._transaction() as db:
            unresolved = bool(db.execute("SELECT 1 FROM runtime_legacy_effects WHERE root=? "
                "AND state IN ('dispatched','unknown') LIMIT 1", (root_id,)).fetchone())
        if task['status'] in {'paused','cancelled'} and root['status'] not in {'completed','partial','failed','cancelled'}:
            self.roots.control(root_id, task['status'], expected_revision=task['version'],
                unknown_effects=unresolved, reason='用户已通过既有任务入口更新状态')
            root = self.roots.get_root(root_id)
        if receipt_ref and root['unknown_effects'] and not unresolved:
            self.roots.reconcile_unknown(root_id, expected_revision=task['version'], receipt_ref=receipt_ref)

    def uncertain_tool(self, reservation):
        state = self.guards.reservation(reservation.reservation_id).state
        if state == 'dispatched':
            self.guards.hold_unknown(reservation.reservation_id)
        elif state == 'reserved':
            self.guards.release(reservation.reservation_id)
        with self.guards._transaction() as db:
            db.execute("UPDATE runtime_legacy_effects SET state='unknown' WHERE reservation_id=? AND state='dispatched'",
                       (reservation.reservation_id,))

    @contextmanager
    def model_call(self, session):
        self.heartbeat(session)
        self.check(session)
        try:
            with self.guards._transaction() as db:
                self.roots._assert(db, session.lease)
                reservation = self.guards._reserve(db, session.root['root_task_id'], 'model',
                    'model:' + uuid4().hex, session.root['task_revision'])
                self.guards._transition(db, reservation.reservation_id, 'dispatched')
        except BudgetExhausted:
            session.budget_exhausted = True
            raise
        try:
            yield
        except BaseException:
            self.guards.hold_unknown(reservation.reservation_id)
            raise
        else:
            self.guards.settle(reservation.reservation_id)

    @contextmanager
    def model_scope(self, session):
        from app.llm.metering import resource_scope
        with capture_model_gate(lambda: self.model_call(session)), resource_scope(
                self.path,session.root['root_task_id'],session.root['trace_id'],session.group):
            yield
            if session.budget_exhausted:
                raise BudgetExhausted('根任务模型调用预算已耗尽，等待明确追加')

    def finish(self, session, status, summary):
        mapped = {'needs_attention':'paused', 'failed':'paused', 'queued':'paused', 'running':'paused',
                  'awaiting_approval':'waiting_approval'}.get(status, status)
        if mapped not in {'completed','partial','failed','cancelled','paused','waiting_approval'}:
            mapped = 'paused'
        try:
            self.roots.transition(session.lease, mapped, reason=str(summary.get('reason') or status)[:300])
        except Exception as error:
            from app.agent.runtime.root_state import LeaseLost
            if not isinstance(error,LeaseLost):raise
            root=self.roots.get_root(session.root['root_task_id'])
            if not root or root['lease_generation']!=session.lease.generation:raise
            # A user pause/cancel already revoked this exact lease. The caller
            # still finishes its run; acknowledge_stopped performs the release.
            if root['status'] not in {'paused','cancelled'}:raise

    def inspect(self, task_id):
        root_id = self.root_id(task_id)
        root = self.roots.get_root(root_id)
        if root is None:
            return None
        with self.guards._transaction() as db:
            configured = db.execute('SELECT 1 FROM guard_roots WHERE root=?',(root_id,)).fetchone()
        return {'root': root, 'budget': self.guards.budget(root_id) if configured else None,
                'events': self.roots.events(root_id)}

    def abort_unissued(self,tasks,task,session):
        """Only the preparing host may release a lease before creating its run."""
        if any(r['id']==session.run_id for r in tasks.list_runs(task['id'])):
            return False
        self.finish(session,'paused',{'reason':'任务状态已变化，尚未派发操作'})
        root_id=session.root['root_task_id']
        with self.guards._transaction() as db:
            root=self.roots._row(db,root_id)
            if root['lease_generation']!=session.lease.generation or root['task_revision']!=task['version']:
                return False
            if root['lease_token'] or root['unknown_effects'] or self.roots._unsettled(db,root_id):
                return False
            db.execute('INSERT OR IGNORE INTO runtime_stop_receipts(root,revision,generation,run_id) VALUES (?,?,?,?)',
                       (root_id,task['version'],session.lease.generation,session.run_id))
            self.roots._event(db,root_id,'root.preparation_aborted',run_id=session.run_id)
        return self.roots.release_quiescent_slot(root_id,expected_revision=task['version'],
            expected_generation=session.lease.generation,drain_receipt=session.run_id)

    def acknowledge_recovered_stop(self,tasks,task):
        """After authoritative write reconciliation, attest only proven stopped owners."""
        root_id=self.root_id(task['id']);root=self.roots.get_root(root_id)
        if not root or root['task_revision']!=task['version']:return False
        runs=tasks.list_runs(task['id'])
        if not runs or any(r['status']=='running' for r in runs):return False
        owner=root.get('lease_owner') or runs[-1]['id']
        if not tasks.is_run_stopped(owner):return False
        if root.get('lease_owner'):
            root=self.roots.fence(root_id,expected_owner=owner,expected_revision=task['version'],
                                  reason='宿主核对旧执行已结束且写入结果明确，释放安全停点')
        generation=root['lease_generation']
        with self.guards._transaction() as db:
            current=self.roots._row(db,root_id)
            if current['lease_generation']!=generation or current['lease_token'] or current['unknown_effects'] or self.roots._unsettled(db,root_id):return False
            db.execute('INSERT OR IGNORE INTO runtime_stop_receipts(root,revision,generation,run_id) VALUES (?,?,?,?)',
                       (root_id,task['version'],generation,owner))
        return self.roots.release_quiescent_slot(root_id,expected_revision=task['version'],
            expected_generation=generation,drain_receipt=owner)

    def acknowledge_stopped(self,tasks,task,session,run_id):
        runs=tasks.list_runs(task['id'])
        if not any(r['id']==run_id and r['status'] not in {'running','queued'} for r in runs):return False
        if any(r['status']=='running' for r in runs):return False
        root_id=session.root['root_task_id']
        with self.guards._transaction() as db:
            root=self.roots._row(db,root_id)
            if root['lease_generation']!=session.lease.generation or root['task_revision']!=task['version']:return False
            if root['lease_token'] or root['unknown_effects'] or self.roots._unsettled(db,root_id):return False
            db.execute('INSERT OR IGNORE INTO runtime_stop_receipts(root,revision,generation,run_id) VALUES (?,?,?,?)',
                       (root_id,task['version'],session.lease.generation,run_id))
        return self.roots.release_quiescent_slot(root_id,expected_revision=task['version'],
            expected_generation=session.lease.generation,drain_receipt=run_id)

    def unknown_effects(self, task_id):
        """Return redacted domain-write effects that need authoritative reconciliation."""
        root_id = self.root_id(task_id)
        if not self.path.exists():
            return []
        with self.guards._transaction() as db:
            rows = db.execute('''SELECT reservation_id,root,version,name,state
                FROM runtime_legacy_effects WHERE root=? AND state IN ('dispatched','unknown')
                ORDER BY rowid''', (root_id,)).fetchall()
            gateway = []
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='guard_executions'").fetchone():
                gateway = db.execute('''SELECT execution_id,reservation_id,root,operation_key,state
                    FROM guard_executions WHERE root=? AND state='unknown' ORDER BY rowid''', (root_id,)).fetchall()
        return [dict(row, kind='legacy_source') for row in rows] + [dict(row, kind='gateway') for row in gateway]

    def reconcile_legacy_effect(self, task, reservation_id, reconciler):
        """Reconcile an effect using a host-owned resolver; never trusts client receipts."""
        root_id = self.root_id(task['id'])
        with self.guards._transaction() as db:
            row = db.execute('''SELECT * FROM runtime_legacy_effects
                WHERE reservation_id=? AND root=? AND state IN ('dispatched','unknown')''',
                             (reservation_id, root_id)).fetchone()
        if row is None:
            raise ValueError('未知写入不存在或已核对')
        import json
        result = reconciler(dict(row))
        if not result or not (result.get('complete') or result.get('safe_stop_evidence')):
            return {'status': 'unknown', 'complete': False,
                    'new_questions': (result or {}).get('new_questions', 0),
                    'result': (result or {}).get('result')}
        with self.guards._transaction() as db:
            proof=result.get('safe_stop_evidence')
            if proof:
                current=self.roots._row(db,root_id)
                if (not proof.get('safe') or proof.get('root')!=root_id or proof.get('revision')!=task['version']
                        or current['task_revision']!=proof['revision'] or current['lease_generation']!=proof.get('generation')
                        or current['lease_token'] or json.loads(row['args_json']).get('run_id')!=proof.get('run_id')):
                    raise ValueError('停止核对凭据已变化，请重新读取任务状态')
                self.roots._event(db,root_id,'root.collection_stop_reconciled',reservation_id=reservation_id,proof=proof)
            self.guards._transition(db,reservation_id,'settled')
            db.execute("UPDATE runtime_legacy_effects SET state='settled' WHERE reservation_id=? AND state IN ('dispatched','unknown')",
                       (reservation_id,))
        self.synchronize(task, receipt_ref='server-reconcile:' + reservation_id)
        return {'status': 'settled', 'complete': True, 'result': result.get('result'),
                'new_questions': result.get('new_questions', 0)}

    def reconcile_gateway_effect(self, task, reservation_id, resolver):
        """Settle a Gateway write only after a host-owned business resolver proves it.

        The resolver receives redacted execution metadata and must return a
        complete authoritative result. No client receipt or second invocation is
        accepted, and an incomplete answer leaves both ledgers unknown.
        """
        root_id = self.root_id(task['id'])
        with self.guards._transaction() as db:
            row = db.execute('''SELECT execution_id,reservation_id,root,operation_key,state,result
                FROM guard_executions WHERE reservation_id=? AND root=? AND state='unknown' ''',
                             (reservation_id, root_id)).fetchone()
        if row is None:
            raise ValueError('未知网关写入不存在或已核对')
        outcome = resolver({key: row[key] for key in ('execution_id','reservation_id','root','operation_key','state')})
        if not outcome or not outcome.get('complete'):
            return {'status': 'unknown', 'complete': False,
                    'result': (outcome or {}).get('result')}
        self.guards.settle(reservation_id)
        with self.guards._transaction() as db:
            db.execute("UPDATE guard_executions SET state='succeeded',result=? WHERE execution_id=? AND state='unknown'",
                       (json.dumps(outcome.get('result'), ensure_ascii=False, default=str), row['execution_id']))
        self.synchronize(task, receipt_ref='server-gateway-reconcile:' + reservation_id)
        return {'status': 'settled', 'complete': True, 'result': outcome.get('result')}

    @staticmethod
    def read_snapshot(path, task_id):
        """Read-only public projection: no constructors, migrations or write locks."""
        path = Path(path)
        if not path.exists():
            return None
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {'runtime_roots','guard_roots'} <= tables:
                return None
            root_id = ExecutionControl.root_id(task_id)
            row = db.execute('SELECT * FROM runtime_roots WHERE root_task_id=?', (root_id,)).fetchone()
            if row is None:
                return None
            root = dict(row)
            root.pop('lease_token', None)
            for key in ('slot_owned','unknown_effects'):
                root[key] = bool(root[key])
            account = db.execute('SELECT * FROM guard_roots WHERE root=?', (root_id,)).fetchone()
            budget = {}
            if account:
                for kind in ('model','tool'):
                    used, held = GuardStore._counts(db, root_id, kind)
                    limit = account[kind + '_limit']
                    budget[kind + '_calls'] = {'limit':limit,'used':used,'held':held,
                        'available':None if limit is None else limit-used-held}
            events = [dict(value, data=json.loads(value['data'])) for value in db.execute(
                'SELECT * FROM runtime_root_events WHERE root_task_id=? ORDER BY sequence', (root_id,))]
            handoffs = [json.loads(value['data']) for value in db.execute(
                'SELECT data FROM handoff_requests WHERE root=? ORDER BY rowid', (root_id,))] if 'handoff_requests' in tables else []
            roles=[dict(value) for value in db.execute('''SELECT revision,role,step_key,prompt_hash,status
                FROM runtime_group_roles WHERE root=? ORDER BY rowid''',(root_id,))] if 'runtime_group_roles' in tables else []
            proposals=[dict(value,proposal=json.loads(value['proposal'])) for value in db.execute(
                'SELECT revision,candidate_id,proposal,status FROM runtime_edit_proposals WHERE root=? ORDER BY rowid',
                (root_id,))] if 'runtime_edit_proposals' in tables else []
            groups=[dict(value) for value in db.execute(
                'SELECT revision,group_key,mode,status FROM runtime_governance_groups WHERE root=? ORDER BY rowid',
                (root_id,))] if 'runtime_governance_groups' in tables else []
            group_events=[dict(value) for value in db.execute(
                'SELECT revision,group_key,sequence,speaker,phase FROM runtime_governance_events WHERE root=? ORDER BY rowid',
                (root_id,))] if 'runtime_governance_events' in tables else []
            graph_events=[dict(value) for value in db.execute(
                'SELECT revision,run_key,speaker,phase FROM runtime_graph_events WHERE root=? ORDER BY rowid',
                (root_id,))] if 'runtime_graph_events' in tables else []
            return {'root':root,'budget':budget,'events':events,'handoffs':handoffs,'roles':roles,'graph_events':graph_events,
                    'edit_proposals':proposals,'governance_groups':groups,'governance_events':group_events}
        finally:
            db.close()

    def extend(self, task_id, *, revision, tool_calls, model_calls, request_id, actor='local_user'):
        if (any(type(value) is not int or not 0 <= value <= 100 for value in (tool_calls, model_calls))
                or not tool_calls + model_calls or not isinstance(request_id, str)
                or not 1 <= len(request_id) <= 100):
            raise ValueError('请明确追加1–100次模型或工具调用以及幂等请求标识')
        root_id = self.root_id(task_id)
        root = self.roots.get_root(root_id)
        if not root or root['task_revision'] != revision:
            raise ValueError('任务版本不存在或已经变化')
        params = json.dumps({'revision': revision, 'tools': tool_calls, 'models': model_calls}, sort_keys=True)
        with self.guards._transaction() as db:
            self.guards._check_revision(db, root_id, revision)
            old = db.execute('SELECT params_json,actor FROM root_budget_extensions WHERE root=? AND request_id=?',
                             (root_id, request_id)).fetchone()
            if old:
                if old['params_json'] != params or old['actor'] != actor:
                    raise IdempotencyConflict('相同追加请求标识的输入不同')
            else:
                current = db.execute('SELECT status,task_revision FROM runtime_roots WHERE root_task_id=?', (root_id,)).fetchone()
                if (not current or current['task_revision'] != revision or
                        current['status'] not in {'paused','waiting_user','waiting_approval'}):
                    raise ValueError('只能为暂停或等待中的任务追加预算，追加不会自动恢复')
                db.execute('UPDATE guard_roots SET model_limit=model_limit+?,tool_limit=tool_limit+? WHERE root=?',
                           (model_calls, tool_calls, root_id))
                db.execute('INSERT INTO root_budget_extensions(root,request_id,params_json,actor) VALUES (?,?,?,?)',
                           (root_id, request_id, params, actor))
        return self.inspect(task_id)
