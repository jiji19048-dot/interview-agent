"""D knowledge graph discovery GroupChat; candidates only, formal graph stays guarded."""
import asyncio
from pathlib import Path
from autogen_agentchat.agents import BaseChatAgent
from autogen_agentchat.base import Response
from autogen_agentchat.conditions import FunctionalTermination
from autogen_agentchat.messages import TextMessage
from autogen_agentchat.teams import SelectorGroupChat
from autogen_core import CancellationToken
from app.agent.runtime.model_client import TextModelBridge

PHASES={'plan':'D_Planner','extract':'D_KnowledgeExtractor','analyze':'D_GraphAnalyst','finish':'D_GraphAnalyst'}
def select_speaker(phase):
    if phase not in PHASES:raise ValueError('SELECTOR_NO_VALID_ACTION')
    return PHASES[phase]

class GraphAgent(BaseChatAgent):
    def __init__(self,name,owner):super().__init__(name,'受控知识图谱角色；不直接发布正式节点/关系');self.owner=owner
    @property
    def produced_message_types(self):return (TextMessage,)
    async def on_reset(self,cancellation_token):pass
    async def on_messages(self,messages,cancellation_token):
        try:
            step=asyncio.create_task(self.owner.step(self.name));self.owner.token.link_future(step);await step
        except BaseException as error:self.owner.failure=error
        return Response(chat_message=TextMessage(source=self.name,content=self.owner.state['phase']))

class GraphGroupChat:
    def __init__(self,*,scan_call=None,read_call=None,analysis_call=None,root_path=None,run_key='graph',runner=None):
        self.scan_call,self.read_call,self.runner=scan_call,read_call,runner
        self.analysis_call=analysis_call
        self.root_path=Path(root_path or '.');self.run_key=run_key
        self.token=CancellationToken();self.failure=None;self.roles=[];self.write_tools=[]
        self.state={'phase':'plan','result':None}
    async def step(self,speaker):
        self.guard();phase=self.state['phase']
        if speaker!=select_speaker(phase):raise ValueError('SELECTOR_ILLEGAL_SPEAKER')
        if not self.roles or self.roles[-1]!=speaker:self.roles.append(speaker)
        if phase=='plan':
            if self.read_call is not None:self.state['phase']='analyze'
            else:self.state['phase']='extract'
        elif phase=='analyze':
            if self.read_call is not None:self.state['result']=await self.read_call()
            elif self.analysis_call is not None:
                self.state['result']={**self.state['result'],'graph_analysis':await self.analysis_call()}
            self.state['phase']='finish'
        elif phase=='extract':
            self.state['result']=await self.scan_call()
            if 'scanned' not in self.state['result']:raise RuntimeError('知识扫描未产生可信完成回执，请核对执行状态')
            self.state['phase']='analyze'
        elif phase=='finish':self.state['phase']='done'
        self.guard()
        if self.runner is not None:
            with self.runner.control.guards._transaction() as db:
                self.runner.control.roots._assert(db,self.runner.session.lease)
                db.execute('CREATE TABLE IF NOT EXISTS runtime_graph_events (root TEXT,revision INTEGER,run_key TEXT,speaker TEXT,phase TEXT,PRIMARY KEY(root,revision,run_key,phase))')
                db.execute('INSERT OR IGNORE INTO runtime_graph_events VALUES (?,?,?,?,?)',(self.runner.session.root['root_task_id'],self.runner.session.root['task_revision'],self.run_key,speaker,phase))
    def guard(self):
        if self.token.is_cancelled():raise asyncio.CancelledError()
        if self.runner is not None:self.runner.guard()
    async def run(self):
        if self.scan_call is None and self.read_call is None:raise ValueError('D组缺少执行端口')
        bridge=TextModelBridge(None)
        team=SelectorGroupChat([GraphAgent(n,self) for n in ('D_Planner','D_KnowledgeExtractor','D_GraphAnalyst')],
            model_client=bridge,selector_func=lambda m:select_speaker(self.state['phase']),
            allow_repeated_speaker=True,max_turns=8,termination_condition=FunctionalTermination(lambda m:self.failure is not None or self.state['phase']=='done'))
        async def consume():
            async for _ in team.run_stream(task='执行D组受控图谱任务',cancellation_token=self.token):pass
        pending=asyncio.create_task(consume())
        try:
            await asyncio.shield(pending)
            if self.failure is not None:raise self.failure
            if self.state['phase']!='done':raise RuntimeError('D组提前结束')
            return {'result':self.state['result'] or {},'roles':self.roles,'write_tools':self.write_tools}
        except asyncio.CancelledError:
            if self.runner is not None:self.runner.session.cancelled.set()
            self.token.cancel();await asyncio.gather(pending,return_exceptions=True);raise
        finally:self.token.cancel();await bridge.close()
