"""Single-step AutoGen roles; application code owns all legal next actions."""
import asyncio
from contextlib import nullcontext
import hashlib
import json
import re

from autogen_agentchat.agents import AssistantAgent
from autogen_core import CancellationToken
from pydantic import BaseModel, ValidationError

from app.agent.runtime.model_client import TextModelBridge
from app.agent.runtime.prompts import build_messages, prompt_fingerprint
from app.agent.runtime.context_builder import ContextBuilder
from app.llm.client import capture_model_gate


ALLOWED_ROLES=frozenset({'c.plan_collection.v1','c.find_sources.v1','c.replan.v1',
    'e.plan_governance.v1','e.review_quality.v1','e.edit_content.v1','d.extract_concepts.v1'})


class RoleOutputError(RuntimeError):
    pass


class GroupRoleRunner:
    def __init__(self,control,session,model_getter,task_getter,questions=None,memory=None):
        self.control,self.session=control,session
        self.model_getter,self.task_getter=model_getter,task_getter
        self.questions=questions
        self.memory=memory
        self.context_builder=ContextBuilder(max_bytes=12000, max_records=50)
        with control.guards._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_group_role_contexts (
                root TEXT NOT NULL, revision INTEGER NOT NULL, role TEXT NOT NULL, step_key TEXT NOT NULL,
                payload_hash TEXT NOT NULL, context_json TEXT NOT NULL,
                PRIMARY KEY(root,revision,role,step_key))''')
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_group_roles (
                root TEXT NOT NULL, revision INTEGER NOT NULL, role TEXT NOT NULL, step_key TEXT NOT NULL,
                input_hash TEXT NOT NULL, prompt_hash TEXT NOT NULL, status TEXT NOT NULL,
                output_json TEXT, PRIMARY KEY(root,revision,role,step_key))''')

    def guard(self):
        self.control.check(self.session)
        task=self.task_getter()
        if (not task or task['version']!=self.session.root['task_revision'] or task['status']!='running'
                or task.get('approved_version')!=task['version']):
            raise RuntimeError('角色任务已停止或版本/授权失效')

    def _remember(self, role, key, parsed):
        if self.memory is None:
            return
        task=self.task_getter() or {}
        owner=str(task.get('owner_user_id') or 'local_user')
        self.memory.append_context(owner, str(task.get('conversation_id') or owner),
            self.session.root['root_task_id'], role[0].upper(), f'role:{role}:{key}', role,
            parsed.model_dump_json()[:4000])

    async def run(self,role,payload,schema:type[BaseModel],*,key):
        if role not in ALLOWED_ROLES or not isinstance(key,str) or not 1<=len(key)<=200:
            raise ValueError('未注册角色或步骤标识')
        self.guard()
        schema_text=json.dumps(schema.model_json_schema(),ensure_ascii=False,sort_keys=True)
        args=(self.session.root['root_task_id'],self.session.root['task_revision'],role,key)
        payload_hash=hashlib.sha256(json.dumps([payload,schema_text],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        evidence=[payload]
        # Candidate reviewers see the current candidate, not earlier verdicts.
        if self.memory is not None and role not in {'e.review_quality.v1','e.edit_content.v1'}:
            task=self.task_getter() or {}
            owner=str(task.get('owner_user_id') or 'local_user')
            private=self.context_builder.build(
                self.memory, owner, self.session.root['root_task_id'], role[0].upper(), limit=50)
            if private['records']:
                evidence.append({'private_group_context': private})
        with self.control.guards._transaction() as db:
            self.control.roots._assert(db,self.session.lease)
            saved=db.execute('SELECT payload_hash,context_json FROM runtime_group_role_contexts WHERE root=? AND revision=? AND role=? AND step_key=?',args).fetchone()
            if saved:
                if saved['payload_hash']!=payload_hash:
                    raise RuntimeError('同一角色步骤业务输入发生变化')
                evidence=json.loads(saved['context_json'])
            else:
                db.execute('INSERT INTO runtime_group_role_contexts VALUES (?,?,?,?,?,?)',(*args,payload_hash,json.dumps(evidence,ensure_ascii=False)))
        messages=build_messages(role,'执行本次受限角色步骤，业务资料见evidence。',
            evidence=evidence,state={'group':role[0],'task_revision':self.session.root['task_revision']})
        messages[0]['content']+='\n当前角色：'+role+'\n本次窄步骤以以下JSON Schema为最终输出契约，覆盖通用角色产物描述；只输出完整JSON，不得调用工具：\n'+schema_text
        encoded=json.dumps(messages,ensure_ascii=False,sort_keys=True)
        if len(encoded.encode())>30000:
            raise ValueError('角色上下文过长，请缩小批次')
        digest=hashlib.sha256(encoded.encode()).hexdigest()
        fingerprint=hashlib.sha256((prompt_fingerprint(role)+schema_text).encode()).hexdigest()
        with self.control.guards._transaction() as db:
            existing=db.execute('SELECT * FROM runtime_group_roles WHERE root=? AND revision=? AND role=? AND step_key=?',args).fetchone()
            if existing:
                if existing['input_hash']!=digest or existing['prompt_hash']!=fingerprint:
                    raise RuntimeError('同一角色步骤输入发生变化')
                if existing['status']=='completed':
                    parsed=schema.model_validate_json(existing['output_json'])
                    self._remember(role,key,parsed)
                    return parsed
                if existing['status']!='blocked':
                    raise RoleOutputError('此角色步骤未完成，请核对；不会自动重复模型请求')
                self.control.roots._assert(db,self.session.lease)
                db.execute("UPDATE runtime_group_roles SET status='running' WHERE root=? AND revision=? AND role=? AND step_key=?",args)
            else:
                db.execute('INSERT INTO runtime_group_roles VALUES (?,?,?,?,?,?,?,NULL)',(*args,digest,fingerprint,'running'))
        model=self.model_getter()
        if model is None:
            self._finish(args,'blocked')
            raise RoleOutputError('模型未配置')
        bridge=TextModelBridge(model,max_output_tokens=1024)
        token=CancellationToken()
        dispatched=False
        try:
            from app.llm.metering import resource_scope,meter_request
            with resource_scope(self.control.path,self.session.root['root_task_id'],self.session.root['trace_id'],role[0].upper()),meter_request(
                    messages,1024,getattr(model,'chat_model','injected_provider')) as usage,self.control.model_call(self.session),capture_model_gate(lambda:nullcontext()):
                agent=AssistantAgent(role.replace('.','_'),model_client=bridge,
                    system_message=messages[0]['content'],max_tool_iterations=1)
                dispatched=True
                result=await agent.run(task=messages[1]['content'],cancellation_token=token)
                if usage:usage.output(result.messages[-1].content)
            self.guard()
            raw=result.messages[-1].content
            if not isinstance(raw,str): raise RoleOutputError('角色未返回文本结构')
            raw=re.sub(r'^```(?:json)?\s*|\s*```$','',raw.strip())
            try:
                parsed=schema.model_validate_json(raw)
            except ValidationError:
                raise RoleOutputError('角色输出未通过结构校验，未自动重试') from None
            self._finish(args,'completed',parsed.model_dump_json())
            self._remember(role,key,parsed)
            return parsed
        except BaseException as error:
            token.cancel()
            self._finish(args,'failed' if dispatched else 'blocked')
            if isinstance(error,(asyncio.CancelledError,GeneratorExit,RoleOutputError)):
                raise
            # Control/budget failures retain their types for the root coordinator.
            from app.agent.runtime.guards import GuardError
            if isinstance(error,GuardError): raise
            raise RoleOutputError('角色生成失败，未自动重复请求') from None
        finally:
            await bridge.close()

    def _finish(self,args,status,output=None):
        with self.control.guards._transaction() as db:
            db.execute('UPDATE runtime_group_roles SET status=?,output_json=? WHERE root=? AND revision=? AND role=? AND step_key=?',
                       (status,output,*args))

    def run_sync(self,*args,**kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.run(*args,**kwargs))
        raise RuntimeError('同步角色接口不能阻塞正在运行的事件循环')
