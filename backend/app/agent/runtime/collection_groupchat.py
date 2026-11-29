"""C group orchestration: real AutoGen team, application-owned effects and state."""
import asyncio
import json
import sqlite3

from autogen_agentchat.agents import BaseChatAgent
from autogen_agentchat.base import Response
from autogen_agentchat.conditions import FunctionalTermination
from autogen_agentchat.messages import TextMessage
from autogen_agentchat.teams import SelectorGroupChat
from autogen_core import CancellationToken

from app.agent.collection_steps import CollectionSteps, WorkflowStopped, NODE_LABELS
from app.agent.runtime.group_teams import current_runner
from app.agent.runtime.model_client import TextModelBridge
from app.agent.streaming import emit_event


ENGINE='autogen_groupchat'


class CollectionGroupPaused(RuntimeError):
    """A bounded team needs explicit human intervention, not a failed write."""


ROLES={'prepare_source':'C_Planner','advance':'C_Planner','finish':'C_Verifier',
       'search':'C_SourceFinder','refine':'C_Planner',
       'collect_web':'C_Collector','collect_keyword':'C_Collector','verify':'C_Verifier'}


def select_speaker(phase):
    if phase not in ROLES:
        raise ValueError('SELECTOR_NO_VALID_ACTION')
    return ROLES[phase]


def collection_engine(tasks,task,requested=ENGINE):
    """Old runtime identities are archived, never resumed or reinterpreted."""
    path=tasks.path.parent/'agent-runtime.sqlite'
    if path.exists():
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_roots'").fetchone():
                row=db.execute('SELECT runtime_kind FROM runtime_roots WHERE root_task_id=?',
                               (f"legacy-task:{task['id']}",)).fetchone()
                if row:return ENGINE if row[0]==ENGINE else 'archived_legacy'
    return requested


def legacy_langgraph_metadata():
    """Describe the retained compatibility path; it is not a new dispatch target."""
    return {'engine':'archived_legacy','status':'archived_read_only',
            'reason':'历史检查点仅供离线审计；正式运行不读取旧检查点，剩余目标需要重新确认',
            'new_dispatch_allowed':False}


class CollectionRoleAgent(BaseChatAgent):
    """A role receives only validated phase state, never arbitrary tool commands."""
    def __init__(self,name,workflow):
        super().__init__(name,description='受控采集组角色；工具权限由后台执行器校验')
        self.workflow=workflow

    @property
    def produced_message_types(self):return (TextMessage,)

    async def on_reset(self,cancellation_token):pass

    async def on_messages(self,messages,cancellation_token):
        owner=self.workflow
        try:
            if cancellation_token.is_cancelled():
                raise WorkflowStopped('组运行已取消')
            step=asyncio.create_task(owner.step(self.name))
            owner.cancel_token.link_future(step)
            await step
        except BaseException as error:
            # Return control through the team normally, then re-raise the original
            # application error. Framework wrappers must not erase budget signals.
            owner.failure=error
        return Response(chat_message=TextMessage(source=self.name,content=json.dumps({
            'phase':owner.state['phase'],'accepted':owner.total,
            'stopped':owner.failure is not None},ensure_ascii=False)))


