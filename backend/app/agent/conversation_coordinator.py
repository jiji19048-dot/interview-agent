"""Application-owned durable conversation coordination around AutoGen roles.

The application stores approval waits and execution receipts. No framework
interrupt, implicit model/tool replay, or graph checkpoint is required.
"""
import json

from app.agent.streaming import emit_event, use_event_sink


class ConversationCoordinator:
    def __init__(self, service):
        self.service=service
        self.repo=service.repository
        with self.repo._connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS agent_coordinator_checkpoints (
                turn_id TEXT PRIMARY KEY REFERENCES agent_workflows(id),
                state_json TEXT NOT NULL, phase TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')

    def save(self,state,phase):
        with self.repo._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.repo._require_live_conversation(db,state['conversation_id'])
            db.execute('''INSERT INTO agent_coordinator_checkpoints(turn_id,state_json,phase) VALUES (?,?,?)
                ON CONFLICT(turn_id) DO UPDATE SET state_json=excluded.state_json,phase=excluded.phase,updated_at=CURRENT_TIMESTAMP''',
                (state['turn_id'],json.dumps(state,ensure_ascii=False),phase))

    def load(self,turn_id):
        with self.repo._connect() as db:
            row=db.execute('SELECT state_json,phase FROM agent_coordinator_checkpoints WHERE turn_id=?',(turn_id,)).fetchone()
            return {'state':json.loads(row['state_json']),'phase':row['phase']} if row else None

    async def step(self,state,name,handler,*,response=False):
        await emit_event('node_started',{'node':name,'turn_id':state['turn_id']})
        result=await handler(state)
        state.update({'response':result} if response else result)
        self.repo.workflow_step(state['turn_id'],name,intent=(result.get('decision') or {}).get('intent'))
        self.save(state,name)
        await emit_event('node_completed',{'node':name,'turn_id':state['turn_id']})

    async def respond(self,state):
        response=state['response']
        if state.get('router_dispatch'):
            response=self.service.router().aggregate(state['router_dispatch'],response)
        wait=self.repo.bind_workflow_reply(state['turn_id'],response)
        return {'needs_confirmation':wait,'response':response}

    async def authorize(self,state):
        bound=state['response']['task'];task=self.repo.get_task(bound['id'])
        valid=bool(task and task['conversation_id']==state['conversation_id']
            and task['version']==bound['version'] and task['approved_version']==bound['version'])
        return {'can_execute':bool(valid and task['status']=='queued'),'execution':task if valid else None}

    async def execute(self,state):
        task=state['response']['task']
        return {'execution':await self.service.executor.run_task(task['id'],expected_version=task['version'])}

    async def feedback(self,state):
        task=state.get('execution');summary=(task or {}).get('summary') or {}
        outcome={'status':task['status'] if task else 'superseded'}
        outcome.update({key:summary[key] for key in ('new_questions','tool_calls') if isinstance(summary.get(key),int)})
        return {'outcome':outcome}

    async def send(self,conversation_id,mode,content,task_id=None,event_sink=None):
        if mode not in {'auto','qa','task'}:raise ValueError('Unknown conversation mode')
        if not content.strip():raise ValueError('Message cannot be blank')
        turn=self.repo.start_workflow(conversation_id)
        state={'turn_id':turn['id'],'conversation_id':conversation_id,'mode':mode,'content':content.strip(),'task_id':task_id}
        try:
            with use_event_sink(event_sink):
                await self.step(state,'context',self.service._load_context)
                await self.step(state,'route',self.service._route_message)
                routes={'product_help':'help','chat':'chat','knowledge_qa':'rag','clarify':'clarify',
                        'task_status':'status','task_control':'control','task_create':'plan','task_modify':'plan','task_run':'plan'}
                name=(self.service.router().dispatch_handler(state['router_dispatch'],conversation_id,turn['id'])
                      if state.get('router_dispatch') else routes[state['decision']['intent']])
                handlers={'help':'help','chat':'chat','rag':'rag','clarify':'clarify','status':'task_info','control':'task_info','plan':'plan'}
                await self.step(state,name,getattr(self.service,'_respond_'+handlers[name]),response=True)
                await self.step(state,'respond',self.respond)
            status='waiting_confirmation' if state['needs_confirmation'] else 'completed'
            self.save(state,'await_confirmation' if state['needs_confirmation'] else 'done')
            self.repo.finish_workflow(turn['id'],status,expected_status='running')
            return state['response']
        except BaseException as error:
            self.repo.finish_workflow(turn['id'],'failed',error_kind=type(error).__name__,expected_status='running')
            raise

    async def execute_approved_task(self,task_id,event_sink=None):
        task=self.repo.get_task(task_id)
        if not task or task['status'] in {'awaiting_approval','cancelled'} or task['approved_version']!=task['version']:
            return task
        turn=self.repo.claim_confirmation_workflow(task_id,task['version'])
        if turn is None:
            if self.repo.has_active_confirmation(task_id,task['version']):return task
            return await self.service.executor.run_task(task_id,expected_version=task['version'],event_sink=event_sink)
        checkpoint=self.load(turn['id'])
        # Old conversation waits are recoverable from authoritative bindings;
        # never replay old routing/planning/chat to reconstruct a framework state.
        state=checkpoint['state'] if checkpoint else {'turn_id':turn['id'],'conversation_id':task['conversation_id'],
            'response':{'mode':'task','task':task},'needs_confirmation':True}
        try:
            with use_event_sink(event_sink):
                await self.step(state,'authorize',self.authorize)
                if state['can_execute']:await self.step(state,'execute',self.execute)
                await self.step(state,'feedback',self.feedback)
            outcome=state.get('outcome') or {}
            status='waiting_execution' if outcome.get('status') in {'queued','running'} else 'waiting_resume' if outcome.get('status') in {'paused','needs_attention','failed'} else 'completed'
            self.save(state,'await_execution' if status!='completed' else 'done')
            self.repo.finish_workflow(turn['id'],status,outcome=outcome,expected_status='confirming')
            return state.get('execution')
        except BaseException as error:
            self.repo.finish_workflow(turn['id'],'execution_interrupted',error_kind=type(error).__name__,expected_status='confirming')
            raise
