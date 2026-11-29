"""Read-only B question answering SelectorGroupChat."""
import asyncio
import re
from pathlib import Path
import inspect
import json
import hashlib
from autogen_agentchat.agents import BaseChatAgent
from autogen_agentchat.base import Response
from autogen_agentchat.conditions import FunctionalTermination
from autogen_agentchat.messages import TextMessage
from autogen_agentchat.teams import SelectorGroupChat
from autogen_core import CancellationToken
from app.agent.runtime.model_client import TextModelBridge
from app.agent.runtime.autogen_adapter import AutoGenAdapter
from app.agent.runtime.contracts import RunRequest
from app.search.service import SearchService

PHASES={'resolve':'B_Planner','retrieve':'B_Retriever','inspect':'B_EvidenceInspector','answer':'B_Answerer','validate':'B_CitationChecker','finish':'B_CitationChecker'}
def select_speaker(phase):
    if phase not in PHASES: raise ValueError('SELECTOR_NO_VALID_ACTION')
    return PHASES[phase]

def evidence_key(item):
    return tuple(item.get(key) for key in ('kind','question_id','asset_sha256','location','url','text'))

class QAAgent(BaseChatAgent):
    def __init__(self,name,owner):
        super().__init__(name,'只读题库问答角色，不可写题库、采集或调用外网')
        self.owner=owner
    @property
    def produced_message_types(self): return (TextMessage,)
    async def on_reset(self,cancellation_token): pass
    async def on_messages(self,messages,cancellation_token):
        try:
            if cancellation_token.is_cancelled(): raise asyncio.CancelledError()
            pending=asyncio.create_task(self.owner.step(self.name))
            self.owner.token.link_future(pending)
            await pending
        except BaseException as error:
            self.owner.failure=error
        return Response(chat_message=TextMessage(source=self.name,content=self.owner.state['phase']))

