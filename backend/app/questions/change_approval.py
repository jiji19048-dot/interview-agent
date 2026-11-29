"""Single-question human approvals and local atomic business receipts.

This service is a host API, never an agent tool. Approval grants no arbitrary
SQL/callback authority. Snapshots contain protected local preview data; audit
events contain only identifiers/hashes, never answer bodies or model keys.
"""
from contextlib import contextmanager
import hashlib
import json
import time
from uuid import uuid4


def encode(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


class QuestionChangeApproval:
    def __init__(self,repo,*,clock=time.time):
        self.repo=repo;self.clock=clock;self._initialized=False

    def initialize(self):
        if self._initialized:return
        with self.repo._connect() as db:
            db.executescript('''
              CREATE TABLE IF NOT EXISTS question_change_requests (
                id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
                question_id INTEGER NOT NULL, action TEXT NOT NULL,
                params_json TEXT NOT NULL, fingerprint TEXT NOT NULL,
                preview_json TEXT NOT NULL, scope_hash TEXT NOT NULL,
                status TEXT NOT NULL, actor TEXT NOT NULL,
                trace_id TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
                decision_json TEXT, receipt_json TEXT);
              CREATE TABLE IF NOT EXISTS question_change_audit (
                event_id TEXT PRIMARY KEY, approval_id TEXT NOT NULL,
                trace_id TEXT NOT NULL, kind TEXT NOT NULL, actor TEXT NOT NULL,
                scope_hash TEXT NOT NULL, created_at REAL NOT NULL);
            ''')
        self._initialized=True

    @contextmanager
    def tx(self):
        self.initialize()
        db=self.repo._connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:db.rollback();raise
        finally:db.close()

    @staticmethod
    def params(action,data):
        if action=='delete':
            if data:raise ValueError('删除请求不接受答案参数')
            return {}
        if action!='answer_overwrite' or set(data)!={'text','status'}:
            raise ValueError('不支持的题目修改动作或参数')
        if not isinstance(data['text'],str) or not data['text'].strip() or len(data['text'])>50000:
            raise ValueError('答案长度应为1至50000字符')
        if data['status']!='reviewed':raise ValueError('人工答案保存必须标记为reviewed')
        return {'text':data['text'],'status':'reviewed'}

    @staticmethod
    def _row(db,key):
        row=db.execute('SELECT * FROM question_change_requests WHERE id=?',(key,)).fetchone()
        if row is None:raise LookupError('审批请求不存在')
        return dict(row)

    @staticmethod
    def _question(db,qid):
        row=db.execute("SELECT * FROM questions WHERE id=? AND review_status!='deleted'",(qid,)).fetchone()
        if row is None:raise LookupError('题目不存在或已删除')
        return dict(row)

    def _audit(self,db,row,kind):
        db.execute('INSERT INTO question_change_audit VALUES (?,?,?,?,?,?,?)',
            (uuid4().hex,row['id'],row['trace_id'],kind,'local_user',row['scope_hash'],self.clock()))

    def _expire(self,db,row):
        if row['status'] in {'pending','approved'} and self.clock()>=row['expires_at']:
            db.execute("UPDATE question_change_requests SET status='expired' WHERE id=?",(row['id'],))
            row['status']='expired';self._audit(db,row,'expired')
        return row

    @staticmethod
    def view(row):
        return {key:row[key] for key in ('id','question_id','action','scope_hash','status','trace_id','created_at','expires_at')} | {
            'preview':json.loads(row['preview_json']),
            'receipt':json.loads(row['receipt_json']) if row['receipt_json'] else None}

    def preview(self,qid,action,params,*,request_id):
        params=self.params(action,params)
        if not isinstance(request_id,str) or not 1<=len(request_id)<=100:raise ValueError('请求标识无效')
        with self.tx() as db:
            old=db.execute('SELECT * FROM question_change_requests WHERE request_id=?',(request_id,)).fetchone()
            if old:
                row=dict(old)
                if (row['question_id'],row['action'],row['params_json'])!=(qid,action,encode(params)):
                    raise ValueError('同一请求标识的审批范围发生变化')
                return self.view(self._expire(db,row))
            question=self._question(db,qid)
            fingerprint=digest(question);now=self.clock();key=uuid4().hex
            preview={'title':question['title'],'question_id':qid,
                'old_answer':question['answer'] or '',
                'new_answer':params.get('text'),
                'effect':'题目从题库与检索中移除，原始采集记录和历史答题快照保留。' if action=='delete' else '将保存为人工核对答案，替换当前答案。'}
            scope=digest({'question_id':qid,'action':action,'params':params,'fingerprint':fingerprint,'expires_at':now+1800})
            db.execute('''INSERT INTO question_change_requests
                (id,request_id,question_id,action,params_json,fingerprint,preview_json,scope_hash,status,actor,trace_id,created_at,expires_at)
                VALUES (?,?,?,?,?,?,?,?,'pending','local_user',?,?,?)''',
                (key,request_id,qid,action,encode(params),fingerprint,encode(preview),scope,uuid4().hex,now,now+1800))
            row=self._row(db,key);self._audit(db,row,'requested')
            return self.view(row)

    def get(self,key):
        with self.tx() as db:return self.view(self._expire(db,self._row(db,key)))

    def decide(self,key,decision,scope_hash,*,request_id):
        if decision not in {'approve','deny'}:raise ValueError('不支持的审批决定')
        with self.tx() as db:
            row=self._expire(db,self._row(db,key))
            if row['scope_hash']!=scope_hash:raise ValueError('审批范围已变化，请重新预览')
            proposed={'decision':decision,'scope_hash':scope_hash,'request_id':request_id,'actor':'local_user'}
            if row['decision_json']:
                if json.loads(row['decision_json'])!=proposed:raise ValueError('该请求已有不同审批决定')
                return self.view(row)
            if row['status']!='pending':raise ValueError('审批已过期、撤销或不再等待确认')
            # Decisions bind a current resource; applying rechecks it again.
            if digest(self._question(db,row['question_id']))!=row['fingerprint']:
                raise ValueError('题目已发生变化，请重新预览')
            status='approved' if decision=='approve' else 'denied'
            db.execute('UPDATE question_change_requests SET status=?,decision_json=? WHERE id=?',(status,encode(proposed),key))
            row['status']=status;self._audit(db,row,status)
            return self.view(row)

    def revoke(self,key):
        with self.tx() as db:
            row=self._expire(db,self._row(db,key))
            if row['status'] in {'revoked','expired','denied'}:return self.view(row)
            if row['status'] not in {'pending','approved'}:raise ValueError('审批已结束；已执行的修改不能撤销为未执行')
            db.execute("UPDATE question_change_requests SET status='revoked' WHERE id=?",(key,))
            row['status']='revoked';self._audit(db,row,'revoked');return self.view(row)

    def apply(self,key,qid,action,params):
        params=self.params(action,params)
        with self.tx() as db:
            row=self._expire(db,self._row(db,key))
            if (row['question_id'],row['action'],row['params_json'])!=(qid,action,encode(params)):
                raise ValueError('审批不覆盖当前题目、动作或答案内容')
            if row['status']=='applied':return json.loads(row['receipt_json'])
            if row['status']!='approved':raise ValueError('请先预览并明确批准这次修改')
            question=self._question(db,qid)
            if digest(question)!=row['fingerprint']:raise ValueError('题目已变化，旧审批不能执行，请重新预览')
            if action=='delete':
                db.execute("UPDATE questions SET review_status='deleted' WHERE id=?",(qid,))
                receipt={'deleted':True}
            else:
                db.execute('''UPDATE questions SET answer=?,answer_status='reviewed',answer_error=NULL,
                              answer_retry_after=NULL WHERE id=?''',(params['text'],qid))
                receipt={'updated':True}
            db.execute("UPDATE question_change_requests SET status='applied',receipt_json=? WHERE id=?",(encode(receipt),key))
            self._audit(db,row,'applied')
            return receipt
