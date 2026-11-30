import asyncio
import inspect
import re
import time

from app.agent.planner import TaskPlanner
from app.agent.intent import IntentDecision, IntentRouter
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.search.service import SearchService
from app.questions.categories import taxonomy_request
from app.knowledge.agent import (knowledge_request, knowledge_discovery_request,
                                  knowledge_discovery_full_scan_request,
                                  knowledge_discovery_read_request, format_knowledge_result,
                                  format_knowledge_discovery_read)
from app.knowledge.improvement import improvement_request, improvement_read_request
from app.practice.agent import practice_request,practice_create_request,format_summary,format_review
from app.agent.streaming import emit_event, event_sink_active
from app.agent.runtime.autogen_adapter import AutoGenAdapter
from app.agent.runtime.contracts import RunRequest
from app.agent.runtime.prompts import build_messages, prompt_fingerprint
from app.agent.runtime.context_builder import ContextBuilder


class AgentService:
    def __init__(self, repository: AgentRepository, search: SearchService, model_getter,
                 tools, executor=None):
        self.repository = repository
        self.search = search
        self.model_getter = model_getter
        self.tools = tools
        self.executor = executor
        self._text_runtime = None
        self._router_controller = None
        self._context_builder = ContextBuilder(max_bytes=12000, max_records=50)
        from app.agent.event_store import AgentEventStore
        self.event_store=AgentEventStore(repository)
        self.event_store.recover_interrupted()
        if executor is not None:
            executor.workflow_dispatcher = self.execute_approved_task

    def text_runtime(self):
        if self._text_runtime is None:
            self._text_runtime = AutoGenAdapter(self.repository.path.parent / 'agent-runtime.sqlite')
        return self._text_runtime

    def router(self):
        if self._router_controller is None:
            from app.agent.runtime.router import RouterController
            self._router_controller=RouterController(self.repository.path.parent/'agent-runtime.sqlite')
        return self._router_controller

    def _conversation_preferences(self, conversation_id: int) -> list[dict]:
        if self.executor is None or not hasattr(self.executor, 'memory'):
            return []
        return self.executor.memory.recall_preferences('local_user', str(conversation_id))

    def _group_context(self, conversation_id: int, group: str) -> dict:
        """Build a bounded private context envelope for the current conversation."""
        if self.executor is None or not hasattr(self.executor, 'memory'):
            return {'schema': 'group-context.v1', 'records': [], 'source_event_ids': [],
                    'omitted_count': 0, 'complete': True}
        return self._context_builder.build(
            self.executor.memory, 'local_user', f'conversation:{conversation_id}', group)

    def _remember_group_message(self, conversation_id: int, group: str,
                                message: dict, role: str) -> None:
        if self.executor is None or not hasattr(self.executor, 'memory'):
            return
        self.executor.memory.append_context(
            'local_user', str(conversation_id), f'conversation:{conversation_id}', group,
            f"message:{message['id']}", role, str(message.get('content', ''))[:4000])

    def _record_user(self, conversation_id: int, mode: str, content: str,
                     decision: IntentDecision, route_ms: int,
                     task_id: int | None = None) -> dict:
        message = self.repository.add_message(conversation_id, "user", mode, content, task_id)
        self.repository.record_route_event(
            conversation_id, message["id"], decision.intent, decision.reason, route_ms,
            prompt_version='router-autogen-v1',
        )
        return message

    def _referenced_task(self, conversation_id: int, content: str,
                         explicit_id: int | None, recent_messages: list[dict]) -> dict | None:
        tasks = self.repository.list_tasks(conversation_id, limit=50)
        named = re.search(r"(?:任务|计划)\s*[#＃]?(\d+)", content)
        target_id = explicit_id or (int(named.group(1)) if named else None)
        if target_id is not None:
            task = self.repository.get_task(target_id)
            if task is None or task["conversation_id"] != conversation_id:
                raise ValueError("Task does not belong to this conversation")
            return task
        if len(tasks) == 1:
            return tasks[0]
        if re.search(r"刚才|上次|上一条|上一个|这个|该任务|刚刚", content):
            for message in reversed(recent_messages):
                if message["task_id"]:
                    return next((task for task in tasks if task["id"] == message["task_id"]), None)
        return None

    def _simple_reply(self, conversation_id: int, content: str, mode: str,
                      reply: str, *, task: dict | None = None, action: str | None = None,
                      schedule_id: int | None = None, decision: IntentDecision, route_ms: int) -> dict:
        task_id = task["id"] if task else None
        self._record_user(conversation_id, mode, content, decision, route_ms, task_id)
        self.repository.add_message(conversation_id, "assistant", mode, reply, task_id)
        result = {"mode": mode, "answer": {"answer": reply, "citations": []},
                  "conversation_id": conversation_id}
        if task:
            result["task"] = task
        if action:
            result["action"] = action
        if schedule_id is not None:
            result["schedule_id"] = schedule_id
        return result

    async def send(self, conversation_id: int, mode: str, content: str,
                   task_id: int | None = None, event_sink=None) -> dict:
        from app.agent.conversation_coordinator import ConversationCoordinator
        from app.llm.settings import model_configuration_snapshot
        with model_configuration_snapshot(self.repository.path.parent):
            return await ConversationCoordinator(self).send(conversation_id, mode, content, task_id, event_sink)

    async def _stream_model_text(self, model, prompt):
        streamer = getattr(model, 'answer_stream', None)
        if not callable(streamer):
            yield await asyncio.to_thread(model.answer, prompt)
            return
        iterator = streamer(prompt)
        if inspect.isawaitable(iterator):
            iterator = await iterator
        emitted = False
        try:
            if hasattr(iterator, '__aiter__'):
                async for chunk in iterator:
                    if chunk:
                        emitted = True
                        yield str(chunk)
            else:
                for chunk in iterator:
                    if chunk:
                        emitted = True
                        yield str(chunk)
        except RuntimeError:
            if emitted:
                raise
            yield await asyncio.to_thread(model.answer, prompt)

    async def execute_approved_task(self, task_id: int, event_sink=None) -> dict | None:
        from app.agent.conversation_coordinator import ConversationCoordinator
        if event_sink is not None:
            return await ConversationCoordinator(self).execute_approved_task(task_id, event_sink)
        task=self.repository.get_task(task_id)
        if task is None or task['status'] in {'awaiting_approval','cancelled'}:return task
        from uuid import uuid4
        operation,_=self.event_store.begin(task['conversation_id'],'host:'+uuid4().hex,{'task_id':task_id})
        async def sink(kind,payload):self.event_store.append(operation['id'],kind,payload)
        await sink('turn_started',{'mode':'task_execute','task_id':task_id})
        try:
            result=await ConversationCoordinator(self).execute_approved_task(task_id,sink)
            result=result or self.repository.get_task(task_id)
            if result and result['status'] not in {'queued','running','awaiting_approval'}:
                await sink('task_stopped',result)
                self.event_store.close_stopped_task_operations(task_id,operation['id'])
            await sink('turn_completed',{'mode':'task_execute','task_id':task_id,'status':result['status'] if result else 'needs_attention'})
            self.event_store.finish(operation['id'],'completed')
            return result
        except BaseException:
            self.event_store.finish(operation['id'],'interrupted')
            raise

    async def _load_context(self, state) -> dict:
        conversation_id, mode, content = state['conversation_id'], state['mode'], state['content']
        task_id = state.get('task_id')
        if self.repository.get_conversation(conversation_id) is None:
            raise ValueError("Conversation does not exist")
        content = content.strip()
        if not content:
            raise ValueError("Message cannot be blank")
        if mode not in {"auto", "task", "qa"}:
            raise ValueError("Unknown conversation mode")
        recent_messages = self.repository.list_messages(conversation_id)[-12:]
        previous_reply = None
        if IntentRouter.might_be_help_followup(content):
            for message in reversed(recent_messages):
                if message["role"] == "assistant":
                    if IntentRouter.is_help_reply(message["content"]):
                        previous_reply = message["content"]
                    break
        help_answer = IntentRouter.help_answer(content, previous_reply)
        previous = None
        run_once = TaskPlanner.is_run_once_followup(content)
        if mode != "qa":
            previous = self._referenced_task(conversation_id, content, task_id, recent_messages)
        return {'content': content, 'recent_messages': recent_messages, 'previous': previous,
                'preferences': self._conversation_preferences(conversation_id),
                'previous_reply': previous_reply, 'help_answer': help_answer, 'run_once': run_once}

    async def _route_message(self, state) -> dict:
        conversation_id, mode, content = state['conversation_id'], state['mode'], state['content']
        recent_messages, previous = state['recent_messages'], state.get('previous')
        previous_reply, help_answer = state.get('previous_reply'), state.get('help_answer')
        run_once = state['run_once']
        route_started = time.perf_counter()
        decision=None;capability_hint=None
        if practice_create_request(content):
            decision=IntentDecision(intent='product_help',reason='按用户明确指令创建答题练习，不创建采集任务')
            capability_hint='learning.inspect'
        elif practice_request(content):
            decision=IntentDecision(intent='product_help',reason='查询真实练习记录或说明答题入口，不创建采集任务')
            capability_hint='learning.inspect'
        elif mode!='qa' and knowledge_discovery_request(content):
            decision=IntentDecision(intent='task_create',reason='扫描题库并提取新知识点，结果进入候选审核区')
            capability_hint='graph.discover'
        elif knowledge_discovery_read_request(content):
            decision=IntentDecision(intent='product_help',reason='读取知识发现候选或图谱版本，不修改正式图谱')
            capability_hint='graph.inspect'
        elif mode!='qa' and improvement_request(content):
            decision=IntentDecision(intent='task_create',reason='依据知识缺口规划受控补题，确认后执行')
        elif improvement_read_request(content):
            decision=IntentDecision(intent='product_help',reason='查询真实来源表现、补题反馈或建议，不执行采集')
            capability_hint='collection.inspect'
        elif knowledge_request(content):
            decision=IntentDecision(intent='product_help',reason='通过只读知识工具查询实际图谱与覆盖，不创建采集计划')
            capability_hint='graph.inspect'
        elif taxonomy_request(content):
            decision=IntentDecision(intent='product_help',reason='读取题库实际分类目录，不创建采集计划')
            capability_hint='taxonomy.inspect'
        elif mode == "qa":
            decision = IntentDecision(intent="product_help" if help_answer is not None else "knowledge_qa")
        elif run_once:
            decision = IntentDecision(intent="task_run", reason="执行已有任务")
            if previous and knowledge_discovery_request(previous.get('instruction','')):
                capability_hint='graph.discover'
        prior_plan=TaskPlan.model_validate(previous['plan']) if previous else None
        dispatch=await self.router().route(state['turn_id'],conversation_id,content,model=self.model_getter(),
            previous=prior_plan,previous_reply=previous_reply,recent_messages=recent_messages,
            forced=decision,capability_hint=capability_hint)
        decision=dispatch.decision
        route_ms = round((time.perf_counter() - route_started) * 1000)

        return {'decision': decision.model_dump(), 'route_ms': route_ms,'router_dispatch':dispatch.model_dump()}

    async def _respond_help(self, state) -> dict:
        conversation_id, content = state['conversation_id'], state['content']
        task_id = state.get('task_id')
        recent_messages = state['recent_messages']
        previous = state.get('previous')
        help_answer = state.get('help_answer')
        decision = IntentDecision.model_validate(state['decision'])
        route_ms = state['route_ms']
        practice_intent=practice_request(content)
        if practice_intent:
            message=self._record_user(conversation_id,'qa',content,decision,route_ms)
            self._remember_group_message(conversation_id, 'F', message, 'user')
            create_request=practice_create_request(content)
            if create_request:
                from app.agent.runtime.learning_groupchat import LearningGroupChat
                from app.agent.runtime.tool_proxy import GroupOperationProxy
                from app.practice.service import PracticeService
                filters={'limit':create_request['limit'],'difficulty':create_request['difficulty'],
                         'require_answer':create_request['require_answer']}
                if filters['difficulty']=='any':
                    filters.pop('difficulty')
                if create_request['topic']:
                    categories=self.executor.questions.list_categories()
                    match=next((item for item in categories
                                 if create_request['topic'].lower() in str(item.get('path', item.get('name',''))).lower()), None)
                    if not match:
                        choices='、'.join(str(item.get('name','')) for item in categories[:8])
                        text=(f"题库中没有找到“{create_request['topic']}”分类，暂未创建练习，避免混入其他主题。"
                              +(f"当前可选分类：{choices}。" if choices else '请先在题库中添加对应分类。'))
                        self.repository.add_message(conversation_id,'assistant','qa',text)
                        return {'mode':'qa','answer':{'answer':text,'citations':[]},
                                'conversation_id':conversation_id,'practice_session':None}
                    filters['category_id']=match['id']
                async def create_learning():
                    return await asyncio.to_thread(self.executor.practice.create_session, filters)
                operation=GroupOperationProxy(self.repository.path.parent/'agent-runtime.sqlite','F',
                                              run_id=str(message['id']))
                grant=operation.grant('practice.create',subject=filters)
                async def guarded_create():
                    with operation.operation('practice.create', subject=filters,grant_id=grant):
                        return await create_learning()
                learning_group=await LearningGroupChat('practice.create',guarded_create,
                    root_path=self.repository.path.parent,subject_ref=str(message['id']),
                    private_context=self._group_context(conversation_id, 'F')).run()
                session=learning_group['result']
                if session is None:
                    text='没有找到符合条件的题目。可以放宽难度、取消“必须有答案”，或先补充对应分类的题目。'
                else:
                    text=f"已创建 {session['total']} 道练习题，练习会话已就绪（{session['id'][:8]}）。请打开左侧“答题练习”开始；我不会替你提交答案。"
                self.repository.record_conversation_tool_event(conversation_id,'practice.create',filters,
                    result={'session_id':session['id'] if session else None,'total':session['total'] if session else 0,
                            'group_roles':learning_group['roles'],'learning_run_id':learning_group['learning_run_id']},
                    duration_ms=0,user_message_id=message['id'])
                assistant_message=self.repository.add_message(conversation_id,'assistant','qa',text)
                self._remember_group_message(conversation_id, 'F', assistant_message, 'assistant')
                return {'mode':'qa','answer':{'answer':text,'citations':[]},'conversation_id':conversation_id,
                        'practice_session':session}
            if practice_intent in {'summary','review'}:
                values={}
                for tool in (('practice_review',) if practice_intent=='review' else ('practice_summary','list_practice_sessions')):
                    started=time.perf_counter()
                    from app.agent.runtime.learning_groupchat import LearningGroupChat
                    async def inspect_learning():return await self.tools.run_async(tool,{},mode='qa',approved=False)
                    learning_group=await LearningGroupChat('learning.inspect',inspect_learning,
                        root_path=self.repository.path.parent,subject_ref=str(message['id']),
                        private_context=self._group_context(conversation_id, 'F')).run()
                    values[tool]=learning_group['result']
                    self.repository.record_conversation_tool_event(conversation_id,tool,{},
                        result={**(values[tool] if isinstance(values[tool],dict) else {'sessions':values[tool]}),
                                'group_roles':learning_group['roles'],'learning_run_id':learning_group['learning_run_id']},
                        duration_ms=round((time.perf_counter()-started)*1000),user_message_id=message['id'])
                text=format_review(values['practice_review']) if practice_intent=='review' else format_summary(values['practice_summary'],values['list_practice_sessions'])
            else:
                text='请打开左侧“答题练习”，按分类、知识点和难度选择题目并开始。也可在题目详情点击“练习这道题”，或在知识地图点击“练习相关题”。先作答再看参考，可自评，并按需请求 DeepSeek 简洁点评。当前对话不会替你提交作答，也不会创建采集任务。'
            assistant_message=self.repository.add_message(conversation_id,'assistant','qa',text)
            self._remember_group_message(conversation_id, 'F', assistant_message, 'assistant')
            return {'mode':'qa','answer':{'answer':text,'citations':[]},'conversation_id':conversation_id}
        feedback_tool=improvement_read_request(content)
        if feedback_tool:
            message=self._record_user(conversation_id,'qa',content,decision,route_ms)
            started=time.perf_counter()
            try:
                result=await self.tools.run_async(feedback_tool,{},mode='qa',approved=False)
                if feedback_tool=='analyze_collection_sources':
                    text='FastAPI 采集来源表现（最多取每个平台最近 20 次运行，未测量不代表可靠）：\n'+'\n'.join(
                        f"- {platform['platform']}：{platform['reason']}" for platform in result)
                elif feedback_tool=='collection_feedback_history':
                    reports=[r['report'] for r in result if r['report']]
                    text='FastAPI 补题反馈：\n'+ ('\n'.join(f"- {r['point_name']}：目标题新增 {r['target_new_questions']} 道，覆盖 {r['before_count']} → {r['after_count']}/{r['target_count']}，仍缺 {r['remaining']} 道。{r['next_action']}" for r in reports[:5]) or '暂无已执行的补题报告。')
                else:
                    text='FastAPI 下一轮建议：'+result['reason']+'\n来源：'+'、'.join(result['plan']['sources'])+'。这是只读建议；可以说“根据 FastAPI 知识缺口补题”创建待确认计划。'
                error=None
            except (LookupError,ValueError) as exc:
                text=str(exc);error=str(exc)
            self.repository.record_conversation_tool_event(conversation_id,feedback_tool,{},result={'summary':text},error=error,
                duration_ms=round((time.perf_counter()-started)*1000),user_message_id=message['id'])
            self.repository.add_message(conversation_id,'assistant','qa',text)
            return {'mode':'qa','answer':{'answer':text,'citations':[]},'conversation_id':conversation_id}
        discovery_read = knowledge_discovery_read_request(content)
        if discovery_read:
            message = self._record_user(conversation_id, 'qa', content, decision, route_ms)
            started = time.perf_counter()
            result = await self.tools.run_async(discovery_read, {}, mode='qa', approved=False)
            text = format_knowledge_discovery_read(discovery_read, result)
            self.repository.record_conversation_tool_event(
                conversation_id, discovery_read, {}, result={'summary': text},
                duration_ms=round((time.perf_counter() - started) * 1000), user_message_id=message['id'],
            )
            self.repository.add_message(conversation_id, 'assistant', 'qa', text)
            return {'mode': 'qa', 'answer': {'answer': text, 'citations': []}, 'conversation_id': conversation_id}
        graph_request = knowledge_request(content)
        if graph_request:
            tool, args = graph_request
            message = self._record_user(conversation_id, 'qa', content, decision, route_ms)
            started = time.perf_counter()
            graph_group={'roles':[]}
            try:
                from app.agent.runtime.graph_groupchat import GraphGroupChat
                async def read_graph():return await self.tools.run_async(tool,args,mode='qa',approved=False)
                graph_group=await GraphGroupChat(read_call=read_graph,root_path=self.repository.path.parent,
                    run_key='read:'+str(message['id'])).run()
                result=graph_group['result']
                text = format_knowledge_result(tool, result)
                error = None
            except LookupError as exc:
                result = {}; text = str(exc); error = str(exc)
            self.repository.record_conversation_tool_event(conversation_id, tool, args,
                result={'scope': result.get('scope', 'FastAPI 试点大纲'), 'summary': text,
                        'group_roles':graph_group['roles']},
                error=error, duration_ms=round((time.perf_counter()-started)*1000), user_message_id=message['id'])
            self.repository.add_message(conversation_id, 'assistant', 'qa', text)
            return {'mode':'qa','answer':{'answer':text,'citations':[]},'conversation_id':conversation_id}
        directory_request=taxonomy_request(content)
        if directory_request:
            tool='suggest_taxonomy_changes' if directory_request=='suggestions' else 'list_category_tree'
            message=self._record_user(conversation_id,'qa',content,decision,route_ms)
            started=time.perf_counter()
            result=await self.tools.run_async(tool,{},mode='qa',approved=False)
            if directory_request=='suggestions':
                text='分类建议（未执行修改）：\n'+('\n'.join(f"- {row['name']}：关联 {row['question_count']} 道题。{row['reason']}" for row in result) or '暂未发现有足够依据的新分类候选。')
            else:
                text='当前分类目录（数量包含子分类）：\n'+'\n'.join(f"- {row['path']}：{row['question_count']} 道" for row in result)
            text+='\n可在“题库 → 分类管理”新增、调整或确认建议。'
            self.repository.record_conversation_tool_event(conversation_id,tool,{},result={'count':len(result)},
                duration_ms=round((time.perf_counter()-started)*1000),user_message_id=message['id'])
            self.repository.add_message(conversation_id,'assistant','qa',text)
            return {'mode':'qa','answer':{'answer':text,'citations':[]},'conversation_id':conversation_id}
        answer = {"answer": help_answer or IntentRouter.HELP_OVERVIEW, "citations": []}
        self._record_user(conversation_id, "qa", content, decision, route_ms)
        self.repository.add_message(conversation_id, "assistant", "qa", answer["answer"])
        return {"mode": "qa", "answer": answer, "conversation_id": conversation_id}

    async def _respond_chat(self, state) -> dict:
        conversation_id, content = state['conversation_id'], state['content']
        task_id = state.get('task_id')
        recent_messages = state['recent_messages']
        previous = state.get('previous')
        help_answer = state.get('help_answer')
        decision = IntentDecision.model_validate(state['decision'])
        route_ms = state['route_ms']
        model = self.model_getter()
        if model is None:
            raise RuntimeError("请先配置 DeepSeek，再使用普通对话")
        history = [{"group": "a", "role": item['role'], "content": item['content'][:300]}
                   for item in recent_messages[-20:] if item['mode'] == 'chat']
        preferences = state.get('preferences') or self._conversation_preferences(conversation_id)
        style = next((item['value']['verbosity'] for item in preferences
                      if item['key'] == 'answer.style' and isinstance(item.get('value'), dict)), None)
        private_context = self._group_context(conversation_id, 'A')
        messages = build_messages('a.respond.v1', content, history=history,
                                  state={'group': 'a', 'answer_style': style or 'balanced',
                                         'private_context': private_context}, output_mode='text')
        request = RunRequest(conversation_id=str(conversation_id), group='A',
                             **({'trace_id':state['router_dispatch']['trace_id']} if state.get('router_dispatch') else {}),
                             prompt_fingerprint=prompt_fingerprint('a.respond.v1', output_mode='text'))
        await emit_event('answer_started', {'mode': 'chat'})
        chunks = []
        async for event in self.text_runtime().stream(request, model, messages):
            if event.type == 'text.delta':
                chunks.append(event.text)
                await emit_event('answer_delta', {'text': event.text})
        answer_text = ''.join(chunks)
        answer = {"answer": answer_text.strip(), "citations": []}
        user_message = self._record_user(conversation_id, "chat", content, decision, route_ms)
        self._remember_group_message(conversation_id, 'A', user_message, 'user')
        assistant_message = self.repository.add_message(conversation_id, "assistant", "chat", answer["answer"])
        self._remember_group_message(conversation_id, 'A', assistant_message, 'assistant')
        return {"mode": "chat", "answer": answer, "conversation_id": conversation_id}

    async def _respond_clarify(self, state) -> dict:
        conversation_id, content = state['conversation_id'], state['content']
        task_id = state.get('task_id')
        recent_messages = state['recent_messages']
        previous = state.get('previous')
        help_answer = state.get('help_answer')
        decision = IntentDecision.model_validate(state['decision'])
        route_ms = state['route_ms']
        answer = {"answer": decision.question or "你希望我查询题库，还是创建或修改采集任务？", "citations": []}
        self._record_user(conversation_id, "clarify", content, decision, route_ms)
        self.repository.add_message(conversation_id, "assistant", "clarify", answer["answer"])
        return {"mode": "clarify", "answer": answer, "conversation_id": conversation_id}

    async def _respond_rag(self, state) -> dict:
        conversation_id, content = state['conversation_id'], state['content']
        task_id = state.get('task_id')
        recent_messages = state['recent_messages']
        previous = state.get('previous')
        help_answer = state.get('help_answer')
        decision = IntentDecision.model_validate(state['decision'])
        route_ms = state['route_ms']
        query = content
        if re.search(r"^(?:它|这个|这|其|两者|前者|后者|那它)", content):
            prior_question = next((item["content"] for item in reversed(recent_messages)
                                   if item["role"] == "user" and item["mode"] == "qa"), None)
            if prior_question:
                query = f"{prior_question[:120]} {content}"
        user_message = self._record_user(conversation_id, "qa", content, decision, route_ms)
        # Per-turn provider binding: another conversation cannot replace this model mid-stream.
        search = SearchService(self.search.repository, self.model_getter(), embedder=self.search.embedder)
        search.knowledge = self.search.knowledge
        started = time.perf_counter()
        request = RunRequest(conversation_id=str(conversation_id),group='B',
            **({'trace_id':state['router_dispatch']['trace_id']} if state.get('router_dispatch') else {}))
        private_context = self._group_context(conversation_id, 'B')
        await emit_event('tool_started', {'tool': 'answer_question', 'query': query})
        try:
            from app.agent.runtime.qa_groupchat import QAGroupChat
            async def on_delta(text):
                await emit_event('answer_delta', {'text': text})
            answer = await QAGroupChat(search,search.model,query,
                previous_question=None,root_path=self.repository.path.parent,
                runtime=self.text_runtime(),request=request,
                evidence_policy='explain_with_model',
                answer_style=next((item['value']['verbosity'] for item in (state.get('preferences') or self._conversation_preferences(conversation_id))
                                   if item['key'] == 'answer.style' and isinstance(item.get('value'), dict)), None),
                private_context=private_context,
                on_delta=on_delta).run()
        except Exception as exc:
            self.repository.record_conversation_tool_event(
                conversation_id, "answer_question", {"query": query},
                result={'qa_run_id':request.run_id,'trace_id':request.trace_id},
                error=str(exc)[:300], duration_ms=round((time.perf_counter() - started) * 1000),
                user_message_id=user_message["id"],
            )
            raise
        await emit_event('tool_completed', {
            'tool': 'answer_question', 'citation_count': len(answer.get('citations', [])),
        })
        self.repository.record_conversation_tool_event(
            conversation_id, "answer_question", {"query": query},
            result={"citation_count": len(answer["citations"]),
                    "titles": [item["title"] for item in answer["citations"]],
                    "group_roles": answer.get('roles',[]),
                    "qa_run_id":answer.get('qa_run_id'),'trace_id':answer.get('trace_id')},
            duration_ms=round((time.perf_counter() - started) * 1000),
            user_message_id=user_message["id"],
        )
        self._remember_group_message(conversation_id, 'B', user_message, 'user')
        assistant_message = self.repository.add_message(conversation_id, "assistant", "qa", answer["answer"])
        self._remember_group_message(conversation_id, 'B', assistant_message, 'assistant')
        return {"mode": "qa", "answer": answer, "conversation_id": conversation_id}

    async def _respond_task_info(self, state) -> dict:
        conversation_id, content = state['conversation_id'], state['content']
        task_id = state.get('task_id')
        recent_messages = state['recent_messages']
        previous = state.get('previous')
        help_answer = state.get('help_answer')
        decision = IntentDecision.model_validate(state['decision'])
        route_ms = state['route_ms']
        ordinal_id = decision.task_id if (
            decision.task_id is not None and re.search(
                rf"(?:第\s*{decision.task_id}\s*个|[#＃]\s*{decision.task_id}(?!\d))", content,
            )
        ) else None
        target = self._referenced_task(conversation_id, content, task_id or ordinal_id,
                                       recent_messages)
        if target is None:
            return self._simple_reply(conversation_id, content, "clarify",
                                      "请说明任务编号，或先在对话中打开要操作的任务。",
                                      decision=decision, route_ms=route_ms)
        if decision.intent == "task_status":
            labels = {"awaiting_approval": "待确认", "queued": "排队中", "running": "执行中",
                      "paused": "已暂停", "completed": "已完成", "failed": "失败",
                      "cancelled": "已取消", "needs_attention": "需要处理"}
            summary = target.get("summary") or {}
            reply = f"任务 {target['id']}（{target['plan']['topic']}）当前{labels.get(target['status'], target['status'])}。"
            if "new_questions" in summary:
                reply += f"已新增 {summary['new_questions']} 道题。"
            schedule = next((item for item in self.repository.list_schedules()
                             if item["source_task_id"] == target["id"]), None)
            if schedule:
                if schedule["enabled"]:
                    reply += f"下次运行时间：{schedule['next_run_at'][:16].replace('T', ' ')}。"
                else:
                    reply += "定时计划已暂停。"
            return self._simple_reply(conversation_id, content, "task_status", reply,
                                      task=target, decision=decision, route_ms=route_ms)
        action_words = {"pause": r"暂停|停一下", "resume": r"恢复|继续", "cancel": r"取消|终止"}
        action = decision.action
        if action is None or not re.search(action_words[action], content):
            return self._simple_reply(conversation_id, content, "clarify",
                                      "请明确说要暂停、恢复还是取消这个任务。",
                                      decision=decision, route_ms=route_ms)
        schedule = next((item for item in self.repository.list_schedules()
                         if item["source_task_id"] == target["id"]), None)
        schedule_requested = schedule and (
            target["status"] == "completed" or re.search(r"每天|每日|每周|定时|周期", content)
        )
        if schedule_requested:
            valid = (action == "pause" and schedule["enabled"] or
                     action == "resume" and not schedule["enabled"] or action == "cancel")
            if not valid:
                return self._simple_reply(conversation_id, content, "task_status",
                                          "这项定时计划已经处于目标状态。", task=target,
                                          decision=decision, route_ms=route_ms)
            label = {"pause": "暂停", "resume": "恢复", "cancel": "取消"}[action]
            return self._simple_reply(conversation_id, content, "task_control",
                                      f"准备{label}定时计划 {schedule['id']}（{target['plan']['topic']}）。请确认后执行。",
                                      task=target, action=action, schedule_id=schedule["id"],
                                      decision=decision, route_ms=route_ms)
        allowed = {"pause": {"queued", "running"},
                   "resume": {"paused", "needs_attention", "failed"},
                   "cancel": {"awaiting_approval", "queued", "running", "paused", "needs_attention", "failed"}}
        if target["status"] not in allowed[action]:
            return self._simple_reply(conversation_id, content, "task_status",
                                      f"任务 {target['id']} 当前状态为 {target['status']}，不能执行此操作。",
                                      task=target, decision=decision, route_ms=route_ms)
        label = {"pause": "暂停", "resume": "恢复", "cancel": "取消"}[action]
        if action=='resume' and self.executor is not None:
            state=self.executor.actions.read_action_state(target['id'])
            if not state['can_resume']:
                response=self._simple_reply(conversation_id,content,'task_status',state['message'],
                    task=target,decision=decision,route_ms=route_ms)
                response['action_state']=state
                return response
        return self._simple_reply(conversation_id, content, "task_control",
                                  f"准备{label}任务 {target['id']}（{target['plan']['topic']}）。请确认后执行。",
                                  task=target, action=action, decision=decision, route_ms=route_ms)

    async def _respond_plan(self, state) -> dict:
        conversation_id, content = state['conversation_id'], state['content']
        discovery=knowledge_discovery_request(content)
        request=improvement_request(content)
        if discovery and self.executor is not None:
            decision=IntentDecision.model_validate(state['decision'])
            full_scan = knowledge_discovery_full_scan_request(content)
            plan=TaskPlan(topic='知识图谱', query='扫描题库发现新知识点', sources=['web'],
                          limit=50 if full_scan else discovery['limit'], schedule='once')
            task=self.repository.create_task(conversation_id,content,plan)
            self._record_user(conversation_id,'task',content,decision,state['route_ms'],task['id'])
            if full_scan:
                message = '已拟定知识发现扫描计划，将按每批最多 50 道自动循环处理全部未扫描题目；结果只进入候选审核区，请确认后执行。'
            else:
                message = f"已拟定知识发现扫描计划，最多分析 {discovery['limit']} 道未扫描题目；结果只进入候选审核区，请确认后执行。"
            self.repository.add_message(conversation_id, 'assistant', 'task', message, task['id'])
            await emit_event('plan_ready', {
                'task_id': task['id'], 'version': task['version'],
                'plan': task['plan'], 'message': message,
                'approval_required': True,
            })
            return {'mode':'task','task':task,'conversation_id':conversation_id}
        if request and self.executor is not None:
            decision=IntentDecision.model_validate(state['decision'])
            previous=state.get('previous')
            if previous and previous['instruction']==content and previous['status'] in {'awaiting_approval','queued','running'} and self.executor.improvement.goal(previous['id'],previous['version']):
                task=previous
            else:
                try:
                    proposal=self.executor.improvement.propose(**request)
                except (ValueError,LookupError) as exc:
                    return self._simple_reply(conversation_id,content,'clarify',str(exc),decision=decision,route_ms=state['route_ms'])
                task=self.repository.create_task(conversation_id,content,TaskPlan.model_validate(proposal['plan']))
                self.executor.improvement.bind(task,proposal)
                self.repository.record_event(task['id'],'knowledge_plan',result=proposal,reason=proposal['reason'],
                    key=f"v{task['version']}:knowledge_plan")
            self._record_user(conversation_id,'task',content,decision,state['route_ms'],task['id'])
            message = '已根据知识缺口选择补题目标、来源和搜索词，请确认计划后执行。'
            self.repository.add_message(conversation_id,'assistant','task',message,task['id'])
            await emit_event('plan_ready', {
                'task_id': task['id'], 'version': task['version'],
                'plan': task['plan'], 'message': message,
                'approval_required': True,
            })
            return {'mode':'task','task':task,'conversation_id':conversation_id}
        task_id = state.get('task_id')
        recent_messages = state['recent_messages']
        previous = state.get('previous')
        help_answer = state.get('help_answer')
        decision = IntentDecision.model_validate(state['decision'])
        route_ms = state['route_ms']
        run_once = decision.intent == "task_run"
        if run_once and previous is None:
            return self._simple_reply(conversation_id, content, "clarify",
                                      "请说明要执行的任务编号。", decision=decision, route_ms=route_ms)
        if decision.intent == "task_modify" and previous is None:
            answer = {"answer": "请先选中要修改的采集任务，或明确说明要修改哪一项。", "citations": []}
            self._record_user(conversation_id, "clarify", content, decision, route_ms)
            self.repository.add_message(conversation_id, "assistant", "clarify", answer["answer"])
            return {"mode": "clarify", "answer": answer, "conversation_id": conversation_id}
        if decision.intent == "task_modify" and previous and previous["status"] not in {
            "awaiting_approval", "paused", "needs_attention",
        }:
            schedule = next((item for item in self.repository.list_schedules()
                             if item["source_task_id"] == previous["id"]), None)
            if schedule:
                if not re.search(r"时间|几点|\d{1,2}[:：点时]|星期|周[一二三四五六日]", content):
                    return self._simple_reply(
                        conversation_id, content, "clarify",
                        "已运行的定时计划目前只支持修改执行时间和星期；其他条件请新建计划。",
                        task=previous, decision=decision, route_ms=route_ms,
                    )
                prior_plan = TaskPlan.model_validate(previous["plan"])
                revised = await TaskPlanner(self.model_getter()).plan_async(content, prior_plan)
                unchanged = {"run_at", "weekday"}
                if any(getattr(revised, key) != getattr(prior_plan, key)
                       for key in prior_plan.model_fields_set | revised.model_fields_set
                       if key not in unchanged):
                    return self._simple_reply(
                        conversation_id, content, "clarify",
                        "请只修改这项定时计划的执行时间或星期。",
                        task=previous, decision=decision, route_ms=route_ms,
                    )
                changes = {}
                if revised.run_at != schedule["run_at"]:
                    changes["run_at"] = revised.run_at
                if revised.weekday != schedule["weekday"] and schedule["frequency"] == "weekly":
                    changes["weekday"] = revised.weekday
                if not changes:
                    return self._simple_reply(
                        conversation_id, content, "task_status", "定时计划的执行时间没有变化。",
                        task=previous, decision=decision, route_ms=route_ms,
                    )
                descriptions = []
                if "run_at" in changes:
                    descriptions.append(f"执行时间改为 {changes['run_at']}")
                if "weekday" in changes:
                    descriptions.append(f"星期改为周{'一二三四五六日'[changes['weekday']]}")
                reply = f"准备修改定时计划 {schedule['id']}：" + "、".join(descriptions) + "。请确认后生效。"
                result = self._simple_reply(
                    conversation_id, content, "schedule_modify", reply,
                    task=previous, schedule_id=schedule["id"],
                    decision=decision, route_ms=route_ms,
                )
                result["changes"] = changes
                return result
        if decision.intent == "task_create":
            previous = None

        if run_once and previous and (
            previous["status"] in {"queued", "running"}
            or (previous["status"] == "awaiting_approval" and previous["plan"]["schedule"] == "once")
        ):
            self._record_user(conversation_id, "task", content, decision, route_ms, previous["id"])
            message = {
                "awaiting_approval": "这项采集计划已待确认，请确认后执行。",
                "queued": "任务已在执行队列中，请查看执行记录。",
                "running": "任务正在执行，请查看执行记录。",
            }[previous["status"]]
            self.repository.add_message(conversation_id, "assistant", "task", message, previous["id"])
            return {"mode": "task", "task": previous, "conversation_id": conversation_id}

        plan = await TaskPlanner(self.model_getter()).plan_async(
            "立即执行一次" if run_once else content,
            TaskPlan.model_validate(previous["plan"]) if previous else None,
        )
        self._record_user(conversation_id, "task", content, decision, route_ms,
                          previous["id"] if previous else None)
        if previous and previous["status"] in {"awaiting_approval", "paused", "needs_attention"}:
            task = self.repository.revise_task(previous["id"], content, plan)
        else:
            task = self.repository.create_task(conversation_id, content, plan)
        message = f"已拟定 {plan.topic} 采集计划，请确认后执行。"
        self.repository.add_message(
            conversation_id, "assistant", "task",
            message, task["id"],
        )
        await emit_event('plan_ready', {
            'task_id': task['id'], 'version': task['version'],
            'plan': task['plan'], 'message': message,
            'approval_required': True,
        })
        return {"mode": "task", "task": task, "conversation_id": conversation_id}
