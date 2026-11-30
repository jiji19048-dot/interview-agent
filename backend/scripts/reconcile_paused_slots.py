"""Audit old stopped roots. Preview is read-only; apply requires an offline host.

Usage: python backend/scripts/reconcile_paused_slots.py --data-root <folder>
       ... --apply --service-stopped --backup-dir <new-folder>
Never starts tasks, changes budgets, edits questions, or cancels user work.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3


def read_db(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
    db.row_factory=sqlite3.Row
    return db


def tables(db):return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def fingerprint(path):
    """Business rows, including all source evidence, remain byte-for-byte equal."""
    digest=hashlib.sha256()
    with closing(read_db(path)) as db:
        for name in sorted(tables(db)):
            if name.startswith('sqlite_'):continue
            digest.update(name.encode())
            quoted='"'+name.replace('"','""')+'"'
            for row in db.execute('SELECT * FROM '+quoted+' ORDER BY rowid'):
                digest.update(repr(tuple(row)).encode('utf-8'))
    return digest.hexdigest()


def preview(data_root):
    root=Path(data_root);runtime=root/'agent-runtime.sqlite';business=root/'questions.db'
    if not runtime.exists():return []
    output=[]
    with closing(read_db(business)) as tasks,closing(read_db(runtime)) as db:
        names=tables(db)
        if 'runtime_roots' not in names:return []
        for row in db.execute('SELECT * FROM runtime_roots WHERE slot_owned=1 ORDER BY root_task_id'):
            item={'root':row['root_task_id'],'revision':row['task_revision'],
                  'generation':row['lease_generation'],'eligible':False,'reason':'not_stopped'}
            output.append(item)
            identifier=row['root_task_id'].removeprefix('legacy-task:')
            if not identifier.isdigit():continue
            task=tasks.execute('SELECT * FROM agent_tasks WHERE id=?',(int(identifier),)).fetchone()
            if not task or task['version']!=row['task_revision']:item['reason']='revision_mismatch';continue
            if row['status'] not in {'paused','waiting_approval','cancelled','failed','completed','partial'}:continue
            if row['lease_token'] or row['lease_owner']:item['reason']='live_lease';continue
            if row['unknown_effects']:item['reason']='unknown_domain_effect';continue
            runs=tasks.execute('SELECT * FROM agent_runs WHERE task_id=? ORDER BY rowid',(task['id'],)).fetchall()
            if not runs or any(r['status'] in {'running','queued','interrupted'} or not r['finished_at'] for r in runs):
                item['reason']='run_not_proven_stopped';continue
            checks=[('runtime_legacy_effects','root',"state IN ('dispatched','unknown')"),
                    ('guard_executions','root',"state IN ('dispatched','unknown')"),
                    ('runtime_group_roles','root',"status='running'"),
                    ('runtime_governance_groups','root',"status='running'"),
                    ('runtime_tool_calls','root_id',"status IN ('dispatched','reserved')"),
                    ('runtime_group_operations','root_id',"status IN ('running','dispatched')"),
                    ('resource_requests','root',"state IN ('reserved','dispatched','held_unknown')")]
            unsafe=next((table for table,column,condition in checks if table in names and db.execute(
                f'SELECT 1 FROM {table} WHERE {column}=? AND ({condition}) LIMIT 1',(row['root_task_id'],)).fetchone()),None)
            if unsafe:item['reason']='unsettled:'+unsafe;continue
            # Old wrappers label every raised exception unknown. Only a settled
            # source ledger for the same run proves these are stopped wrappers.
            proxy_evidence=[]
            if 'runtime_tool_calls' in names:
                for call in db.execute("SELECT * FROM runtime_tool_calls WHERE root_id=? AND status='unknown'",(row['root_task_id'],)):
                    effects=db.execute("SELECT * FROM runtime_legacy_effects WHERE root=? AND name=? AND state='settled'",
                                       (row['root_task_id'],call['tool_name'])).fetchall() if 'runtime_legacy_effects' in names else []
                    if not call['finished_at'] or not any(json.loads(e['args_json']).get('run_id')==call['run_id'] for e in effects):
                        unsafe='unreconciled_tool_wrapper';break
                    proxy_evidence.append(call['execution_id'])
            if unsafe:item['reason']=unsafe;continue
            if 'runtime_group_operations' in names:
                if db.execute("SELECT 1 FROM runtime_group_operations WHERE root_id=? AND status='unknown' AND (action<>'governance.publish' OR finished_at IS NULL)",
                              (row['root_task_id'],)).fetchone():item['reason']='unreconciled_group_operation';continue
            item.update(eligible=True,reason='finished_runs_and_settled_effects',task_id=task['id'],
                        run_id=runs[-1]['id'],settled_wrapper_ids=proxy_evidence)
    return output


def reconcile(data_root,*,apply=False,service_stopped=False,backup_dir=None):
    root=Path(data_root);items=preview(root)
    if not apply:return {'mode':'preview','roots':items}
    if not service_stopped:raise ValueError('Stop API and worker processes before --apply; pass --service-stopped only after checking.')
    with closing(read_db(root/'questions.db')) as db:
        if db.execute("SELECT 1 FROM agent_runs WHERE status='running'").fetchone():raise ValueError('Active run; no changes made')
    destination=Path(backup_dir) if backup_dir else root/'backups'/('pause-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f'))
    destination.mkdir(parents=True,exist_ok=False)
    before=fingerprint(root/'questions.db')
    for source in [root/'questions.db',*root.glob('*.sqlite')]:
        with closing(read_db(source)) as src,closing(sqlite3.connect(destination/source.name)) as dst:src.backup(dst)
    (destination/'manifest.json').write_text(json.dumps({'business_fingerprint':before,'preview':items},ensure_ascii=False,indent=2),encoding='utf-8')
    from app.agent.runtime.execution_control import ExecutionControl
    control=ExecutionControl(root/'agent-runtime.sqlite');applied=[]
    for item in items:
        if not item['eligible']:continue
        # Re-evaluate evidence after backup; no global slot reset is permitted.
        current=next((r for r in preview(root) if r['root']==item['root']),None)
        if current!=item:raise ValueError('Control state changed during backup; restart preview')
        with control.guards._transaction() as db:
            row=control.roots._row(db,item['root'])
            if row['lease_generation']!=item['generation'] or row['task_revision']!=item['revision'] or row['lease_token']:
                raise ValueError('Root changed; no release')
            db.execute('INSERT OR IGNORE INTO runtime_stop_receipts(root,revision,generation,run_id) VALUES (?,?,?,?)',
                       (item['root'],item['revision'],item['generation'],item['run_id']))
            control.roots._event(db,item['root'],'root.stop_reconciled',run_id=item['run_id'],
                reason=item['reason'],settled_wrapper_ids=item['settled_wrapper_ids'])
        if control.roots.release_quiescent_slot(item['root'],expected_revision=item['revision'],
                expected_generation=item['generation'],drain_receipt=item['run_id']):applied.append(item['root'])
    after=fingerprint(root/'questions.db')
    if before!=after:raise RuntimeError('Business data changed; investigate before resuming service')
    return {'mode':'apply','released':applied,'business_unchanged':True,'roots':items}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root',required=True,type=Path)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--service-stopped',action='store_true')
    parser.add_argument('--backup-dir',type=Path)
    args=parser.parse_args()
    print(json.dumps(reconcile(args.data_root,apply=args.apply,service_stopped=args.service_stopped,backup_dir=args.backup_dir),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
