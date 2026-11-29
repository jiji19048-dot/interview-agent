"""Frozen-list approval for destructive question batch operations."""
import hashlib
import json
import time
from uuid import uuid4


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


class BatchQuestionApproval:
    def __init__(self, repo, *, clock=time.time):
        self.repo, self.clock = repo, clock
        with repo._connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS question_batch_change_requests (
                id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, action TEXT NOT NULL,
                items_json TEXT NOT NULL, fingerprint TEXT NOT NULL, scope_hash TEXT NOT NULL,
                status TEXT NOT NULL, trace_id TEXT NOT NULL, created_at REAL NOT NULL,
                expires_at REAL NOT NULL, decision_json TEXT, receipt_json TEXT)''')

    @staticmethod
    def _validate_items(action, items):
        if action not in {'delete', 'merge'} or not isinstance(items, list) or not items or len(items) > 100:
            raise ValueError('批量变更范围无效')
        if action == 'delete':
            if any(type(item) is not int or item < 1 for item in items) or len(set(items)) != len(items):
                raise ValueError('删除清单必须是不重复的题目 ID')
            return [{'question_id': item} for item in items]
        normalized=[]
        for item in items:
            if not isinstance(item, dict) or set(item) != {'candidate_id','question_id'}:
                raise ValueError('合并清单必须包含 candidate_id 和 question_id')
            if any(type(item[key]) is not int or item[key] < 1 for key in item):
                raise ValueError('合并清单 ID 无效')
            normalized.append({'candidate_id':item['candidate_id'],'question_id':item['question_id']})
        if len({item['candidate_id'] for item in normalized}) != len(normalized):
            raise ValueError('合并清单不能重复候选')
        return normalized

    def _snapshot(self, db, action, items):
        snapshot=[]
        if action == 'delete':
            for item in items:
                row=db.execute("SELECT id,title,review_status,answer,category_id,difficulty FROM questions WHERE id=? AND review_status!='deleted'",
                               (item['question_id'],)).fetchone()
                if row is None: raise LookupError('题目不存在或已删除')
                snapshot.append(dict(row))
        else:
            for item in items:
                candidate=db.execute("SELECT id,status,question_id,normalized_text,source_answer,answer_draft FROM candidates WHERE id=?",
                                     (item['candidate_id'],)).fetchone()
                question=db.execute("SELECT id,review_status,title,answer,answer_status FROM questions WHERE id=? AND review_status!='deleted'",
                                    (item['question_id'],)).fetchone()
                if candidate is None or candidate['status'] != 'pending' or question is None:
                    raise LookupError('候选或目标题目不存在、已处理或已删除')
                snapshot.append({'candidate':dict(candidate),'question':dict(question)})
        return snapshot

    def preview(self, action, items, *, request_id):
        items=self._validate_items(action, items)
        if not isinstance(request_id,str) or not 1 <= len(request_id) <= 100: raise ValueError('请求标识无效')
        with self.repo._connect() as db:
            old=db.execute('SELECT * FROM question_batch_change_requests WHERE request_id=?',(request_id,)).fetchone()
            encoded=_json(items)
            if old:
                if (old['action'],old['items_json']) != (action,encoded): raise ValueError('同一请求标识的审批范围发生变化')
                return self.get(old['id'])
            snapshot=self._snapshot(db,action,items); now=self.clock()
            fingerprint=_hash(snapshot); scope=_hash({'action':action,'items':items,'fingerprint':fingerprint,'expires_at':now+1800})
            key=uuid4().hex
            db.execute('''INSERT INTO question_batch_change_requests
                VALUES (?,?,?,?,?,?, 'pending',?,?,?,NULL,NULL)''',
                (key,request_id,action,encoded,fingerprint,scope,uuid4().hex,now,now+1800))
        return self.get(key)

    def _row(self, db, key):
        row=db.execute('SELECT * FROM question_batch_change_requests WHERE id=?',(key,)).fetchone()
        if row is None: raise LookupError('批量审批请求不存在')
        return dict(row)

    def _view(self,row):
        return {key:row[key] for key in ('id','request_id','action','scope_hash','status','created_at','expires_at')} | {
            'items':json.loads(row['items_json']), 'receipt':json.loads(row['receipt_json']) if row['receipt_json'] else None}

    def get(self,key):
        with self.repo._connect() as db:
            row=self._row(db,key)
            if row['status']=='pending' and self.clock() >= row['expires_at']:
                db.execute("UPDATE question_batch_change_requests SET status='expired' WHERE id=?",(key,)); row['status']='expired'
            return self._view(row)

    def decide(self,key,decision,scope_hash,*,request_id):
        if decision not in {'approve','deny'}: raise ValueError('审批决定无效')
        with self.repo._connect() as db:
            db.execute('BEGIN IMMEDIATE'); row=self._row(db,key)
            if row['scope_hash'] != scope_hash: raise ValueError('审批范围已变化，请重新预览')
            if row['status'] != 'pending': raise ValueError('审批已结束或过期')
            current=self._snapshot(db,row['action'],json.loads(row['items_json']))
            if _hash(current) != row['fingerprint']: raise ValueError('对象清单或版本已变化，请重新预览')
            db.execute("UPDATE question_batch_change_requests SET status=?,decision_json=? WHERE id=?",
                       ('approved' if decision=='approve' else 'denied',_json({'decision':decision,'request_id':request_id}),key))
            return self._view(self._row(db,key))

    def apply(self,key):
        with self.repo._connect() as db:
            db.execute('BEGIN IMMEDIATE'); row=self._row(db,key)
            if row['status']=='applied': return json.loads(row['receipt_json'])
            if row['status'] != 'approved': raise ValueError('请先批准批量变更')
            items=json.loads(row['items_json'])
            try:
                snapshot=self._snapshot(db,row['action'],items)
            except LookupError:
                raise ValueError('对象清单或版本已变化，请重新预览') from None
            if _hash(snapshot) != row['fingerprint']: raise ValueError('对象清单或版本已变化，请重新预览')
            if row['action']=='delete':
                changed=0
                for item in items:
                    changed += db.execute("UPDATE questions SET review_status='deleted' WHERE id=? AND review_status!='deleted'",(item['question_id'],)).rowcount
                receipt={'deleted':changed}
            else:
                merged=0
                for item in items:
                    candidate=db.execute("SELECT source_answer FROM candidates WHERE id=? AND status='pending'",(item['candidate_id'],)).fetchone()
                    if candidate is None: raise ValueError('候选在执行前已发生变化')
                    db.execute("UPDATE candidates SET status='merged',question_id=? WHERE id=? AND status='pending'",(item['question_id'],item['candidate_id']))
                    if candidate['source_answer']:
                        db.execute("UPDATE questions SET answer=?,answer_status='source_original',source_answer_raw=?,answer_error=NULL WHERE id=? AND review_status!='deleted' AND (answer_status IS NULL OR answer_status='ai_draft')",
                                   (candidate['source_answer'],candidate['source_answer'],item['question_id']))
                    merged+=1
                receipt={'merged':merged}
            db.execute("UPDATE question_batch_change_requests SET status='applied',receipt_json=? WHERE id=?",(_json(receipt),key))
            return receipt
