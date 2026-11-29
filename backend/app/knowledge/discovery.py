import json
import re
import uuid
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone

from pydantic import ValidationError

from .deduplication import candidate_match
from .discovery_schemas import DiscoverySource, ExtractionResult, RELATION_KINDS
from .embeddings import AdaptiveEmbedding
from .prompts import PROMPT_VERSION, extraction_prompt
from .validation import validate_point, validate_relation
from .versions import KnowledgeGraphVersionService


def _now():
    return datetime.now(timezone.utc).isoformat()


def _slug(value: str) -> str:
    value = re.sub(r'[^0-9a-zA-Z\u4e00-\u9fff]+', '-', value.casefold()).strip('-')
    return value[:48] or 'knowledge'


class KnowledgeDiscoveryService:
    """Extracts evidence-backed graph candidates; only approvals publish nodes/edges."""

    def __init__(self, knowledge, model_getter=lambda: None, embedder=None):
        self.knowledge = knowledge
        self.repo = knowledge.repo
        self.model_getter = model_getter
        self.embedder = embedder or AdaptiveEmbedding(model_getter)
        self._init_tables()
        self.versions = KnowledgeGraphVersionService(knowledge)
        with self.repo._connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS knowledge_agent_extraction_receipts (
                operation_key TEXT PRIMARY KEY, result_json TEXT NOT NULL)''')

    def stage_handoff_proposal(self, handoff_id, baseline_version, topics, evidence_refs=()):
        """Persist an E→D proposal for human review; never publishes the graph."""
        if not isinstance(handoff_id, str) or not handoff_id or type(baseline_version) is not int or baseline_version < 1:
            raise ValueError('图谱接力参数无效')
        topics=tuple(str(topic).strip() for topic in topics if str(topic).strip())
        if not topics or len(topics)>100:
            raise ValueError('图谱变更候选不能为空')
        refs=tuple(str(ref) for ref in evidence_refs)
        payload={'handoff_id':handoff_id,'baseline_version':baseline_version,
                 'proposed_topics':topics,'evidence_refs':refs,'status':'pending_review'}
        with self.repo._connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS knowledge_handoff_proposals(
                handoff_id TEXT PRIMARY KEY, baseline_version INTEGER NOT NULL,
                proposal_json TEXT NOT NULL, created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending_review', reviewed_at TEXT,
                review_reason TEXT)''')
            # Older databases were created before the review columns existed.
            columns = {row['name'] for row in conn.execute(
                'PRAGMA table_info(knowledge_handoff_proposals)').fetchall()}
            if 'status' not in columns:
                conn.execute("ALTER TABLE knowledge_handoff_proposals ADD COLUMN status TEXT NOT NULL DEFAULT 'pending_review'")
            if 'reviewed_at' not in columns:
                conn.execute("ALTER TABLE knowledge_handoff_proposals ADD COLUMN reviewed_at TEXT")
            if 'review_reason' not in columns:
                conn.execute("ALTER TABLE knowledge_handoff_proposals ADD COLUMN review_reason TEXT")
            old=conn.execute('SELECT proposal_json FROM knowledge_handoff_proposals WHERE handoff_id=?',(handoff_id,)).fetchone()
            encoded=json.dumps(payload,ensure_ascii=False,sort_keys=True)
            if old:
                if old['proposal_json']!=encoded: raise ValueError('同一图谱接力内容发生变化')
            else:
                conn.execute('''INSERT INTO knowledge_handoff_proposals
                    (handoff_id,baseline_version,proposal_json,created_at,status)
                    VALUES (?,?,?,?,?)''',
                    (handoff_id,baseline_version,encoded,_now(),'pending_review'))
        return payload

    def list_handoff_proposals(self, limit=100):
        limit=max(1,min(int(limit),200))
        with self.repo._connect() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_handoff_proposals'").fetchone():
                return []
            rows=conn.execute('''SELECT proposal_json,created_at,status,reviewed_at,review_reason
                FROM knowledge_handoff_proposals ORDER BY created_at DESC LIMIT ?''', (limit,)).fetchall()
        return [{**json.loads(row['proposal_json']), 'created_at':row['created_at'],
                 'status': row['status'], 'reviewed_at': row['reviewed_at'],
                 'review_reason': row['review_reason']} for row in rows]

    def review_handoff_proposal(self, handoff_id, decision, reason=None):
        """Record a human decision for an E→D proposal.

        This is deliberately a review receipt only. It does not publish graph
        nodes or relations; concrete candidates still use their own approval
        endpoints and version checks.
        """
        if decision not in {'approve', 'reject'}:
            raise ValueError('图谱接力审核决定无效')
        reason = (reason or '').strip()[:300]
        with self.repo._connect() as conn:
            conn.row_factory = sqlite3.Row
            columns = {row['name'] for row in conn.execute(
                'PRAGMA table_info(knowledge_handoff_proposals)').fetchall()}
            if not columns:
                raise LookupError('图谱接力提案不存在')
            row = conn.execute('''SELECT * FROM knowledge_handoff_proposals
                WHERE handoff_id=?''', (handoff_id,)).fetchone()
            if row is None:
                raise LookupError('图谱接力提案不存在')
            status = row['status'] if 'status' in row.keys() else 'pending_review'
            target = 'approved' if decision == 'approve' else 'rejected'
            if status in {'approved', 'rejected'}:
                if status != target:
                    raise ValueError('该图谱接力提案已经作出相反决定')
                return self._handoff_receipt(row, status)
            reviewed = _now()
            conn.execute('''UPDATE knowledge_handoff_proposals
                SET status=?,reviewed_at=?,review_reason=? WHERE handoff_id=?''',
                (target, reviewed, reason, handoff_id))
            updated = dict(row)
            updated.update(status=target, reviewed_at=reviewed, review_reason=reason)
        return self._handoff_receipt(updated, target)

    @staticmethod
    def _handoff_receipt(row, status):
        payload = json.loads(row['proposal_json']) if isinstance(row, sqlite3.Row) else json.loads(row['proposal_json'])
        return {'handoff_id': row['handoff_id'], 'status': status,
                'baseline_version': row['baseline_version'],
                'proposed_topics': payload.get('proposed_topics', []),
                'formal_publish': False,
                'message': '已记录审核回执；具体知识点仍需候选审核后发布。'}

    @staticmethod
    def _retry_locked(operation, *, attempts: int = 5):
        """Retry short SQLite lock conflicts with bounded exponential backoff.

        The callback must open and close its own connection/transaction.  A
        failed transaction is therefore rolled back before it is retried.
        Non-lock errors are propagated immediately.
        """
        attempts = max(1, int(attempts))
        for attempt in range(attempts):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                message = str(exc).casefold()
                if 'locked' not in message and 'busy' not in message:
                    raise
                if attempt + 1 >= attempts:
                    raise
                time.sleep(min(1.0, 0.05 * (2 ** attempt)))

    def _init_tables(self):
        with self.repo._connect() as conn:
            conn.executescript('''
            CREATE TABLE IF NOT EXISTS knowledge_extraction_runs (
                id TEXT PRIMARY KEY, topic TEXT NOT NULL, input_text TEXT NOT NULL,
                source_json TEXT NOT NULL, prompt_version TEXT NOT NULL, model TEXT,
                status TEXT NOT NULL, error TEXT, response_summary TEXT, created_at TEXT NOT NULL,
                finished_at TEXT
            );
            CREATE TABLE IF NOT EXISTS knowledge_point_candidates (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES knowledge_extraction_runs(id),
                topic TEXT NOT NULL, name TEXT NOT NULL, aliases_json TEXT NOT NULL,
                description TEXT NOT NULL, evidence_json TEXT NOT NULL, embedding_json TEXT NOT NULL,
                confidence REAL NOT NULL, validation_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                decision TEXT, duplicate_of TEXT, approved_point_id TEXT,
                source_json TEXT NOT NULL, prompt_version TEXT NOT NULL,
                created_at TEXT NOT NULL, reviewed_at TEXT, review_reason TEXT
            );
            CREATE TABLE IF NOT EXISTS knowledge_relation_candidates (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES knowledge_extraction_runs(id),
                source_name TEXT NOT NULL, target_name TEXT NOT NULL, kind TEXT NOT NULL,
                evidence_json TEXT NOT NULL, confidence REAL NOT NULL, validation_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', source_json TEXT NOT NULL,
                prompt_version TEXT NOT NULL, created_at TEXT NOT NULL, reviewed_at TEXT, review_reason TEXT
            );
            CREATE TABLE IF NOT EXISTS knowledge_merge_candidates (
                id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL REFERENCES knowledge_point_candidates(id),
                existing_point_id TEXT NOT NULL, similarity REAL NOT NULL, reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS knowledge_candidate_evidence (
                id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id TEXT NOT NULL,
                candidate_kind TEXT NOT NULL, text TEXT NOT NULL, location TEXT,
                source_json TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_knowledge_point_candidates_status
                ON knowledge_point_candidates(status, created_at);
            CREATE INDEX IF NOT EXISTS idx_knowledge_relation_candidates_status
                ON knowledge_relation_candidates(status, created_at);
            ''')
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(knowledge_extraction_runs)')}
            if 'response_summary' not in columns:
                conn.execute('ALTER TABLE knowledge_extraction_runs ADD COLUMN response_summary TEXT')

    def _run(self, text, topic, source):
        run_id = uuid.uuid4().hex
        with self.repo._connect() as conn:
            conn.execute('''INSERT INTO knowledge_extraction_runs
                (id,topic,input_text,source_json,prompt_version,status,created_at) VALUES (?,?,?,?,?,?,?)''',
                (run_id, topic, text, json.dumps(source, ensure_ascii=False), PROMPT_VERSION, 'running', _now()))
        return run_id

    def _finish(self, run_id, status, error=None, model=None, response_summary=None):
        with self.repo._connect() as conn:
            conn.execute('''UPDATE knowledge_extraction_runs SET status=?,error=?,model=?,response_summary=?,finished_at=? WHERE id=?''',
                         (status, error, model, response_summary, _now(), run_id))

    def _directory(self, topic):
        topic_id = None if topic in {None, '', 'auto', 'all'} else self.knowledge._topic(topic)
        with self.repo._connect() as conn:
            query = 'SELECT id,topic,name,aliases_json,explanation FROM knowledge_points'
            args = () if topic_id is None else (topic_id,)
            if topic_id:
                query += ' WHERE topic=?'
            rows = [dict(row) for row in conn.execute(query, args)]
        for row in rows:
            row['aliases'] = json.loads(row.pop('aliases_json'))
        return rows

    def extract(self, text: str, *, topic: str = 'agent', source: dict | None = None) -> dict:
        text = str(text or '').strip()
        if not text or len(text) > 100_000:
            raise ValueError('text must contain 1-100000 characters')
        source_model = DiscoverySource.model_validate(source or {})
        topic_id = 'auto' if topic in {None, '', 'auto', 'all'} else self.knowledge._topic(topic)
        source_dict = source_model.model_dump(exclude_none=True)
        from app.agent.runtime.group_teams import current_runner
        runner=current_runner()
        operation_key=None
        if runner is not None:
            runner.guard()
            operation_key=hashlib.sha256(json.dumps([runner.session.root['root_task_id'],
                runner.session.root['task_revision'],text,topic_id,source_dict,PROMPT_VERSION],
                ensure_ascii=False,sort_keys=True).encode()).hexdigest()
            with self.repo._connect() as conn:
                receipt=conn.execute('SELECT result_json FROM knowledge_agent_extraction_receipts WHERE operation_key=?',
                                     (operation_key,)).fetchone()
            if receipt:return json.loads(receipt[0])
        run_id = self._run(text, topic_id, source_dict)
        model = self.model_getter()
        if model is None:
            self._finish(run_id, 'failed', 'model_not_configured')
            raise ValueError('Model is not configured')
        try:
            from app.agent.runtime.group_teams import current_runner
            runner=current_runner()
            if runner is not None:
                runner.guard()
                payload={'text':text,'topic':topic_id,'directory':self._directory(topic_id),
                         'source':source_dict,'legacy_prompt':extraction_prompt(text,topic_id,self._directory(topic_id))}
                key=hashlib.sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
                raw=runner.run_sync('d.extract_concepts.v1',payload,ExtractionResult,key=key).model_dump_json()
            else:
                raw = model.answer(extraction_prompt(text, topic_id, self._directory(topic_id)))
            parsed = ExtractionResult.model_validate(json.loads(raw))
        except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
            self._finish(run_id, 'failed', 'invalid_extraction_json')
            raise ValueError('模型输出不是符合要求的知识抽取 JSON') from exc
        except RuntimeError as exc:
            self._finish(run_id, 'failed', 'model_error')
            raise

        points = self._directory(topic_id)
        known_topics = {item['id'] for item in self.knowledge.topics()}
        point_names = {item['name'] for item in points}
        point_names.update(alias for item in points for alias in item['aliases'])
        point_results, relation_results = [], []
        if runner is not None:runner.guard()
        with self.repo._connect() as conn:
            for point in parsed.knowledge_points:
                if runner is not None:runner.guard()
                errors = validate_point(point, text, known_topics)
                if 'evidence_not_found' in errors:
                    self._finish(run_id, 'failed', 'evidence_not_found')
                    raise ValueError('知识点证据必须出现在输入原文中')
                embedding = self.embedder.embed(' '.join([point.name, *point.aliases, point.description]))
                match = candidate_match(point, points, self.embedder)
                status = 'pending'
                decision = 'new_candidate'
                duplicate_of = None
                if match:
                    duplicate_of, similarity, reason = match
                    decision = 'merge_candidate'
                cid = 'kpc-' + uuid.uuid4().hex
                evidence = [{'text': point.evidence, 'location': source_dict.get('location')}]
                conn.execute('''INSERT INTO knowledge_point_candidates
                    (id,run_id,topic,name,aliases_json,description,evidence_json,embedding_json,
                     confidence,validation_json,status,decision,duplicate_of,source_json,prompt_version,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (cid, run_id, point.topic, point.name, json.dumps(point.aliases, ensure_ascii=False),
                     point.description, json.dumps(evidence, ensure_ascii=False), json.dumps(embedding),
                     point.confidence, json.dumps({'errors': errors}, ensure_ascii=False), status, decision,
                     duplicate_of, json.dumps(source_dict, ensure_ascii=False), PROMPT_VERSION, _now()))
                if match:
                    conn.execute('''INSERT INTO knowledge_merge_candidates
                        (id,candidate_id,existing_point_id,similarity,reason,created_at)
                        VALUES (?,?,?,?,?,?)''',
                        ('merge-' + uuid.uuid4().hex, cid, duplicate_of, similarity, reason, _now()))
                conn.execute('''INSERT INTO knowledge_candidate_evidence
                    (candidate_id,candidate_kind,text,location,source_json,created_at) VALUES (?,?,?,?,?,?)''',
                    (cid, 'point', point.evidence, source_dict.get('location'),
                     json.dumps(source_dict, ensure_ascii=False), _now()))
                point_results.append(self._point_result(conn, cid))
                point_names.add(point.name)
            for relation in parsed.relations:
                errors = validate_relation(relation, text, point_names)
                # prerequisite cycles are rejected when both endpoints are formal and the edge closes a path.
                if relation.kind == 'prerequisite' and self._would_cycle(conn, relation.source_name, relation.target_name, points):
                    errors.append('relation_cycle')
                rid = 'krc-' + uuid.uuid4().hex
                evidence = [{'text': relation.evidence, 'location': source_dict.get('location')}]
                conn.execute('''INSERT INTO knowledge_relation_candidates
                    (id,run_id,source_name,target_name,kind,evidence_json,confidence,validation_json,
                     status,source_json,prompt_version,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (rid, run_id, relation.source_name, relation.target_name, relation.kind,
                     json.dumps(evidence, ensure_ascii=False), relation.confidence,
                     json.dumps({'errors': errors}, ensure_ascii=False), 'pending',
                     json.dumps(source_dict, ensure_ascii=False), PROMPT_VERSION, _now()))
                conn.execute('''INSERT INTO knowledge_candidate_evidence
                    (candidate_id,candidate_kind,text,location,source_json,created_at) VALUES (?,?,?,?,?,?)''',
                    (rid, 'relation', relation.evidence, source_dict.get('location'),
                     json.dumps(source_dict, ensure_ascii=False), _now()))
                relation_results.append(self._relation_result(conn, rid))
            if runner is not None:runner.guard()
            output={'run_id':run_id,'status':'pending','prompt_version':PROMPT_VERSION,
                    'point_candidates':point_results,'relation_candidates':relation_results}
            if operation_key:
                conn.execute('INSERT INTO knowledge_agent_extraction_receipts VALUES (?,?)',
                             (operation_key,json.dumps(output,ensure_ascii=False)))
        self._finish(run_id, 'completed', model=getattr(model, 'chat_model', type(model).__name__),
                     response_summary=str(raw)[:1000])
        return {'run_id': run_id, 'status': 'pending', 'prompt_version': PROMPT_VERSION,
                'point_candidates': point_results, 'relation_candidates': relation_results}

    def _init_question_scan_table(self):
        with self.repo._connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS knowledge_question_discovery (
                question_id INTEGER PRIMARY KEY, content_hash TEXT NOT NULL, status TEXT NOT NULL,
                run_id TEXT, candidate_count INTEGER NOT NULL DEFAULT 0, error TEXT,
                processed_at TEXT, updated_at TEXT NOT NULL
            )''')

    @staticmethod
    def _question_hash(row):
        content = '\n'.join([str(row['title'] or ''), str(row['answer'] or ''), str(row['tags_json'] or '')])
        return hashlib.sha256(content.encode('utf-8')).hexdigest()

    def scan_questions(self, *, topic: str | None = None, limit: int = 20,
                       only_unprocessed: bool = True, question_ids: list[int] | None = None,
                       exclude_question_ids: set[int] | list[int] | None = None) -> dict:
        # A batch is intentionally retried as a unit.  Each question update
        # is transactional, so completed rows are skipped on the next pass;
        # this preserves resumability when another request briefly holds the
        # database writer lock.
        return self._retry_locked(lambda: self._scan_questions_once(
            topic=topic, limit=limit, only_unprocessed=only_unprocessed,
            question_ids=question_ids, exclude_question_ids=exclude_question_ids,
        ))

    def _scan_questions_once(self, *, topic: str | None = None, limit: int = 20,
                             only_unprocessed: bool = True, question_ids: list[int] | None = None,
                             exclude_question_ids: set[int] | list[int] | None = None) -> dict:
        """Batch scan questions and create candidates; formal graph is never changed."""
        self._init_question_scan_table()
        limit = max(1, min(int(limit), 50))
        if topic and topic not in {'auto', 'all'}:
            topic_id = self.knowledge._topic(topic)
        else:
            topic_id = None
        with self.repo._connect() as conn:
            params = []
            query = "SELECT id,title,answer,tags_json,review_status FROM questions WHERE review_status!='deleted'"
            if question_ids:
                values = [int(item) for item in question_ids[:50]]
                query += f" AND id IN ({','.join('?' * len(values))})"
                params.extend(values)
            if exclude_question_ids:
                excluded = [int(item) for item in exclude_question_ids]
                query += f" AND id NOT IN ({','.join('?' * len(excluded))})"
                params.extend(excluded)
            rows = [dict(row) for row in conn.execute(query + ' ORDER BY id', params)]
            prior = {row['question_id']: dict(row) for row in conn.execute('SELECT * FROM knowledge_question_discovery')}
        selected = []
        for row in rows:
            digest = self._question_hash(row)
            old = prior.get(row['id'])
            if only_unprocessed and old and old['status'] == 'completed' and old['content_hash'] == digest:
                continue
            selected.append((row, digest))
            if len(selected) >= limit:
                break
        scanned = completed = failed = candidates = skipped = 0
        errors = []
        for row, digest in selected:
            from app.agent.runtime.group_teams import current_runner
            runner=current_runner()
            if runner is not None:runner.guard()
            scanned += 1
            with self.repo._connect() as conn:
                conn.execute('''INSERT INTO knowledge_question_discovery
                    (question_id,content_hash,status,run_id,candidate_count,error,updated_at)
                    VALUES (?,?,?,NULL,0,NULL,?)
                    ON CONFLICT(question_id) DO UPDATE SET content_hash=excluded.content_hash,status='running',error=NULL,updated_at=excluded.updated_at''',
                    (row['id'], digest, 'running', _now()))
            text = f"题目：{row['title']}\n答案：{row['answer'] or ''}\n标签：{row['tags_json'] or ''}"
            try:
                result = self.extract(text, topic=topic_id or 'auto', source={'title': row['title'], 'location': f'question:{row["id"]}'})
                count = len(result['point_candidates']) + len(result['relation_candidates'])
                with self.repo._connect() as conn:
                    conn.execute('''UPDATE knowledge_question_discovery SET status='completed',run_id=?,candidate_count=?,processed_at=?,updated_at=? WHERE question_id=?''',
                                 (result['run_id'], count, _now(), _now(), row['id']))
                completed += 1
                candidates += count
            except (LookupError, ValueError, RuntimeError) as exc:
                if runner is not None:runner.guard()
                message = str(exc)[:300]
                with self.repo._connect() as conn:
                    conn.execute('''UPDATE knowledge_question_discovery SET status='failed',error=?,updated_at=? WHERE question_id=?''',
                                 (message, _now(), row['id']))
                failed += 1
                errors.append({'question_id': row['id'], 'error': message})
        with self.repo._connect() as conn:
            skipped = conn.execute("SELECT COUNT(*) FROM knowledge_question_discovery WHERE status='completed'").fetchone()[0] - completed
        return {'topic': topic or 'all', 'requested': limit, 'scanned': scanned, 'completed': completed,
                'failed': failed, 'skipped': max(0, skipped), 'candidate_count': candidates, 'errors': errors,
                'scanned_question_ids': [row['id'] for row, _ in selected]}

    def scan_all_questions(self, *, topic: str | None = None, batch_size: int = 50,
                           max_batches: int = 100) -> dict:
        """Scan every currently unprocessed question in resumable batches.

        A failed question is excluded for the remainder of this invocation so
        one bad model response cannot make the loop select the same row forever.
        Failed rows remain eligible on a later run, allowing a retry after the
        model or prompt has been fixed.
        """
        if self.model_getter() is None:
            raise ValueError('Model is not configured')
        batch_size = max(1, min(int(batch_size), 50))
        max_batches = max(1, min(int(max_batches), 100))
        seen: set[int] = set()
        aggregate = {
            'topic': topic or 'all', 'requested': None, 'scanned': 0, 'completed': 0,
            'failed': 0, 'skipped': 0, 'candidate_count': 0, 'errors': [],
            'batches': 0, 'truncated': False,
        }
        for _ in range(max_batches):
            result = self.scan_questions(
                topic=topic, limit=batch_size, only_unprocessed=True,
                exclude_question_ids=seen,
            )
            ids = set(result.get('scanned_question_ids', []))
            if not ids:
                break
            seen.update(ids)
            aggregate['batches'] += 1
            for key in ('scanned', 'completed', 'failed', 'candidate_count'):
                aggregate[key] += result[key]
            aggregate['errors'].extend(result['errors'])
            if result['scanned'] < batch_size:
                break
        else:
            aggregate['truncated'] = True
        aggregate['skipped'] = self._retry_locked(lambda: self._completed_count() - aggregate['completed'])
        return aggregate

    def _completed_count(self) -> int:
        with self.repo._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM knowledge_question_discovery WHERE status='completed'"
            ).fetchone()[0]

    @staticmethod
    def _point_result(conn, cid):
        row = dict(conn.execute('SELECT * FROM knowledge_point_candidates WHERE id=?', (cid,)).fetchone())
        for key in ('aliases_json', 'evidence_json', 'embedding_json', 'validation_json', 'source_json'):
            row[key[:-5] if key.endswith('_json') else key] = json.loads(row.pop(key))
        return row

    @staticmethod
    def _relation_result(conn, rid):
        row = dict(conn.execute('SELECT * FROM knowledge_relation_candidates WHERE id=?', (rid,)).fetchone())
        for key in ('evidence_json', 'validation_json', 'source_json'):
            row[key[:-5]] = json.loads(row.pop(key))
        return row

    def _would_cycle(self, conn, source_name, target_name, points):
        names = {p['id']: p['name'] for p in points}
        ids = {value.casefold(): key for key, value in names.items()}
        source = ids.get(source_name.casefold())
        target = ids.get(target_name.casefold())
        if not source or not target:
            return False
        edges = [(row['source'], row['target']) for row in conn.execute(
            "SELECT source,target FROM knowledge_relations WHERE kind='prerequisite'")]
        edges.append((source, target))
        graph = {}
        for left, right in edges:
            graph.setdefault(left, set()).add(right)
        stack = [target]
        seen = set()
        while stack:
            node = stack.pop()
            if node == source:
                return True
            if node in seen:
                continue
            seen.add(node)
            stack.extend(graph.get(node, ()))
        return False

    def list_candidates(self, status='pending', kind='all', limit=100):
        status = status if status in {'pending', 'approved', 'rejected', 'merged', 'all'} else 'pending'
        limit = max(1, min(int(limit), 200))
        with self.repo._connect() as conn:
            items, relations = [], []
            if kind in {'all', 'point'}:
                query = 'SELECT * FROM knowledge_point_candidates' + ('' if status == 'all' else ' WHERE status=?') + ' ORDER BY created_at DESC LIMIT ?'
                args = (limit,) if status == 'all' else (status, limit)
                items = [self._point_result(conn, row['id']) for row in conn.execute(query, args)]
            if kind in {'all', 'relation'}:
                query = 'SELECT * FROM knowledge_relation_candidates' + ('' if status == 'all' else ' WHERE status=?') + ' ORDER BY created_at DESC LIMIT ?'
                args = (limit,) if status == 'all' else (status, limit)
                relations = [self._relation_result(conn, row['id']) for row in conn.execute(query, args)]
        return {'items': items, 'relations': relations, 'total': len(items) + len(relations), 'status': status}

    def candidate(self, candidate_id):
        with self.repo._connect() as conn:
            row = conn.execute('SELECT id FROM knowledge_point_candidates WHERE id=?', (candidate_id,)).fetchone()
            if row:
                return self._point_result(conn, candidate_id)
            row = conn.execute('SELECT id FROM knowledge_relation_candidates WHERE id=?', (candidate_id,)).fetchone()
            if row:
                return self._relation_result(conn, candidate_id)
        return None

    def approve_point(self, candidate_id):
        with self.repo._connect() as conn:
            row = conn.execute('SELECT * FROM knowledge_point_candidates WHERE id=?', (candidate_id,)).fetchone()
            if row is None:
                raise LookupError('知识点候选不存在')
            if row['status'] != 'pending':
                raise ValueError('候选已经审核')
            errors = json.loads(row['validation_json']).get('errors', [])
            if errors:
                raise ValueError('候选存在校验错误，不能直接批准')
            if row['duplicate_of']:
                conn.execute("UPDATE knowledge_point_candidates SET status='merged',reviewed_at=?,review_reason=? WHERE id=?",
                             (_now(), '合并到已有知识点', candidate_id))
                return self._point_result(conn, candidate_id)
            topic = next(item for item in self.knowledge.topics() if item['id'] == row['topic'])
            point_id = _slug(row['topic']) + '-' + _slug(row['name']) + '-' + uuid.uuid4().hex[:8]
            conn.execute('''INSERT INTO knowledge_points
                (id,topic,name,aliases_json,explanation,reference,target_count,method)
                VALUES (?,?,?,?,?,?,3,?)''',
                (point_id, row['topic'], row['name'], row['aliases_json'], row['description'],
                 row['source_json'] and json.loads(row['source_json']).get('url') or topic['reference'],
                 'llm-discovery-v1'))
            conn.execute("UPDATE knowledge_point_candidates SET status='approved',approved_point_id=?,reviewed_at=? WHERE id=?",
                         (point_id, _now(), candidate_id))
            result = self._point_result(conn, candidate_id)
        self.versions.publish({'kind': 'add_point', 'candidate_id': candidate_id, 'point_id': point_id})
        return result

    def _review_relation(self, candidate_id, status, reason=None):
        with self.repo._connect() as conn:
            row = conn.execute('SELECT * FROM knowledge_relation_candidates WHERE id=?', (candidate_id,)).fetchone()
            if row is None:
                raise LookupError('关系候选不存在')
            if row['status'] != 'pending':
                raise ValueError('候选已经审核')
            if status == 'approved':
                errors = json.loads(row['validation_json']).get('errors', [])
                if errors:
                    raise ValueError('关系存在校验错误，不能直接批准')
                source, target = self._resolve_names(conn, row['source_name'], row['target_name'])
                if not source or not target:
                    raise ValueError('关系端点尚未批准')
                conn.execute('''INSERT OR IGNORE INTO knowledge_relations
                    (source,target,kind,method,reference,confidence,evidence) VALUES (?,?,?,?,?,?,?)''',
                    (source, target, row['kind'], 'llm-discovery-v1',
                     json.loads(row['source_json']).get('url') or '', row['confidence'],
                     json.loads(row['evidence_json'])[0]['text']))
            conn.execute('UPDATE knowledge_relation_candidates SET status=?,reviewed_at=?,review_reason=? WHERE id=?',
                         (status, _now(), reason, candidate_id))
            result = self._relation_result(conn, candidate_id)
        if status == 'approved':
            self.versions.publish({'kind': 'add_relation', 'candidate_id': candidate_id,
                                   'source': source, 'target': target})
        return result

    def _resolve_names(self, conn, source_name, target_name):
        result = []
        for wanted in (source_name, target_name):
            row = conn.execute('SELECT id,name,aliases_json FROM knowledge_points').fetchall()
            match = next((item['id'] for item in row
                          if item['name'].casefold() == wanted.casefold() or
                          wanted.casefold() in {a.casefold() for a in json.loads(item['aliases_json'])}), None)
            if not match:
                cand = conn.execute("SELECT approved_point_id FROM knowledge_point_candidates WHERE name=? AND status='approved'", (wanted,)).fetchone()
                match = cand['approved_point_id'] if cand else None
            result.append(match)
        return result

    def approve_relation(self, candidate_id):
        return self._review_relation(candidate_id, 'approved')

    def reject_point(self, candidate_id, reason=None):
        return self._reject('knowledge_point_candidates', candidate_id, reason)

    def reject_relation(self, candidate_id, reason=None):
        return self._reject('knowledge_relation_candidates', candidate_id, reason)

    def _reject(self, table, candidate_id, reason):
        with self.repo._connect() as conn:
            row = conn.execute(f'SELECT * FROM {table} WHERE id=?', (candidate_id,)).fetchone()
            if row is None:
                raise LookupError('候选不存在')
            if row['status'] != 'pending':
                raise ValueError('候选已经审核')
            conn.execute(f"UPDATE {table} SET status='rejected',reviewed_at=?,review_reason=? WHERE id=?",
                         (_now(), reason, candidate_id))
            return dict(conn.execute(f'SELECT * FROM {table} WHERE id=?', (candidate_id,)).fetchone())
