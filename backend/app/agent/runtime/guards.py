"""Standalone M1 call-count ledger and exact-scope tool gateway.

Only model/tool call counts are metered here, not tokens, money, leases, resource
ACLs or provider reconciliation. Contexts, definitions and grants must be supplied
by trusted application code, never deserialized from model tool arguments. No
existing business tools are registered by this module. Each transition is a short
SQLite transaction; external handlers run after dispatch has committed.
"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Iterator
from uuid import uuid4


class GuardError(RuntimeError):
    code = 'GUARD_STATE_CONFLICT'


class BudgetExhausted(GuardError):
    code = 'BUDGET_EXHAUSTED'

    def __init__(self,message,kind=None):
        self.kind=kind
        super().__init__(message)


class PermissionDenied(GuardError):
    code = 'APPROVAL_SCOPE_MISMATCH'


class IdempotencyConflict(GuardError):
    code = 'IDEMPOTENCY_CONFLICT'


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, allow_nan=False)


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class ExecutionContext:
    root_task_id: str
    task_revision: int
    group: str
    principal: str
    group_run_id: str = ''


@dataclass(frozen=True)
class ToolDefinition:
    tool_id: str
    version: str
    allowed_groups: frozenset[str]
    effect_type: str = 'read_only'

    def __post_init__(self) -> None:
        if self.effect_type not in {'read_only', 'staging_write', 'domain_write',
                                    'destructive', 'answer_overwrite'}:
            raise ValueError('Unknown tool effect')
        object.__setattr__(self, 'allowed_groups', frozenset(self.allowed_groups))


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    root_task_id: str
    task_revision: int
    kind: str
    operation_key: str
    state: str


@dataclass(frozen=True)
class ExecutionResult:
    execution_id: str
    state: str
    result: Any = None


class GuardStore:
    """Persistent counts; unknown dispatched calls remain charged across restarts."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path == ':memory:':
            raise ValueError('GuardStore requires a persistent SQLite file')
        with self._transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS guard_roots (
                    root TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                    model_limit INTEGER, tool_limit INTEGER);
                CREATE TABLE IF NOT EXISTS guard_reservations (
                    reservation_id TEXT PRIMARY KEY, root_task_id TEXT NOT NULL,
                    task_revision INTEGER NOT NULL, kind TEXT NOT NULL,
                    operation_key TEXT NOT NULL, state TEXT NOT NULL,
                    UNIQUE(root_task_id, operation_key));
                CREATE TABLE IF NOT EXISTS guard_grants (
                    grant_id TEXT PRIMARY KEY, spec TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS guard_executions (
                    execution_id TEXT PRIMARY KEY, root TEXT NOT NULL,
                    operation_key TEXT NOT NULL, context TEXT NOT NULL,
                    input_hash TEXT NOT NULL, grant_id TEXT NOT NULL,
                    reservation_id TEXT NOT NULL, state TEXT NOT NULL, result TEXT,
                    UNIQUE(root, operation_key));
            ''')

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def create_budget(self, root_task_id: str, *, model_calls: int | None,
                      tool_calls: int | None) -> None:
        for value in (model_calls, tool_calls):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError('Call limits must be nonnegative integers or None')
        with self._transaction() as db:
            row = db.execute('SELECT * FROM guard_roots WHERE root=?', (root_task_id,)).fetchone()
            if row:
                if (row['model_limit'], row['tool_limit']) != (model_calls, tool_calls):
                    raise IdempotencyConflict('Root budget already exists with different limits')
                return
            db.execute('INSERT INTO guard_roots VALUES (?,1,?,?)',
                       (root_task_id, model_calls, tool_calls))

    def set_revision(self, root_task_id: str, task_revision: int) -> None:
        if type(task_revision) is not int or task_revision < 1:
            raise ValueError('Invalid revision')
        with self._transaction() as db:
            root = self._root(db, root_task_id)
            if task_revision < root['revision']:
                raise PermissionDenied('Task revision cannot move backwards')
            db.execute('UPDATE guard_roots SET revision=? WHERE root=?',
                       (task_revision, root_task_id))

    @staticmethod
    def _root(db: sqlite3.Connection, root: str) -> sqlite3.Row:
        row = db.execute('SELECT * FROM guard_roots WHERE root=?', (root,)).fetchone()
        if row is None:
            raise GuardError('Root budget is not configured')
        return row

    def _check_revision(self, db: sqlite3.Connection, root: str, revision: int) -> None:
        if self._root(db, root)['revision'] != revision:
            raise PermissionDenied('Task revision is no longer current')

    @staticmethod
    def _counts(db: sqlite3.Connection, root: str, kind: str) -> tuple[int, int]:
        rows = db.execute('SELECT state,COUNT(*) AS n FROM guard_reservations '
                          'WHERE root_task_id=? AND kind=? GROUP BY state', (root, kind))
        counts = {r['state']: r['n'] for r in rows}
        return (sum(counts.get(s, 0) for s in ('dispatched', 'held_unknown', 'settled')),
                counts.get('reserved', 0))

    def budget(self, root_task_id: str) -> dict[str, dict[str, int | None]]:
        with self._transaction() as db:
            root = self._root(db, root_task_id)
            result = {}
            for kind in ('model', 'tool'):
                used, held = self._counts(db, root_task_id, kind)
                limit = root[kind + '_limit']
                result[kind + '_calls'] = dict(limit=limit, used=used, held=held,
                                              available=None if limit is None else limit-used-held)
            return result

    def _reserve(self, db: sqlite3.Connection, root: str, kind: str, key: str,
                 revision: int) -> Reservation:
        if kind not in {'model', 'tool'} or not key:
            raise ValueError('Expected model/tool kind and stable operation key')
        self._check_revision(db, root, revision)
        old = db.execute('SELECT * FROM guard_reservations WHERE root_task_id=? '
                         'AND operation_key=?', (root, key)).fetchone()
        if old:
            if old['kind'] != kind or old['task_revision'] != revision:
                raise IdempotencyConflict('Reservation key has different inputs')
            return Reservation(**dict(old))
        used, held = self._counts(db, root, kind)
        limit = self._root(db, root)[kind + '_limit']
        if limit is not None and used + held >= limit:
            raise BudgetExhausted(f'{kind} call budget exhausted',kind=kind)
        reservation = Reservation(str(uuid4()), root, revision, kind, key, 'reserved')
        db.execute('INSERT INTO guard_reservations VALUES (?,?,?,?,?,?)',
                   tuple(asdict(reservation).values()))
        return reservation

    def reserve(self, root_task_id: str, *, kind: str, operation_key: str,
                task_revision: int = 1) -> Reservation:
        with self._transaction() as db:
            return self._reserve(db, root_task_id, kind, operation_key, task_revision)

    @staticmethod
    def _reservation(db: sqlite3.Connection, reservation_id: str) -> Reservation:
        row = db.execute('SELECT * FROM guard_reservations WHERE reservation_id=?',
                         (reservation_id,)).fetchone()
        if row is None:
            raise GuardError('Unknown reservation')
        return Reservation(**dict(row))

    def reservation(self, reservation_id: str) -> Reservation:
        with self._transaction() as db:
            return self._reservation(db, reservation_id)

    def _transition(self, db: sqlite3.Connection, reservation_id: str,
                    target: str) -> Reservation:
        old = self._reservation(db, reservation_id)
        if old.state == target:
            return old
        allowed = {'dispatched': {'reserved'}, 'settled': {'dispatched', 'held_unknown'},
                   'released': {'reserved'}, 'held_unknown': {'dispatched'}}
        if old.state not in allowed[target]:
            raise GuardError(f'Cannot transition {old.state} to {target}')
        if target == 'dispatched':
            self._check_revision(db, old.root_task_id, old.task_revision)
        db.execute('UPDATE guard_reservations SET state=? WHERE reservation_id=?',
                   (target, reservation_id))
        return self._reservation(db, reservation_id)

    def dispatch(self, reservation_id: str) -> Reservation:
        with self._transaction() as db:
            return self._transition(db, reservation_id, 'dispatched')

    def settle(self, reservation_id: str) -> Reservation:
        with self._transaction() as db:
            return self._transition(db, reservation_id, 'settled')

    def release(self, reservation_id: str) -> Reservation:
        with self._transaction() as db:
            return self._transition(db, reservation_id, 'released')

    def hold_unknown(self, reservation_id: str) -> Reservation:
        with self._transaction() as db:
            return self._transition(db, reservation_id, 'held_unknown')

    def issue_grant(self, grant_id: str, *, context: ExecutionContext,
                    tool: ToolDefinition, arguments: dict[str, Any],
                    max_operations: int = 1, source: str = 'explicit_task_request',
                    expires_at: float | None = None) -> None:
        if type(max_operations) is not int or max_operations < 1:
            raise ValueError('Grant must have a positive operation count')
        if source not in {'user_approval', 'explicit_task_request', 'product_policy'}:
            raise ValueError('Unknown grant source')
        spec = _json(dict(context=asdict(context), tool_id=tool.tool_id, version=tool.version,
                          effect_type=tool.effect_type, arguments_hash=_hash(arguments),
                          max_operations=max_operations, source=source, expires_at=expires_at))
        with self._transaction() as db:
            self._check_revision(db, context.root_task_id, context.task_revision)
            old = db.execute('SELECT spec FROM guard_grants WHERE grant_id=?', (grant_id,)).fetchone()
            if old:
                if old['spec'] != spec:
                    raise IdempotencyConflict('Grant is immutable')
                return
            db.execute('INSERT INTO guard_grants(grant_id,spec) VALUES (?,?)', (grant_id, spec))

    def revoke_grant(self, grant_id: str) -> None:
        with self._transaction() as db:
            if not db.execute('UPDATE guard_grants SET revoked=1 WHERE grant_id=?',
                              (grant_id,)).rowcount:
                raise GuardError('Unknown grant')


class Gateway:
    def __init__(self, store: GuardStore):
        self.store = store
        self._tools: dict[tuple[str, str], tuple[ToolDefinition, Callable]] = {}

    def register(self, tool: ToolDefinition, handler: Callable[[dict[str, Any]], Any]) -> None:
        key = (tool.tool_id, tool.version)
        if key in self._tools:
            raise GuardError('Tool version already registered')
        self._tools[key] = (tool, handler)

    def _check_grant(self, db: sqlite3.Connection, grant_id: str | None,
                     context: ExecutionContext, tool: ToolDefinition,
                     arguments: dict[str, Any], *, claim: bool) -> None:
        row = db.execute('SELECT * FROM guard_grants WHERE grant_id=?', (grant_id,)).fetchone()
        if not row or row['revoked']:
            raise PermissionDenied('Active exact-scope authorization required')
        spec = json.loads(row['spec'])
        if (spec['context'] != asdict(context) or spec['tool_id'] != tool.tool_id
                or spec['version'] != tool.version or spec['effect_type'] != tool.effect_type
                or spec['arguments_hash'] != _hash(arguments)):
            raise PermissionDenied('Authorization does not cover this operation')
        if spec['expires_at'] is not None and time.time() >= spec['expires_at']:
            raise PermissionDenied('Authorization expired')
        if tool.effect_type in {'destructive', 'answer_overwrite'} and spec['source'] != 'user_approval':
            raise PermissionDenied('Explicit user approval required')
        if claim:
            count = db.execute("SELECT COUNT(*) FROM guard_executions WHERE grant_id=? "
                               "AND state IN ('prepared','dispatched','unknown','succeeded')",
                               (grant_id,)).fetchone()[0]
            if count >= spec['max_operations']:
                raise PermissionDenied('Authorization operation count exhausted')

    @staticmethod
    def _result(row: sqlite3.Row) -> ExecutionResult:
        return ExecutionResult(row['execution_id'], row['state'],
                               None if row['result'] is None else json.loads(row['result']))

    def invoke(self, *, context: ExecutionContext, tool_id: str, version: str,
               arguments: dict[str, Any], idempotency_key: str,
               grant_id: str | None = None) -> ExecutionResult:
        registered = self._tools.get((tool_id, version))
        if registered is None:
            raise PermissionDenied('Unregistered tool version')
        tool, handler = registered
        if context.group not in tool.allowed_groups:
            raise PermissionDenied('Tool is not allowed for this group')
        if not isinstance(arguments, dict) or not idempotency_key:
            raise ValueError('Expected arguments object and stable invocation key')
        # Freeze caller-owned data before checking and invoking it.
        arguments = json.loads(_json(arguments))
        input_hash = _hash(dict(tool_id=tool_id, version=version, arguments=arguments))
        with self.store._transaction() as db:
            self.store._check_revision(db, context.root_task_id, context.task_revision)
            old = db.execute('SELECT * FROM guard_executions WHERE root=? AND operation_key=?',
                             (context.root_task_id, idempotency_key)).fetchone()
            if old:
                if old['context'] != _json(asdict(context)):
                    raise PermissionDenied('Execution belongs to a different context')
                if old['input_hash'] != input_hash:
                    raise IdempotencyConflict('Invocation key has different inputs')
                return self._result(old)
            self._check_grant(db, grant_id, context, tool, arguments, claim=True)
            reservation = self.store._reserve(db, context.root_task_id, 'tool',
                                              'gateway:' + idempotency_key, context.task_revision)
            execution_id = str(uuid4())
            db.execute('INSERT INTO guard_executions VALUES (?,?,?,?,?,?,?,?,NULL)',
                       (execution_id, context.root_task_id, idempotency_key, _json(asdict(context)),
                        input_hash, grant_id, reservation.reservation_id, 'prepared'))
        # Revalidate cancellation-equivalent revision changes and revocation immediately
        # before dispatch. A failed preflight safely releases its unspent reservation.
        try:
            with self.store._transaction() as db:
                self.store._check_revision(db, context.root_task_id, context.task_revision)
                self._check_grant(db, grant_id, context, tool, arguments, claim=False)
                self.store._transition(db, reservation.reservation_id, 'dispatched')
                db.execute("UPDATE guard_executions SET state='dispatched' WHERE execution_id=?",
                           (execution_id,))
        except GuardError:
            with self.store._transaction() as db:
                self.store._transition(db, reservation.reservation_id, 'released')
                db.execute("UPDATE guard_executions SET state='cancelled' WHERE execution_id=?",
                           (execution_id,))
            raise
        try:
            result = handler(arguments)
            result_json = _json(result)
        except BaseException as exc:
            # After dispatch, a write may already have applied, even when result
            # serialization fails. Persist uncertainty before propagating cancellation.
            state = 'unknown' if tool.effect_type != 'read_only' else 'failed'
            with self.store._transaction() as db:
                self.store._transition(db, reservation.reservation_id,
                                       'held_unknown' if state == 'unknown' else 'settled')
                db.execute('UPDATE guard_executions SET state=? WHERE execution_id=?',
                           (state, execution_id))
            if not isinstance(exc, Exception):
                raise
            return ExecutionResult(execution_id, state)
        with self.store._transaction() as db:
            self.store._transition(db, reservation.reservation_id, 'settled')
            db.execute("UPDATE guard_executions SET state='succeeded',result=? WHERE execution_id=?",
                       (result_json, execution_id))
        return ExecutionResult(execution_id, 'succeeded', json.loads(result_json))
