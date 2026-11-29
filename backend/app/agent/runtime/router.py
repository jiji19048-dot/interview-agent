"""Top-level semantic Router plus deterministic capability Dispatcher.

No native tools, business plans, approvals, or group-private history are exposed.
"""
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from contextlib import closing
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel,ConfigDict,Field

from app.agent.intent import IntentDecision,IntentName,IntentRouter
from app.agent.runtime.autogen_adapter import AutoGenAdapter
from app.agent.runtime.contracts import RunRequest
from app.agent.runtime.prompts import build_messages,prompt_fingerprint


class SemanticDecision(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    intent:Literal['chat','product_help','knowledge_qa','task_create','task_modify','task_run',
                   'task_control','task_status','clarify','qa','task']
    reason:str=Field(default='',max_length=160)
    question:str|None=Field(default=None,max_length=200)
    action:Literal['pause','resume','cancel']|None=None
    task_id:int|None=Field(default=None,ge=1)


class RouterDispatch(BaseModel):
    model_config=ConfigDict(extra='forbid',frozen=True,strict=True)
    event_id:str=Field(min_length=1,max_length=100)
    conversation_id:int=Field(ge=1)
    intent:IntentName
    target_group:Literal['A','B','C','D','E','F','system']
    capability:str
    handler:Literal['chat','help','rag','plan','control','status','clarify']
    requires_confirmation:bool
    reason:str=Field(default='',max_length=160)
    decision:IntentDecision
    trace_id:str


CAPABILITIES={
    'chat.respond':('A','chat',False),'product.explain':('A','help',False),
    'knowledge.answer':('B','rag',False),'questions.collect':('C','plan',True),
    'graph.discover':('D','plan',True),'graph.inspect':('D','help',False),
    'learning.inspect':('F','help',False),'collection.inspect':('C','help',False),
    'taxonomy.inspect':('E','help',False),'task.inspect':('system','status',False),
    'task.control':('system','control',True),'request.clarify':('A','clarify',False)}
INTENT_CAPABILITY={'chat':'chat.respond','product_help':'product.explain','knowledge_qa':'knowledge.answer',
    'task_create':'questions.collect','task_modify':'questions.collect','task_run':'questions.collect',
    'task_control':'task.control','task_status':'task.inspect','clarify':'request.clarify'}


class _SemanticNeeded(Exception):pass


class _Capture:
    def answer(self,prompt):raise _SemanticNeeded()


class _Fixed:
    def __init__(self,value):self.value=value
    def answer(self,prompt):return self.value


class RouterController:
    def __init__(self,path):
        self.runtime=AutoGenAdapter(path)
        with self.runtime._connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS runtime_router_decisions (
                event_id TEXT PRIMARY KEY, conversation_id INTEGER NOT NULL, input_hash TEXT NOT NULL,
                trace_id TEXT NOT NULL, provenance TEXT NOT NULL, status TEXT NOT NULL, dispatch_json TEXT);
                CREATE TABLE IF NOT EXISTS runtime_router_events (
                event_id TEXT NOT NULL, phase TEXT NOT NULL, trace_id TEXT NOT NULL,
                PRIMARY KEY(event_id,phase));
                CREATE TABLE IF NOT EXISTS runtime_router_relays (
                handoff_id TEXT PRIMARY KEY, root TEXT NOT NULL, revision INTEGER NOT NULL,
                capability TEXT NOT NULL, target_group TEXT NOT NULL, trace_id TEXT NOT NULL,
                status TEXT NOT NULL);''')

    async def route(self,event_id,conversation_id,text,*,model=None,previous=None,previous_reply=None,
                    recent_messages=None,forced=None,capability_hint=None,model_call_limit=1):
        if not isinstance(event_id,str) or not 1<=len(event_id)<=100 or type(conversation_id) is not int or conversation_id<1:
            raise ValueError('非法路由事件身份')
        if model_call_limit not in (0,1):raise ValueError('Router每条消息最多一次模型调用')
        history=[{'group':'router','role':m['role'],'content':m['content'][:300]}
                 for m in (recent_messages or [])[-12:]]
        identity=[conversation_id,text,previous.model_dump() if previous else None,previous_reply,history,
                  forced.model_dump() if forced else None,capability_hint,model_call_limit,'router-autogen-v1']
        digest=hashlib.sha256(json.dumps(identity,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        with self.runtime._connect() as db:
            inserted=db.execute("INSERT OR IGNORE INTO runtime_router_decisions VALUES (?,?,?,?,?,'running',NULL)",
                (event_id,conversation_id,digest,uuid4().hex,'pending')).rowcount
            row=db.execute('SELECT * FROM runtime_router_decisions WHERE event_id=?',(event_id,)).fetchone()
        if not inserted:
            if row['input_hash']!=digest:raise RuntimeError('同一路由事件的输入发生冲突')
            if row['dispatch_json'] is None:raise RuntimeError('路由事件未完成，不自动重复模型请求')
            return self.validate_dispatch(json.loads(row['dispatch_json']))
        trace_id=row['trace_id'];provenance='rule'
        try:
            if forced is not None:
                decision=forced
            else:
                try:
                    decision=IntentRouter(_Capture() if model is not None else None).route(
                        text,previous,previous_reply,recent_messages)
                except _SemanticNeeded:
                    request=RunRequest(conversation_id=str(conversation_id),group='Router',
                        root_task_id='route:'+hashlib.sha256(event_id.encode()).hexdigest(),
                        run_id='router:'+hashlib.sha256(event_id.encode()).hexdigest(),trace_id=trace_id,
                        model_call_limit=model_call_limit,max_output_tokens=512,
                        prompt_fingerprint=prompt_fingerprint('router.route.v1'))
                    messages=build_messages('router.route.v1',text,history=history,state={
                        'group':'router','previous_plan':previous.model_dump() if previous else None,
                        'previous_reply':previous_reply,'capabilities':list(CAPABILITIES)})
                    messages[0]['content']+='\n当前角色：Router。意图分类，不做任务拆解，不调用工具，不生成授权。只返回以下窄Schema的完整JSON：\n'+json.dumps(SemanticDecision.model_json_schema(),ensure_ascii=False)
                    parts=[]
                    try:
                        async for event in self.runtime.stream(request,model,messages):
                            if event.type=='text.delta':parts.append(event.text)
                        raw=re.sub(r'^```(?:json)?\s*|\s*```$','',''.join(parts).strip())
                        parsed=SemanticDecision.model_validate_json(raw)
                        decision=IntentRouter(_Fixed(parsed.model_dump_json())).route(text,previous,previous_reply,recent_messages)
                        provenance='autogen'
                    except (ValueError,RuntimeError,TypeError):
                        decision=IntentRouter(None).route(text,previous,previous_reply,recent_messages)
                        provenance='fallback'
            capability=capability_hint or INTENT_CAPABILITY[decision.intent]
            if capability not in CAPABILITIES:raise ValueError('能力未注册')
            group,handler,confirmation=CAPABILITIES[capability]
            dispatch=RouterDispatch(event_id=event_id,conversation_id=conversation_id,intent=decision.intent,
                target_group=group,capability=capability,handler=handler,requires_confirmation=confirmation,
                reason=decision.reason,decision=decision,trace_id=trace_id)
            self.validate_dispatch(dispatch.model_dump())
            with self.runtime._connect() as db:
                db.execute("UPDATE runtime_router_decisions SET provenance=?,status='dispatched',dispatch_json=? WHERE event_id=?",
                    (provenance,dispatch.model_dump_json(),event_id))
                for phase in ('classified','dispatched'):
                    db.execute('INSERT OR IGNORE INTO runtime_router_events VALUES (?,?,?)',(event_id,phase,trace_id))
            return dispatch
        except BaseException:
            with self.runtime._connect() as db:
                db.execute("UPDATE runtime_router_decisions SET status='interrupted' WHERE event_id=?",(event_id,))
            raise

    @staticmethod
    def validate_dispatch(value):
        dispatch=RouterDispatch.model_validate(value)
        if CAPABILITIES.get(dispatch.capability)!=(dispatch.target_group,dispatch.handler,dispatch.requires_confirmation):
            raise ValueError('路由能力与执行处理器不匹配')
        allowed={'help':{'product_help'},'plan':{'task_create','task_modify','task_run'},
                 'chat':{'chat'},'rag':{'knowledge_qa'},'control':{'task_control'},
                 'status':{'task_status'},'clarify':{'clarify'}}
        if dispatch.intent not in allowed[dispatch.handler] or dispatch.decision.intent!=dispatch.intent:
            raise ValueError('路由意图与处理器不匹配')
        return dispatch

    def aggregate(self,dispatch,response):
        dispatch=self.validate_dispatch(dispatch.model_dump() if isinstance(dispatch,RouterDispatch) else dispatch)
        row=self.inspect(dispatch.event_id)
        if row is None or row['dispatch_json']!=dispatch.model_dump_json():raise ValueError('路由结果未经过受控派发')
        if response.get('conversation_id')!=dispatch.conversation_id:raise ValueError('结果不属于当前会话')
        if response.get('task') and response['task'].get('conversation_id')!=dispatch.conversation_id:
            raise ValueError('任务结果不属于当前会话')
        with self.runtime._connect() as db:
            db.execute("UPDATE runtime_router_decisions SET status='aggregated' WHERE event_id=?",(dispatch.event_id,))
            db.execute('INSERT OR IGNORE INTO runtime_router_events VALUES (?,?,?)',
                (dispatch.event_id,'aggregated',dispatch.trace_id))
        return {**response,'routing':{'target_group':dispatch.target_group,'capability':dispatch.capability,
                'event_id':dispatch.event_id,'trace_id':dispatch.trace_id}}

    def dispatch_handler(self,value,conversation_id,event_id):
        dispatch=self.validate_dispatch(value)
        if (dispatch.event_id,dispatch.conversation_id)!=(event_id,conversation_id):
            raise ValueError('路由事件不属于当前会话或请求')
        row=self.inspect(event_id)
        if row is None or row['dispatch_json']!=dispatch.model_dump_json():
            raise ValueError('路由未经过后端受控派发')
        return dispatch.handler

    def inspect(self,event_id):
        with self.runtime._connect() as db:
            row=db.execute('SELECT * FROM runtime_router_decisions WHERE event_id=?',(event_id,)).fetchone()
            return dict(row) if row is not None else None

    @staticmethod
    def public_routes(path,conversation_id):
        path=Path(path)
        if not path.exists():return []
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as db:
            db.row_factory=sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_router_decisions'").fetchone():return []
            rows=db.execute('SELECT event_id,trace_id,provenance,status,dispatch_json FROM runtime_router_decisions WHERE conversation_id=? ORDER BY rowid',
                            (conversation_id,)).fetchall()
            result=[]
            for row in rows:
                dispatch=json.loads(row['dispatch_json']) if row['dispatch_json'] else {}
                result.append({key:row[key] for key in ('event_id','trace_id','provenance','status')} |
                    {key:dispatch.get(key) for key in ('target_group','capability','handler','requires_confirmation')})
            return result

    @classmethod
    def synchronize_handoff(cls,store,handoff_id):
        from app.agent.runtime.handoffs import CAPABILITIES as HANDOFF_CAPABILITIES
        state=store.state(handoff_id)
        if state.result is None:return
        if HANDOFF_CAPABILITIES.get(state.request.capability)!=state.target_group:
            raise ValueError('交接能力与目标组不匹配')
        router=cls(store.path)
        with router.runtime._connect() as db:
            db.execute('INSERT INTO runtime_router_relays VALUES (?,?,?,?,?,?,?) '
                'ON CONFLICT(handoff_id) DO UPDATE SET status=excluded.status',
                (handoff_id,state.root_task_id,state.task_revision,state.request.capability,state.target_group,state.trace_id,state.status))

    @classmethod
    def relay_handoff(cls,store,handoff_id,handler):
        """Typed requests use the capability registry, never an extra LLM guess."""
        from app.agent.runtime.handoffs import CAPABILITIES as HANDOFF_CAPABILITIES
        state=store.state(handoff_id)
        if HANDOFF_CAPABILITIES.get(state.request.capability)!=state.target_group:
            raise ValueError('交接能力与目标组不匹配')
        router=cls(store.path)
        with router.runtime._connect() as db:
            db.execute("INSERT OR IGNORE INTO runtime_router_relays VALUES (?,?,?,?,?,?,'dispatched')",
                (handoff_id,state.root_task_id,state.task_revision,state.request.capability,state.target_group,state.trace_id))
        try:
            result=store.execute(handoff_id,handler)
        except BaseException:
            with router.runtime._connect() as db:
                db.execute("UPDATE runtime_router_relays SET status='needs_attention' WHERE handoff_id=?",(handoff_id,))
            raise
        with router.runtime._connect() as db:
            db.execute('UPDATE runtime_router_relays SET status=? WHERE handoff_id=?',(result.status,handoff_id))
        return result
