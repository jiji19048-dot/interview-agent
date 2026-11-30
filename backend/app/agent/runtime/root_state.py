"""Trusted, SQLite-backed root identity, conversation slots and fenced leases.

These methods are application controls, never model tools. A claim is an explicit
start/resume action: releasing a slot never starts a queued task. Budgets remain
in GuardStore in the same database and are never recreated on resume/revision.
"""

from contextlib import contextmanager
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Callable, Iterator
from uuid import uuid4

from .guards import GuardError


class RootStateError(GuardError):
    code = 'ROOT_STATE_CONFLICT'


class SlotOccupied(RootStateError):
    code = 'EXECUTION_SLOT_OCCUPIED'


class LeaseLost(RootStateError):
    code = 'EXECUTION_LEASE_LOST'


@dataclass(frozen=True)
class Lease:
    root_task_id: str
    task_revision: int
    owner: str
    token: str
    generation: int
    expires_at: float


WAITING = frozenset({'paused', 'waiting_user', 'waiting_approval', 'waiting_child', 'waiting_tool'})
TERMINAL = frozenset({'completed', 'partial', 'failed', 'cancelled'})


class RootStore:
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time):
        self.path = str(path)
        self._clock = clock  # Injected by trusted host/tests, never a request timestamp.
        if self.path == ':memory:':
            raise ValueError('RootStore requires a persistent SQLite file')
        with self._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_roots (
                root_task_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
                task_revision INTEGER NOT NULL, trace_id TEXT NOT NULL UNIQUE,
                runtime_kind TEXT NOT NULL, status TEXT NOT NULL,
                row_version INTEGER NOT NULL, slot_owned INTEGER NOT NULL DEFAULT 0,
                unknown_effects INTEGER NOT NULL DEFAULT 0,
                lease_owner TEXT, lease_token TEXT, lease_generation INTEGER NOT NULL DEFAULT 0,
                lease_expires_at REAL, reason TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)''')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS runtime_conversation_slot
                ON runtime_roots(conversation_id) WHERE slot_owned=1''')
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_root_events (
                root_task_id TEXT NOT NULL, sequence INTEGER NOT NULL,
                trace_id TEXT NOT NULL, task_revision INTEGER NOT NULL,
                type TEXT NOT NULL, data TEXT NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY(root_task_id,sequence))''')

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

    @staticmethod
    def _row(db, root_id):
        row = db.execute('SELECT * FROM runtime_roots WHERE root_task_id=?', (root_id,)).fetchone()
        if row is None:
            raise RootStateError('Unknown root task')
        return row

    @staticmethod
    def _view(row):
        result = dict(row)
        for key in ('slot_owned', 'unknown_effects'):
            result[key] = bool(result[key])
        # Tokens are private execution authority, not diagnostic state.
        result.pop('lease_token', None)
        return result

    @staticmethod
    def _revision(revision):
        if type(revision) is not int or revision < 1:
            raise ValueError('Revision must be a positive integer')

    @staticmethod
    def _ttl(ttl):
        if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError('Lease TTL must be positive and finite')

    def _event(self, db, root_id, event_type, **data):
        row = self._row(db, root_id)
        sequence = db.execute('SELECT COALESCE(MAX(sequence),0)+1 FROM runtime_root_events '
                              'WHERE root_task_id=?', (root_id,)).fetchone()[0]
        db.execute('INSERT INTO runtime_root_events VALUES (?,?,?,?,?,?,?)',
                   (root_id, sequence, row['trace_id'], row['task_revision'], event_type,
                    json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False), self._clock()))

    def _update(self, db, row, **values):
        values['row_version'] = row['row_version'] + 1
        values['updated_at'] = self._clock()
        fields = ','.join(key + '=?' for key in values)
        changed = db.execute(f'UPDATE runtime_roots SET {fields} '
                             'WHERE root_task_id=? AND row_version=?',
                             (*values.values(), row['root_task_id'], row['row_version'])).rowcount
        if changed != 1:
            raise RootStateError('Root state changed concurrently')
        return self._row(db, row['root_task_id'])

    @staticmethod
    def _unsettled(db, root_id):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # A held call-count reservation is cost uncertainty, not proof of an
        # uncertain domain write. Gateway uses unknown specifically for effects.
        legacy_unknown = bool('runtime_legacy_effects' in tables and db.execute(
            "SELECT 1 FROM runtime_legacy_effects WHERE root=? AND state IN ('dispatched','unknown') LIMIT 1",
            (root_id,)).fetchone())
        return legacy_unknown or bool('guard_executions' in tables and db.execute(
            "SELECT 1 FROM guard_executions WHERE root=? AND state='unknown' LIMIT 1",
            (root_id,)).fetchone())

    def ensure_root(self, root_id: str, conversation_id: str, revision: int,
                    runtime_kind: str = 'autogen_groupchat') -> dict:
        self._revision(revision)
        if any(not isinstance(value, str) or not value.strip()
               for value in (root_id, conversation_id, runtime_kind)):
            raise ValueError('Root, conversation and runtime must be nonempty strings')
        with self._transaction() as db:
            row = db.execute('SELECT * FROM runtime_roots WHERE root_task_id=?', (root_id,)).fetchone()
            if row:
                if (row['conversation_id'], row['runtime_kind']) != (conversation_id, runtime_kind):
                    raise RootStateError('Root identity/runtime binding is immutable')
                return self._view(self._revise(db, row, revision))
            now = self._clock()
            db.execute('''INSERT INTO runtime_roots
                (root_task_id,conversation_id,task_revision,trace_id,runtime_kind,status,
                 row_version,created_at,updated_at) VALUES (?,?,?,?,?,'queued',1,?,?)''',
                (root_id, conversation_id, revision, uuid4().hex, runtime_kind, now, now))
            self._event(db, root_id, 'root.created', status='queued')
            return self._view(self._row(db, root_id))

    def get_root(self, root_id: str) -> dict | None:
        with self._transaction() as db:
            row = db.execute('SELECT * FROM runtime_roots WHERE root_task_id=?', (root_id,)).fetchone()
            return None if row is None else self._view(row)

    def _revise(self, db, row, revision):
        if revision < row['task_revision']:
            raise RootStateError('Task revision is no longer current')
        if revision == row['task_revision']:
            return row
        root_id = row['root_task_id']
        unknown = bool(row['unknown_effects']) or self._unsettled(db, root_id)
        updated = self._update(db, row, task_revision=revision,
                              status='paused' if row['slot_owned'] else 'queued',
                              unknown_effects=int(unknown), lease_owner=None, lease_token=None,
                              lease_expires_at=None, lease_generation=row['lease_generation'] + 1,
                              reason='revision_changed')
        # Same-file ledger: fence old grants/reservations without resetting counts.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='guard_roots'").fetchone():
            budget = db.execute('SELECT revision FROM guard_roots WHERE root=?', (root_id,)).fetchone()
            if budget and budget['revision'] > revision:
                raise RootStateError('Budget revision is newer than root revision')
            db.execute('UPDATE guard_roots SET revision=? WHERE root=?', (revision, root_id))
        self._event(db, root_id, 'root.revised', previous_revision=row['task_revision'])
        return updated

    def revise(self, root_id: str, revision: int, *, expected_revision: int | None = None) -> dict:
        self._revision(revision)
        with self._transaction() as db:
            row = self._row(db, root_id)
            if expected_revision is not None and row['task_revision'] != expected_revision:
                raise RootStateError('Task revision changed concurrently')
            return self._view(self._revise(db, row, revision))

    def claim(self, root_id: str, revision: int, owner: str, ttl: float = 60) -> Lease:
        self._revision(revision)
        self._ttl(ttl)
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError('Lease owner must be a nonempty string')
        with self._transaction() as db:
            row = self._row(db, root_id)
            if row['task_revision'] != revision:
                raise RootStateError('Task revision is no longer current')
            if row['unknown_effects'] or self._unsettled(db, root_id):
                raise RootStateError('Unresolved tool effects require reconciliation before execution')
            if row['status'] in TERMINAL:
                raise RootStateError('Terminal root requires an explicit new revision')
            if row['lease_token'] and row['lease_expires_at'] > self._clock():
                raise LeaseLost('Root already has a live execution lease')
            occupied = db.execute('SELECT root_task_id FROM runtime_roots WHERE conversation_id=? '
                                  'AND slot_owned=1 AND root_task_id<>?',
                                  (row['conversation_id'], root_id)).fetchone()
            if occupied:
                raise SlotOccupied('Conversation execution slot is occupied')
            lease = Lease(root_id, revision, owner, uuid4().hex,
                          row['lease_generation'] + 1, self._clock() + ttl)
            self._update(db, row, status='running', slot_owned=1, lease_owner=owner,
                         lease_token=lease.token, lease_generation=lease.generation,
                         lease_expires_at=lease.expires_at, reason=None)
            self._event(db, root_id, 'root.claimed', owner=owner, generation=lease.generation)
            return lease

    def _assert(self, db, lease):
        row = self._row(db, lease.root_task_id)
        if (row['task_revision'] != lease.task_revision or row['lease_token'] != lease.token
                or row['lease_generation'] != lease.generation or row['lease_owner'] != lease.owner
                or row['lease_expires_at'] is None or row['lease_expires_at'] <= self._clock()
                or row['status'] != 'running' or not row['slot_owned']):
            raise LeaseLost('Execution lease is expired, revoked or superseded')
        return row

    def assert_lease(self, lease: Lease) -> dict:
        with self._transaction() as db:
            return self._view(self._assert(db, lease))

    def heartbeat(self, lease: Lease, ttl: float = 60) -> Lease:
        self._ttl(ttl)
        with self._transaction() as db:
            row = self._assert(db, lease)
            expiry = max(row['lease_expires_at'], self._clock() + ttl)
            self._update(db, row, lease_expires_at=expiry)
            self._event(db, lease.root_task_id, 'root.heartbeat', generation=lease.generation)
            return replace(lease, expires_at=expiry)

    def _transition(self, db, row, status, reason, unknown_effects):
        if status not in WAITING | TERMINAL:
            raise RootStateError('Invalid root status transition')
        if row['status'] in TERMINAL:
            raise RootStateError('Cannot transition a terminal root')
        if unknown_effects is not None and type(unknown_effects) is not bool:
            raise ValueError('unknown_effects must be a boolean')
        unknown = bool(row['unknown_effects'] or unknown_effects or
                       self._unsettled(db, row['root_task_id']))
        if unknown and status in {'completed', 'partial'}:
            raise RootStateError('Unresolved tool effects cannot be reported complete')
        updated = self._update(db, row, status=status, reason=reason,
                              unknown_effects=int(unknown),
                              slot_owned=int(bool(row['slot_owned']) and
                                             (status not in TERMINAL or unknown)),
                              lease_owner=None, lease_token=None, lease_expires_at=None)
        self._event(db, row['root_task_id'], 'root.transitioned',
                    previous_status=row['status'], status=status, reason=reason, unknown_effects=unknown)
        return self._view(updated)

    def transition(self, lease: Lease, status: str, *, reason: str | None = None,
                   unknown_effects: bool | None = None, expected_version: int | None = None) -> dict:
        with self._transaction() as db:
            row = self._assert(db, lease)
            if expected_version is not None and row['row_version'] != expected_version:
                raise RootStateError('Root state changed concurrently')
            return self._transition(db, row, status, reason, unknown_effects)

    def control(self, root_id: str, status: str, *, expected_revision: int,
                reason: str | None = None, unknown_effects: bool | None = None) -> dict:
        """Trusted user control path; revokes a worker before its next dispatch."""
        if status not in WAITING | {'cancelled'}:
            raise RootStateError('Control supports pause/wait/cancel only')
        with self._transaction() as db:
            row = self._row(db, root_id)
            if row['task_revision'] != expected_revision:
                raise RootStateError('Task revision is no longer current')
            result=self._transition(db, row, status, reason, unknown_effects)
            # Cancellation revokes authority immediately, but an already issued
            # external operation still owns the slot until its producer drains.
            if row['slot_owned'] and not result['slot_owned']:
                result=self._view(self._update(db,self._row(db,root_id),slot_owned=1))
            return result

    def fence(self, root_id: str, *, expected_owner: str, expected_revision: int,
              reason: str) -> dict:
        """Host must first establish old owner is inactive; this proves no tool rollback."""
        with self._transaction() as db:
            row = self._row(db, root_id)
            if (not expected_owner or row['status'] != 'running' or not row['lease_token']
                    or row['task_revision'] != expected_revision or row['lease_owner'] != expected_owner):
                raise RootStateError('Lease owner or revision changed concurrently')
            if not reason:
                raise ValueError('Fencing requires an audit reason')
            updated = self._update(db, row, status='paused', lease_owner=None, lease_token=None,
                                  lease_expires_at=None, lease_generation=row['lease_generation'] + 1,
                                  reason=reason, unknown_effects=int(bool(row['unknown_effects']) or
                                                                   self._unsettled(db, root_id)))
            self._event(db, root_id, 'root.fenced', previous_owner=expected_owner, reason=reason)
            return self._view(updated)

    def reconcile_unknown(self, root_id: str, *, expected_revision: int, receipt_ref: str) -> dict:
        """Trusted recovery service attests a real receipt; this never retries tools.

        The caller must validate the authoritative recovery receipt and reconcile
        any Gateway execution records first. This API is not a user/model grant.
        """
        if not isinstance(receipt_ref, str) or not receipt_ref.strip():
            raise ValueError('Authoritative reconciliation receipt reference required')
        with self._transaction() as db:
            row = self._row(db, root_id)
            if row['task_revision'] != expected_revision:
                raise RootStateError('Task revision is no longer current')
            if self._unsettled(db, root_id):
                raise RootStateError('Gateway write outcomes are still unknown')
            if not row['unknown_effects']:
                return self._view(row)
            status = 'paused' if row['status'] == 'failed' else row['status']
            updated = self._update(db, row, unknown_effects=0, status=status,
                                  slot_owned=int(bool(row['slot_owned']) and status not in TERMINAL),
                                  reason='reconciled')
            self._event(db, root_id, 'root.reconciled', receipt_ref=receipt_ref, status=status)
            return self._view(updated)

    def events(self, root_id: str) -> list[dict]:
        with self._transaction() as db:
            self._row(db, root_id)
            return [dict(row, data=json.loads(row['data'])) for row in db.execute(
                'SELECT * FROM runtime_root_events WHERE root_task_id=? ORDER BY sequence', (root_id,))]

    def release_quiescent_slot(self, root_id, *, expected_revision, expected_generation, drain_receipt):
        with self._transaction() as db:
            row=self._row(db,root_id)
            if row['task_revision']!=expected_revision or row['lease_generation']!=expected_generation:
                raise LeaseLost('停点凭据已过期，不能释放新的执行名额')
            receipt=db.execute('SELECT 1 FROM runtime_stop_receipts WHERE root=? AND revision=? AND generation=? AND run_id=?',
                               (root_id,expected_revision,expected_generation,drain_receipt)).fetchone()
            if not receipt or row['lease_token'] or row['status'] not in WAITING|TERMINAL or row['unknown_effects'] or self._unsettled(db,root_id):
                return False
            if row['slot_owned']:
                self._update(db,row,slot_owned=0)
                self._event(db,root_id,'root.slot_released',run_id=drain_receipt,generation=expected_generation)
            return True
