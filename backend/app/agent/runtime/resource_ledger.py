"""Root-scoped token holds and rate estimates, never a provider billing claim."""
from contextlib import contextmanager
import json
import sqlite3
from uuid import uuid4

from .guards import BudgetExhausted, IdempotencyConflict


def integer(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(name+' must be a nonnegative integer')


class ResourceLedger:
    def __init__(self, path):
        self.path=str(path)
        with self.tx() as db:
            db.executescript('''
              CREATE TABLE IF NOT EXISTS resource_accounts (
                root TEXT PRIMARY KEY, trace TEXT NOT NULL, input_limit INTEGER,
                output_limit INTEGER, cost_limit INTEGER, currency TEXT,
                input_rate INTEGER, output_rate INTEGER);
              CREATE TABLE IF NOT EXISTS resource_requests (
                id TEXT PRIMARY KEY, root TEXT NOT NULL, actor_group TEXT NOT NULL,
                model TEXT NOT NULL, state TEXT NOT NULL, input_hold INTEGER NOT NULL,
                output_hold INTEGER NOT NULL, cost_hold INTEGER,
                input_used INTEGER, output_used INTEGER, cost_used INTEGER, source TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
              CREATE TABLE IF NOT EXISTS resource_events (
                root TEXT NOT NULL, request_id TEXT NOT NULL, kind TEXT NOT NULL,
                data TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(root,request_id,kind));
            ''')

    @contextmanager
    def tx(self):
        db=sqlite3.connect(self.path,timeout=10,isolation_level=None)
        db.row_factory=sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback();raise
        finally:db.close()

    def ensure(self,root,trace):
        with self.tx() as db:
            db.execute('INSERT OR IGNORE INTO resource_accounts(root,trace) VALUES (?,?)',(root,trace))
            if db.execute('SELECT trace FROM resource_accounts WHERE root=?',(root,)).fetchone()[0]!=trace:
                raise IdempotencyConflict('Resource root trace changed')

    @staticmethod
    def _account(db,root):
        row=db.execute('SELECT * FROM resource_accounts WHERE root=?',(root,)).fetchone()
        if not row:raise ValueError('Unknown resource account')
        return dict(row)

    @staticmethod
    def _event(db,root,key,kind,data):
        db.execute('INSERT INTO resource_events(root,request_id,kind,data) VALUES (?,?,?,?)',
                   (root,key,kind,json.dumps(data,sort_keys=True)))

    @staticmethod
    def _cost(a,inputs,outputs):
        if a['currency'] is None:return None
        return (inputs*a['input_rate']+outputs*a['output_rate']+999999)//1000000

    def configure(self,root,*,request_id,**changes):
        allowed={'input_limit','output_limit','cost_limit','currency','input_rate','output_rate'}
        if not changes or set(changes)-allowed or not isinstance(request_id,str) or not request_id:
            raise ValueError('Invalid resource configuration')
        for name,value in changes.items():
            if name!='currency':integer(value,name)
            elif value not in {'CNY','USD'}:raise ValueError('Use CNY or USD')
        with self.tx() as db:
            account=self._account(db,root)
            old=db.execute("SELECT data FROM resource_events WHERE root=? AND request_id=? AND kind='configure'",(root,request_id)).fetchone()
            data=json.dumps(changes,sort_keys=True)
            if old:
                if old[0]!=data:raise IdempotencyConflict('Budget request parameters changed')
                return
            proposed={**account,**changes}
            priced=all(proposed[k] is not None for k in ('currency','input_rate','output_rate'))
            if any(k in changes for k in ('currency','input_rate','output_rate')):
                if not priced:raise ValueError('Supply currency and both rates')
                has_calls=db.execute("SELECT 1 FROM resource_requests WHERE root=? AND state!='released' LIMIT 1",(root,)).fetchone()
                if has_calls and any(proposed[k]!=account[k] for k in ('currency','input_rate','output_rate')):
                    raise ValueError('Price snapshot cannot change after requests; historical estimates are retained')
            if proposed['cost_limit'] is not None and not priced:raise ValueError('Fee limit requires an explicit price snapshot')
            current=self._snapshot(db,root)
            for key,dimension in (('input_limit','input_tokens'),('output_limit','output_tokens'),('cost_limit','cost')):
                if key in changes:
                    previous=account[key]
                    if previous is not None and changes[key]<previous:
                        raise ValueError('Budget updates can only extend an existing limit')
                    if changes[key]<current[dimension]['used']+current[dimension]['held']:
                        raise ValueError('Limit is below spent or outstanding usage')
            db.execute('UPDATE resource_accounts SET input_limit=?,output_limit=?,cost_limit=?,currency=?,input_rate=?,output_rate=? WHERE root=?',
                tuple(proposed[k] for k in ('input_limit','output_limit','cost_limit','currency','input_rate','output_rate'))+(root,))
            self._event(db,root,request_id,'configure',changes)

    def reserve(self,root,*,input_estimate,output_limit,group,model):
        integer(input_estimate,'input_estimate');integer(output_limit,'output_limit')
        with self.tx() as db:
            a=self._account(db,root);info=self._snapshot(db,root)
            cost=self._cost(a,input_estimate,output_limit)
            for dimension,amount in (('input_tokens',input_estimate),('output_tokens',output_limit),('cost',cost)):
                available=info[dimension]['available']
                if available is not None and (available<0 or amount is None or amount>available):
                    error=BudgetExhausted('根任务Token或费用估算预算不足，已暂停；请明确追加后继续。',kind='resource')
                    error.code='RESOURCE_BUDGET_EXHAUSTED'
                    error.required_resources={'input_tokens':input_estimate,'output_tokens':output_limit,'cost':cost}
                    raise error
            key=uuid4().hex
            db.execute('''INSERT INTO resource_requests(id,root,actor_group,model,state,input_hold,output_hold,cost_hold)
                          VALUES (?,?,?,?,'reserved',?,?,?)''',(key,root,group,model,input_estimate,output_limit,cost))
            self._event(db,root,key,'reserve',{'input':input_estimate,'output':output_limit,'cost':cost})
            return key

    def settle(self,key,inputs,outputs,*,source):
        integer(inputs,'inputs');integer(outputs,'outputs')
        if source not in {'provider_reported','estimated'}:raise ValueError('Unknown usage source')
        with self.tx() as db:
            row=db.execute('SELECT * FROM resource_requests WHERE id=?',(key,)).fetchone()
            if not row:raise ValueError('Unknown resource reservation')
            if row['state']=='settled':
                if (row['input_used'],row['output_used'],row['source'])!=(inputs,outputs,source):
                    raise IdempotencyConflict('Settlement differs from saved receipt')
                return
            if row['state'] not in {'reserved','dispatched','held_unknown'}:
                raise ValueError('A released request cannot be settled')
            a=self._account(db,row['root']);cost=self._cost(a,inputs,outputs)
            db.execute("UPDATE resource_requests SET state='settled',input_used=?,output_used=?,cost_used=?,source=? WHERE id=?",(inputs,outputs,cost,source,key))
            self._event(db,row['root'],key,'settle',{'input':inputs,'output':outputs,'cost':cost,'source':source})

    def unknown(self,key):
        with self.tx() as db:
            row=db.execute('SELECT root,state FROM resource_requests WHERE id=?',(key,)).fetchone()
            if not row:raise ValueError('Unknown resource reservation')
            if row['state'] not in {'reserved','dispatched'}:return
            db.execute("UPDATE resource_requests SET state='held_unknown',source='unknown' WHERE id=?",(key,))
            self._event(db,row['root'],key,'unknown',{})

    def reconcile(self, key, receipt, *, resolver):
        """Settle unknown usage only from a host-owned provider resolver."""
        if not callable(resolver):
            raise ValueError('资源回执解析器未注册')
        with self.tx() as db:
            row=db.execute("SELECT * FROM resource_requests WHERE id=? AND state='held_unknown'",(key,)).fetchone()
        if row is None:
            raise ValueError('未知资源请求不存在或已核对')
        result=resolver(dict(row))
        if not result or not result.get('complete'):
            return {'status':'unknown','complete':False}
        inputs,outputs=result.get('input_tokens'),result.get('output_tokens')
        if type(inputs) is not int or inputs<0 or type(outputs) is not int or outputs<0:
            raise ValueError('服务端资源回执格式无效')
        self.settle(key,inputs,outputs,source='provider_reported')
        return {'status':'settled','complete':True,'input_tokens':inputs,'output_tokens':outputs}

    def dispatch(self,key):
        with self.tx() as db:
            row=db.execute('SELECT root,state FROM resource_requests WHERE id=?',(key,)).fetchone()
            if not row or row['state'] not in {'reserved','dispatched'}:
                raise ValueError('Resource request is not dispatchable')
            if row['state']=='dispatched':return
            db.execute("UPDATE resource_requests SET state='dispatched' WHERE id=?",(key,))
            self._event(db,row['root'],key,'dispatch',{})

    def release(self,key):
        with self.tx() as db:
            row=db.execute('SELECT root,state FROM resource_requests WHERE id=?',(key,)).fetchone()
            if not row or row['state']!='reserved':raise ValueError('Only unissued reservations can be released')
            db.execute("UPDATE resource_requests SET state='released' WHERE id=?",(key,))
            self._event(db,row['root'],key,'release',{})

    @staticmethod
    def _snapshot(db,root):
        a=ResourceLedger._account(db,root)
        result={'root':root,'trace_id':a['trace'],'usage_sources':{},'requests':0}
        rows=db.execute('SELECT * FROM resource_requests WHERE root=?',(root,)).fetchall()
        for dimension,prefix,limit in (('input_tokens','input',a['input_limit']),('output_tokens','output',a['output_limit']),('cost','cost',a['cost_limit'])):
            used=sum(r[prefix+'_used'] or 0 for r in rows if r['state']=='settled')
            held=sum(r[prefix+'_hold'] or 0 for r in rows if r['state'] in {'reserved','dispatched','held_unknown'})
            result[dimension]={'limit':limit,'used':used,'held':held,'available':None if limit is None else limit-used-held}
        for row in rows:
            if row['state']=='released':continue
            source=row['source'] or 'pending'
            result['usage_sources'][source]=result['usage_sources'].get(source,0)+1
        result['requests']=sum(row['state']!='released' for row in rows)
        result['cost'].update(currency=a['currency'],source='rate_estimated' if a['currency'] else 'unknown',
                              input_rate=a['input_rate'],output_rate=a['output_rate'])
        return result

    def snapshot(self,root):
        with self.tx() as db:return self._snapshot(db,root)

    @classmethod
    def read_snapshot(cls,path,root):
        # Diagnostics do not create files, tables or new resource accounts.
        from pathlib import Path
        if not Path(path).exists():return None
        db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
        try:
            db.row_factory=sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='resource_accounts'").fetchone():return None
            if not db.execute('SELECT 1 FROM resource_accounts WHERE root=?',(root,)).fetchone():return None
            return cls._snapshot(db,root)
        finally:db.close()
