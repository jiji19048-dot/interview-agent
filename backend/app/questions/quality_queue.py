"""Incremental check receipts and frozen selections independent of pagination."""

import hashlib
import json
import uuid

from app.processing.quality import VERSION


QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS question_quality_checks (
 question_id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, rules_version TEXT NOT NULL,
 audit_id TEXT NOT NULL, verdict TEXT NOT NULL, resolved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS question_quality_selections (
 id TEXT PRIMARY KEY, items_json TEXT NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,
 updated INTEGER NOT NULL DEFAULT 0, conflicts INTEGER NOT NULL DEFAULT 0,
 applications_json TEXT NOT NULL DEFAULT '[]', lease_until TEXT
);
"""


def content_signature(saved):
    q=saved['question']
    values={key:q.get(key) for key in ('id','title','category','tags_json','answer','answer_status','source_answer_raw','review_status')}
    if q.get('difficulty_method')=='manual':
        values['manual_difficulty']=[q.get(key) for key in ('difficulty','difficulty_reason','difficulty_method')]
    values['links']=[{key:link.get(key) for key in ('id','normalized_text','source_body','source_context',
                         'source_config_id','source_answer','evidence_confidence')} for link in saved['links']]
    return hashlib.sha256(json.dumps(values,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


class QualityQueue:
    def fingerprint(self,saved):
        contexts=[]
        for link in saved['links']:
            sid=link.get('source_config_id')
            if sid:
                source=self.repository.get_source_record(sid) or {}
                contexts.append([sid,*[source.get(key) for key in ('platform','keywords','discovery_query','topic')]])
        return content_signature(saved)+':'+hashlib.sha256(json.dumps(contexts,sort_keys=True).encode()).hexdigest()

    def remember(self,conn,audit_id,qid,assessment,*,resolved=False):
        from app.questions.governance import snapshot
        saved=snapshot(conn,qid)
        if saved is not None and not self.has_newer_check(conn,audit_id,qid):
            conn.execute('''INSERT OR REPLACE INTO question_quality_checks
                (question_id,fingerprint,rules_version,audit_id,verdict,resolved) VALUES(?,?,?,?,?,?)''',
                (qid,self.fingerprint(saved),VERSION,audit_id,assessment['verdict'],int(resolved)))

    def has_newer_check(self,conn,audit_id,qid):
        return conn.execute('''SELECT 1 FROM question_quality_checks c
            JOIN question_audits current ON current.id=c.audit_id
            JOIN question_audits incoming ON incoming.id=?
            WHERE c.question_id=? AND current.rowid>incoming.rowid''',
            (audit_id,qid)).fetchone() is not None

    def bootstrap_checks(self,conn):
        from app.questions.governance import snapshot
        # Only initialise missing receipts; explicit decisions and undo must not be overwritten.
        rows=conn.execute('''SELECT i.*,a.rowid AS audit_order FROM question_audit_items i
                            JOIN question_audits a ON a.id=i.audit_id
                            WHERE i.assessment_json IS NOT NULL
                            AND NOT EXISTS (SELECT 1 FROM question_quality_checks c WHERE c.question_id=i.question_id)
                            ORDER BY a.rowid DESC''').fetchall()
        seen=set()
        for row in rows:
            qid=row['question_id']
            if qid in seen:
                continue
            seen.add(qid)
            live=snapshot(conn,qid)
            if not live or live['question']['review_status']=='deleted':
                continue
            if content_signature(live)!=content_signature(json.loads(row['snapshot_json'])):
                continue
            if not row['fingerprint'] and any(link.get('source_config_id') for link in live['links']):
                # Older reports did not freeze source configuration; do not certify unknown evidence.
                continue
            if row['fingerprint'] and row['fingerprint']!=self.fingerprint(live):
                continue
            assessment=json.loads(row['assessment_json'])
            if assessment.get('version')!=VERSION:
                continue
            self.remember(conn,row['audit_id'],qid,assessment,resolved=bool(row['applied_id']))

    def merge_target_is_current(self,conn,audit_id,target,*,corpus=None,actual=None):
        from app.questions.governance import snapshot
        actual=actual or snapshot(conn,target)
        if not actual or actual['question']['review_status']=='deleted':
            return False
        if corpus is None:
            run=conn.execute('SELECT corpus_json FROM question_audits WHERE id=?',(audit_id,)).fetchone()
            corpus=json.loads(run['corpus_json']) if run else {}
        expected=corpus.get(str(target))
        if expected and content_signature(actual)==content_signature(expected):
            return True
        # Trust only the latest committed target snapshot from a real merge in this audit.
        for previous in conn.execute('''SELECT after_json,actions_json FROM question_audit_applications
                WHERE audit_id=? AND restored_at IS NULL ORDER BY rowid DESC''',(audit_id,)):
            merged=json.loads(previous['after_json']).get(str(target))
            if merged:
                merges=[action['question_id'] for action in json.loads(previous['actions_json']) if action['action']=='merge']
                valid=any(conn.execute('''SELECT 1 FROM question_audit_items WHERE audit_id=?
                    AND question_id=? AND json_extract(assessment_json,'$.duplicate_of')=?''',
                    (audit_id,source,target)).fetchone() for source in merges)
                return bool(valid and merged==actual)
        return False

    def check_is_current(self,conn,qid,saved):
        row=conn.execute('SELECT * FROM question_quality_checks WHERE question_id=?',(qid,)).fetchone()
        if row and row['verdict']=='duplicate' and not row['resolved']:
            item=conn.execute('''SELECT json_extract(assessment_json,'$.duplicate_of') AS target FROM question_audit_items
                WHERE audit_id=? AND question_id=?''',(row['audit_id'],qid)).fetchone()
            if not item or not self.merge_target_is_current(conn,row['audit_id'],item['target']):
                return False
        return bool(row and row['rules_version']==VERSION and row['fingerprint']==self.fingerprint(saved))

    def overview(self,*,offset=0,limit=50,verdict='issues'):
        from app.questions.governance import snapshot, suggestion
        with self.connect() as conn:
            self.bootstrap_checks(conn)
            ids=[r['id'] for r in conn.execute("SELECT id FROM questions WHERE review_status!='deleted' ORDER BY id")]
            counts={'total':len(ids),'checked':0,'passed':0,'pending':0,'needs_scan':0,'legacy_pass':0,
                    'reject':0,'duplicate':0,'review':0,'resolved':0}
            items=[]
            for qid in ids:
                saved=snapshot(conn,qid)
                if not self.check_is_current(conn,qid,saved):
                    counts['needs_scan']+=1
                    continue
                receipt=conn.execute('SELECT * FROM question_quality_checks WHERE question_id=?',(qid,)).fetchone()
                counts['checked']+=1
                kind=receipt['verdict']
                if kind=='pass':
                    counts['passed']+=1
                    counts['legacy_pass']+=not receipt['resolved']
                elif not receipt['resolved']:
                    counts['pending']+=1
                    counts[kind]+=1
                if receipt['resolved']:
                    counts['resolved']+=1
                    continue
                if verdict=='issues' and kind=='pass' or verdict!='issues' and verdict!=kind:
                    continue
                row=conn.execute('SELECT * FROM question_audit_items WHERE audit_id=? AND question_id=?',
                                 (receipt['audit_id'],qid)).fetchone()
                if not row:
                    continue
                a=json.loads(row['assessment_json'])
                q=saved['question']
                target=snapshot(conn,a['duplicate_of']) if a.get('duplicate_of') else None
                items.append({'audit_id':receipt['audit_id'],'question_id':qid,'title':q['title'],
                              'answer':q['answer'],'assessment':a,'suggested_action':suggestion(a),
                              'duplicate_target':{'id':target['question']['id'],'title':target['question']['title'],
                                                  'answer':target['question']['answer']} if target else None})
            active=conn.execute("SELECT id FROM question_audits WHERE status!='ready' ORDER BY rowid DESC LIMIT 1").fetchone()
            return {'counts':counts,'items':items[offset:offset+limit],'filtered_total':len(items),
                    'active_audit_id':active['id'] if active else None}

    def create_selection(self,*,verdict='issues',action='suggested',question_ids=None,exclude_question_ids=None):
        report=self.overview(verdict='pass' if action=='pass' else verdict,limit=10000)
        wanted=set(question_ids) if question_ids is not None else None
        excluded=set(exclude_question_ids or [])
        items=[]
        for item in report['items']:
            if item['question_id'] in excluded or wanted is not None and item['question_id'] not in wanted:
                continue
            choice='assess' if action=='pass' else 'keep' if action=='keep' else item['suggested_action']
            # Uncertain findings require a human decision, never automatically mark them as passed.
            if action=='suggested' and item['assessment']['verdict']=='review':
                continue
            items.append({'audit_id':item['audit_id'],'question_id':item['question_id'],'action':choice})
        selection_id=uuid.uuid4().hex
        destructive=sum(i['action'] in {'quarantine','merge'} for i in items)
        with self.connect() as conn:
            conn.execute('INSERT INTO question_quality_selections(id,items_json) VALUES(?,?)',
                         (selection_id,json.dumps(items)))
        return {'id':selection_id,'count':len(items),'destructive':destructive,
                'actions':{name:sum(i['action']==name for i in items) for name in ('assess','keep','quarantine','merge')}}

    def apply_selection(self,selection_id,confirm):
        from datetime import datetime,timedelta,timezone
        if confirm!='确认处理问题':
            raise ValueError('请确认本次选择的处理范围和操作')
        now=datetime.now(timezone.utc)
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row=conn.execute('SELECT * FROM question_quality_selections WHERE id=?',(selection_id,)).fetchone()
            if row is None:
                raise LookupError('批量处理任务不存在')
            if row['lease_until'] and row['lease_until']>now.isoformat():
                raise ValueError('本批正在处理，请稍后继续')
            conn.execute('UPDATE question_quality_selections SET lease_until=? WHERE id=?',
                         ((now+timedelta(minutes=2)).isoformat(),selection_id))
        items=json.loads(row['items_json'])
        cursor,updated,conflicts=row['cursor'],row['updated'],row['conflicts']
        applications=json.loads(row['applications_json'])
        try:
            batch=items[cursor:cursor+100]
            grouped={}
            for item in batch:
                grouped.setdefault(item['audit_id'],[]).append(item)
            completed={}
            for audit_id,group in grouped.items():
                with self.connect() as conn:
                    for item in group:
                        prior=conn.execute('''SELECT a.id,a.selection_id FROM question_audit_items i
                            JOIN question_audit_applications a ON a.id=i.applied_id
                            WHERE i.audit_id=? AND i.question_id=?''',
                            (audit_id,item['question_id'])).fetchone()
                        if prior and prior['selection_id']==selection_id:
                            completed[item['question_id']]=prior['id']
                remaining=[item for item in group if item['question_id'] not in completed]
                def execute(entries):
                    destructive=any(item['action'] in {'quarantine','merge'} for item in entries)
                    result=self.apply(audit_id,[{'question_id':i['question_id'],'action':i['action']} for i in entries],
                        '确认隔离与合并' if destructive else '确认应用',_selection_id=selection_id,
                        _pass_only=all(i['action']=='assess' for i in entries))
                    for item in entries:
                        completed[item['question_id']]=result['application_id']
                if remaining:
                    try:
                        execute(remaining)
                    except ValueError:
                        # One stale row must not prevent unrelated rows from being processed.
                        for item in remaining:
                            try:
                                execute([item])
                            except ValueError:
                                completed[item['question_id']]=None
            for item in batch:
                application_id=completed[item['question_id']]
                updated+=bool(application_id)
                conflicts+=not bool(application_id)
                if application_id and application_id not in applications:
                    applications.append(application_id)
                cursor+=1
                with self.connect() as conn:
                    conn.execute('''UPDATE question_quality_selections SET cursor=?,updated=?,conflicts=?,applications_json=? WHERE id=?''',
                                 (cursor,updated,conflicts,json.dumps(applications),selection_id))
        finally:
            with self.connect() as conn:
                conn.execute('UPDATE question_quality_selections SET lease_until=NULL WHERE id=?',(selection_id,))
        return {'id':selection_id,'done':cursor>=len(items),'processed':cursor,'total':len(items),
                'updated':updated,'conflicts':conflicts,'application_ids':applications}

    def activity(self):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute('''SELECT id,audit_id,created_at,restored_at,automatic,
                   json_array_length(actions_json) AS count FROM question_audit_applications ORDER BY rowid DESC LIMIT 30''')]
