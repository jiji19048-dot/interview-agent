"""Human gate for E-group answer-edit proposals.

The group may propose a candidate draft, but only this host-owned service can
apply it.  A proposal is bound to the candidate snapshot observed by E.
"""
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':'), default=str).encode()).hexdigest()


class GovernanceProposalService:
    def __init__(self, path, repository, *, initialize=True):
        self.runtime_path = str(path)
        self.path = str(repository.database)
        self.repository = repository
        if not initialize:
            return
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_governance_proposals (
                proposal_id TEXT PRIMARY KEY, root TEXT NOT NULL, revision INTEGER NOT NULL,
                candidate_id INTEGER NOT NULL, candidate_hash TEXT NOT NULL, proposal_json TEXT NOT NULL,
                status TEXT NOT NULL, decision TEXT, created_at TEXT NOT NULL,
                decided_at TEXT, receipt_json TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS governance_proposal_audit (
                event_id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL, root TEXT NOT NULL,
                revision INTEGER NOT NULL, candidate_id INTEGER NOT NULL, action TEXT NOT NULL,
                scope_hash TEXT NOT NULL, created_at TEXT NOT NULL)''')

    @staticmethod
    def candidate_hash(candidate):
        return _hash({key: candidate.get(key) for key in (
            'id', 'normalized_text', 'source_answer', 'answer_draft', 'source_context', 'status')})

    def create(self, root, revision, candidate_id, proposal):
        candidate = self.repository.get_candidate(candidate_id)
        if candidate is None or candidate.get('status') != 'pending':
            raise ValueError('候选不存在或已处理')
        if not isinstance(proposal, dict) or not proposal.get('answer', '').strip():
            raise ValueError('修订建议缺少答案')
        proposal_id = uuid4().hex
        created_at = datetime.now(timezone.utc).isoformat()
        scope_hash = _hash({'root': root, 'revision': revision, 'candidate_id': candidate_id,
                            'candidate_hash': self.candidate_hash(candidate), 'proposal': proposal})
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute('''INSERT INTO runtime_governance_proposals
                (proposal_id,root,revision,candidate_id,candidate_hash,proposal_json,status,decision,created_at,decided_at,receipt_json)
                VALUES (?,?,?,?,?,?,?,'',?,NULL,NULL)''',
                (proposal_id, root, revision, candidate_id, self.candidate_hash(candidate),
                 json.dumps(proposal, ensure_ascii=False, sort_keys=True), 'pending_review', created_at))
            db.execute('INSERT INTO governance_proposal_audit VALUES (?,?,?,?,?,?,?,?)',
                       (uuid4().hex, proposal_id, root, revision, candidate_id, 'requested', scope_hash, created_at))
        return {'proposal_id': proposal_id, 'status': 'pending_review', 'candidate_id': candidate_id,
                'scope_hash': scope_hash, 'proposal': proposal}

    def list(self, root, revision, status=None):
        query = 'SELECT * FROM runtime_governance_proposals WHERE root=? AND revision=?'
        args = [root, revision]
        if status:
            query += ' AND status=?'; args.append(status)
        query += ' ORDER BY created_at, proposal_id'
        with sqlite3.connect(self.path, timeout=10) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_governance_proposals'").fetchone():
                return []
            return [self._view(row) for row in db.execute(query, args)]

    def decide(self, root, revision, proposal_id, decision):
        decision = 'reject' if decision == 'deny' else decision
        if decision not in {'approve', 'reject'}:
            raise ValueError('不支持的审批决定')
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.path, timeout=10, isolation_level=None) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            try:
                result = self._decide_tx(db, root, revision, proposal_id, decision, now)
                db.commit()
                return result
            except BaseException:
                db.rollback()
                raise

    def _decide_tx(self, db, root, revision, proposal_id, decision, now):
            row = db.execute('''SELECT * FROM runtime_governance_proposals
                WHERE proposal_id=? AND root=? AND revision=?''',
                (proposal_id, root, revision)).fetchone()
            if row is None: raise LookupError('治理修订建议不存在')
            if row['status'] in {'rejected', 'applied'}:
                if row['decision'] != decision: raise ValueError('该建议已有不同审批决定')
                return self._view(row)
            if decision == 'reject':
                db.execute("UPDATE runtime_governance_proposals SET status='rejected',decision=?,decided_at=? WHERE proposal_id=?",
                           (decision, now, proposal_id))
                row = db.execute('SELECT * FROM runtime_governance_proposals WHERE proposal_id=?', (proposal_id,)).fetchone()
                db.execute('INSERT INTO governance_proposal_audit VALUES (?,?,?,?,?,?,?,?)',
                    (uuid4().hex, proposal_id, root, revision, row['candidate_id'], 'rejected',
                     self._scope_hash(row), now))
                return self._view(row)
            candidate = self.repository.get_candidate(row['candidate_id'])
            if candidate is None or candidate.get('status') != 'pending':
                raise ValueError('候选已变化或已处理，请重新治理')
            if self.candidate_hash(candidate) != row['candidate_hash']:
                raise ValueError('候选内容已变化，请重新生成治理建议')
            proposal = json.loads(row['proposal_json'])
            cursor = db.execute('''UPDATE candidates SET answer_draft=?,answer_status='reviewed',answer_error=NULL
                WHERE id=? AND status='pending' ''', (proposal['answer'], row['candidate_id']))
            if cursor.rowcount != 1:
                raise ValueError('候选草稿写入失败，请重新治理')
            receipt = {'candidate_id': row['candidate_id'], 'draft_saved': True}
            db.execute("UPDATE runtime_governance_proposals SET status='applied',decision=?,decided_at=?,receipt_json=? WHERE proposal_id=?",
                       (decision, now, json.dumps(receipt), proposal_id))
            row = db.execute('SELECT * FROM runtime_governance_proposals WHERE proposal_id=?', (proposal_id,)).fetchone()
            db.execute('INSERT INTO governance_proposal_audit VALUES (?,?,?,?,?,?,?,?)',
                (uuid4().hex, proposal_id, root, revision, row['candidate_id'], 'applied',
                 self._scope_hash(row), now))
            return self._view(row)

    @staticmethod
    def _scope_hash(row):
        return _hash({'root': row['root'], 'revision': row['revision'], 'candidate_id': row['candidate_id'],
                      'candidate_hash': row['candidate_hash'], 'proposal': row['proposal_json']})

    @staticmethod
    def _view(row):
        return {'proposal_id': row['proposal_id'], 'root': row['root'], 'revision': row['revision'],
                'candidate_id': row['candidate_id'], 'status': row['status'], 'decision': row['decision'],
                'proposal': json.loads(row['proposal_json']),
                'receipt': json.loads(row['receipt_json']) if row['receipt_json'] else None,
                'created_at': row['created_at'], 'decided_at': row['decided_at']}
