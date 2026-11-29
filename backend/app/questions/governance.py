"""Persistent historical audits and reversible, optimistic transactions."""

import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from app.questions.quality_queue import QualityQueue, QUEUE_SCHEMA, content_signature


SCHEMA = """
CREATE TABLE IF NOT EXISTS question_audits (
  id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending',
  use_model INTEGER NOT NULL, model_calls INTEGER NOT NULL DEFAULT 0,
  corpus_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  lease_until TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS question_audit_items (
  audit_id TEXT NOT NULL REFERENCES question_audits(id), question_id INTEGER NOT NULL,
  snapshot_json TEXT NOT NULL, assessment_json TEXT, applied_id TEXT,
  PRIMARY KEY(audit_id, question_id)
);
CREATE TABLE IF NOT EXISTS question_audit_applications (
  id TEXT PRIMARY KEY, audit_id TEXT NOT NULL REFERENCES question_audits(id),
  actions_json TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, restored_at TEXT
);
"""


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def snapshot(connection, qid):
    question = connection.execute('SELECT * FROM questions WHERE id=?', (qid,)).fetchone()
    if question is None:
        return None
    links = [dict(row) for row in connection.execute(
        'SELECT * FROM candidates WHERE question_id=? ORDER BY id', (qid,))]
    return {"question": dict(question), "links": links}


def suggestion(assessment):
    return {"pass": "assess", "reject": "quarantine", "duplicate": "merge", "review": "assess"}[assessment['verdict']]


