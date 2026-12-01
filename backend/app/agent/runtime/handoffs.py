"""Persistent, deterministic Router handoffs, independent of any agent framework.

Only trusted application code binds roots/runs, routes capabilities and supplies
artifact ACLs. This module grants no business-write authority and does not migrate
the legacy collection/governance implementation into separate agent teams.
Dispatch is durable and idempotent; execute claims once and never blindly retries
an interrupted handler. Production workers must reconcile an interrupted claim.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Annotated, Callable, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


Group = Literal['A', 'B', 'C', 'D', 'E', 'F']
Short = Annotated[str, Field(min_length=1, max_length=200)]
Text = Annotated[str, Field(max_length=2000)]
CAPABILITIES = {'questions.collect': 'C', 'questions.govern': 'E',
                'graph.propose_changes': 'D'}
ALLOWED_EDGES = frozenset({('C', 'questions.govern'), ('D', 'questions.collect'),
                           ('F', 'questions.govern'), ('E', 'graph.propose_changes')})
OUTPUT_KINDS = {'questions.collect': frozenset({'candidate_batch'}),
                'questions.govern': frozenset({'governance_report'}),
                'graph.propose_changes': frozenset({'graph_change_proposal'})}


class HandoffError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)


class ArtifactRef(StrictModel):
    artifact_id: Short
    version: int = Field(ge=1)
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class ConstraintsPayload(StrictModel):
    topics: tuple[Short, ...] = Field(default=(), max_length=100)
    source_refs: tuple[Short, ...] = Field(default=(), max_length=100)
    max_items: int = Field(ge=1, le=10000)
    answer_required: bool = False
    time_scope: Text = ''


class Candidate(StrictModel):
    candidate_id: Short
    question: Text
    answer: Text = ''
    topics: tuple[Short, ...] = Field(default=(), max_length=100)
    source_refs: tuple[Short, ...] = Field(default=(), max_length=100)


class CandidateBatchPayload(StrictModel):
    candidates: tuple[Candidate, ...] = Field(max_length=200)


class GovernanceItem(StrictModel):
    candidate_id: Short
    decision: Literal['accepted', 'pending_review', 'duplicate', 'rejected']
    reason: Text = ''
    question_id: Short | None = None
    question_version: int | None = Field(default=None, ge=1)


class GovernanceReportPayload(StrictModel):
    items: tuple[GovernanceItem, ...] = Field(max_length=200)


class CoverageGapPayload(StrictModel):
    graph_version: int = Field(ge=1)
    topic: Short
    current_count: int = Field(ge=0)
    target_count: int = Field(ge=0)
    scope_ref: ArtifactRef | None = None


class GraphChangePayload(StrictModel):
    baseline_version: int = Field(ge=1)
    proposed_topics: tuple[Short, ...] = Field(default=(), max_length=100)
    evidence_refs: tuple[ArtifactRef, ...] = Field(default=(), max_length=100)


PAYLOADS = {'constraints_snapshot': ConstraintsPayload, 'candidate_batch': CandidateBatchPayload,
            'governance_report': GovernanceReportPayload, 'coverage_gap': CoverageGapPayload,
            'graph_change_proposal': GraphChangePayload}
Payload = ConstraintsPayload | CandidateBatchPayload | GovernanceReportPayload | CoverageGapPayload | GraphChangePayload


class Artifact(StrictModel):
    schema_version: Literal['artifact.v1'] = 'artifact.v1'
    ref: ArtifactRef
    root_task_id: Short
    task_revision: int = Field(ge=1)
    producer_group: Group
    producer_run_id: Short
    kind: Literal['constraints_snapshot', 'candidate_batch', 'governance_report', 'coverage_gap', 'graph_change_proposal']
    payload_schema: Short
    payload: Payload
    routed_groups: tuple[Group, ...] = Field(default=(), max_length=6)
    size_bytes: int = Field(ge=0, le=65536)
    created_at: Short
    supersedes: ArtifactRef | None = None


class Acceptance(StrictModel):
    metric: Literal['collected_candidates', 'accepted_new_questions', 'duplicates', 'rejected']
    operator: Literal['gte', 'lte', 'eq']
    target: int = Field(ge=0, le=100000)
    scope_ref: ArtifactRef


class HandoffRequest(StrictModel):
    capability: Short
    objective: str = Field(min_length=1, max_length=2000)
    constraints_ref: ArtifactRef
    input_artifacts: tuple[ArtifactRef, ...] = Field(default=(), max_length=100)
    acceptance: tuple[Acceptance, ...] = Field(default=(), max_length=20)
    continuation_key: str = Field(pattern=r'^[A-Za-z][A-Za-z0-9_.:-]{0,99}$')
    idempotency_key: Short
    authorization_ref: Short | None = None
    budget_ref: Short | None = None
    summary: Text = ''


class Metric(StrictModel):
    metric: Literal['collected_candidates', 'accepted_new_questions', 'duplicates', 'rejected']
    value: int = Field(ge=0, le=100000)
    unit: Literal['questions', 'candidates']
    scope_ref: ArtifactRef


class UnmetCriterion(StrictModel):
    criterion_index: int = Field(ge=0, le=19)
    reason: Text


class ResultError(StrictModel):
    code: Short
    message: Text
    recovery: Literal['retry', 'replan', 'ask_user', 'request_approval', 'pause', 'stop']


class HandoffResult(StrictModel):
    outcome: Literal['completed', 'partial', 'needs_input', 'needs_approval', 'paused', 'failed', 'cancelled']
    output_artifacts: tuple[ArtifactRef, ...] = Field(default=(), max_length=100)
    metrics: tuple[Metric, ...] = Field(default=(), max_length=20)
    unmet_criteria: tuple[UnmetCriterion, ...] = Field(default=(), max_length=20)
    error: ResultError | None = None
    usage_ref: Short | None = None
    terminal: bool | None = None
    summary: Text = ''

    @model_validator(mode='after')
    def valid_terminal(self):
        terminal = self.outcome not in {'needs_input', 'needs_approval', 'paused'}
        if self.terminal is not None and self.terminal != terminal:
            raise ValueError('terminal contradicts outcome')
        if self.outcome == 'completed' and (self.unmet_criteria or self.error):
            raise ValueError('completed cannot contain unmet criteria or error')
        object.__setattr__(self, 'terminal', terminal)
        return self


class ReturnTo(StrictModel):
    group: Group
    group_run_id: Short
    continuation_key: Short


class HandoffState(StrictModel):
    handoff_id: Short
    root_task_id: Short
    task_revision: int
    trace_id: Short
    source_group: Group
    source_run_id: Short
    target_group: Group
    assigned_run_id: Short | None = None
    parent_handoff_id: Short | None = None
    return_to: ReturnTo
    request: HandoffRequest
    status: Literal['pending', 'dispatched', 'running', 'waiting_child', 'needs_input', 'needs_approval',
                    'paused', 'completed', 'partial', 'failed', 'cancelled', 'superseded']
    result: HandoffResult | None = None
    depth: int
    handler_claimed: bool = False
    dispatch_attempt: int = Field(default=0, ge=0)


class DispatchPayload(StrictModel):
    request_event_id: Short
    resolved_group: Group
    target_group_run_id: Short
    dispatch_attempt: int = 1
    resumed_from_result_event_id: Short | None = None
    interaction_ref: Short | None = None


class EventSource(StrictModel):
    group: str = Field(pattern=r'^(?:[A-F]|router)$')
    group_run_id: Short


class HandoffEvent(StrictModel):
    schema_version: Literal['handoff.v1'] = 'handoff.v1'
    event_id: Short
    event_type: Literal['requested', 'dispatched', 'result']
    root_task_id: Short
    task_revision: int
    trace_id: Short
    handoff_id: Short
    parent_handoff_id: Short | None
    causation_event_id: Short | None
    sequence: int
    source: EventSource
    destination: str
    created_at: Short
    payload: HandoffRequest | DispatchPayload | HandoffResult


def _json(value):
    if isinstance(value, BaseModel):
        value = value.model_dump(mode='json')
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


class HandoffStore:
    def __init__(self, path: str | Path, *, max_hops: int = 16, max_depth: int = 4,
                 capabilities: dict[str, str] | None = None, allowed_edges=None, output_kinds=None):
        self.path = str(path)
        if self.path == ':memory:' or max_hops < 1 or max_depth < 1:
            raise ValueError('Persistent SQLite path and positive limits required')
        self.max_hops, self.max_depth = max_hops, max_depth
        self.capabilities = dict(CAPABILITIES if capabilities is None else capabilities)
        self.allowed_edges = frozenset(ALLOWED_EDGES if allowed_edges is None else allowed_edges)
        self.output_kinds = {k: frozenset(v) for k, v in
                             (OUTPUT_KINDS if output_kinds is None else output_kinds).items()}
        with self._transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS handoff_roots (
                    root TEXT PRIMARY KEY, revision INTEGER NOT NULL, trace TEXT NOT NULL,
                    hops INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS handoff_runs (
                    run_id TEXT PRIMARY KEY, root TEXT NOT NULL, revision INTEGER NOT NULL,
                    group_name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS handoff_artifacts (
                    artifact_id TEXT NOT NULL, version INTEGER NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(artifact_id, version));
                CREATE TABLE IF NOT EXISTS handoff_requests (
                    handoff_id TEXT PRIMARY KEY, root TEXT NOT NULL, revision INTEGER NOT NULL,
                    source_run TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    request_json TEXT NOT NULL, fingerprint TEXT NOT NULL, data TEXT NOT NULL,
                    UNIQUE(root, revision, source_run, idempotency_key));
                CREATE TABLE IF NOT EXISTS handoff_events (
                    root TEXT NOT NULL, sequence INTEGER NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(root, sequence));
                CREATE TABLE IF NOT EXISTS handoff_resumes (
                    handoff_id TEXT NOT NULL, interaction_ref TEXT NOT NULL,
                    expected_result_event_id TEXT NOT NULL, assigned_run_id TEXT NOT NULL,
                    PRIMARY KEY(handoff_id, interaction_ref));
                CREATE TABLE IF NOT EXISTS handoff_collection_work (
                    root TEXT NOT NULL,batch_key TEXT NOT NULL,handoff_id TEXT NOT NULL UNIQUE,
                    PRIMARY KEY(root,batch_key));
                CREATE TABLE IF NOT EXISTS handoff_retired_runs (run_id TEXT PRIMARY KEY);
            ''')

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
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

    def bind_root(self, root_task_id: str, task_revision: int, trace_id: str):
        """Trusted binding to RootStore. Revision advancement never resets hops."""
        if not root_task_id or not trace_id or type(task_revision) is not int or task_revision < 1:
            raise HandoffError('INVALID_SCHEMA')
        with self._transaction() as db:
            root = db.execute('SELECT * FROM handoff_roots WHERE root=?', (root_task_id,)).fetchone()
            if root and (root['trace'] != trace_id or task_revision < root['revision']):
                raise HandoffError('STALE_REVISION')
            db.execute('INSERT INTO handoff_roots(root,revision,trace) VALUES(?,?,?) '
                       'ON CONFLICT(root) DO UPDATE SET revision=excluded.revision',
                       (root_task_id, task_revision, trace_id))
            if root and task_revision > root['revision']:
                for row in db.execute('SELECT data FROM handoff_requests WHERE root=? AND revision<?',
                                      (root_task_id, task_revision)).fetchall():
                    state = HandoffState.model_validate_json(row['data'])
                    if state.status not in {'completed', 'partial', 'failed', 'cancelled', 'superseded'}:
                        self._save(db, state.model_copy(update={'status': 'superseded'}))

    def _root(self, db, root, revision):
        row = db.execute('SELECT * FROM handoff_roots WHERE root=?', (root,)).fetchone()
        if not row:
            raise HandoffError('ROOT_NOT_FOUND')
        if row['revision'] != revision:
            raise HandoffError('STALE_REVISION')
        return row

    def _run(self, db, root, revision, group, run):
        row = db.execute('SELECT * FROM handoff_runs WHERE run_id=?', (run,)).fetchone()
        retired = db.execute('SELECT 1 FROM handoff_retired_runs WHERE run_id=?', (run,)).fetchone()
        if retired or not row or (row['root'], row['revision'], row['group_name']) != (root, revision, group):
            raise HandoffError('INVALID_SOURCE_RUN')

    def register_run(self, root_task_id, task_revision, group, *, group_run_id=None):
        """Bind an existing legacy run or create an internal group run; never model input."""
        if group not in {'A', 'B', 'C', 'D', 'E', 'F'}:
            raise HandoffError('INVALID_SOURCE_RUN')
        run = group_run_id or uuid4().hex
        with self._transaction() as db:
            self._root(db, root_task_id, task_revision)
            existing = db.execute('SELECT * FROM handoff_runs WHERE run_id=?', (run,)).fetchone()
            if existing:
                self._run(db, root_task_id, task_revision, group, run)
            else:
                db.execute('INSERT INTO handoff_runs VALUES(?,?,?,?)', (run, root_task_id, task_revision, group))
        return run

    def _artifact(self, db, ref, root, revision, group):
        ref = ArtifactRef.model_validate(ref)
        row = db.execute('SELECT data FROM handoff_artifacts WHERE artifact_id=? AND version=?',
                         (ref.artifact_id, ref.version)).fetchone()
        if not row:
            raise HandoffError('ARTIFACT_NOT_FOUND')
        artifact = Artifact.model_validate_json(row['data'])
        digest = hashlib.sha256(_json(artifact.payload).encode('utf-8')).hexdigest()
        if artifact.ref != ref or digest != ref.sha256:
            raise HandoffError('ARTIFACT_HASH_MISMATCH')
        if artifact.root_task_id != root or group not in (artifact.producer_group, *artifact.routed_groups):
            raise HandoffError('ACCESS_DENIED')
        if artifact.task_revision != revision:
            raise HandoffError('STALE_REVISION')
        return artifact

    def save_artifact(self, *, root_task_id, task_revision, producer_group, producer_run_id,
                      kind, payload, routed_groups=(), supersedes=None):
        schema = PAYLOADS.get(kind)
        if not schema:
            raise HandoffError('INVALID_SCHEMA')
        # Validate JSON wire data to allow JSON arrays while preserving immutable tuples.
        content = schema.model_validate_json(_json(payload))
        encoded = _json(content).encode('utf-8')
        if len(encoded) > 65536:
            raise HandoffError('ARTIFACT_TOO_LARGE')
        with self._transaction() as db:
            self._root(db, root_task_id, task_revision)
            self._run(db, root_task_id, task_revision, producer_group, producer_run_id)
            aid, version = uuid4().hex, 1
            if supersedes is not None:
                old = self._artifact(db, supersedes, root_task_id, task_revision, producer_group)
                if old.producer_group != producer_group or old.kind != kind:
                    raise HandoffError('ACCESS_DENIED')
                aid = old.ref.artifact_id
                latest = db.execute('SELECT MAX(version) FROM handoff_artifacts WHERE artifact_id=?', (aid,)).fetchone()[0]
                if latest != old.ref.version:
                    raise HandoffError('ARTIFACT_VERSION_CONFLICT')
                version = latest + 1
            artifact = Artifact(ref=ArtifactRef(artifact_id=aid, version=version,
                sha256=hashlib.sha256(encoded).hexdigest()), root_task_id=root_task_id,
                task_revision=task_revision, producer_group=producer_group, producer_run_id=producer_run_id,
                kind=kind, payload_schema=kind.replace('_', '-') + '.v1', payload=content,
                routed_groups=tuple(sorted(set(routed_groups))), size_bytes=len(encoded),
                created_at=_now(), supersedes=supersedes)
            db.execute('INSERT INTO handoff_artifacts VALUES(?,?,?)', (aid, version, _json(artifact)))
            return artifact

    def read_artifact(self, ref, *, root_task_id, task_revision, group):
        with self._transaction() as db:
            artifact = self._artifact(db, ref, root_task_id, task_revision, group)
            self._root(db, root_task_id, task_revision)
            return artifact

    def read_artifact_page(self, ref, *, root_task_id, task_revision, group,
                           offset=0, limit=50):
        """Read a bounded page while preserving the artifact's root/group ACL."""
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 100:
            raise HandoffError('INVALID_SCHEMA')
        with self._transaction() as db:
            artifact = self._artifact(db, ref, root_task_id, task_revision, group)
            payload = artifact.payload.model_dump(mode='json')
            list_key = next((key for key, value in payload.items() if isinstance(value, list)), None)
            if list_key is None:
                return {'ref': artifact.ref.model_dump(mode='json'), 'kind': artifact.kind,
                        'offset': 0, 'limit': limit, 'total': 0, 'has_more': False,
                        'items': [], 'meta': payload}
            values = payload[list_key]
            items = values[offset:offset + limit]
            return {'ref': artifact.ref.model_dump(mode='json'), 'kind': artifact.kind,
                    'field': list_key, 'offset': offset, 'limit': limit,
                    'total': len(values), 'has_more': offset + len(items) < len(values),
                    'items': items,
                    'meta': {key: value for key, value in payload.items() if key != list_key}}

    def _state(self, db, handoff_id):
        row = db.execute('SELECT data FROM handoff_requests WHERE handoff_id=?', (handoff_id,)).fetchone()
        if not row:
            raise HandoffError('HANDOFF_NOT_FOUND')
        return HandoffState.model_validate_json(row['data'])

    def _save(self, db, state):
        db.execute('UPDATE handoff_requests SET data=? WHERE handoff_id=?', (_json(state), state.handoff_id))

    def _event(self, db, state, event_type, payload):
        previous = db.execute('SELECT data FROM handoff_events WHERE root=? ORDER BY sequence DESC LIMIT 1',
                              (state.root_task_id,)).fetchone()
        last = HandoffEvent.model_validate_json(previous['data']) if previous else None
        source = EventSource(group=state.source_group, group_run_id=state.source_run_id)
        destination = 'router'
        if event_type == 'dispatched':
            source = EventSource(group='router', group_run_id='router')
            destination = state.target_group + ':' + state.assigned_run_id
        elif event_type == 'result':
            source = EventSource(group=state.target_group, group_run_id=state.assigned_run_id)
        event = HandoffEvent(event_id=uuid4().hex, event_type=event_type,
            root_task_id=state.root_task_id, task_revision=state.task_revision, trace_id=state.trace_id,
            handoff_id=state.handoff_id, parent_handoff_id=state.parent_handoff_id,
            causation_event_id=last.event_id if last else None, sequence=last.sequence + 1 if last else 1,
            source=source, destination=destination, created_at=_now(), payload=payload)
        db.execute('INSERT INTO handoff_events VALUES(?,?,?)', (state.root_task_id, event.sequence, _json(event)))
        return event

    def request(self, root_task_id, task_revision, source_group, source_run_id, request: HandoffRequest,
                *, parent_handoff_id=None, collection_batch_key=None):
        request = HandoffRequest.model_validate_json(_json(request))
        wire = _json({'request': request.model_dump(mode='json'), 'parent_handoff_id': parent_handoff_id})
        with self._transaction() as db:
            root = self._root(db, root_task_id, task_revision)
            self._run(db, root_task_id, task_revision, source_group, source_run_id)
            target = self.capabilities.get(request.capability)
            if target is None or (source_group, request.capability) not in self.allowed_edges:
                raise HandoffError('UNSUPPORTED_CAPABILITY')
            if collection_batch_key is not None:
                # Only a frozen host collection manifest authorizes a normal work
                # item. LLM arguments cannot declare arbitrary calls free of hops.
                if parent_handoff_id or source_group!='C' or request.capability!='questions.govern':
                    raise HandoffError('INVALID_COLLECTION_BATCH')
                table=db.execute("SELECT 1 FROM sqlite_master WHERE name='collection_governance_batches'").fetchone()
                batch=db.execute('SELECT * FROM collection_governance_batches WHERE batch_key=? AND root=? AND revision=? AND source_run=?',
                    (collection_batch_key,root_task_id,task_revision,source_run_id)).fetchone() if table else None
                if not batch or request.idempotency_key!=collection_batch_key or len(request.input_artifacts)!=1:
                    raise HandoffError('INVALID_COLLECTION_BATCH')
                artifact=self._artifact(db,request.input_artifacts[0],root_task_id,task_revision,'E')
                frozen=json.loads(batch['manifest'])
                expected=[(str(row['id']),row['question'],row['answer'],(row['source_url'],) if row['source_url'] else ()) for row in frozen]
                actual=[(row.candidate_id,row.question,row.answer,row.source_refs) for row in artifact.payload.candidates] if artifact.kind=='candidate_batch' else None
                if actual!=expected:raise HandoffError('INVALID_COLLECTION_BATCH')
            existing = db.execute('SELECT request_json,data FROM handoff_requests WHERE '
                'root=? AND revision=? AND source_run=? AND idempotency_key=?',
                (root_task_id, task_revision, source_run_id, request.idempotency_key)).fetchone()
            if existing:
                if existing['request_json'] != wire:
                    raise HandoffError('IDEMPOTENCY_CONFLICT')
                return HandoffState.model_validate_json(existing['data'])
            refs = (request.constraints_ref, *request.input_artifacts, *(a.scope_ref for a in request.acceptance))
            for ref in refs:
                self._artifact(db, ref, root_task_id, task_revision, source_group)
                self._artifact(db, ref, root_task_id, task_revision, target)
            constraints = self._artifact(db, request.constraints_ref, root_task_id, task_revision, target)
            if constraints.kind != 'constraints_snapshot':
                raise HandoffError('INVALID_CONSTRAINTS')
            parent, depth = None, 1
            owners = [HandoffState.model_validate_json(row['data']) for row in
                      db.execute('SELECT data FROM handoff_requests WHERE root=? AND revision=?',
                                 (root_task_id, task_revision))]
            assigned_parent = next((s for s in owners if s.assigned_run_id == source_run_id), None)
            if assigned_parent and assigned_parent.handoff_id != parent_handoff_id:
                raise HandoffError('INVALID_PARENT_HANDOFF')
            if parent_handoff_id:
                parent = self._state(db, parent_handoff_id)
                if (parent.root_task_id, parent.task_revision, parent.target_group, parent.assigned_run_id) != (
                        root_task_id, task_revision, source_group, source_run_id) or parent.status not in {'running', 'dispatched'}:
                    raise HandoffError('INVALID_PARENT_HANDOFF')
                if request.constraints_ref != parent.request.constraints_ref:
                    raise HandoffError('CONSTRAINTS_RELAXED')
                depth = parent.depth + 1
            fingerprint = hashlib.sha256(_json({'capability': request.capability,
                'inputs': [r.model_dump(mode='json') for r in request.input_artifacts],
                'constraints': request.constraints_ref.model_dump(mode='json'),
                'acceptance': [a.model_dump(mode='json') for a in request.acceptance]}).encode()).hexdigest()
            duplicate = db.execute('SELECT data FROM handoff_requests WHERE root=? AND revision=? AND fingerprint=?',
                                   (root_task_id, task_revision, fingerprint)).fetchone()
            if duplicate:
                old = HandoffState.model_validate_json(duplicate['data'])
                if old.status == 'completed' and old.source_run_id == source_run_id:
                    return old
                raise HandoffError('NO_PROGRESS')
            if collection_batch_key is not None:
                used=db.execute('SELECT count(*) FROM handoff_collection_work WHERE root=?',(root_task_id,)).fetchone()[0]
                if used>=200:raise HandoffError('COLLECTION_BATCH_LIMIT_REACHED')
            elif root['hops'] >= self.max_hops or depth > self.max_depth:
                raise HandoffError('HANDOFF_LIMIT_REACHED')
            state = HandoffState(handoff_id=uuid4().hex, root_task_id=root_task_id, task_revision=task_revision,
                trace_id=root['trace'], source_group=source_group, source_run_id=source_run_id,
                target_group=target, parent_handoff_id=parent_handoff_id,
                return_to=ReturnTo(group=source_group, group_run_id=source_run_id,
                                   continuation_key=request.continuation_key), request=request,
                status='pending', depth=depth)
            db.execute('INSERT INTO handoff_requests VALUES(?,?,?,?,?,?,?,?)',
                (state.handoff_id, root_task_id, task_revision, source_run_id,
                 request.idempotency_key, wire, fingerprint, _json(state)))
            if collection_batch_key is not None:
                db.execute('INSERT INTO handoff_collection_work VALUES (?,?,?)',(root_task_id,collection_batch_key,state.handoff_id))
            else:db.execute('UPDATE handoff_roots SET hops=hops+1 WHERE root=?', (root_task_id,))
            if parent:
                self._save(db, parent.model_copy(update={'status': 'waiting_child'}))
            self._event(db, state, 'requested', request)
            return state

    def dispatch(self, handoff_id):
        with self._transaction() as db:
            state = self._state(db, handoff_id)
            self._root(db, state.root_task_id, state.task_revision)
            if state.assigned_run_id:
                return state
            # One side-effect branch per root; a parent waiting on its child is idle.
            for row in db.execute('SELECT data FROM handoff_requests WHERE root=? AND revision=?',
                                  (state.root_task_id, state.task_revision)):
                other = HandoffState.model_validate_json(row['data'])
                if other.handoff_id != handoff_id and other.status in {'running', 'dispatched'}:
                    raise HandoffError('ACTIVE_HANDOFF_EXISTS')
            run = uuid4().hex
            db.execute('INSERT INTO handoff_runs VALUES(?,?,?,?)',
                       (run, state.root_task_id, state.task_revision, state.target_group))
            state = state.model_copy(update={'status': 'dispatched', 'assigned_run_id': run, 'dispatch_attempt': 1})
            self._save(db, state)
            request_event = next(HandoffEvent.model_validate_json(row['data']) for row in
                db.execute('SELECT data FROM handoff_events WHERE root=? ORDER BY sequence', (state.root_task_id,))
                if HandoffEvent.model_validate_json(row['data']).handoff_id == handoff_id)
            self._event(db, state, 'dispatched', DispatchPayload(request_event_id=request_event.event_id,
                resolved_group=state.target_group, target_group_run_id=run))
            return state

    def resume(self, handoff_id, *, expected_result_event_id: str, interaction_ref: str):
        """Explicit trusted continuation after input, approval or pause resolution.

        This does not grant approval or start a handler. The caller must recheck
        root controls, authorization and budgets before execute/tool dispatch.
        The exact waiting result is compared atomically; a repeated interaction
        returns current state without assigning another run or emitting an event.
        Previous result events remain immutable and old producers are fenced.
        """
        if any(type(value) is not str or not 1 <= len(value) <= 200
               for value in (expected_result_event_id, interaction_ref)):
            raise HandoffError('INVALID_SCHEMA')
        with self._transaction() as db:
            state = self._state(db, handoff_id)
            self._root(db, state.root_task_id, state.task_revision)
            previous = db.execute('SELECT expected_result_event_id FROM handoff_resumes '
                                  'WHERE handoff_id=? AND interaction_ref=?',
                                  (handoff_id, interaction_ref)).fetchone()
            if previous:
                if previous['expected_result_event_id'] != expected_result_event_id:
                    raise HandoffError('IDEMPOTENCY_CONFLICT')
                return state
            if state.status not in {'needs_input', 'needs_approval', 'paused'} or state.result is None or state.result.terminal:
                raise HandoffError('HANDOFF_NOT_WAITING')
            history = [HandoffEvent.model_validate_json(row['data']) for row in
                       db.execute('SELECT data FROM handoff_events WHERE root=? ORDER BY sequence',
                                  (state.root_task_id,))]
            result_events = [e for e in history if e.handoff_id == handoff_id and e.event_type == 'result']
            if not result_events or result_events[-1].event_id != expected_result_event_id:
                raise HandoffError('RESULT_EVENT_MISMATCH')
            for row in db.execute('SELECT data FROM handoff_requests WHERE root=? AND revision=?',
                                  (state.root_task_id, state.task_revision)):
                other = HandoffState.model_validate_json(row['data'])
                if other.handoff_id != handoff_id and other.status in {'running', 'dispatched'}:
                    raise HandoffError('ACTIVE_HANDOFF_EXISTS')
            # Recheck exact artifacts; resumption cannot widen the original scope.
            for ref in (state.request.constraints_ref, *state.request.input_artifacts,
                        *(a.scope_ref for a in state.request.acceptance)):
                self._artifact(db, ref, state.root_task_id, state.task_revision, state.source_group)
                self._artifact(db, ref, state.root_task_id, state.task_revision, state.target_group)
            run = uuid4().hex
            db.execute('INSERT INTO handoff_runs VALUES(?,?,?,?)',
                       (run, state.root_task_id, state.task_revision, state.target_group))
            db.execute('INSERT OR IGNORE INTO handoff_retired_runs VALUES(?)', (state.assigned_run_id,))
            attempt = max(1, state.dispatch_attempt) + 1
            state = state.model_copy(update={'status': 'dispatched', 'result': None,
                'assigned_run_id': run, 'handler_claimed': False, 'dispatch_attempt': attempt})
            self._save(db, state)
            db.execute('INSERT INTO handoff_resumes VALUES(?,?,?,?)',
                       (handoff_id, interaction_ref, expected_result_event_id, run))
            requested = next(e for e in history if e.handoff_id == handoff_id and e.event_type == 'requested')
            self._event(db, state, 'dispatched', DispatchPayload(request_event_id=requested.event_id,
                resolved_group=state.target_group, target_group_run_id=run, dispatch_attempt=attempt,
                resumed_from_result_event_id=expected_result_event_id, interaction_ref=interaction_ref))
            return state

    def complete(self, handoff_id, group_run_id, result: HandoffResult):
        result = HandoffResult.model_validate_json(_json(result))
        with self._transaction() as db:
            state = self._state(db, handoff_id)
            if not state.assigned_run_id or state.assigned_run_id != group_run_id:
                raise HandoffError('INVALID_SOURCE_RUN')
            if state.result is not None:
                if state.result == result:
                    return state
                raise HandoffError('IDEMPOTENCY_CONFLICT')
            if state.status == 'waiting_child':
                raise HandoffError('WAITING_CHILD')
            for ref in result.output_artifacts:
                artifact = self._artifact(db, ref, state.root_task_id, state.task_revision, state.source_group)
                if (artifact.producer_group, artifact.producer_run_id) != (state.target_group, group_run_id):
                    raise HandoffError('INVALID_OUTPUT_ARTIFACT')
                if artifact.kind not in self.output_kinds.get(state.request.capability, frozenset()):
                    raise HandoffError('INVALID_OUTPUT_ARTIFACT')
            for metric in result.metrics:
                self._artifact(db, metric.scope_ref, state.root_task_id, state.task_revision, state.source_group)
            if result.outcome == 'completed':
                metrics = {(m.metric, m.scope_ref): m.value for m in result.metrics}
                for criterion in state.request.acceptance:
                    actual = metrics.get((criterion.metric, criterion.scope_ref))
                    if actual is None or not {'gte': lambda: actual >= criterion.target,
                        'lte': lambda: actual <= criterion.target, 'eq': lambda: actual == criterion.target}[criterion.operator]():
                        raise HandoffError('ACCEPTANCE_NOT_MET')
            root = db.execute('SELECT revision FROM handoff_roots WHERE root=?', (state.root_task_id,)).fetchone()
            stale = root['revision'] != state.task_revision
            state = state.model_copy(update={'status': 'superseded' if stale else result.outcome, 'result': result})
            self._save(db, state)
            self._event(db, state, 'result', result)
            if state.parent_handoff_id and result.terminal and not stale:
                parent = self._state(db, state.parent_handoff_id)
                self._save(db, parent.model_copy(update={'status': 'running'}))
            return state

    def execute(self, handoff_id, handler: Callable):
        """Optional synchronous adapter hook; handler receives only checked artifacts.

        A persisted claim prevents duplicate drivers, including after restore.
        A handler failure leaves the claim held for explicit operator reconciliation.
        """
        self.dispatch(handoff_id)
        with self._transaction() as db:
            state = self._state(db, handoff_id)
            self._root(db, state.root_task_id, state.task_revision)
            if state.handler_claimed or state.result is not None:
                return state
            state = state.model_copy(update={'status': 'running', 'handler_claimed': True})
            self._save(db, state)
            artifacts = tuple(self._artifact(db, ref, state.root_task_id, state.task_revision, state.target_group)
                              for ref in state.request.input_artifacts)
        return self.complete(handoff_id, state.assigned_run_id, handler(state, artifacts))

    def state(self, handoff_id):
        with self._transaction() as db:
            return self._state(db, handoff_id)

    def states(self, root_task_id):
        with self._transaction() as db:
            return tuple(HandoffState.model_validate_json(row['data']) for row in
                         db.execute('SELECT data FROM handoff_requests WHERE root=? ORDER BY rowid', (root_task_id,)))

    def events(self, root_task_id):
        with self._transaction() as db:
            return tuple(HandoffEvent.model_validate_json(row['data']) for row in
                         db.execute('SELECT data FROM handoff_events WHERE root=? ORDER BY sequence', (root_task_id,)))
