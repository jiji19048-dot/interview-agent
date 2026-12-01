"""E team: rules first, isolated model proposals, application-controlled commit."""
import asyncio
import hashlib
import json

from autogen_agentchat.agents import BaseChatAgent
from autogen_agentchat.base import Response
from autogen_agentchat.conditions import FunctionalTermination
from autogen_agentchat.messages import TextMessage
from autogen_agentchat.teams import SelectorGroupChat
from autogen_core import CancellationToken

from app.agent.runtime.group_roles import RoleOutputError
from app.agent.runtime.group_teams import ReviewStrategy,ReviewDecision,EditProposal
from app.agent.runtime.model_client import TextModelBridge
from app.agent.runtime.prompts import prompt_fingerprint
from app.agent.runtime.guards import BudgetExhausted


PHASES={'load':'E_Planner','plan_model':'E_Planner','rules':'E_QualityReviewer',
        'review_model':'E_QualityReviewer','edit':'E_ContentEditor',
        'finalize':'E_QualityReviewer','publish':'E_Publisher','advance':'E_Planner','finish':'E_Planner'}


def select_speaker(phase):
    if phase not in PHASES:raise ValueError('SELECTOR_NO_VALID_ACTION')
    return PHASES[phase]


class GovernanceRoleAgent(BaseChatAgent):
    def __init__(self,name,owner):
        super().__init__(name,'受控E治理角色；不持有原生工具或写库授权')
        self.owner=owner

    @property
    def produced_message_types(self):return (TextMessage,)

    async def on_reset(self,cancellation_token):pass

    async def on_messages(self,messages,cancellation_token):
        owner=self.owner
        try:
            step=asyncio.create_task(owner.step(self.name))
            owner.token.link_future(step)
            await step
        except BaseException as error:
            owner.failure=error
        return Response(chat_message=TextMessage(source=self.name,content=json.dumps({
            'phase':owner.state['phase'],'stopped':owner.failure is not None},ensure_ascii=False)))