class CollectionGroupChatWorkflow(CollectionSteps):
    engine=ENGINE

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.runner=current_runner()
        if self.runner is None:raise RuntimeError('GroupChat需要有效根任务作用域')
        self.failure=None
        self.cancel_token=CancellationToken()
        self.state=None
        with self.runner.control.guards._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS collection_group_checkpoints (
                root TEXT NOT NULL, revision INTEGER NOT NULL, state_json TEXT NOT NULL,
                PRIMARY KEY(root,revision))''')

    def save(self):
        with self.runner.control.guards._transaction() as db:
            self.runner.control.roots._assert(db,self.runner.session.lease)
            db.execute('INSERT INTO collection_group_checkpoints VALUES (?,?,?) '
                       'ON CONFLICT(root,revision) DO UPDATE SET state_json=excluded.state_json',
                       (self.runner.session.root['root_task_id'],self.task['version'],
                        json.dumps(self.state,ensure_ascii=False)))

    async def step(self,speaker):
        state=self.state
        if self.cancel_token.is_cancelled():raise asyncio.CancelledError()
        self.guard_without_interrupt(state)
        self.runner.guard()
        phase=state['phase']
        if speaker!=select_speaker(phase):raise ValueError('SELECTOR_ILLEGAL_SPEAKER')
        await emit_event('collection_node_started',{'node':phase,'engine':ENGINE,'speaker':speaker})
        if phase=='verify':
            # Publication receipts, not model estimates, determine accepted totals.
            after=state['after_collection']
            next_phase=(self.route_web_collection(state) if after=='collect_web' else 'advance')
            changes={}
        else:
            changes=await getattr(self,phase)(state)
            updated={**state,**changes}
            routes={'prepare_source':self.route_source,'search':self.route_search,
                    'refine':self.route_refine,'advance':self.route_advance}
            if phase in ('collect_web','collect_keyword'):
                next_phase='verify'
                changes['after_collection']=phase
            elif phase=='finish':next_phase='done'
            else:next_phase=routes[phase](updated)
        if self.cancel_token.is_cancelled():raise asyncio.CancelledError()
        self.total=max(self.total,state['total'],changes.get('total',0))
        self.state={**state,**changes,'phase':next_phase,'last_node':phase,
                    'turns':state['turns']+1,'total':self.total}
        self.save()
        self.tasks.record_event(self.task['id'],'group_role',
            result={'speaker':speaker,'node':phase,'engine':ENGINE,'total':self.total},
            reason=f"{speaker} · {NODE_LABELS.get(phase,'核验有效产出')}",
            key=f"v{self.task['version']}:group:{self.state['turns']}:{phase}",
            run_id=self.run_id,prompt_version='collection-groupchat-v1')
        await emit_event('collection_node_completed',{'node':phase,'total':self.total,
                                                     'engine':ENGINE,'speaker':speaker})

    async def run(self,after):
        with self.runner.control.guards._transaction() as db:
            row=db.execute('SELECT state_json FROM collection_group_checkpoints WHERE root=? AND revision=?',
                (self.runner.session.root['root_task_id'],self.task['version'])).fetchone()
        self.state=json.loads(row[0]) if row else {
            'task_id':self.task['id'],'version':self.task['version'],'index':0,'total':0,
            'query':self.plan.query,'hits':[],'search_round':1,
            'after':after.isoformat() if after else None,'last_node':'',
            'phase':'prepare_source','after_collection':None,'turns':0}
        self.total=self.state['total']
        self.guard_without_interrupt(self.state)
        if self.state['phase']=='done':return self.state
        remaining=64-self.state['turns']
        if remaining<=0:raise CollectionGroupPaused('采集组轮次已达硬上限，已保留进度，需要人工介入')
        bridge=TextModelBridge(None)  # Selector must always return a legal role; no fallback LLM.
        def selector(messages):return select_speaker(self.state['phase'])
        team=SelectorGroupChat([CollectionRoleAgent(name,self) for name in
            ('C_Planner','C_SourceFinder','C_Collector','C_Verifier')],model_client=bridge,
            selector_func=selector,allow_repeated_speaker=True,max_turns=remaining,
            termination_condition=FunctionalTermination(
                lambda messages:self.failure is not None or self.state['phase']=='done'))
        async def consume():
            async for event in team.run_stream(task='执行当前已授权采集计划；从持久阶段继续。',
                                               cancellation_token=self.cancel_token):
                pass  # Framework chat is private; publish only typed stage/tool events.
        pending=asyncio.create_task(consume())
        try:
            # AutoGen drains its runtime inside generator.finally. Shielding gives
            # us control before that drain so no next tool starts after cancel.
            await asyncio.shield(pending)
            if self.failure is not None:raise self.failure
            if self.state['phase']!='done':
                raise CollectionGroupPaused('组运行提前结束，进度已保留，需要人工介入')
            return self.state
        except asyncio.CancelledError:
            self.runner.session.cancelled.set()
            self.cancel_token.cancel()
            await asyncio.gather(pending,return_exceptions=True)
            raise
        finally:
            self.cancel_token.cancel()
            await bridge.close()