class GovernanceRepository(QualityQueue):
    def __init__(self, repository):
        self.repository = repository
        with self.connect() as conn:
            conn.executescript(SCHEMA + QUEUE_SCHEMA)
            for name,definition in [('auto_pass','INTEGER NOT NULL DEFAULT 0'),('incremental','INTEGER NOT NULL DEFAULT 0'),
                                    ('skipped_count','INTEGER NOT NULL DEFAULT 0')]:
                if name not in {r['name'] for r in conn.execute('PRAGMA table_info(question_audits)')}:
                    conn.execute(f'ALTER TABLE question_audits ADD COLUMN {name} {definition}')
            for name,definition in [('automatic','INTEGER NOT NULL DEFAULT 0'),('selection_id','TEXT'),
                                    ('checks_before_json','TEXT'),('checks_after_json','TEXT')]:
                if name not in {r['name'] for r in conn.execute('PRAGMA table_info(question_audit_applications)')}:
                    conn.execute(f'ALTER TABLE question_audit_applications ADD COLUMN {name} {definition}')
            if 'fingerprint' not in {r['name'] for r in conn.execute('PRAGMA table_info(question_audit_items)')}:
                conn.execute('ALTER TABLE question_audit_items ADD COLUMN fingerprint TEXT')

    @contextmanager
    def connect(self):
        with closing(self.repository._connect()) as connection:
            with connection:
                yield connection

    def create(self, question_ids=None, *, use_model=False, incremental=False, auto_pass=False):
        audit_id = uuid.uuid4().hex
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            active = [row['id'] for row in conn.execute(
                "SELECT id FROM questions WHERE review_status!='deleted' ORDER BY id")]
            ids = sorted(set(active if question_ids is None else question_ids))
            if not ids or len(ids) > 10000 or not set(ids).issubset(active):
                raise ValueError('请选择仍在题库中的 1–10000 道题目')
            # Freeze the comparison corpus as well as the selected records.
            corpus = {str(qid): snapshot(conn, qid) for qid in active}
            skipped=0
            if incremental:
                self.bootstrap_checks(conn)
                pending=[qid for qid in ids if not self.check_is_current(conn,qid,corpus[str(qid)])]
                skipped=len(ids)-len(pending)
                ids=pending
            conn.execute('INSERT INTO question_audits(id,use_model,corpus_json,incremental,auto_pass,skipped_count,status) VALUES(?,?,?,?,?,?,?)',
                         (audit_id,int(use_model),dump(corpus),int(incremental),int(auto_pass),skipped,'pending' if ids else 'ready'))
            conn.executemany('INSERT INTO question_audit_items(audit_id,question_id,snapshot_json,fingerprint) VALUES(?,?,?,?)',
                             [(audit_id, qid, dump(corpus[str(qid)]),self.fingerprint(corpus[str(qid)])) for qid in ids])
        return self.get(audit_id)

    def get(self, audit_id, *, offset=0, limit=50, verdict=None):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM question_audits WHERE id=?', (audit_id,)).fetchone()
            if row is None:
                raise LookupError('扫描任务不存在')
            result = {key: row[key] for key in ('id', 'status', 'use_model', 'model_calls', 'created_at', 'error',
                                               'auto_pass','incremental','skipped_count')}
            records = conn.execute('SELECT * FROM question_audit_items WHERE audit_id=? ORDER BY question_id',
                                   (audit_id,)).fetchall()
            result['total'] = len(records)
            result['processed'] = sum(item['assessment_json'] is not None for item in records)
            counts = {key: 0 for key in ('pass', 'review', 'reject', 'duplicate')}
            items = []
            for item in records:
                assessment = json.loads(item['assessment_json'] or 'null')
                if assessment:
                    counts[assessment['verdict']] += 1
                if verdict and (assessment or {}).get('verdict') != verdict:
                    continue
                saved = json.loads(item['snapshot_json'])
                q = saved['question']
                items.append({"question_id": item['question_id'], "title": q['title'],
                              "answer": q['answer'], "difficulty": q['difficulty'],
                              "difficulty_method": q['difficulty_method'], "assessment": assessment,
                              "suggested_action": suggestion(assessment) if assessment else None,
                              "applied_id": item['applied_id']})
            result.update(counts=counts, filtered_total=len(items), items=items[offset:offset+limit])
            result['applications'] = [dict(record) for record in conn.execute(
                'SELECT id,created_at,restored_at FROM question_audit_applications WHERE audit_id=? ORDER BY created_at DESC,id',
                (audit_id,))]
            return result

    def list(self):
        with self.connect() as conn:
            ids = [row['id'] for row in conn.execute('SELECT id FROM question_audits ORDER BY created_at DESC,rowid DESC LIMIT 20')]
        return [self.get(audit_id, limit=0) for audit_id in ids]

    def reserve(self, audit_id):
        now = datetime.now(timezone.utc)
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM question_audits WHERE id=?', (audit_id,)).fetchone()
            if row is None:
                raise LookupError('扫描任务不存在')
            if row['status'] == 'ready':
                return None
            if row['lease_until'] and row['lease_until'] > now.isoformat():
                raise ValueError('本任务正在扫描，请稍后刷新；中断的任务可在租约到期后继续')
            conn.execute("UPDATE question_audits SET status='scanning',lease_until=?,error=NULL WHERE id=?",
                         ((now + timedelta(minutes=15)).isoformat(), audit_id))
            return dict(row)

    def pending(self, audit_id, limit):
        with self.connect() as conn:
            return [(row['question_id'], json.loads(row['snapshot_json'])) for row in conn.execute(
                'SELECT * FROM question_audit_items WHERE audit_id=? AND assessment_json IS NULL ORDER BY question_id LIMIT ?',
                (audit_id, limit))]

    def charge_model(self, audit_id):
        with self.connect() as conn:
            count = conn.execute('UPDATE question_audits SET model_calls=model_calls+1 WHERE id=? AND model_calls<10',
                                 (audit_id,)).rowcount
            if not count:
                raise RuntimeError('本任务模型复核预算已用完')

    def save_result(self, audit_id, qid, assessment):
        with self.connect() as conn:
            changed=conn.execute('UPDATE question_audit_items SET assessment_json=? WHERE audit_id=? AND question_id=? AND assessment_json IS NULL',
                         (dump(assessment), audit_id, qid))
            if changed.rowcount:
                item=conn.execute('SELECT snapshot_json,fingerprint FROM question_audit_items WHERE audit_id=? AND question_id=?',(audit_id,qid)).fetchone()
                live=snapshot(conn,qid)
                if live and content_signature(live)==content_signature(json.loads(item['snapshot_json'])) and (
                        not item['fingerprint'] or item['fingerprint']==self.fingerprint(live)):
                    self.remember(conn,audit_id,qid,assessment)

    def auto_apply_passes(self,audit_id):
        with self.connect() as conn:
            run=conn.execute('SELECT auto_pass FROM question_audits WHERE id=?',(audit_id,)).fetchone()
            if not run or not run['auto_pass']:
                return
            ids=[row['question_id'] for row in conn.execute('''SELECT question_id FROM question_audit_items
                 WHERE audit_id=? AND assessment_json IS NOT NULL AND applied_id IS NULL
                   AND json_extract(assessment_json,'$.verdict')='pass' ''',(audit_id,))]
        for offset in range(0,len(ids),100):
            batch=[{'question_id':qid,'action':'assess'} for qid in ids[offset:offset+100]]
            try:
                self.apply(audit_id,batch,'确认应用',_automatic=True)
            except ValueError:
                for item in batch:
                    try:
                        self.apply(audit_id,[item],'确认应用',_automatic=True)
                    except ValueError:
                        # Concurrent user edits invalidate the preview; never overwrite them.
                        continue

    def release(self, audit_id, error=None):
        with self.connect() as conn:
            count = conn.execute('SELECT COUNT(*) FROM question_audit_items WHERE audit_id=? AND assessment_json IS NULL',
                                 (audit_id,)).fetchone()[0]
            conn.execute('UPDATE question_audits SET status=?,lease_until=NULL,error=? WHERE id=?',
                         ('pending' if count else 'ready', error, audit_id))

    def apply(self, audit_id, items, confirm, *, _automatic=False, _selection_id=None, _pass_only=False):
        if not items or len(items) > 100 or len({i['question_id'] for i in items}) != len(items):
            raise ValueError('每批请选择 1–100 道不同题目')
        destructive = any(i['action'] in ('quarantine', 'merge') for i in items)
        if confirm != ('确认隔离与合并' if destructive else '确认应用'):
            raise ValueError('请再次确认预览中的隔离与合并操作' if destructive else '请确认应用')
        application_id = uuid.uuid4().hex
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            run = conn.execute('SELECT * FROM question_audits WHERE id=?', (audit_id,)).fetchone()
            if run is None or (run['status'] != 'ready' and not (_automatic or _pass_only)):
                raise ValueError('请先完成扫描再应用结果')
            corpus = json.loads(run['corpus_json'])
            changes, before = [], {}
            destructive_ids = {i['question_id'] for i in items if i['action'] in ('quarantine', 'merge')}
            for item in items:
                qid, action = item['question_id'], item['action']
                row = conn.execute('SELECT * FROM question_audit_items WHERE audit_id=? AND question_id=?',
                                   (audit_id, qid)).fetchone()
                if row is None or row['applied_id'] or not row['assessment_json']:
                    raise ValueError('题目不在本报告中或已经应用，请刷新报告')
                assessment = json.loads(row['assessment_json'])
                if self.has_newer_check(conn,audit_id,qid):
                    raise ValueError('已有更新的检查或处理决定，请刷新报告')
                if (_automatic or _pass_only) and (action!='assess' or assessment['verdict']!='pass'):
                    raise ValueError('仅通过项允许自动保存')
                saved = json.loads(row['snapshot_json'])
                live=snapshot(conn,qid)
                expected=json.loads(row['snapshot_json'])
                if (live and expected['question'].get('difficulty')=='unknown'
                        and not expected['question'].get('difficulty_method')
                        and live['question'].get('difficulty_method')=='rules-v1'):
                    # Startup fills only missing rule difficulty, not a user edit or quality decision.
                    for key in ('difficulty','difficulty_reason','difficulty_confidence','difficulty_method'):
                        expected['question'][key]=live['question'][key]
                if live != expected:
                    raise ValueError(f'题目 #{qid} 在扫描后已被修改，请重新扫描')
                if not self.check_is_current(conn,qid,saved) or (
                        row['fingerprint'] and row['fingerprint']!=self.fingerprint(saved)):
                    raise ValueError('检查规则或来源配置已变化，请重新检查')
                before[str(qid)] = live
                target = assessment['duplicate_of'] if action == 'merge' else None
                if action == 'quarantine' and assessment['verdict'] != 'reject':
                    raise ValueError('仅明确拦截的题目可按报告隔离')
                if action == 'merge':
                    if assessment['verdict'] != 'duplicate' or not target or target >= qid or target in destructive_ids:
                        raise ValueError('仅可合并到仍然保留的已确认重复题')
                    actual=snapshot(conn,target)
                    if not self.merge_target_is_current(conn,audit_id,target,corpus=corpus,actual=actual):
                        raise ValueError('合并目标题目已发生变化，请重新扫描')
                    before[str(target)] = actual
                if action not in ('assess', 'keep', 'quarantine', 'merge'):
                    raise ValueError('不支持的处理动作')
                changes.append((qid, action, target, assessment))
            checks_before={qid:dict(row) if (row:=conn.execute('SELECT * FROM question_quality_checks WHERE question_id=?',
                          (int(qid),)).fetchone()) else None for qid in before}
            for qid, action, target, assessment in changes:
                if action != 'keep':
                    conn.execute('UPDATE questions SET assessment_json=? WHERE id=?', (dump(assessment), qid))
                    if action == 'assess':
                        level = assessment['difficulty']
                        conn.execute("""UPDATE questions SET difficulty=?,difficulty_reason=?,difficulty_confidence=?,
                                     difficulty_method=? WHERE id=? AND COALESCE(difficulty_method,'')!='manual'""",
                                     (level['level'],level['reason'],level['confidence'],level['method'],qid))
                    if action in ('quarantine', 'merge'):
                        conn.execute("UPDATE questions SET review_status='deleted' WHERE id=?", (qid,))
                    if action == 'merge':
                        conn.execute("UPDATE candidates SET question_id=?,status='merged' WHERE question_id=?", (target, qid))
                        source = before[str(qid)]['question']
                        # Never replace an existing answer, manual classification or difficulty.
                        conn.execute('''UPDATE questions SET answer=?,answer_status=?,source_answer_raw=?
                                     WHERE id=? AND answer IS NULL AND source_answer_raw IS NULL''',
                                     (source['answer'],source['answer_status'],source['source_answer_raw'],target))
                conn.execute('UPDATE question_audit_items SET applied_id=? WHERE audit_id=? AND question_id=?',
                             (application_id,audit_id,qid))
                self.remember(conn,audit_id,qid,assessment,resolved=True)
                if target:
                    # Source consolidation is an intentional change, not a reason to repeat the target's check.
                    receipt=conn.execute('SELECT * FROM question_quality_checks WHERE question_id=?',(target,)).fetchone()
                    if receipt:
                        conn.execute('UPDATE question_quality_checks SET fingerprint=? WHERE question_id=?',
                                     (self.fingerprint(snapshot(conn,target)),target))
            after = {qid: snapshot(conn, int(qid)) for qid in before}
            checks_after={qid:dict(row) if (row:=conn.execute('SELECT * FROM question_quality_checks WHERE question_id=?',
                          (int(qid),)).fetchone()) else None for qid in before}
            conn.execute('''INSERT INTO question_audit_applications(id,audit_id,actions_json,before_json,after_json,
                            automatic,selection_id,checks_before_json,checks_after_json) VALUES(?,?,?,?,?,?,?,?,?)''',
                         (application_id,audit_id,dump(items),dump(before),dump(after),int(_automatic),_selection_id,
                          dump(checks_before),dump(checks_after)))
        return {"application_id": application_id, "updated": len(items)}

    def restore(self, application_id, confirm):
        if confirm != '确认恢复':
            raise ValueError('请确认恢复')
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM question_audit_applications WHERE id=? AND restored_at IS NULL',
                               (application_id,)).fetchone()
            if row is None:
                raise ValueError('应用记录不存在或已经恢复')
            before, after = json.loads(row['before_json']), json.loads(row['after_json'])
            if any(snapshot(conn, int(qid)) != saved for qid, saved in after.items()):
                raise ValueError('应用后题目或来源已被修改，不能覆盖新改动；请重新核对')
            if row['checks_after_json']:
                for qid,saved in json.loads(row['checks_after_json']).items():
                    current=conn.execute('SELECT * FROM question_quality_checks WHERE question_id=?',(int(qid),)).fetchone()
                    if (dict(current) if current else None)!=saved:
                        raise ValueError('应用后题目已重新检查或处理，不能覆盖新决定')
            for saved in before.values():
                q = saved['question']
                columns = [col for col in q if col != 'id']
                conn.execute('UPDATE questions SET '+','.join(f'{col}=?' for col in columns)+' WHERE id=?',
                             [q[col] for col in columns]+[q['id']])
            for saved in before.values():
                for link in saved['links']:
                    conn.execute('UPDATE candidates SET question_id=?,status=? WHERE id=?',
                                 (link['question_id'],link['status'],link['id']))
            conn.execute('UPDATE question_audit_applications SET restored_at=CURRENT_TIMESTAMP WHERE id=?', (application_id,))
            conn.execute('UPDATE question_audit_items SET applied_id=NULL WHERE applied_id=?', (application_id,))
            if row['checks_before_json']:
                for qid,saved in json.loads(row['checks_before_json']).items():
                    conn.execute('DELETE FROM question_quality_checks WHERE question_id=?',(int(qid),))
                    if saved:
                        conn.execute('''INSERT INTO question_quality_checks(question_id,fingerprint,rules_version,audit_id,verdict,resolved)
                                        VALUES(?,?,?,?,?,?)''',[saved[key] for key in ('question_id','fingerprint','rules_version','audit_id','verdict','resolved')])
            else:
                for item in json.loads(row['actions_json']):
                    check=conn.execute('SELECT assessment_json FROM question_audit_items WHERE audit_id=? AND question_id=?',
                                       (row['audit_id'],item['question_id'])).fetchone()
                    self.remember(conn,row['audit_id'],item['question_id'],json.loads(check['assessment_json']),resolved=False)
        return {"restored": len(json.loads(row['actions_json']))}
