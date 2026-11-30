"""Local user controls, not tools exposed to model agents."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator


class BudgetExtension(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    version: int = Field(ge=1)
    tool_calls: int = Field(default=0, ge=0, le=100)
    model_calls: int = Field(default=0, ge=0, le=100)
    request_id: str = Field(min_length=1, max_length=100)

    @model_validator(mode='after')
    def nonzero(self):
        if not self.tool_calls + self.model_calls:
            raise ValueError('追加调用次数必须大于0')
        return self


class ResourceConfiguration(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    version: int = Field(ge=1)
    request_id: str = Field(min_length=1,max_length=100)
    input_limit: int | None = Field(default=None,ge=0,le=10**12)
    output_limit: int | None = Field(default=None,ge=0,le=10**12)
    cost_limit: int | None = Field(default=None,ge=0,le=10**12)
    currency: str | None = Field(default=None,pattern='^(CNY|USD)$')
    input_rate: int | None = Field(default=None,ge=0,le=10**12)
    output_rate: int | None = Field(default=None,ge=0,le=10**12)


class ProposalDecision(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    decision: str = Field(pattern='^(approve|deny|reject)$')


def control_router(tasks, executor):
    router = APIRouter(prefix='/api/agent/tasks')

    @router.get('/{task_id}/actions')
    def actions(task_id: int):
        get_task(task_id)
        from app.agent.task_actions import TaskActionService
        return TaskActionService(tasks).read_action_state(task_id)

    def get_task(task_id):
        task = tasks.get_task(task_id)
        if task is None:
            raise HTTPException(404, '任务不存在')
        return task

    @router.get('/{task_id}/runtime')
    def inspect(task_id: int):
        task = get_task(task_id)
        path = tasks.path.parent / 'agent-runtime.sqlite'
        from app.agent.runtime.execution_control import ExecutionControl
        info = ExecutionControl.read_snapshot(path, task_id)
        result = info or {'root': None, 'budget': None, 'events': []}
        result['legacy_task_status'] = task['status']
        from app.agent.task_actions import TaskActionService
        result['action_state']=TaskActionService(tasks).read_action_state(task_id)
        result.setdefault('handoffs', [])
        from app.agent.runtime.governance_proposals import GovernanceProposalService
        root_id = (result.get('root') or {}).get('root_task_id') or f'legacy-task:{task_id}'
        result['governance_proposals'] = GovernanceProposalService(
            path, executor.questions, initialize=False).list(root_id, task['version'])
        # The new host-owned proposal ledger lives with the question repository,
        # while the legacy runtime snapshot may still contain old projections.
        # Expose one canonical list to the UI so stale legacy rows cannot be
        # rendered as actionable approvals.
        result['edit_proposals'] = result['governance_proposals']
        # Metadata projection is bounded and scoped to this task. No arguments,
        # reference text, model keys or lease tokens are exposed.
        if path.exists():
            import sqlite3
            with sqlite3.connect(path) as db:
                db.row_factory = sqlite3.Row
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tool_calls'").fetchone():
                    result['tool_proxy_calls'] = [dict(row) for row in db.execute('''
                        SELECT execution_id,tool_name,tool_version,actor_group,revision,
                               run_id,trace_id,input_hash,status,created_at,finished_at
                        FROM runtime_tool_calls WHERE root_id=? ORDER BY rowid DESC LIMIT 100''',
                        (f'legacy-task:{task_id}',))][::-1]
        result.setdefault('tool_proxy_calls', [])
        result['unknown_effects'] = control_unknown_effects(executor, task_id)
        from app.agent.runtime.resource_ledger import ResourceLedger
        result['resources'] = ResourceLedger.read_snapshot(path,f'legacy-task:{task_id}')
        return result

    def control_unknown_effects(executor, task_id):
        # Diagnostics must stay read-only for tasks that have never entered
        # execution. Accessing the lazy ExecutionControl property would create
        # the runtime database just to answer an empty projection.
        if not (tasks.path.parent / 'agent-runtime.sqlite').exists():
            return []
        # Keep the diagnostic projection read-only even when an older runtime
        # database contains only text-run tables. Do not instantiate the lazy
        # ExecutionControl here, because its constructor performs migrations.
        import sqlite3
        path = tasks.path.parent / 'agent-runtime.sqlite'
        root_id = f'legacy-task:{int(task_id)}'
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            effects = []
            if 'runtime_legacy_effects' in tables:
                effects.extend(dict(row, kind='legacy_source') for row in db.execute(
                    "SELECT reservation_id,root,version,name,state FROM runtime_legacy_effects WHERE root=? AND state IN ('dispatched','unknown') ORDER BY rowid", (root_id,)))
            if 'guard_executions' in tables:
                effects.extend(dict(row, kind='gateway') for row in db.execute(
                    "SELECT execution_id,reservation_id,root,operation_key,state FROM guard_executions WHERE root=? AND state='unknown' ORDER BY rowid", (root_id,)))
            return effects
        finally:
            db.close()

    @router.get('/{task_id}/unknown-effects')
    def unknown_effects(task_id: int):
        get_task(task_id)
        return control_unknown_effects(executor, task_id)

    @router.post('/{task_id}/unknown-effects/{reservation_id}/reconcile')
    def reconcile_unknown(task_id: int, reservation_id: str):
        task = get_task(task_id)
        from app.agent.recovery import reconcile_source_call
        try:
            effects = control_unknown_effects(executor, task_id)
            effect = next((item for item in effects if item.get('reservation_id') == reservation_id), None)
            if effect is None:
                raise ValueError('未知写入不存在或已核对')
            if effect.get('kind') == 'gateway':
                # Only a server-installed domain resolver may attest a Gateway
                # write. The endpoint itself never accepts a receipt payload.
                resolver = getattr(executor, 'gateway_unknown_resolver', None)
                result = executor.execution_control.reconcile_gateway_effect(
                    task, reservation_id,
                    resolver if callable(resolver) else (lambda _: {'complete': False}))
            else:
                result = executor.execution_control.reconcile_legacy_effect(
                    task, reservation_id,
                    lambda item: reconcile_source_call(
                        tasks, executor.questions, task, item['name'],
                        __import__('json').loads(item['args_json'])))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if not result.get('complete'):
            raise HTTPException(409, '写入结果仍无法确认，保持待核对状态；未发起新工具调用')
        executor.execution_control.acknowledge_recovered_stop(tasks,task)
        return result

    @router.get('/{task_id}/edit-proposals')
    def edit_proposals(task_id: int, status: str | None = None):
        task = get_task(task_id)
        root_id = executor.execution_control.root_id(task_id)
        from app.agent.runtime.governance_proposals import GovernanceProposalService
        return GovernanceProposalService(tasks.path.parent / 'agent-runtime.sqlite', executor.questions, initialize=False).list(
            root_id, task['version'], status)

    @router.post('/{task_id}/edit-proposals/{proposal_id}/decision')
    def decide_edit_proposal(task_id: int, proposal_id: str, data: ProposalDecision):
        task = get_task(task_id)
        if data.decision not in {'approve', 'deny', 'reject'}:
            raise HTTPException(422, '审批决定必须是 approve 或 deny')
        root_id = executor.execution_control.root_id(task_id)
        from app.agent.runtime.governance_proposals import GovernanceProposalService
        try:
            return GovernanceProposalService(tasks.path.parent / 'agent-runtime.sqlite', executor.questions).decide(
                root_id, task['version'], proposal_id, data.decision)
        except LookupError as error:
            raise HTTPException(404, str(error)) from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error


    @router.post('/{task_id}/resources')
    def resources(task_id: int,data: ResourceConfiguration):
        task=get_task(task_id)
        if (task['version']!=data.version or task['approved_version']!=data.version
                or task['status'] in {'completed','cancelled','awaiting_approval','running'}):
            raise HTTPException(409,'请先暂停并确认当前计划版本；设置预算不会自动执行任务')
        changes=data.model_dump(exclude={'version','request_id'},exclude_none=True)
        if not changes:raise HTTPException(409,'请至少设置一个预算维度或完整费率')
        from app.agent.runtime.resource_ledger import ResourceLedger
        from app.agent.runtime.collection_groupchat import collection_engine
        from app.knowledge.agent import knowledge_discovery_request
        control=executor.execution_control
        root_id=control.root_id(task_id)
        root=control.roots.get_root(root_id)
        if root is None:
            engine=collection_engine(tasks,task,executor.collection_engine_name)
            root=control.roots.ensure_root(root_id,str(task['conversation_id']),task['version'],
                runtime_kind=engine)
        try:
            ledger=ResourceLedger(control.path);ledger.ensure(root_id,root['trace_id'])
            ledger.configure(root_id,request_id=data.request_id,**changes)
            return ledger.snapshot(root_id)
        except (ValueError,RuntimeError) as error:
            raise HTTPException(409,str(error)) from error

    @router.post('/{task_id}/budget')
    def extend(task_id: int, data: BudgetExtension):
        task = get_task(task_id)
        if task['version'] != data.version or task['approved_version'] != data.version:
            raise HTTPException(409, '计划版本或授权已变化，不能沿用旧请求追加')
        if task['status'] in {'completed','cancelled','awaiting_approval'}:
            raise HTTPException(409, '此任务当前不能追加执行预算')
        info=executor.execution_control.inspect(task_id)
        if info is None or info['budget'] is None:
            raise HTTPException(409, '此任务尚无根预算，请先执行已批准计划')
        if not (tasks.path.parent / 'agent-runtime.sqlite').exists():
            raise HTTPException(409, '此任务尚无根预算，请先执行已批准计划')
        try:
            return executor.execution_control.extend(task_id, revision=data.version,
                tool_calls=data.tool_calls, model_calls=data.model_calls, request_id=data.request_id)
        except (ValueError, RuntimeError) as error:
            raise HTTPException(409, str(error)) from error

    return router
