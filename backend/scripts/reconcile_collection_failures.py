"""Preview or reconcile provably stopped collection failures without restarting tasks."""
import argparse
from contextlib import closing
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from app.agent.runtime.collection_reconciliation import collection_stop_evidence


def read_db(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
    db.row_factory=sqlite3.Row
    return db


class ReadRepository:
    def __init__(self,path):self.path=Path(path)
    def get_candidate(self,identifier):
        with closing(read_db(self.path)) as db:
            row=db.execute('SELECT * FROM candidates WHERE id=?',(identifier,)).fetchone()
            return dict(row) if row else None
    def get_task(self,identifier):
        with closing(read_db(self.path)) as db:
            row=db.execute('SELECT * FROM agent_tasks WHERE id=?',(identifier,)).fetchone()
            if not row:return None
            task=dict(row);task['plan']=json.loads(task['plan_json']);task['summary']=json.loads(task['summary_json'] or '{}')
            return task
    def list_runs(self,identifier):
        with closing(read_db(self.path)) as db:return [dict(row) for row in db.execute('SELECT * FROM agent_runs WHERE task_id=? ORDER BY rowid',(identifier,))]
    def is_run_stopped(self,identifier):
        with closing(read_db(self.path)) as db:
            row=db.execute('SELECT status,finished_at FROM agent_runs WHERE id=?',(identifier,)).fetchone()
            return bool(row and row['finished_at'] and row['status'] not in {'running','queued','interrupted'})


def fingerprint(path):
    digest=hashlib.sha256()
    with closing(read_db(path)) as db:
        for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
            digest.update(name.encode())
            quoted='"'+name.replace('"','""')+'"'
            for row in db.execute('SELECT * FROM '+quoted+' ORDER BY rowid'):digest.update(repr(tuple(row)).encode('utf-8'))
    return digest.hexdigest()


def preview(data_root):
    root=Path(data_root);runtime=root/'agent-runtime.sqlite';repo=ReadRepository(root/'questions.db');items=[]
    if not runtime.exists():return items
    with closing(read_db(runtime)) as db:
        for row in db.execute('SELECT * FROM runtime_roots WHERE slot_owned=1 AND unknown_effects=1 ORDER BY root_task_id'):
            item={'root':row['root_task_id'],'revision':row['task_revision'],'generation':row['lease_generation'],
                  'eligible':False,'reason':'missing_task','effects':[]};items.append(item)
            identifier=row['root_task_id'].removeprefix('legacy-task:')
            task=repo.get_task(int(identifier)) if identifier.isdigit() else None
            if not task or task['version']!=row['task_revision']:continue
            if task['status'] not in {'paused','needs_attention','failed','cancelled'} or row['lease_owner'] or row['lease_token']:
                item['reason']='active_root';continue
            runs=repo.list_runs(task['id'])
            if not runs or any(not repo.is_run_stopped(run['id']) for run in runs):item['reason']='producer_not_proven_stopped';continue
            names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            pending=[('runtime_tool_calls','root_id',"status IN ('reserved','dispatched')"),
                     ('runtime_group_operations','root_id',"status IN ('running','dispatched')"),
                     ('resource_requests','root',"state IN ('reserved','dispatched')")]
            if any(table in names and db.execute(f'SELECT 1 FROM {table} WHERE {column}=? AND {condition}',(row['root_task_id'],)).fetchone() for table,column,condition in pending):
                item['reason']='in_flight_operation';continue
            effects=db.execute("SELECT * FROM runtime_legacy_effects WHERE root=? AND state IN ('dispatched','unknown')",(row['root_task_id'],)).fetchall()
            if not effects:item['reason']='no_supported_source_effect';continue
            proofs=[]
            for effect in effects:
                args=json.loads(effect['args_json']);owner=args.get('run_id')
                if effect['name'] not in {'collect_keyword_source','collect_web_pages'} or not repo.is_run_stopped(owner):
                    item['reason']='unsupported_or_live_effect';break
                proof=collection_stop_evidence(runtime,repo,task,owner)
                if not proof['safe']:item['reason']=proof['reason'];break
                proofs.append({'reservation_id':effect['reservation_id'],'proof':proof})
            else:
                item.update(eligible=True,reason='finished_producers_and_frozen_receipts',task_id=task['id'],effects=proofs)
    return items


def reconcile(data_root,*,apply=False,service_stopped=False,backup_dir=None):
    root=Path(data_root);items=preview(root)
    if not apply:return {'mode':'preview','roots':items}
    if not service_stopped:raise ValueError('Stop API and workers before applying; --service-stopped is required')
    with closing(read_db(root/'questions.db')) as db:
        if db.execute("SELECT 1 FROM agent_runs WHERE status='running'").fetchone():raise ValueError('Active Agent execution')
    destination=Path(backup_dir) if backup_dir else root/'backups'/('collection-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f'))
    destination.mkdir(parents=True,exist_ok=False)
    before=fingerprint(root/'questions.db')
    for path in [root/'questions.db',*root.glob('*.sqlite')]:
        with closing(read_db(path)) as src,closing(sqlite3.connect(destination/path.name)) as dst:src.backup(dst)
    (destination/'manifest.json').write_text(json.dumps({'business_fingerprint':before,'roots':items},ensure_ascii=False,indent=2),encoding='utf-8')
    from app.agent.runtime.execution_control import ExecutionControl
    control=ExecutionControl(root/'agent-runtime.sqlite');repo=ReadRepository(root/'questions.db');released=[]
    for item in items:
        if not item['eligible']:continue
        current=next((r for r in preview(root) if r['root']==item['root']),None)
        if current!=item:raise ValueError('Control evidence changed; repeat preview')
        with control.guards._transaction() as db:
            row=control.roots._row(db,item['root'])
            if row['task_revision']!=item['revision'] or row['lease_generation']!=item['generation'] or row['lease_token']:
                raise ValueError('Root generation changed; no reconciliation')
        task=repo.get_task(item['task_id'])
        for effect in item['effects']:
            result=control.reconcile_legacy_effect(task,effect['reservation_id'],
                lambda row,proof=effect['proof']:{'complete':False,'safe_stop_evidence':proof,'new_questions':0})
            if not result['complete']:raise ValueError('Source proof no longer sufficient')
        control.acknowledge_recovered_stop(repo,task)
        if not control.inspect(task['id'])['root']['slot_owned']:released.append(task['id'])
    if before!=fingerprint(root/'questions.db'):raise RuntimeError('Business rows changed')
    return {'mode':'apply','released_tasks':released,'business_unchanged':True,'roots':items}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--data-root',required=True,type=Path);p.add_argument('--apply',action='store_true')
    p.add_argument('--service-stopped',action='store_true');p.add_argument('--backup-dir',type=Path)
    args=p.parse_args()
    print(json.dumps(reconcile(args.data_root,apply=args.apply,service_stopped=args.service_stopped,backup_dir=args.backup_dir),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
