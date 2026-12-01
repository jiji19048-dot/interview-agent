"""Read-only proof of frozen collection work; never retries business writes."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def collection_stop_evidence(path,questions,task,run_id):
    path=Path(path)
    failure={'safe':False,'reason':'missing_evidence'}
    if not path.exists():return failure
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'collection_governance_batches' not in tables:return failure
        root=f"legacy-task:{task['id']}";revision=task['version']
        owner=db.execute('SELECT task_revision,lease_generation FROM runtime_roots WHERE root_task_id=?',(root,)).fetchone()
        if not owner or owner['task_revision']!=revision:return {'safe':False,'reason':'root_revision_changed'}
        batches=db.execute('SELECT * FROM collection_governance_batches WHERE root=? AND revision=? AND source_run=?',
                           (root,revision,'legacy:'+run_id)).fetchall()
        if not batches:return failure
        checks=[('runtime_group_roles',"status='running'"),('runtime_governance_groups',"status='running'"),
                ('guard_executions',"state IN ('dispatched','unknown')")]
        for table,condition in checks:
            if table in tables and db.execute(f'SELECT 1 FROM {table} WHERE root=? AND ({condition}) LIMIT 1',(root,)).fetchone():
                return {'safe':False,'reason':'unsettled:'+table}
        receipt_count=0;staged_count=0
        for batch in batches:
            for item in json.loads(batch['manifest']):
                current=questions.get_candidate(item['id'])
                if not current:return {'safe':False,'reason':'missing_candidate'}
                context=json.loads(batch['context_json'])
                snapshot={key:(current.get(key) or context if key=='source_context' else current.get(key)) for key in item['snapshot']}
                if snapshot!=item['snapshot']:return {'safe':False,'reason':'changed_candidate'}
            request=None
            if 'handoff_requests' in tables:
                request=db.execute('SELECT data FROM handoff_requests WHERE root=? AND revision=? AND source_run=? AND idempotency_key=?',
                                   (root,revision,batch['source_run'],batch['batch_key'])).fetchone()
            state=json.loads(request[0]) if request else None
            # A request can be durably dispatched before its batch reference was
            # saved. Inspect the authoritative request, not only handoff_id.
            if batch['handoff_id'] and state is None:return {'safe':False,'reason':'missing_handoff'}
            if state:
                result=state.get('result')
                if state.get('assigned_run_id') or state.get('handler_claimed'):
                    if not result or result.get('outcome') not in {'completed','partial'} or not batch['receipt']:
                        return {'safe':False,'reason':'unresolved_handler'}
                elif batch['receipt']:return {'safe':False,'reason':'invalid_receipt'}
            elif batch['receipt']:return {'safe':False,'reason':'unbound_receipt'}
            receipt_count+=bool(batch['receipt']);staged_count+=not bool(batch['receipt'])
        return {'safe':True,'reason':'frozen_receipts_and_unissued_work','completed_batches':receipt_count,
                'staged_batches':staged_count,'run_id':run_id,'revision':revision,'root':root,'generation':owner['lease_generation']}
