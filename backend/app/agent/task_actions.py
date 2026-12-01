"""Read-only host decisions shared by HTTP, conversation and worker execution."""
import json
import sqlite3
from app.agent.runtime.execution_control import ExecutionControl


class ActionBlocked(ValueError):
    def __init__(self, state):
        self.state=state
        super().__init__(state['message'])


class TaskActionService:
    def __init__(self, tasks):self.tasks=tasks

    def read_action_state(self, task_id):
        task=self.tasks.get_task(task_id)
        if not task:raise ValueError('任务不存在')
        result={'task_id':task_id,'task_revision':task['version'],'can_resume':False,
                'reason_code':'READY','message':'可以继续执行。','blocking_task':None,
                'budget':None,'allowed_actions':['inspect','cancel']}
        def blocked(code,message):
            result.update(reason_code=code,message=message)
            if code.endswith('BUDGET_EXHAUSTED'):result['allowed_actions'].append('configure_budget')
            return result
        if self.tasks.get_conversation(task['conversation_id']) is None:return blocked('CONVERSATION_DELETED','会话已删除，不能恢复执行。')
        if task['status'] in {'completed','cancelled'}:
            snapshot=ExecutionControl.read_snapshot(self.tasks.path.parent/'agent-runtime.sqlite',task_id)
            result['reconciliation_required']=bool((snapshot or {}).get('root',{}).get('unknown_effects'))
            return blocked('TASK_TERMINAL','任务已结束，不能继续。')
        if task['approved_version']!=task['version']:return blocked('PLAN_NOT_APPROVED','请先确认当前计划版本。')
        if any(r['status']=='running' for r in self.tasks.list_runs(task_id)):
            return blocked('STOPPING' if task['status']!='running' else 'RUNNING','当前执行尚未结束，请等待当前步骤返回。')
        path=self.tasks.path.parent/'agent-runtime.sqlite'
        info=ExecutionControl.read_snapshot(path,task_id)
        if info:result['budget']=info['budget']
        deterministic_tail=False
        if path.exists():
            with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as db:
                db.row_factory=sqlite3.Row
                tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                root_id=f'legacy-task:{task_id}'
                unknown=(info or {}).get('root',{}).get('unknown_effects',False)
                if 'runtime_legacy_effects' in tables:
                    unknown |= bool(db.execute("SELECT 1 FROM runtime_legacy_effects WHERE root=? AND state IN ('dispatched','unknown')",(root_id,)).fetchone())
                if 'guard_executions' in tables:
                    unknown |= bool(db.execute("SELECT 1 FROM guard_executions WHERE root=? AND state='unknown'",(root_id,)).fetchone())
                if unknown:return blocked('WRITE_RECONCILIATION_REQUIRED','写入结果尚待核对，核对前不会重复采集。')
                if (info or {}).get('root',{}).get('runtime_kind','autogen_groupchat')!='autogen_groupchat':
                    return blocked('LEGACY_RECONFIRMATION_REQUIRED','历史执行仅供核对，请确认剩余范围后新建计划。')
                if 'collection_group_checkpoints' in tables:
                    checkpoint=db.execute('SELECT state_json FROM collection_group_checkpoints WHERE root=? AND revision=?',(root_id,task['version'])).fetchone()
                    saved=json.loads(checkpoint[0]) if checkpoint else {}
                    if saved.get('turns',0)>=64 and saved.get('phase')!='done':
                        return blocked('TURN_LIMIT_REACHED','采集组轮次已达安全上限，请核对已保存结果并确认剩余范围后新建计划。')
                if (task.get('summary') or {}).get('control_error') in {'COLLECTION_BATCH_LIMIT_REACHED','HANDOFF_LIMIT_REACHED'}:
                    return blocked((task.get('summary') or {})['control_error'],'本轮工作量达到安全上限，成果已保存；请核对剩余范围后新建计划。')
                deterministic_tail=self._deterministic_tail(db,tables,root_id,task)
                if 'runtime_roots' in tables:
                    occupant=db.execute('SELECT root_task_id,status FROM runtime_roots WHERE conversation_id=? AND slot_owned=1 AND root_task_id<>?',
                                        (str(task['conversation_id']),root_id)).fetchone()
                    if occupant:
                        identifier=occupant['root_task_id'].removeprefix('legacy-task:')
                        other=self.tasks.get_task(int(identifier)) if identifier.isdigit() else None
                        result['blocking_task']={'id':other['id'],'title':other['plan']['topic'],'status':other['status']} if other else {'id':None,'title':'其他执行','status':occupant['status']}
                        return blocked('WAITING_FOR_TASK',f"等待任务「{result['blocking_task']['title']}」安全停止或完成。")
        with self.tasks._connect() as db:
            active=db.execute("SELECT t.id FROM agent_tasks t JOIN agent_runs r ON r.task_id=t.id WHERE t.conversation_id=? AND t.id<>? AND r.status='running' LIMIT 1",
                              (task['conversation_id'],task_id)).fetchone()
        if active:
            other=self.tasks.get_task(active['id'])
            result['blocking_task']={'id':other['id'],'title':other['plan']['topic'],'status':other['status']}
            return blocked('WAITING_FOR_TASK',f"等待任务「{other['plan']['topic']}」结束。")
        # A stopped workflow may still finish deterministically from saved receipts.
        summary=task.get('summary') or {}
        budget=result['budget'] or {}
        code=summary.get('control_error') or ''
        model_required=(code=='MODEL_BUDGET_EXHAUSTED' or
                        code=='BUDGET_EXHAUSTED' and summary.get('budget_kind') in {None,'model'})
        for kind in (('tool','model') if summary.get('budget_kind')=='tool' else ('model','tool')):
            available=budget.get(kind+'_calls',{}).get('available')
            # A rules-only collection can proceed without model calls. A saved
            # failed model step must be funded before reopening its execution.
            required=kind=='tool' or model_required
            if available is not None and available<=0 and required and not deterministic_tail:
                return blocked(kind.upper()+'_BUDGET_EXHAUSTED',f"{'模型' if kind=='model' else '工具'}调用额度已用完，请设置追加额度后继续。")
        from app.agent.runtime.resource_ledger import ResourceLedger
        resources=ResourceLedger.read_snapshot(path,f'legacy-task:{task_id}') if path.exists() else None
        if resources and not deterministic_tail and summary.get('control_error') in {'RESOURCE_BUDGET_EXHAUSTED','BUDGET_EXHAUSTED'}:
            required=summary.get('required_resources') or {}
            if any(resources.get(key,{}).get('available') is not None and (resources[key]['available']<=0 or required.get(key) is not None and resources[key]['available']<required[key]) for key in ('input_tokens','output_tokens','cost')):
                return blocked('RESOURCE_BUDGET_EXHAUSTED','Token 或费用额度不足，请查看并调整对应预算。')
        result.update(can_resume=True,allowed_actions=['resume','inspect','cancel'])
        return result

    @staticmethod
    def _deterministic_tail(db,tables,root_id,task):
        if 'collection_group_checkpoints' not in tables:return False
        row=db.execute('SELECT state_json FROM collection_group_checkpoints WHERE root=? AND revision=?',
                       (root_id,task['version'])).fetchone()
        if not row:return False
        state=json.loads(row[0])
        if state.get('task_id')!=task['id'] or state.get('version')!=task['version']:return False
        # Only already persisted finish phases are provably free of model/tool dispatch.
        if state.get('phase') not in {'finish','done'}:return False
        if 'collection_governance_batches' in tables and db.execute(
                'SELECT 1 FROM collection_governance_batches WHERE root=? AND revision=? AND receipt IS NULL',
                (root_id,task['version'])).fetchone():return False
        return True

    def require_resume(self,task_id):
        state=self.read_action_state(task_id)
        if not state['can_resume']:raise ActionBlocked(state)
        return state
