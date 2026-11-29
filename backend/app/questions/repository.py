import json
import re
import sqlite3
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.sources.creator import creator_id_from_url
from app.sources.contracts import SourcePost
from app.questions.identity import concept_key
from app.questions.categories import CategoryRepository,infer_question_type
from app.questions.publication_receipts import (
    SCHEMA as PUBLICATION_SCHEMA, record_publication, summarize as summarize_publications,
    current_publication_owner, record_intake,
)


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY,
  platform TEXT NOT NULL,
  source_id TEXT NOT NULL,
  source_url TEXT,
  source_title TEXT,
  source_body TEXT NOT NULL,
  published_at TEXT,
  interview_at TEXT,
  fetched_at TEXT NOT NULL,
  content_kind TEXT NOT NULL,
  original_text TEXT NOT NULL,
  normalized_text TEXT NOT NULL,
  evidence_asset_sha256 TEXT,
  evidence_location TEXT,
  evidence_confidence TEXT NOT NULL DEFAULT 'high',
  ocr_text TEXT,
  source_answer TEXT,
  answer_evidence_asset_sha256 TEXT,
  answer_draft TEXT,
  answer_status TEXT,
  answer_error TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  question_id INTEGER,
  source_config_id INTEGER REFERENCES source_configs(id),
  UNIQUE(platform, source_id, normalized_text)
);
CREATE TABLE IF NOT EXISTS questions (
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  category TEXT NOT NULL,
  tags_json TEXT NOT NULL DEFAULT '[]',
  answer TEXT,
  answer_status TEXT,
  source_answer_raw TEXT,
  answer_error TEXT,
  answer_retry_after TEXT,
  review_status TEXT NOT NULL DEFAULT 'new',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS candidates_question_id ON candidates(question_id);
CREATE INDEX IF NOT EXISTS candidates_status ON candidates(status);
CREATE TABLE IF NOT EXISTS document_chunks (
  id INTEGER PRIMARY KEY,
  asset_sha256 TEXT NOT NULL,
  location TEXT NOT NULL,
  text TEXT NOT NULL,
  UNIQUE(asset_sha256, location)
);
CREATE TABLE IF NOT EXISTS source_configs (
  id INTEGER PRIMARY KEY,
  platform TEXT NOT NULL,
  keywords TEXT NOT NULL,
  topic TEXT NOT NULL DEFAULT '通用',
  source_type TEXT NOT NULL DEFAULT 'keyword',
  display_name TEXT,
  daily_limit INTEGER NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  archived INTEGER NOT NULL DEFAULT 0,
  origin_source_id INTEGER,
  discovery_query TEXT,
  quality_score INTEGER,
  quality_override INTEGER,
  assessed_at TEXT,
  archived_reason TEXT,
  cooldown_until TEXT,
  UNIQUE(platform, keywords)
);
CREATE TABLE IF NOT EXISTS crawl_runs (
  id INTEGER PRIMARY KEY,
  source_config_id INTEGER NOT NULL REFERENCES source_configs(id),
  local_date TEXT NOT NULL,
  status TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  post_count INTEGER NOT NULL DEFAULT 0,
  candidate_count INTEGER NOT NULL DEFAULT 0,
  question_count INTEGER NOT NULL DEFAULT 0,
  source_answer_count INTEGER NOT NULL DEFAULT 0,
  skipped_count INTEGER NOT NULL DEFAULT 0,
  off_topic_count INTEGER NOT NULL DEFAULT 0,
  topic_checked_count INTEGER NOT NULL DEFAULT 0,
  lead_count INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  UNIQUE(source_config_id, local_date)
);
CREATE TABLE IF NOT EXISTS answer_attempts (
  id INTEGER PRIMARY KEY,
  local_date TEXT NOT NULL,
  question_id INTEGER NOT NULL REFERENCES questions(id),
  attempted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS answer_attempts_local_date ON answer_attempts(local_date);
CREATE TABLE IF NOT EXISTS agent_decisions (
  id INTEGER PRIMARY KEY,
  source_config_id INTEGER REFERENCES source_configs(id),
  action TEXT NOT NULL,
  reason TEXT NOT NULL,
  query TEXT,
  score INTEGER,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS quality_feedback (
  id INTEGER PRIMARY KEY,
  question_id INTEGER NOT NULL REFERENCES questions(id),
  source_config_id INTEGER REFERENCES source_configs(id),
  kind TEXT NOT NULL,
  reason TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS quality_feedback_source ON quality_feedback(source_config_id);
CREATE TABLE IF NOT EXISTS quality_batch_previews (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  applied_at TEXT
);
CREATE TABLE IF NOT EXISTS candidate_quality_feedback (
  id INTEGER PRIMARY KEY,
  candidate_id INTEGER NOT NULL REFERENCES candidates(id),
  source_config_id INTEGER REFERENCES source_configs(id),
  reason TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  reverted_at TEXT
);
CREATE TABLE IF NOT EXISTS scout_runs (
  id INTEGER PRIMARY KEY,
  source_config_id INTEGER NOT NULL REFERENCES source_configs(id),
  local_date TEXT NOT NULL,
  query_count INTEGER NOT NULL DEFAULT 0,
  created_count INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'running',
  error TEXT,
  UNIQUE(source_config_id, local_date)
);
CREATE TABLE IF NOT EXISTS search_embeddings (
  model_id TEXT NOT NULL,
  item_key TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  vector_json TEXT NOT NULL,
  PRIMARY KEY(model_id, item_key)
);
"""

STALE_RUN_AFTER = timedelta(minutes=20)


def _question_key(text: str) -> str:
    return concept_key(text)


class QuestionRepository(CategoryRepository):
    def __init__(self, database: Path):
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(SCHEMA + PUBLICATION_SCHEMA)
            for table, columns in {
                "candidates": (
                    "source_answer", "answer_evidence_asset_sha256", "answer_draft",
                    "answer_status", "answer_error", "source_config_id",
                    "evidence_confidence",
                ),
                "questions": ("source_answer_raw", "answer_error", "answer_retry_after"),
            }.items():
                existing = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
                for column in columns:
                    if column not in existing:
                        definition = "INTEGER" if column == "source_config_id" else "TEXT"
                        if column == "evidence_confidence":
                            definition = "TEXT NOT NULL DEFAULT 'high'"
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            for table, definitions in {
                "candidates": {"source_context": "TEXT", "requested_difficulty": "TEXT", "assessment_json": "TEXT"},
                "questions": {"assessment_json": "TEXT", "difficulty": "TEXT NOT NULL DEFAULT 'unknown'",
                              "difficulty_reason": "TEXT", "difficulty_confidence": "REAL",
                              "difficulty_method": "TEXT"},
            }.items():
                existing = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
                for column, definition in definitions.items():
                    if column not in existing:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            source_columns = {row["name"] for row in connection.execute("PRAGMA table_info(source_configs)")}
            if "quality_override" not in source_columns:
                connection.execute("ALTER TABLE source_configs ADD COLUMN quality_override INTEGER")
            run_columns = {row["name"] for row in connection.execute("PRAGMA table_info(crawl_runs)")}
            if "off_topic_count" not in run_columns:
                connection.execute("ALTER TABLE crawl_runs ADD COLUMN off_topic_count INTEGER NOT NULL DEFAULT 0")
            if "topic_checked_count" not in run_columns:
                connection.execute("ALTER TABLE crawl_runs ADD COLUMN topic_checked_count INTEGER NOT NULL DEFAULT 0")
            candidate_feedback_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(candidate_quality_feedback)")
            }
            if "reverted_at" not in candidate_feedback_columns:
                connection.execute("ALTER TABLE candidate_quality_feedback ADD COLUMN reverted_at TEXT")
            if "topic" not in source_columns:
                connection.execute("ALTER TABLE source_configs ADD COLUMN topic TEXT NOT NULL DEFAULT '通用'")
            if "archived" not in source_columns:
                connection.execute("ALTER TABLE source_configs ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            if "source_type" not in source_columns:
                connection.execute("ALTER TABLE source_configs ADD COLUMN source_type TEXT NOT NULL DEFAULT 'keyword'")
            if "display_name" not in source_columns:
                connection.execute("ALTER TABLE source_configs ADD COLUMN display_name TEXT")
            for column, definition in {
                "origin_source_id": "INTEGER",
                "discovery_query": "TEXT",
                "quality_score": "INTEGER",
                "assessed_at": "TEXT",
                "archived_reason": "TEXT",
                "cooldown_until": "TEXT",
            }.items():
                if column not in source_columns:
                    connection.execute(f"ALTER TABLE source_configs ADD COLUMN {column} {definition}")
            run_columns = {row["name"] for row in connection.execute("PRAGMA table_info(crawl_runs)")}
            for column in ("question_count", "source_answer_count", "skipped_count"):
                if column not in run_columns:
                    connection.execute(f"ALTER TABLE crawl_runs ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")

        self.initialize_taxonomy()

    def initialize_missing_difficulties(self) -> int:
        """Backfill historical unrated questions without running quality actions or models."""
        from app.processing.quality import assess_difficulty

        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            rows=connection.execute("""SELECT id,title FROM questions
                WHERE review_status!='deleted' AND difficulty='unknown'
                AND COALESCE(difficulty_method,'')=''""").fetchall()
            changes=[]
            for row in rows:
                rating=assess_difficulty(row['title'])
                changes.append((rating['level'],rating['reason'],rating['confidence'],rating['method'],row['id']))
            connection.executemany('''UPDATE questions SET difficulty=?,difficulty_reason=?,
                difficulty_confidence=?,difficulty_method=? WHERE id=?''',changes)
        return len(changes)

    def _connect(self) -> sqlite3.Connection:
        # The API, worker and Agent can write the same SQLite file at the
        # same time.  Waiting here lets short write transactions finish
        # instead of surfacing a transient ``database is locked`` error to
        # the user.  WAL is intentionally configured separately by the
        # deployment bootstrap; setting it on every connection would itself
        # contend for the write lock.
        connection = sqlite3.connect(self.database, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @staticmethod
    def _assessment_record(row) -> dict:
        result = dict(row)
        result["assessment"] = json.loads(result.pop("assessment_json") or "null")
        return result

    @staticmethod
    def _copy_assessment(connection, candidate, question_id: int) -> None:
        assessment = json.loads(candidate["assessment_json"] or "null")
        if not assessment:
            return
        difficulty = assessment["difficulty"]
        connection.execute(
            """UPDATE questions SET assessment_json=?, difficulty=?, difficulty_reason=?,
               difficulty_confidence=?, difficulty_method=? WHERE id=?""",
            (candidate["assessment_json"], difficulty["level"], difficulty["reason"],
             difficulty["confidence"], difficulty["method"], question_id),
        )

    def save_candidate_assessment(self, candidate_id: int, assessment: dict | None) -> None:
        with self._connect() as connection:
            connection.execute("UPDATE candidates SET assessment_json=? WHERE id=? AND status='pending'",
                               (json.dumps(assessment, ensure_ascii=False), candidate_id))

    def set_candidate_context(self, candidate_id: int, context: str) -> None:
        with self._connect() as connection:
            connection.execute("UPDATE candidates SET source_context=? WHERE id=? AND status='pending'",
                               (context, candidate_id))

    def quality_question_entries(self) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT id, title FROM questions ORDER BY id")]

    def update_question_difficulty(self, question_id: int, difficulty: str, reason: str) -> bool:
        if difficulty not in {"basic", "advanced", "expert", "unknown"}:
            raise ValueError("Invalid difficulty")
        if not reason.strip() or len(reason.strip()) > 300:
            raise ValueError("Difficulty reason must be 1-300 characters")
        with self._connect() as connection:
            return connection.execute(
                """UPDATE questions SET difficulty=?, difficulty_reason=?, difficulty_confidence=1,
                   difficulty_method='manual' WHERE id=? AND review_status!='deleted'""",
                (difficulty, reason.strip(), question_id),
            ).rowcount == 1

    def backup(self, destination: Path) -> None:
        with self._connect() as source, sqlite3.connect(destination) as backup:
            source.backup(backup)

    def add_candidate(
        self,
        post: SourcePost,
        question_text: str,
        *,
        normalized_text: str | None = None,
        evidence_asset_sha256: str | None = None,
        evidence_location: str | None = None,
        ocr_text: str | None = None,
        source_answer: str | None = None,
        answer_evidence_asset_sha256: str | None = None,
        source_config_id: int | None = None,
        evidence_confidence: str = "high",
        source_context: str | None = None,
        requested_difficulty: str = "any",
    ) -> int:
        original = question_text.strip()
        normalized = (normalized_text or original).strip()
        if not original or not normalized:
            raise ValueError("Question text cannot be blank")
        source_answer = source_answer.strip() if source_answer else None
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            existing=connection.execute('''SELECT c.id,i.task_id,i.task_revision FROM candidates c
                LEFT JOIN candidate_execution_intakes i ON i.candidate_id=c.id
                WHERE c.platform=? AND c.source_id=? AND c.normalized_text=?''',
                (post.platform,post.source_id,normalized)).fetchone()
            owner=current_publication_owner()
            if existing and existing['task_id'] is not None and (
                owner is None or (owner.task_id,owner.revision)!=(existing['task_id'],existing['task_revision'])):
                return int(existing['id'])
            connection.execute(
                """INSERT INTO candidates
                   (platform, source_id, source_url, source_title, source_body,
                    published_at, interview_at, fetched_at, content_kind,
                    original_text, normalized_text, evidence_asset_sha256,
                    evidence_location, evidence_confidence, ocr_text, source_answer,
                    answer_evidence_asset_sha256, answer_status, source_config_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(platform, source_id, normalized_text) DO UPDATE SET
                   source_config_id=COALESCE(candidates.source_config_id, excluded.source_config_id),
                   evidence_confidence=CASE WHEN excluded.evidence_confidence='high'
                     THEN 'high' ELSE candidates.evidence_confidence END,
                   evidence_location=CASE
                     WHEN candidates.evidence_asset_sha256 IS NULL
                       AND excluded.evidence_asset_sha256 IS NOT NULL
                     THEN excluded.evidence_location ELSE candidates.evidence_location END,
                   ocr_text=CASE
                     WHEN candidates.evidence_asset_sha256 IS NULL
                       AND excluded.evidence_asset_sha256 IS NOT NULL
                     THEN excluded.ocr_text ELSE candidates.ocr_text END,
                   evidence_asset_sha256=COALESCE(
                     candidates.evidence_asset_sha256, excluded.evidence_asset_sha256),
                   source_answer=COALESCE(candidates.source_answer, excluded.source_answer),
                   answer_evidence_asset_sha256=COALESCE(
                     candidates.answer_evidence_asset_sha256,
                     excluded.answer_evidence_asset_sha256),
                   answer_draft=CASE WHEN excluded.source_answer IS NOT NULL
                     THEN NULL ELSE candidates.answer_draft END,
                   answer_status=CASE WHEN excluded.source_answer IS NOT NULL
                     THEN 'source_original' ELSE candidates.answer_status END,
                   answer_error=CASE WHEN excluded.source_answer IS NOT NULL
                     THEN NULL ELSE candidates.answer_error END""",
                (
                    post.platform,
                    post.source_id,
                    post.canonical_url,
                    post.title,
                    post.body_text,
                    post.published_at.isoformat() if post.published_at else None,
                    post.interview_at.isoformat() if post.interview_at else None,
                    post.fetched_at.isoformat(),
                    post.content_kind,
                    original,
                    normalized,
                    evidence_asset_sha256,
                    evidence_location,
                    evidence_confidence,
                    ocr_text,
                    source_answer,
                    answer_evidence_asset_sha256,
                    "source_original" if source_answer else None,
                    source_config_id,
                ),
            )
            row = connection.execute(
                "SELECT id, question_id FROM candidates WHERE platform=? AND source_id=? AND normalized_text=?",
                (post.platform, post.source_id, normalized),
            ).fetchone()
            if existing is None:record_intake(connection,row['id'])
            connection.execute(
                """UPDATE candidates SET source_context=COALESCE(?, source_context),
                   requested_difficulty=COALESCE(requested_difficulty, ?) WHERE id=?""",
                (source_context, requested_difficulty, row["id"]),
            )
            if source_answer and row["question_id"] is not None:
                connection.execute(
                    """UPDATE questions SET answer=?, answer_status='source_original',
                       source_answer_raw=?, answer_error=NULL
                       WHERE id=? AND (answer_status IS NULL OR answer_status='ai_draft')""",
                    (source_answer, source_answer, row["question_id"]),
                )
            return int(row["id"])

    def save_candidate_draft(self, candidate_id: int, answer: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE candidates SET answer_draft=?, answer_status='ai_draft', answer_error=NULL
                   WHERE id=? AND status='pending' AND source_answer IS NULL""",
                (answer, candidate_id),
            )
            return cursor.rowcount == 1

    def set_candidate_answer_error(self, candidate_id: int, error: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """UPDATE candidates SET answer_error=? WHERE id=?
                   AND status='pending' AND source_answer IS NULL""",
                (error, candidate_id),
            )

    def list_candidates(self, status: str = "pending") -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM candidates WHERE status=? ORDER BY id DESC", (status,)
            ).fetchall()
            return [self._assessment_record(row) for row in rows]

    def list_background_pending_candidates(self, limit: int = 1000) -> list[dict]:
        """Return only candidates owned by ordinary/background sources.

        Agent-owned source configs are scoped to an approved task. Publishing
        them from the daily backfill would bypass that task's budget and
        authorization, especially after a pause or restart.
        """
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT c.* FROM candidates c
                   LEFT JOIN source_configs s ON s.id=c.source_config_id
                   WHERE c.status='pending'
                     AND (s.source_type IS NULL OR s.source_type NOT IN ('agent_keyword','agent_page'))
                   ORDER BY c.id DESC LIMIT ?""", (max(1, limit),)
            ).fetchall()
            return [self._assessment_record(row) for row in rows]

    def get_candidate(self, candidate_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
            return self._assessment_record(row) if row else None

    @staticmethod
    def _candidate_answer(candidate):
        if candidate['answer_status'] == 'reviewed' and candidate['answer_draft']:
            return candidate['answer_draft'], 'reviewed'
        return (candidate['source_answer'] or candidate['answer_draft'],
                'source_original' if candidate['source_answer'] else candidate['answer_status'])

    def approve(self, candidate_id: int, category: str, tags: list[str], category_id: int | None = None) -> int:
        with self._connect() as connection:
            selected_category=self._resolve_category(connection,category,category_id=category_id,create=True)
            category=selected_category['name']
            candidate = connection.execute(
                "SELECT * FROM candidates WHERE id=? AND status='pending'", (candidate_id,)
            ).fetchone()
            if candidate is None:
                raise ValueError("Candidate is missing or already reviewed")
            answer, answer_status = self._candidate_answer(candidate)
            cursor = connection.execute(
                """INSERT INTO questions
                   (title, category, tags_json, answer, answer_status, source_answer_raw, answer_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    candidate["normalized_text"], category,
                    json.dumps(list(dict.fromkeys(tags)), ensure_ascii=False),
                    answer, answer_status,
                    candidate["source_answer"], candidate["answer_error"],
                ),
            )
            question_id = int(cursor.lastrowid)
            connection.execute("UPDATE questions SET category_id=?,original_category=?,classification_method='manual' WHERE id=?",
                (selected_category['id'],category,question_id))
            connection.execute("UPDATE questions SET question_type=? WHERE id=?",(infer_question_type(candidate["normalized_text"]),question_id))
            self._copy_assessment(connection, candidate, question_id)
            connection.execute(
                "UPDATE candidates SET status='approved', question_id=? WHERE id=?",
                (question_id, candidate_id),
            )
            return question_id

    def publish_candidate(self, candidate_id: int, category: str, tags: list[str],
                          duplicate_of: int | None = None, category_id: int | None = None) -> tuple[int, bool]:
        if not category.strip():
            raise ValueError("Category cannot be blank")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            candidate = connection.execute(
                "SELECT * FROM candidates WHERE id=? AND status='pending'", (candidate_id,)
            ).fetchone()
            if candidate is None:
                raise ValueError("Candidate is missing or already reviewed")
            from app.agent.runtime.collection_handoff import check_scoped_governance
            check_scoped_governance(dict(candidate))
            selected_category=self._resolve_category(connection,category,category_id=category_id,create=True)
            category=selected_category['name']
            key = _question_key(candidate["normalized_text"])
            existing = next((row for row in connection.execute(
                "SELECT id, title, category, tags_json, answer_status,classification_method FROM questions ORDER BY id"
            ) if _question_key(row["title"]) == key or row["id"] == duplicate_of), None)
            if duplicate_of is not None and existing is None:
                raise ValueError("Duplicate target no longer exists")
            if existing is not None:
                question_id = int(existing["id"])
                if existing["category"] == "待分类" and category != "待分类" and existing["classification_method"] != "manual":
                    connection.execute(
                        "UPDATE questions SET category=?, tags_json=?,category_id=?,classification_method='automatic' WHERE id=?",
                        (category, json.dumps(list(dict.fromkeys(tags)), ensure_ascii=False),selected_category["id"], question_id),
                    )
                if candidate["source_answer"] and existing["answer_status"] in (None, "ai_draft"):
                    connection.execute(
                        """UPDATE questions SET answer=?, answer_status='source_original',
                           source_answer_raw=?, answer_error=NULL WHERE id=?""",
                        (candidate["source_answer"], candidate["source_answer"], question_id),
                    )
                elif candidate["answer_draft"] and existing["answer_status"] is None:
                    connection.execute(
                        """UPDATE questions SET answer=?, answer_status='ai_draft',
                           answer_error=NULL WHERE id=?""",
                        (candidate["answer_draft"], question_id),
                    )
                connection.execute(
                    "UPDATE candidates SET status='merged', question_id=? WHERE id=?",
                    (question_id, candidate_id),
                )
                record_publication(connection, candidate, question_id, False)
                return question_id, False
            answer, answer_status = self._candidate_answer(candidate)
            cursor = connection.execute(
                """INSERT INTO questions
                   (title, category, tags_json, answer, answer_status, source_answer_raw, answer_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    candidate["normalized_text"], category.strip(),
                    json.dumps(list(dict.fromkeys(tags)), ensure_ascii=False),
                    answer, answer_status,
                    candidate["source_answer"], candidate["answer_error"],
                ),
            )
            question_id = int(cursor.lastrowid)
            connection.execute("UPDATE questions SET category_id=?,original_category=?,classification_method='automatic' WHERE id=?",
                (selected_category['id'],category,question_id))
            connection.execute("UPDATE questions SET question_type=? WHERE id=?",(infer_question_type(candidate["normalized_text"]),question_id))
            self._copy_assessment(connection, candidate, question_id)
            connection.execute(
                "UPDATE candidates SET status='approved', question_id=? WHERE id=?",
                (question_id, candidate_id),
            )
            record_publication(connection, candidate, question_id, True)
            return question_id, True

    def publication_summary(self, task_id: int, revision: int) -> dict:
        with self._connect() as connection:
            return summarize_publications(connection, task_id, revision)

    def count_task_source_publications(self, task_id: int, revision: int, source_id: int) -> int:
        with self._connect() as connection:
            return connection.execute('''SELECT COUNT(DISTINCT question_id) FROM publication_receipts
                WHERE task_id=? AND task_revision=? AND source_config_id=? AND outcome='published' ''',
                (task_id,revision,source_id)).fetchone()[0]

    def update_question_classification(self, question_id: int, category: str, tags: list[str], category_id: int | None = None) -> bool:
        with self._connect() as connection:
            if not connection.execute("SELECT 1 FROM questions WHERE id=? AND review_status!='deleted'",(question_id,)).fetchone():
                return False
            selected=self._resolve_category(connection,category,category_id=category_id,create=True)
            cursor=connection.execute("""UPDATE questions SET category=?,category_id=?,tags_json=?,
                classification_method='manual' WHERE id=? AND review_status!='deleted'""",
                (selected['name'],selected['id'],json.dumps(list(dict.fromkeys(tags)),ensure_ascii=False),question_id))
            return cursor.rowcount==1

    def merge_candidate(self, candidate_id: int, question_id: int) -> None:
        with self._connect() as connection:
            if connection.execute("SELECT 1 FROM questions WHERE id=?", (question_id,)).fetchone() is None:
                raise ValueError("Question does not exist")
            cursor = connection.execute(
                "UPDATE candidates SET status='merged', question_id=? WHERE id=? AND status='pending'",
                (question_id, candidate_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("Candidate is missing or already reviewed")
            connection.execute(
                """UPDATE questions SET answer=(SELECT source_answer FROM candidates WHERE id=?),
                   answer_status='source_original',
                   source_answer_raw=(SELECT source_answer FROM candidates WHERE id=?),
                   answer_error=NULL
                   WHERE id=? AND (answer_status IS NULL OR answer_status='ai_draft')
                   AND (SELECT source_answer FROM candidates WHERE id=?) IS NOT NULL""",
                (candidate_id, candidate_id, question_id, candidate_id),
            )

    def reject_candidate(self, candidate_id: int, reason: str | None = None) -> int | None:
        if reason is not None and (not reason.strip() or len(reason.strip()) > 300):
            raise ValueError("Feedback reason must be 1-300 characters")
        with self._connect() as connection:
            candidate = connection.execute(
                "SELECT source_config_id FROM candidates WHERE id=? AND status='pending'", (candidate_id,),
            ).fetchone()
            cursor = connection.execute(
                "UPDATE candidates SET status='rejected' WHERE id=? AND status='pending'",
                (candidate_id,),
            )
            if cursor.rowcount != 1:
                raise ValueError("Candidate is missing or already reviewed")
            source_id = candidate["source_config_id"]
            if reason is not None:
                connection.execute(
                    """INSERT INTO candidate_quality_feedback (candidate_id, source_config_id, reason)
                       VALUES (?, ?, ?)""", (candidate_id, source_id, reason.strip()),
                )
            return source_id

    def restore_candidate(self, candidate_id: int) -> int | None:
        with self._connect() as connection:
            candidate = connection.execute(
                "SELECT source_config_id FROM candidates WHERE id=? AND status='rejected'", (candidate_id,),
            ).fetchone()
            cursor = connection.execute(
                "UPDATE candidates SET status='pending' WHERE id=? AND status='rejected'",
                (candidate_id,),
            )
            if cursor.rowcount != 1:
                raise ValueError("Candidate is missing or not rejected")
            connection.execute(
                """UPDATE candidate_quality_feedback SET reverted_at=CURRENT_TIMESTAMP
                   WHERE candidate_id=? AND reverted_at IS NULL""", (candidate_id,),
            )
            return candidate["source_config_id"]

    def save_answer(self, question_id: int, answer: str, status: str, *, before_save=None) -> bool:
        if status not in {"reviewed", "ai_draft", "source_formatted"}:
            raise ValueError("Invalid answer status")
        with self._connect() as connection:
            if before_save is not None:before_save()
            cursor = connection.execute(
                """UPDATE questions SET answer=?, answer_status=?, answer_error=NULL,
                   answer_retry_after=NULL
                   WHERE id=? AND review_status!='deleted' AND (
                     ?='reviewed' OR
                     (?='ai_draft' AND (answer_status IS NULL OR answer_status='ai_draft')) OR
                     (?='source_formatted' AND source_answer_raw IS NOT NULL
                       AND answer_status IN ('source_original', 'source_formatted'))
                   )""",
                (answer, status, question_id, status, status, status),
            )
            return cursor.rowcount == 1

    def set_question_answer_error(self, question_id: int, error: str) -> None:
        retry_after = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with self._connect() as connection:
            connection.execute(
                """UPDATE questions SET answer_error=?, answer_retry_after=? WHERE id=?
                   AND (answer_status IS NULL OR answer_status='ai_draft')""",
                (error, retry_after, question_id),
            )

    def list_unanswered_question_ids(self, limit: int = 10) -> list[int]:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            return [row["id"] for row in connection.execute(
                """SELECT id FROM questions WHERE review_status!='deleted'
                   AND answer IS NULL AND source_answer_raw IS NULL
                   AND (answer_retry_after IS NULL OR answer_retry_after<=?)
                   ORDER BY id LIMIT ?""",
                (now, max(1, limit)),
            )]

    def claim_daily_answer_attempt(self, question_id: int, local_date: str, daily_limit: int) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            used = connection.execute(
                "SELECT COUNT(*) FROM answer_attempts WHERE local_date=?", (local_date,),
            ).fetchone()[0]
            if used >= daily_limit:
                return False
            connection.execute(
                "INSERT INTO answer_attempts (local_date, question_id, attempted_at) VALUES (?, ?, ?)",
                (local_date, question_id, datetime.now(timezone.utc).isoformat()),
            )
            return True

    def get_question(self, question_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM questions WHERE id=? AND review_status!='deleted'", (question_id,),
            ).fetchone()
            if row is None:
                return None
            sources = connection.execute(
                """SELECT platform, source_id, source_url, source_title, original_text,
                          evidence_asset_sha256, evidence_location, ocr_text, published_at,
                          interview_at, fetched_at, content_kind, source_answer,
                          answer_evidence_asset_sha256
                   FROM candidates WHERE question_id=? ORDER BY id""",
                (question_id,),
            ).fetchall()
            result = self._assessment_record(row)
            if result.get('category_id'):
                directory={r['id']:r for r in self._directory(connection)}
                category=directory.get(result['category_id'])
                if category:
                    result['category_path']=category['path']
            result["tags"] = json.loads(result.pop("tags_json"))
            result["sources"] = [dict(source) for source in sources]
            result["original_phrasings"] = [source["original_text"] for source in sources]
            return result

    def list_questions(self, category: str | None = None, query: str | None = None,
                       difficulty: str | None = None, category_id: int | None = None, question_type: str | None = None) -> list[dict]:
        sql = "SELECT id FROM questions WHERE review_status!='deleted'"
        params: list[str] = []
        if difficulty:
            if difficulty not in {"basic", "advanced", "expert", "unknown"}:
                raise ValueError("Invalid difficulty")
            sql += " AND difficulty=?"
            params.append(difficulty)
        if category_id is not None or category:
            with self._connect() as connection:
                try:
                    selected=self._resolve_category(connection,category,category_id=category_id)
                except ValueError:
                    if category_id is not None:
                        raise
                    return []
                ids=self.category_ids(connection,selected['id'])
            sql += ' AND category_id IN ('+','.join('?' for _ in ids)+')'
            params.extend(ids)
        if question_type:
            sql += ' AND question_type=?'
            params.append(question_type)
        if query:
            sql += " AND (title LIKE ? OR answer LIKE ? OR tags_json LIKE ?)"
            params.extend([f"%{query}%"] * 3)
        sql += " ORDER BY id DESC"
        with self._connect() as connection:
            ids = [row["id"] for row in connection.execute(sql, params)]
        return [question for question_id in ids if (question := self.get_question(question_id))]

    def delete_question(self, question_id: int) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE questions SET review_status='deleted' WHERE id=? AND review_status!='deleted'",
                (question_id,),
            )
            return cursor.rowcount == 1

    def add_document_chunk(self, asset_sha256: str, location: str, text: str) -> None:
        if not text.strip():
            return
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO document_chunks (asset_sha256, location, text) VALUES (?, ?, ?)",
                (asset_sha256, location, text),
            )

    def list_document_chunks(self) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM document_chunks ORDER BY id")]

    def list_search_entries(self) -> tuple[list[dict], list[dict]]:
        with self._connect() as connection:
            questions = [
                {**dict(row), "tags": json.loads(row["tags_json"])}
                for row in connection.execute(
                    """SELECT q.id, q.title, q.category, q.tags_json, q.answer,
                              (SELECT source_url FROM candidates WHERE question_id=q.id
                               ORDER BY id LIMIT 1) AS source_url
                       FROM questions q WHERE q.review_status!='deleted'"""
                )
            ]
            chunks = [dict(row) for row in connection.execute(
                "SELECT id, asset_sha256, location, text FROM document_chunks ORDER BY id"
            )]
        return questions, chunks

    def load_search_embeddings(self, model_id: str) -> dict[str, dict]:
        with self._connect() as connection:
            return {
                row["item_key"]: {
                    "fingerprint": row["fingerprint"],
                    "vector": json.loads(row["vector_json"]),
                }
                for row in connection.execute(
                    "SELECT item_key, fingerprint, vector_json FROM search_embeddings WHERE model_id=?",
                    (model_id,),
                )
            }

    def save_search_embeddings(self, model_id: str, entries: list[tuple[str, str, list[float]]]) -> None:
        if not entries:
            return
        with self._connect() as connection:
            connection.executemany(
                """INSERT INTO search_embeddings (model_id, item_key, fingerprint, vector_json)
                   VALUES (?, ?, ?, ?) ON CONFLICT(model_id, item_key) DO UPDATE SET
                   fingerprint=excluded.fingerprint, vector_json=excluded.vector_json""",
                [(model_id, key, fingerprint, json.dumps(vector)) for key, fingerprint, vector in entries],
            )

    def count_candidates(self) -> int:
        with self._connect() as connection:
            return connection.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]

    def count_questions(self) -> int:
        with self._connect() as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM questions WHERE review_status!='deleted'"
            ).fetchone()[0]

    def create_source(self, platform: str, keywords: str, daily_limit: int, topic: str = "通用") -> dict:
        if (platform not in {"xhs", "douyin", "nowcoder", "github"}
                or not keywords.strip() or not topic.strip() or not 1 <= daily_limit <= 50):
            raise ValueError("Invalid platform, keywords or daily limit")
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO source_configs (platform, keywords, topic, daily_limit)
                   VALUES (?, ?, ?, ?) ON CONFLICT(platform, keywords) DO UPDATE SET
                   topic=excluded.topic, daily_limit=excluded.daily_limit, enabled=1, archived=0""",
                (platform, keywords.strip(), topic.strip(), daily_limit),
            )
            row = connection.execute(
                "SELECT * FROM source_configs WHERE platform=? AND keywords=?",
                (platform, keywords.strip()),
            ).fetchone()
            return dict(row)

    def create_agent_keyword(
        self, platform: str, query: str, topic: str, task_id: int, daily_limit: int,
    ) -> dict:
        if platform not in {"nowcoder", "github", "douyin", "xhs"} or not query.strip():
            raise ValueError("Invalid agent source")
        key = f"{query.strip()} [agent-task:{task_id}]"
        with self._connect() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO source_configs
                   (platform, keywords, topic, source_type, display_name, daily_limit,
                    enabled, origin_source_id, discovery_query)
                   VALUES (?, ?, ?, 'agent_keyword', ?, ?, 0, ?, ?)""",
                (platform, key, topic, query.strip(), daily_limit, task_id, query.strip()),
            )
            return dict(connection.execute(
                "SELECT * FROM source_configs WHERE platform=? AND keywords=?", (platform, key),
            ).fetchone())

    def create_creator(self, platform: str, profile_url: str, display_name: str, daily_limit: int) -> dict:
        creator_id = creator_id_from_url(platform, profile_url)
        if not display_name.strip() or not 1 <= daily_limit <= 50:
            raise ValueError("Creator name and daily limit are required")
        canonical = (
            f"https://www.douyin.com/user/{creator_id}" if platform == "douyin"
            else f"https://www.xiaohongshu.com/user/profile/{creator_id}"
        )
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO source_configs
                   (platform, keywords, topic, source_type, display_name, daily_limit)
                   VALUES (?, ?, '博主', 'creator', ?, ?)
                   ON CONFLICT(platform, keywords) DO UPDATE SET
                     source_type='creator', display_name=excluded.display_name,
                     daily_limit=excluded.daily_limit, enabled=1, archived=0""",
                (platform, canonical, display_name.strip(), daily_limit),
            )
            row = connection.execute(
                "SELECT * FROM source_configs WHERE platform=? AND keywords=?",
                (platform, canonical),
            ).fetchone()
            return dict(row)

    def create_agent_page(
        self, url: str, title: str, topic: str, origin_source_id: int, query: str,
    ) -> tuple[dict, bool]:
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

        parsed = urlsplit(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
            raise ValueError("Agent source must be a public page URL")
        parameters = [(key, value) for key, value in parse_qsl(parsed.query)
                      if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid"}]
        canonical = urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path or "/", urlencode(parameters), ""))
        with self._connect() as connection:
            cursor = connection.execute(
                """INSERT OR IGNORE INTO source_configs
                   (platform, keywords, topic, source_type, display_name, daily_limit,
                    enabled, origin_source_id, discovery_query)
                   VALUES ('web', ?, ?, 'agent_page', ?, 1, 0, ?, ?)""",
                (canonical, topic, title[:180], origin_source_id, query),
            )
            row = connection.execute(
                "SELECT * FROM source_configs WHERE platform='web' AND keywords=?", (canonical,),
            ).fetchone()
            return dict(row), cursor.rowcount == 1

    def has_captured_url(self, url: str) -> bool:
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM candidates WHERE source_url=? LIMIT 1", (url,),
            ).fetchone() is not None

    def has_source_run(self, source_id: int) -> bool:
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM crawl_runs WHERE source_config_id=? LIMIT 1", (source_id,),
            ).fetchone() is not None

    def latest_source_run(self, source_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM crawl_runs WHERE source_config_id=? ORDER BY id DESC LIMIT 1",
                (source_id,),
            ).fetchone()
            return dict(row) if row else None

    def latest_question_id(self) -> int:
        with self._connect() as connection:
            return connection.execute("SELECT COALESCE(MAX(id), 0) FROM questions").fetchone()[0]

    def count_source_questions_since(self, source_id: int, question_id: int) -> int:
        with self._connect() as connection:
            return connection.execute(
                """SELECT COUNT(DISTINCT question_id) FROM candidates
                   WHERE source_config_id=? AND question_id>?""",
                (source_id, question_id),
            ).fetchone()[0]

    def list_agent_sources(self, limit: int = 50) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                """SELECT * FROM source_configs WHERE source_type='agent_page'
                   ORDER BY id DESC LIMIT ?""", (limit,),
            )]

    def record_agent_decision(
        self, source_id: int | None, action: str, reason: str,
        *, query: str | None = None, score: int | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO agent_decisions (source_config_id, action, reason, query, score)
                   VALUES (?, ?, ?, ?, ?)""",
                (source_id, action, reason[:500], query, score),
            )

    def list_agent_decisions(self, limit: int = 50) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                """SELECT d.*, s.platform, s.keywords, s.display_name
                   FROM agent_decisions d LEFT JOIN source_configs s ON s.id=d.source_config_id
                   ORDER BY d.id DESC LIMIT ?""", (limit,),
            )]

    def recent_search_queries(self, source_id: int, limit: int = 20) -> list[str]:
        with self._connect() as connection:
            return [row["query"] for row in connection.execute(
                """SELECT query FROM agent_decisions WHERE source_config_id=?
                   AND action='searched' AND query IS NOT NULL ORDER BY id DESC LIMIT ?""",
                (source_id, limit),
            )]

    def recent_scout_run(self, source_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM scout_runs WHERE source_config_id=? AND status='done'
                   ORDER BY id DESC LIMIT 1""", (source_id,),
            ).fetchone()
            return dict(row) if row else None

    def claim_scout_run(self, source_id: int, local_date: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO scout_runs (source_config_id, local_date) VALUES (?, ?)",
                (source_id, local_date),
            )
            return cursor.rowcount == 1

    def finish_scout_run(
        self, source_id: int, local_date: str, query_count: int, created_count: int,
        error: str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """UPDATE scout_runs SET query_count=?, created_count=?, status=?, error=?
                   WHERE source_config_id=? AND local_date=?""",
                (query_count, created_count, "failed" if error else "done", error,
                 source_id, local_date),
            )

    def scout_usage(self, local_date: str) -> tuple[int, int]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT COALESCE(SUM(query_count), 0), COALESCE(SUM(created_count), 0)
                   FROM scout_runs WHERE local_date=?""", (local_date,),
            ).fetchone()
            return int(row[0]), int(row[1])

    def assess_source(
        self, source_id: int, score: int, *, archived_reason: str | None = None,
        cooldown_until: str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """UPDATE source_configs SET quality_score=?, assessed_at=?, archived_reason=?,
                   cooldown_until=?, archived=CASE WHEN ? IS NULL THEN archived ELSE 1 END,
                   enabled=CASE WHEN ? IS NULL THEN enabled ELSE 0 END WHERE id=?""",
                (max(0, min(score, 100)), datetime.now(timezone.utc).isoformat(),
                 archived_reason, cooldown_until,
                 archived_reason, archived_reason, source_id),
            )

    def set_source_quality_override(self, source_id: int, score: int | None) -> None:
        if score is not None and not 0 <= score <= 100:
            raise ValueError("Quality override must be 0-100")
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE source_configs SET quality_override=? WHERE id=?",
                (score, source_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("Source does not exist")
        self.record_agent_decision(
            source_id, "quality_override",
            f"人工优先级设置为 {score}" if score is not None else "已清除人工优先级",
            score=score,
        )

    def recent_source_runs(self, source_id: int, limit: int = 3) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                """SELECT * FROM crawl_runs WHERE source_config_id=? AND status!='running'
                   ORDER BY id DESC LIMIT ?""", (source_id, limit),
            )]

    def restore_agent_source(self, source_id: int) -> dict:
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE source_configs SET archived=0, enabled=1, archived_reason=NULL,
                   cooldown_until=NULL WHERE id=? AND source_type='agent_page' AND archived=1""",
                (source_id,),
            )
            if cursor.rowcount != 1:
                raise ValueError("Agent source is missing or not archived")
            return dict(connection.execute("SELECT * FROM source_configs WHERE id=?", (source_id,)).fetchone())

    def list_sources(self, enabled_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM source_configs WHERE archived=0"
        if enabled_only:
            sql += " AND enabled=1"
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(sql + " ORDER BY id")]

    def get_source(self, source_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM source_configs WHERE id=? AND archived=0", (source_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_source_record(self, source_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM source_configs WHERE id=?", (source_id,)).fetchone()
            return dict(row) if row else None

    def record_question_feedback(self, question_id: int, kind: str, reason: str) -> dict:
        if kind not in {"irrelevant_question", "poor_answer", "good_question"}:
            raise ValueError("Unknown feedback kind")
        if not reason.strip() or len(reason.strip()) > 300:
            raise ValueError("Feedback reason must be 1-300 characters")
        with self._connect() as connection:
            question = connection.execute(
                "SELECT answer_status FROM questions WHERE id=? AND review_status!='deleted'",
                (question_id,),
            ).fetchone()
            if question is None:
                raise ValueError("Question does not exist")
            source_id = None
            if kind != "poor_answer" or question["answer_status"] in {"source_original", "source_formatted"}:
                row = connection.execute(
                    """SELECT source_config_id FROM candidates WHERE question_id=?
                       AND source_config_id IS NOT NULL
                       AND (?!='poor_answer' OR source_answer IS NOT NULL)
                       ORDER BY id DESC LIMIT 1""",
                    (question_id, kind),
                ).fetchone()
                source_id = row["source_config_id"] if row else None
            cursor = connection.execute(
                """INSERT INTO quality_feedback (question_id, source_config_id, kind, reason)
                   VALUES (?, ?, ?, ?)""",
                (question_id, source_id, kind, reason.strip()),
            )
            return dict(connection.execute(
                "SELECT * FROM quality_feedback WHERE id=?", (cursor.lastrowid,),
            ).fetchone())

    def source_feedback_counts(self, source_id: int) -> dict[str, int]:
        with self._connect() as connection:
            counts = {row["kind"]: row["total"] for row in connection.execute(
                """SELECT kind, COUNT(*) AS total FROM quality_feedback
                   WHERE source_config_id=? GROUP BY kind""", (source_id,),
            )}
            rejected = connection.execute(
                """SELECT COUNT(*) FROM candidate_quality_feedback
                   WHERE source_config_id=? AND reverted_at IS NULL""", (source_id,),
            ).fetchone()[0]
            if rejected:
                counts["irrelevant_question"] = counts.get("irrelevant_question", 0) + rejected
            return counts

    def source_publication_dates(self, source_id: int) -> list[str]:
        with self._connect() as connection:
            return [row["published_at"] for row in connection.execute(
                """SELECT MIN(published_at) AS published_at FROM candidates
                   WHERE source_config_id=? AND published_at IS NOT NULL
                   GROUP BY platform, source_id""", (source_id,),
            )]

    def preview_batch_tags(self, question_ids: list[int], add_tags: list[str]) -> dict:
        ids = list(dict.fromkeys(question_ids))
        tags = list(dict.fromkeys(tag.strip() for tag in add_tags if tag.strip()))
        if not ids or len(ids) > 50 or not tags or len(tags) > 20:
            raise ValueError("Select 1-50 questions and 1-20 tags")
        changes = []
        for question_id in ids:
            question = self.get_question(question_id)
            if question is None:
                raise ValueError("Question does not exist")
            before = question["tags"]
            changes.append({"id": question_id, "title": question["title"],
                            "before": before, "after": list(dict.fromkeys([*before, *tags]))})
        preview_id = uuid.uuid4().hex
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO quality_batch_previews (id, kind, payload_json) VALUES (?, 'tags', ?)",
                (preview_id, json.dumps(changes, ensure_ascii=False)),
            )
        return {"preview_id": preview_id, "changes": changes}

    def preview_candidate_cleanup(self, candidate_ids: list[int]) -> dict:
        ids = list(dict.fromkeys(candidate_ids))
        if not ids or len(ids) > 50:
            raise ValueError("Select 1-50 rejected candidates")
        candidates = []
        for candidate_id in ids:
            candidate = self.get_candidate(candidate_id)
            if candidate is None or candidate["status"] != "rejected":
                raise ValueError("Only rejected candidates can be cleaned up")
            candidates.append({"id": candidate_id, "title": candidate["normalized_text"],
                               "status": "rejected"})
        preview_id = uuid.uuid4().hex
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO quality_batch_previews (id, kind, payload_json) VALUES (?, 'cleanup', ?)",
                (preview_id, json.dumps(candidates, ensure_ascii=False)),
            )
        return {"preview_id": preview_id, "candidates": candidates}

    def apply_quality_preview(self, preview_id: str, confirm: str, expected_kind: str) -> dict:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            preview = connection.execute(
                "SELECT * FROM quality_batch_previews WHERE id=? AND applied_at IS NULL", (preview_id,),
            ).fetchone()
            if preview is None:
                raise ValueError("Preview is missing or already applied")
            if preview["kind"] != expected_kind:
                raise ValueError("Preview action does not match endpoint")
            expected = "确认修改" if preview["kind"] == "tags" else "确认清理"
            if confirm != expected:
                raise ValueError("Confirmation does not match the preview action")
            items = json.loads(preview["payload_json"])
            for item in items:
                if preview["kind"] == "tags":
                    current = connection.execute(
                        "SELECT title, tags_json FROM questions WHERE id=? AND review_status!='deleted'",
                        (item["id"],),
                    ).fetchone()
                    if current is None or current["title"] != item["title"] or json.loads(current["tags_json"]) != item["before"]:
                        raise ValueError("Question changed after preview")
                else:
                    current = connection.execute(
                        "SELECT normalized_text, status FROM candidates WHERE id=?", (item["id"],),
                    ).fetchone()
                    if current is None or current["status"] != "rejected" or current["normalized_text"] != item["title"]:
                        raise ValueError("Candidate changed after preview")
            if preview["kind"] == "tags":
                connection.executemany(
                    "UPDATE questions SET tags_json=? WHERE id=?",
                    [(json.dumps(item["after"], ensure_ascii=False), item["id"]) for item in items],
                )
            else:
                connection.executemany(
                    "UPDATE candidates SET status='archived' WHERE id=?",
                    [(item["id"],) for item in items],
                )
            connection.execute(
                "UPDATE quality_batch_previews SET applied_at=CURRENT_TIMESTAMP WHERE id=?", (preview_id,),
            )
            connection.execute(
                "INSERT INTO agent_decisions (action, reason) VALUES (?, ?)",
                ("batch_tags" if preview["kind"] == "tags" else "candidate_cleanup",
                 f"人工确认预览 {preview_id}，影响 ID：{','.join(str(item['id']) for item in items)}"),
            )
            return {"updated" if preview["kind"] == "tags" else "archived": len(items)}

    def update_source(
        self, source_id: int, *, keywords: str | None = None,
        daily_limit: int | None = None, topic: str | None = None,
        enabled: bool | None = None, display_name: str | None = None,
    ) -> dict:
        current = self.get_source(source_id)
        if current is None:
            raise ValueError("Source does not exist")
        updated = {
            "keywords": keywords.strip() if keywords is not None else current["keywords"],
            "daily_limit": daily_limit if daily_limit is not None else current["daily_limit"],
            "topic": topic.strip() if topic is not None else current["topic"],
            "enabled": int(enabled) if enabled is not None else current["enabled"],
            "display_name": display_name.strip() if display_name is not None else current["display_name"],
        }
        if not updated["keywords"] or not updated["topic"] or not 1 <= updated["daily_limit"] <= 50:
            raise ValueError("Invalid keywords, topic or daily limit")
        if current["source_type"] == "creator":
            creator_id_from_url(current["platform"], updated["keywords"])
            if not updated["display_name"]:
                raise ValueError("Creator name cannot be blank")
        try:
            with self._connect() as connection:
                connection.execute(
                    """UPDATE source_configs SET keywords=?, daily_limit=?, topic=?, enabled=?, display_name=?
                       WHERE id=? AND archived=0""",
                    (updated["keywords"], updated["daily_limit"], updated["topic"], updated["enabled"],
                     updated["display_name"], source_id),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("Source keywords already exist for this platform") from exc
        return self.get_source(source_id)

    def archive_source(self, source_id: int) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE source_configs SET archived=1, enabled=0 WHERE id=? AND archived=0",
                (source_id,),
            )
            if cursor.rowcount != 1:
                raise ValueError("Source does not exist")

    def ensure_default_sources(self) -> None:
        defaults = (
            ("douyin", "AI Agent 开发面经", "AI Agent", 10),
            ("xhs", "AI Agent 面试题", "AI Agent", 10),
            ("nowcoder", "AI Agent 开发面经", "AI Agent", 10),
            ("nowcoder", "FastAPI 面试题", "后端", 10),
            ("github", "AI Agent 面试题", "AI Agent", 10),
        )
        with self._connect() as connection:
            connection.executemany(
                """INSERT OR IGNORE INTO source_configs
                   (platform, keywords, topic, daily_limit) VALUES (?, ?, ?, ?)""",
                defaults,
            )

    def set_source_enabled(self, source_id: int, enabled: bool) -> dict:
        return self.update_source(source_id, enabled=enabled)

    def start_run(self, source_id: int, local_date: str, force: bool = False) -> tuple[dict, bool]:
        if self.get_source(source_id) is None:
            raise ValueError("Source does not exist")
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM crawl_runs WHERE source_config_id=? AND local_date=?",
                (source_id, local_date),
            ).fetchone()
            if row:
                stale = (
                    row["status"] == "running"
                    and datetime.fromisoformat(row["started_at"])
                    < datetime.now(timezone.utc) - STALE_RUN_AFTER
                )
                if not stale and (not force or row["status"] == "running"):
                    return dict(row), False
                connection.execute(
                    """UPDATE crawl_runs SET status='running', started_at=?, finished_at=NULL,
                       post_count=0, candidate_count=0, question_count=0,
                       source_answer_count=0, skipped_count=0, off_topic_count=0,
                       topic_checked_count=0,
                       lead_count=0, error=NULL WHERE id=?""",
                    (now, row["id"]),
                )
                run_id = row["id"]
            else:
                run_id = connection.execute(
                    """INSERT INTO crawl_runs (source_config_id, local_date, status, started_at)
                       VALUES (?, ?, 'running', ?)""",
                    (source_id, local_date, now),
                ).lastrowid
            return dict(connection.execute("SELECT * FROM crawl_runs WHERE id=?", (run_id,)).fetchone()), True

    def finish_run(
        self, run_id: int, status: str, post_count: int = 0,
        candidate_count: int = 0, lead_count: int = 0, error: str | None = None,
        question_count: int = 0, source_answer_count: int = 0, skipped_count: int = 0,
        off_topic_count: int = 0,
        topic_checked_count: int = 0,
    ) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute(
                """UPDATE crawl_runs SET status=?, finished_at=?, post_count=?,
                   candidate_count=?, question_count=?, source_answer_count=?, skipped_count=?,
                   off_topic_count=?, topic_checked_count=?, lead_count=?, error=? WHERE id=?""",
                (status, now, post_count, candidate_count, question_count,
                 source_answer_count, skipped_count, off_topic_count,
                 topic_checked_count, lead_count, error, run_id),
            )
            return dict(connection.execute("SELECT * FROM crawl_runs WHERE id=?", (run_id,)).fetchone())

    def list_source_runs(self, limit: int = 50) -> list[dict]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(
                """SELECT crawl_runs.*, source_configs.platform, source_configs.keywords,
                          source_configs.source_type, source_configs.display_name
                   FROM crawl_runs JOIN source_configs ON source_configs.id=crawl_runs.source_config_id
                   ORDER BY crawl_runs.id DESC LIMIT ?""",
                (limit,),
            )]

    def source_ids_run_on(self, local_date: str) -> set[int]:
        cutoff = datetime.now(timezone.utc) - STALE_RUN_AFTER
        with self._connect() as connection:
            return {
                row["source_config_id"] for row in connection.execute(
                    "SELECT source_config_id, status, started_at FROM crawl_runs WHERE local_date=?",
                    (local_date,),
                )
                if row["status"] != "running" or datetime.fromisoformat(row["started_at"]) >= cutoff
            }