class QAGroupChat:
    def __init__(self,search,model,query,*,previous_question=None,root_path=None,on_delta=None,
                 runtime=None,request=None,evidence_policy='strict_bank',answer_style=None,
                 private_context=None):
        if evidence_policy not in ('strict_bank','explain_with_model'):
            raise ValueError('无效问答证据策略')
        self.search,self.model=search,model
        self.query=(f'{previous_question} {query}' if previous_question and re.match(r'^(它|这|这个|那)',query) else query)
        self.root_path=Path(root_path or '.')
        self.on_delta=on_delta
        self.runtime=runtime or AutoGenAdapter(self.root_path/'agent-runtime.sqlite')
        self.request=request or RunRequest(conversation_id='local-qa',group='B')
        if self.request.group!='B':raise ValueError('只允许B问答请求')
        self.evidence_policy=evidence_policy
        self.answer_style=answer_style
        self.private_context = private_context
        self.token=CancellationToken();self.failure=None
        self.roles=[];self.write_tools=[]
        self.state={'phase':'resolve','citations':[],'answer':'','answer_origin':'bank_grounded',
                    'retrieval_rounds':0,'retrieval_queries':[]}
        with self.runtime._connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS runtime_qa_groups (
                run_id TEXT PRIMARY KEY, input_hash TEXT NOT NULL, status TEXT NOT NULL, result_json TEXT);
                CREATE TABLE IF NOT EXISTS runtime_qa_group_events (
                run_id TEXT NOT NULL, sequence INTEGER NOT NULL, speaker TEXT NOT NULL,
                phase TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY(run_id,sequence));''')

    def begin(self):
        digest=hashlib.sha256(json.dumps([self.request.model_dump(),self.query,self.evidence_policy,'b-groupchat-v1'],
                                        ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        with self.runtime._connect() as db:
            inserted=db.execute("INSERT OR IGNORE INTO runtime_qa_groups VALUES (?,?,'running',NULL)",
                                (self.request.run_id,digest)).rowcount
            row=db.execute('SELECT * FROM runtime_qa_groups WHERE run_id=?',(self.request.run_id,)).fetchone()
        if not inserted:
            if row['input_hash']!=digest:raise RuntimeError('同一问答运行标识的输入发生冲突')
            if row['status']!='completed':raise RuntimeError('问答运行未完成，请核对；不会自动重复模型请求')
            return json.loads(row['result_json'])

    def finish(self,status,result=None):
        with self.runtime._connect() as db:
            db.execute('UPDATE runtime_qa_groups SET status=?,result_json=? WHERE run_id=?',
                       (status,json.dumps(result,ensure_ascii=False) if result is not None else None,self.request.run_id))

    def audit(self,speaker,phase,status):
        with self.runtime._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            sequence=db.execute('SELECT COALESCE(MAX(sequence),0)+1 FROM runtime_qa_group_events WHERE run_id=?',
                                (self.request.run_id,)).fetchone()[0]
            db.execute('INSERT INTO runtime_qa_group_events VALUES (?,?,?,?,?)',
                       (self.request.run_id,sequence,speaker,phase,status))
    def guard(self):
        if self.token.is_cancelled(): raise asyncio.CancelledError()
    async def step(self,speaker):
        self.guard();phase=self.state['phase']
        if speaker!=select_speaker(phase): raise ValueError('SELECTOR_ILLEGAL_SPEAKER')
        self.audit(speaker,phase,'started')
        if not self.roles or self.roles[-1]!=speaker:self.roles.append(speaker)
        if phase=='resolve': self.state['phase']='retrieve'
        elif phase=='retrieve':
            # B is allowed one bounded read-only refinement when the first
            # query has no evidence. It never writes, calls a source tool, or
            # loops on model output.
            query = self.query if self.state['retrieval_rounds'] == 0 else self.query + ' 面试题'
            self.state['retrieval_rounds'] += 1
            self.state['retrieval_queries'].append(query)
            prepared=await asyncio.to_thread(self.search._prepare_answer,query,read_only=True)
            self.state['citations']=prepared.get('citations',[])
            self.state['knowledge_context']=prepared.get('knowledge_context',[])
            self.prepared=prepared
            if self.private_context:
                self.prepared = {**self.prepared, 'private_context': self.private_context}
            self.state['phase']='inspect'
        elif phase=='inspect':
            evidence=[];seen=set()
            for item in self.state['citations']:
                key=evidence_key(item)
                if not isinstance(item.get('text'),str) or not item['text'].strip() or key in seen:continue
                seen.add(key);evidence.append(item)
            self.state['citations']=evidence[:5]
            self.prepared={**self.prepared,'citations':self.state['citations']}
            if not self.state['citations'] and self.state['retrieval_rounds'] < 2:
                self.state['phase']='retrieve'
            else:self.state['phase']=('answer' if self.state['citations'] or
                self.model is not None and self.evidence_policy=='explain_with_model' else 'finish')
        elif phase=='answer':
            if self.model is None:
                self.state['answer']='没有配置模型，无法生成题库问答。';self.state['phase']='validate'
                self.guard();self.audit(speaker,phase,'completed');return
            runtime=self.runtime or AutoGenAdapter(self.root_path/'agent-runtime.sqlite')
            generator=SearchService(None,self.model).ask_runtime_stream(
                self.query,runtime,self.request,prepared=self.prepared,answer_style=self.answer_style)
            try:
                async for item in generator:
                    self.guard()
                    if item['type']=='delta' and self.on_delta is not None:
                        value=self.on_delta(item['text'])
                        if inspect.isawaitable(value):await value
                    elif item['type']=='complete':
                        self.state['answer']=item['answer']
                        self.state['answer_origin']=item['answer_origin']
            finally:
                await generator.aclose()
            self.state['phase']='validate'
        elif phase=='validate':
            answer=self.state['answer']
            prose=re.sub(r'```[\s\S]*?```|`[^`]*`','',answer)
            refs={int(x) for x in re.findall(r'\[(\d+)\]',prose)}
            if any(value<1 or value>len(self.state['citations']) for value in refs):
                raise ValueError('引用编号超出证据范围')
            documents=getattr(self.search,'_documents',None)
            if self.state['citations'] and callable(documents):
                current=await asyncio.to_thread(documents)
                available={evidence_key(item['result']) for item in current}
                if any(evidence_key(item) not in available for item in self.state['citations']):
                    raise ValueError('回答期间题库证据已发生变化，请重新提问核对')
            self.state['phase']='finish'
        elif phase=='finish':
            self.state['phase']='done'
        self.guard()
        self.audit(speaker,phase,'completed')
    async def run(self):
        self.guard()
        replay=self.begin()
        if replay is not None:return replay
        bridge=TextModelBridge(None)
        team=SelectorGroupChat([QAAgent(n,self) for n in ('B_Planner','B_Retriever','B_EvidenceInspector','B_Answerer','B_CitationChecker')],
            model_client=bridge,selector_func=lambda messages:select_speaker(self.state['phase']),
            allow_repeated_speaker=True,max_turns=8,
            termination_condition=FunctionalTermination(lambda messages:self.failure is not None or self.state['phase']=='done'))
        async def consume():
            async for _ in team.run_stream(task='只读回答题库问题',cancellation_token=self.token): pass
        pending=asyncio.create_task(consume())
        try:
            await asyncio.shield(pending)
            if self.failure is not None: raise self.failure
            if self.state['phase']!='done': raise RuntimeError('问答组提前结束')
            result={'answer':self.state['answer'] or '没有找到足够的题目或文档依据。','citations':self.state['citations'],
                    'answer_origin': self.state['answer_origin'],
                    'roles':self.roles,'write_tools':self.write_tools,
                    'qa_run_id':self.request.run_id,'trace_id':self.request.trace_id,
                    'retrieval_rounds':self.state['retrieval_rounds'],'retrieval_queries':self.state['retrieval_queries'],
                    'citation_validation':
                        'numbering_and_snapshot' if callable(getattr(self.search,'_documents',None)) else 'numbering_only'}
            self.finish('completed',result)
            return result
        except asyncio.CancelledError:
            self.token.cancel();await asyncio.gather(pending,return_exceptions=True)
            self.finish('cancelled');raise
        except BaseException:
            self.finish('failed');raise
        finally:
            self.token.cancel();await bridge.close()
