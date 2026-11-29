"""Business publication receipts: committed in the same transaction as a question."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from uuid import uuid4


SCHEMA = """
CREATE TABLE IF NOT EXISTS candidate_execution_intakes (
  candidate_id INTEGER PRIMARY KEY REFERENCES candidates(id),
  task_id INTEGER NOT NULL, task_revision INTEGER NOT NULL, run_id TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS publication_receipts (
  receipt_id TEXT PRIMARY KEY,
  task_id INTEGER,
  task_revision INTEGER,
  run_id TEXT NOT NULL,
  source_config_id INTEGER,
  candidate_id INTEGER NOT NULL UNIQUE REFERENCES candidates(id),
  question_id INTEGER NOT NULL REFERENCES questions(id),
  outcome TEXT NOT NULL CHECK(outcome IN ('published','merged')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS publication_receipts_owner
ON publication_receipts(task_id,task_revision);
CREATE TABLE IF NOT EXISTS publication_outbox (
  receipt_id TEXT PRIMARY KEY REFERENCES publication_receipts(receipt_id),
  event_type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  delivered_at TEXT
);
"""


@dataclass(frozen=True)
class PublicationOwner:
    task_id: int
    revision: int
    run_id: str


_owner = ContextVar("publication_owner", default=None)


def current_publication_owner():
    return _owner.get()


def record_intake(connection,candidate_id):
    owner=_owner.get()
    if owner is not None:
        connection.execute('INSERT OR IGNORE INTO candidate_execution_intakes(candidate_id,task_id,task_revision,run_id) VALUES (?,?,?,?)',
                           (candidate_id,owner.task_id,owner.revision,owner.run_id))


@contextmanager
def publication_scope(*, task_id, revision, run_id):
    token = _owner.set(PublicationOwner(task_id, revision, run_id))
    try:
        yield
    finally:
        _owner.reset(token)


def record_publication(connection, candidate, question_id, created):
    """Called only with the live business transaction after the actual mutation."""
    owner = _owner.get()
    receipt_id = uuid4().hex
    outcome = "published" if created else "merged"
    connection.execute(
        """INSERT INTO publication_receipts
           (receipt_id,task_id,task_revision,run_id,source_config_id,candidate_id,question_id,outcome)
           VALUES (?,?,?,?,?,?,?,?)""",
        (receipt_id, owner.task_id if owner else None,
         owner.revision if owner else None, owner.run_id if owner else "host",
         candidate["source_config_id"], candidate["id"], question_id, outcome),
    )
    connection.execute(
        "INSERT INTO publication_outbox(receipt_id,event_type,payload_json) VALUES (?,?,?)",
        (receipt_id, "question." + outcome, json.dumps({
            "receipt_id": receipt_id, "candidate_id": candidate["id"],
            "question_id": question_id, "outcome": outcome,
        }, ensure_ascii=False)),
    )


def summarize(connection, task_id, revision):
    candidates=connection.execute('''SELECT c.* FROM candidate_execution_intakes i JOIN candidates c ON c.id=i.candidate_id
        WHERE i.task_id=? AND i.task_revision=?''',(task_id,revision)).fetchall()
    assessments=[(json.loads(c['assessment_json']) if c['assessment_json'] else {},c) for c in candidates]
    unrelated=sum(a.get('topic_relevance')=='unrelated' for a,c in assessments)
    rejected=sum(a.get('verdict')=='reject' and a.get('topic_relevance')!='unrelated' for a,c in assessments)
    duplicates=sum(c['status']=='merged' or a.get('verdict')=='duplicate' for a,c in assessments)
    pending=sum(c['status']=='pending' and a.get('verdict') not in {'reject','duplicate'} for a,c in assessments)
    rows = connection.execute(
        """SELECT r.*,q.answer_status,q.answer FROM publication_receipts r
           JOIN questions q ON q.id=r.question_id
           WHERE r.task_id=? AND r.task_revision=? ORDER BY r.rowid""",
        (task_id, revision),
    ).fetchall()
    published = {row["question_id"]: row for row in rows if row["outcome"] == "published"}
    source = sum(row["answer_status"] in {"source_original", "source_formatted"}
                 and bool(row["answer"]) for row in published.values())
    ai = sum(row["answer_status"] == "ai_draft" and bool(row["answer"])
             for row in published.values())
    reviewed = sum(row["answer_status"] == "reviewed" and bool(row["answer"])
                   for row in published.values())
    return {
        "candidate_count":len(candidates),"unrelated_count":unrelated,"quality_rejected_count":rejected,
        "duplicate_count":duplicates,"pending_count":pending,
        "new_questions": len(published), "question_ids": sorted(published),
        "source_answers": source, "ai_answers": ai, "reviewed_answers": reviewed,
        "missing_answers": len(published) - source - ai - reviewed,
        "merged": sum(row["outcome"] == "merged" for row in rows),
        "receipt_ids": [row["receipt_id"] for row in rows],
    }