class GovernanceGroupChat:
    def __init__(self,runner,*,publication=None,candidate_ids=None,source_context=None,payload=None):
        self.runner,self.publication=runner,publication
        self.mode='publication' if publication is not None else 'review'
        self.ids=list(dict.fromkeys(candidate_ids or []))
        if self.mode=='publication' and (not self.ids or len(self.ids)>20):
            raise ValueError('治理批次需包含1–20个明确候选')
        self.context,self.payload=source_context,payload
        from app.processing.quality import VERSION as quality_policy_version
        policy=[quality_policy_version,*[prompt_fingerprint(r) for r in ('e.plan_governance.v1','e.review_quality.v1','e.edit_content.v1')]]
        self.key=hashlib.sha256(json.dumps(['e-groupchat-v1',self.mode,self.ids,source_context,payload,policy],
            ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        self.root=runner.session.root['root_task_id'];self.revision=runner.session.root['task_revision']
        self.token=CancellationToken();self.failure=None
        with runner.control.guards._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_governance_groups (
                root TEXT NOT NULL, revision INTEGER NOT NULL, group_key TEXT NOT NULL,
                mode TEXT NOT NULL, status TEXT NOT NULL, state_json TEXT NOT NULL,
                PRIMARY KEY(root,revision,group_key))''')
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_governance_events (
                root TEXT NOT NULL, revision INTEGER NOT NULL, group_key TEXT NOT NULL,
                sequence INTEGER NOT NULL, speaker TEXT NOT NULL, phase TEXT NOT NULL,
                PRIMARY KEY(root,revision,group_key,sequence))''')
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_review_allowances (
                root TEXT NOT NULL,revision INTEGER NOT NULL,source_key TEXT NOT NULL,candidate_id INTEGER NOT NULL,
                PRIMARY KEY(root,revision,source_key,candidate_id))''')
            row=db.execute('SELECT state_json FROM runtime_governance_groups WHERE root=? AND revision=? AND group_key=?',
                           (self.root,self.revision,self.key)).fetchone()
        self.state=json.loads(row[0]) if row else {
            'phase':'load' if self.mode=='publication' else 'plan_model','index':0,'turns':0,
            'reviews':0,'answer_attempts':0,'payload':payload,'decision':None,
            'result':{'published':0,'merged':0,'skipped':0} if self.mode=='publication' else None}

    def guard(self):
        if self.token.is_cancelled():raise asyncio.CancelledError()
        self.runner.guard()
        if self.publication is not None:
            from app.agent.runtime.collection_handoff import check_scoped_governance
            check_scoped_governance()

    def save(self,status='running',speaker=None,phase=None):
        with self.runner.control.guards._transaction() as db:
            self.runner.control.roots._assert(db,self.runner.session.lease)
            db.execute('INSERT INTO runtime_governance_groups VALUES (?,?,?,?,?,?) '
                'ON CONFLICT(root,revision,group_key) DO UPDATE SET status=excluded.status,state_json=excluded.state_json',
                (self.root,self.revision,self.key,self.mode,status,json.dumps(self.state,ensure_ascii=False)))
            if speaker:
                db.execute('INSERT OR IGNORE INTO runtime_governance_events VALUES (?,?,?,?,?,?)',
                    (self.root,self.revision,self.key,self.state['turns'],speaker,phase))

    async def step(self,speaker):
        self.guard()
        phase=self.state['phase']
        if speaker!=select_speaker(phase):raise ValueError('SELECTOR_ILLEGAL_SPEAKER')
        try:
            await self.act(phase)
        except RoleOutputError:
            if self.mode!='publication':raise
            self.state['decision']={'verdict':'review','confidence':0.0,
                'reason':'自动复核未返回有效结果，保留待审核','duplicate_of':None}
            self.state['phase']='finalize'
        self.guard()
        self.state['turns']+=1
        self.save('completed' if self.state['phase']=='done' else 'running',speaker,phase)

    async def act(self,phase):
        state=self.state;payload=state.get('payload')
        repo=self.publication.repository if self.publication is not None else None
        if phase=='load':
            if state['index']>=len(self.ids):state['phase']='finish';return
            cid=self.ids[state['index']]
            candidate=repo.get_candidate(cid)
            if candidate is None or candidate['status']!='pending':
                state['result']['skipped']+=1;state['phase']='advance';return
            if self.context and not candidate.get('source_context'):
                repo.set_candidate_context(cid,self.context);candidate=repo.get_candidate(cid)
            state.update(candidate_id=cid,candidate=candidate,decision=None,payload=None,phase='rules')
        elif phase=='rules':
            gate=self.publication.processor.quality_gate
            gate.review_calls=state['reviews']
            assessment=gate.assess_record(state['candidate'],repo.quality_question_entries(),defer_model=True)
            state['reviews']=gate.review_calls
            state['payload']=assessment.pop('_model_payload',None)
            plan=(self.runner.task_getter() or {}).get('plan',{})
            require=bool(plan.get('require_source_answer',False))
            if state['payload']:
                state['payload']['admission_policy']={'require_source_answer':require,'allow_missing_answer':not require,
                    'question_admission':'Check the independent question and topic; absent optional answers do not reject a valid question.',
                    'answer_policy':'Only validate pairing when an answer exists. Missing required source answers stay pending; never invent source evidence.'}
            if require and not state['candidate'].get('source_answer'):
                assessment.update(verdict='review',reason='本次仅允许原帖答案，该候选缺少可核验原答')
                state['payload']=None
            policy=(self.runner.task_getter() or {}).get('execution_budget')
            if state['payload'] and policy and self.mode=='publication':
                candidate=state['candidate']
                source=str(candidate.get('source_config_id') or f"{candidate['platform']}:{candidate['source_id']}")
                with self.runner.control.guards._transaction() as db:
                    used=db.execute('SELECT count(*) FROM runtime_review_allowances WHERE root=? AND revision=? AND source_key=?',
                                    (self.root,self.revision,source)).fetchone()[0]
                    existing=db.execute('SELECT 1 FROM runtime_review_allowances WHERE root=? AND revision=? AND source_key=? AND candidate_id=?',
                                        (self.root,self.revision,source,state['candidate_id'])).fetchone()
                    stage_used=db.execute("SELECT count(*) FROM runtime_group_roles WHERE root=? AND revision=? AND role LIKE 'e.%' AND status IN ('completed','failed','running')",(self.root,self.revision)).fetchone()[0]
                    stage_limit=policy.get('stage_model_calls',{}).get('governance',policy['model_calls'])
                    needed=1 if state.get('batch_strategy') else 2
                    allowed=(existing or used<policy['source_review_calls']) and stage_used+needed<=stage_limit
                    if allowed:db.execute('INSERT OR IGNORE INTO runtime_review_allowances VALUES (?,?,?,?)',
                                          (self.root,self.revision,source,state['candidate_id']))
                available=self.runner.control.guards.budget(self.root)['model_calls']['available']
                if not allowed or available is not None and available<=2:
                    assessment.update(verdict='review',confidence=0.0,reason='本来源审核额度已达上限或已预留后续步骤额度，候选保留待审核')
                    state['payload']=None
            state['assessment']=assessment
            state['phase']='plan_model' if state['payload'] else 'finalize'
        elif phase=='plan_model':
            if self.mode=='publication' and state.get('batch_strategy'):
                strategy=ReviewStrategy.model_validate(state['batch_strategy'])
            else:
                plan_payload=payload
                if self.mode=='publication':
                    plan_payload={**payload,'batch_scope':[{'candidate_id':cid,'question':repo.get_candidate(cid)['normalized_text'][:250]} for cid in self.ids]}
                strategy=await self.runner.run('e.plan_governance.v1',plan_payload,ReviewStrategy,key=self.role_key(plan_payload))
                if self.mode=='publication':state['batch_strategy']=strategy.model_dump()
            state['strategy']=strategy.model_dump()
            if strategy.action=='retain':
                state['decision']={'verdict':'review','confidence':0.0,'reason':strategy.reason,'duplicate_of':None}
                state['phase']='finalize'
            else:state['phase']='review_model'
        elif phase=='review_model':
            decision=await self.runner.run('e.review_quality.v1',
                {**payload,'planner_decision':state['strategy']},ReviewDecision,key=self.role_key(payload))
            similar={item['question_id'] for item in payload.get('similar_questions',[])}
            if decision.verdict=='duplicate' and decision.duplicate_of not in similar:
                raise RoleOutputError('重复目标不在本次相似候选范围内')
            if decision.suggest_edit=='generate_missing' and (payload.get('source_answer') or payload.get('answer_draft')):
                raise RoleOutputError('原答案存在，不能按缺答生成')
            state['decision']=decision.model_dump()
            # An unadmitted question cannot trigger paid answer generation.
            # Collection answer backfill is separate from quality admission.
            original_answer=bool(payload.get('source_answer') or payload.get('answer_draft'))
            admitted=(decision.verdict=='pass' and decision.confidence>=0.8 and
                      (state.get('assessment') or {}).get('topic_relevance')!='unrelated')
            permitted=((admitted and decision.suggest_edit=='format_only' and original_answer) or
                       self.mode=='review' and (admitted or decision.suggest_edit=='format_only' and original_answer))
            state['phase']='edit' if decision.suggest_edit!='none' and permitted else 'finalize'
        elif phase=='edit':
            policy=(self.runner.task_getter() or {}).get('execution_budget')
            if policy and self.mode=='publication':
                with self.runner.control.guards._transaction() as db:
                    used=db.execute("SELECT count(*) FROM runtime_group_roles WHERE root=? AND revision=? AND role LIKE 'e.%' AND status IN ('completed','failed','running')",(self.root,self.revision)).fetchone()[0]
                if used>=policy.get('stage_model_calls',{}).get('governance',policy['model_calls']):
                    state['decision']={**state['decision'],'verdict':'review','reason':'本轮修订额度已达上限，保留原答案待审核','duplicate_of':None}
                    state['phase']='finalize'
                    return
            decision=state['decision']
            proposal=await self.runner.run('e.edit_content.v1',
                {**payload,'edit_mode':decision['suggest_edit'],'review_decision':decision},EditProposal,key=self.role_key(payload))
            if proposal.edit_mode!=decision['suggest_edit'] or type(payload.get('candidate_id')) is not int:
                raise RoleOutputError('修订类型或候选标识不匹配')
            self.guard()
            from app.agent.runtime.group_teams import GovernanceGroup
            GovernanceGroup(self.runner)  # Creates the shared proposal table, without invoking a team.
            candidate = (self.runner.questions.get_candidate(payload['candidate_id'])
                         if self.runner.questions is not None else None)
            if candidate is not None and candidate.get('status') == 'pending':
                from app.agent.runtime.governance_proposals import GovernanceProposalService
                GovernanceProposalService(self.runner.control.path, self.runner.questions).create(
                    self.root, self.revision, payload['candidate_id'], proposal.model_dump())
            with self.runner.control.guards._transaction() as db:
                self.runner.control.roots._assert(db,self.runner.session.lease)
                db.execute("INSERT OR IGNORE INTO runtime_edit_proposals VALUES (?,?,?,?,?,'pending_review')",
                    (self.root,self.revision,payload['candidate_id'],self.role_key(payload),proposal.model_dump_json()))
            state['decision']={**decision,'verdict':'review','reason':'已保存修订建议，原答案未修改','duplicate_of':None}
            state['phase']='finalize'
        elif phase=='finalize':
            decision=state['decision']
            if self.mode=='review':
                state['result']={k:decision[k] for k in ('verdict','confidence','reason','duplicate_of')}
                state['phase']='done'
            else:
                if decision is not None:
                    from app.processing.quality import QuestionQualityGate
                    raw=json.dumps({k:decision[k] for k in ('verdict','confidence','reason','duplicate_of')},ensure_ascii=False)
                    state['assessment']=QuestionQualityGate.apply_model_review(state['assessment'],raw)
                repo.save_candidate_assessment(state['candidate_id'],state['assessment'])
                state['phase']='publish'
        elif phase=='publish':
            result,attempted=self.publication.publish_assessed_candidate(state['candidate_id'],state['assessment'],
                self.context,allow_answer=state['answer_attempts']<self.publication.answer_limit)
            state['answer_attempts']+=int(attempted);state['result'][result]+=1;state['phase']='advance'
        elif phase=='advance':
            state['index']+=1;state['phase']='load'
        elif phase=='finish':state['phase']='done'
        else:raise ValueError('SELECTOR_NO_VALID_ACTION')

    def role_key(self,payload):
        return hashlib.sha256(json.dumps([self.key,payload],ensure_ascii=False,sort_keys=True).encode()).hexdigest()

    async def run(self):
        self.guard()
        if self.state['phase']=='done':return self.state['result']
        remaining=256-self.state['turns']
        if remaining<=0:raise RoleOutputError('治理组轮次已达硬上限，需要核对后继续')
        self.save()
        bridge=TextModelBridge(None)
        team=SelectorGroupChat([GovernanceRoleAgent(name,self) for name in
            ('E_Planner','E_QualityReviewer','E_ContentEditor','E_Publisher')],model_client=bridge,
            selector_func=lambda messages:select_speaker(self.state['phase']),allow_repeated_speaker=True,
            max_turns=remaining,termination_condition=FunctionalTermination(
                lambda messages:self.failure is not None or self.state['phase']=='done'))
        async def consume():
            async for event in team.run_stream(task='仅治理本次受控候选，按持久阶段继续。',cancellation_token=self.token):pass
        pending=asyncio.create_task(consume())
        try:
            await asyncio.shield(pending)
            if self.failure is not None:raise self.failure
            if self.state['phase']!='done':raise RoleOutputError('治理组提前结束，保留待核对')
            return self.state['result']
        except asyncio.CancelledError:
            self.runner.session.cancelled.set()
            self.token.cancel();await asyncio.gather(pending,return_exceptions=True);raise
        except BudgetExhausted:
            self.save('blocked');raise
        finally:
            self.token.cancel();await bridge.close()

    def run_sync(self):
        try:asyncio.get_running_loop()
        except RuntimeError:return asyncio.run(self.run())
        raise RuntimeError('同步治理组不能阻塞正在运行的事件循环')
