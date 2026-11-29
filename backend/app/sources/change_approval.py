"""Human approval for archiving a source configuration."""
import hashlib,json,time
from contextlib import contextmanager
from uuid import uuid4

def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

class SourceChangeApproval:
    def __init__(self,repo,clock=time.time):self.repo=repo;self.clock=clock;self.ready=False
    def init(self):
        if self.ready:return
        with self.repo._connect() as db:db.executescript('''
          CREATE TABLE IF NOT EXISTS source_change_requests(
            id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, source_id INTEGER NOT NULL,
            fingerprint TEXT NOT NULL, scope_hash TEXT NOT NULL, status TEXT NOT NULL,
            created_at REAL NOT NULL, expires_at REAL NOT NULL, decision_json TEXT, receipt_json TEXT);
          CREATE TABLE IF NOT EXISTS source_change_audit(
            event_id TEXT PRIMARY KEY, approval_id TEXT NOT NULL, kind TEXT NOT NULL,
            scope_hash TEXT NOT NULL, actor TEXT NOT NULL, created_at REAL NOT NULL);''')
        self.ready=True
    @contextmanager
    def tx(self):
        self.init();db=self.repo._connect()
        try:db.execute('BEGIN IMMEDIATE');yield db;db.commit()
        except BaseException:db.rollback();raise
        finally:db.close()
    def _source(self,db,sid):
        row=db.execute('SELECT * FROM source_configs WHERE id=? AND archived=0',(sid,)).fetchone()
        if not row:raise LookupError('采集来源不存在或已归档')
        return dict(row)
    def _row(self,db,key):
        row=db.execute('SELECT * FROM source_change_requests WHERE id=?',(key,)).fetchone()
        if not row:raise LookupError('来源审批不存在')
        return dict(row)
    def _audit(self,db,row,kind):db.execute('INSERT INTO source_change_audit VALUES (?,?,?,?,?,?)',(uuid4().hex,row['id'],kind,row['scope_hash'],'local_user',self.clock()))
    def _expire(self,db,row):
        if row['status'] in {'pending','approved'} and self.clock()>=row['expires_at']:
            db.execute("UPDATE source_change_requests SET status='expired' WHERE id=?",(row['id'],));row['status']='expired';self._audit(db,row,'expired')
        return row
    def view(self,row):return {'id':row['id'],'source_id':row['source_id'],'scope_hash':row['scope_hash'],'status':row['status'],'created_at':row['created_at'],'expires_at':row['expires_at'],'receipt':json.loads(row['receipt_json']) if row['receipt_json'] else None}
    def preview(self,sid,*,request_id):
        if not isinstance(request_id,str) or not request_id:raise ValueError('请求标识无效')
        with self.tx() as db:
            old=db.execute('SELECT * FROM source_change_requests WHERE request_id=?',(request_id,)).fetchone()
            source=self._source(db,sid);fp=digest(source);now=self.clock()
            if old:
                row=dict(old)
                if row['source_id']!=sid or row['fingerprint']!=fp:raise ValueError('同一请求来源已变化')
                return self.view(self._expire(db,row))
            scope=digest({'source_id':sid,'fingerprint':fp,'action':'archive','expires_at':now+1800});key=uuid4().hex
            db.execute('''INSERT INTO source_change_requests(id,request_id,source_id,fingerprint,scope_hash,status,created_at,expires_at) VALUES(?,?,?,?,?,'pending',?,?)''',(key,request_id,sid,fp,scope,now,now+1800));row=self._row(db,key);self._audit(db,row,'requested');return self.view(row)|{'preview':{'platform':source['platform'],'topic':source['topic'],'keywords':source['keywords'],'effect':'停用并归档此采集来源，历史题目与采集记录保留。'}}
    def get(self,key):
        with self.tx() as db:return self.view(self._expire(db,self._row(db,key)))
    def decide(self,key,decision,scope_hash,request_id):
        if decision not in {'approve','deny'}:raise ValueError('审批决定无效')
        with self.tx() as db:
            row=self._expire(db,self._row(db,key))
            if row['scope_hash']!=scope_hash:raise ValueError('审批范围已变化')
            decision_row={'decision':decision,'scope_hash':scope_hash,'request_id':request_id,'actor':'local_user'}
            if row['decision_json']:
                if json.loads(row['decision_json'])!=decision_row:raise ValueError('审批决定冲突')
                return self.view(row)
            if row['status']!='pending':raise ValueError('审批已结束')
            if digest(self._source(db,row['source_id']))!=row['fingerprint']:raise ValueError('来源已变化，请重新预览')
            status='approved' if decision=='approve' else 'denied';db.execute('UPDATE source_change_requests SET status=?,decision_json=? WHERE id=?',(status,json.dumps(decision_row,ensure_ascii=False),key));row['status']=status;self._audit(db,row,status);return self.view(row)
    def revoke(self,key):
        with self.tx() as db:
            row=self._expire(db,self._row(db,key))
            if row['status'] in {'expired','denied','revoked'}:return self.view(row)
            if row['status']!='pending' and row['status']!='approved':raise ValueError('审批已结束')
            db.execute("UPDATE source_change_requests SET status='revoked' WHERE id=?",(key,));row['status']='revoked';self._audit(db,row,'revoked');return self.view(row)
    def apply(self,key,sid):
        with self.tx() as db:
            row=self._expire(db,self._row(db,key))
            if row['source_id']!=sid:raise ValueError('审批不覆盖当前来源')
            if row['status']=='applied':return json.loads(row['receipt_json'])
            if row['status']!='approved':raise ValueError('请先批准来源归档')
            if digest(self._source(db,sid))!=row['fingerprint']:raise ValueError('来源已变化，旧审批不能执行')
            db.execute('UPDATE source_configs SET archived=1,enabled=0 WHERE id=? AND archived=0',(sid,));receipt={'archived':True};db.execute('UPDATE source_change_requests SET status=\'applied\',receipt_json=? WHERE id=?',(json.dumps(receipt),key));self._audit(db,row,'applied');return receipt
