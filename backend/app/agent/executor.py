import asyncio
import json
import re
import time
from contextlib import nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.agent.repository import AgentRepository
from app.agent.collection_steps import WorkflowStopped
from app.agent.recovery import canonical_page, reconcile_source_call, web_hits
from app.agent.schemas import TaskPlan
from app.agent.scout import SearchHit, SourceScout, WebSearch
from app.agent.tools import ToolRegistry
from app.llm.client import capture_model_usage
from app.questions.repository import QuestionRepository
from app.questions.publication_receipts import publication_scope
from app.knowledge.service import KnowledgeService
from app.knowledge.agent import (register_knowledge_tools, knowledge_discovery_request,
                                  knowledge_discovery_full_scan_request)
from app.knowledge.discovery import KnowledgeDiscoveryService
from app.knowledge.improvement import ImprovementService
from app.knowledge.improvement_api import register_improvement_tools
from app.practice.service import PracticeService
from app.agent.streaming import emit_event, use_event_sink
from app.agent.runtime.execution_control import ExecutionControl
from app.agent.runtime.root_state import RootStateError
from app.agent.runtime.guards import BudgetExhausted, GuardError
from app.agent.runtime.collection_handoff import CollectionGovernanceRelay, governance_scope, GovernanceRelayError
from app.agent.runtime.group_roles import GroupRoleRunner
from app.agent.runtime.group_teams import group_scope
from app.agent.runtime.collection_groupchat import CollectionGroupChatWorkflow, CollectionGroupPaused, collection_engine
from app.agent.runtime.handoffs import HandoffStore, HandoffRequest
from app.agent.runtime.memory import MemoryService


_root_session = ContextVar('collection_root_session', default=None)


class LegacyExecutionBlocked(GuardError):
    code = 'LEGACY_RECONFIRMATION_REQUIRED'


class _CallLimit(Exception):
    def __init__(self, reason, recovered=0):
        super().__init__(reason)
        self.recovered = recovered


class _KnownCollectionPause(_CallLimit):
    """Between local sources, with no child still running at this boundary."""
    effect_complete = True


class _KnownCollectionStop(WorkflowStopped):
    effect_complete = True


class _SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=160)
    exclude_seen: bool = False


class _DirectoryArgs(BaseModel):
    model_config=ConfigDict(extra='forbid')


class _KnowledgeDiscoveryArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    topic: str = Field(default='all', min_length=1, max_length=80)
    limit: int = Field(default=20, ge=1, le=50)
    only_unprocessed: bool = True
    scan_all: bool = False


class _QuestionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=500)


class _WebHit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=8, max_length=2000)
    title: str = Field(min_length=2, max_length=300)


class _CollectWebArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hits: list[_WebHit] = Field(max_length=10)
    topic: str = Field(min_length=2, max_length=80)
    query: str = Field(min_length=2, max_length=160)
    remaining: int = Field(ge=1, le=50)
    after: datetime | None = None
    require_source_answer: bool = False
    difficulty: Literal["any", "basic", "advanced", "expert"] = "any"
    task_id: int | None = Field(default=None, ge=1)
    plan_version: int | None = Field(default=None, ge=1)
    run_id: str | None = None


class _CollectKeywordArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platform: Literal["nowcoder", "github", "douyin", "xhs"]
    topic: str = Field(min_length=2, max_length=80)
    query: str = Field(min_length=2, max_length=160)
    remaining: int = Field(ge=1, le=50)
    after: datetime | None = None
    require_source_answer: bool = False
    difficulty: Literal["any", "basic", "advanced", "expert"] = "any"
    task_id: int = Field(ge=1)
    plan_version: int | None = Field(default=None, ge=1)
    run_id: str | None = None


class TaskExecutor:
    def __init__(
        self, tasks: AgentRepository, questions: QuestionRepository, source_service,
        *, search=None, search_service=None, model=None, model_getter=None,
        max_calls: int = 5, heartbeat_seconds: float = 60, collection_engine_name: str = 'autogen_groupchat',
    ):
        self.tasks = tasks
        if collection_engine_name != 'autogen_groupchat':
            raise ValueError('未知采集引擎')
        self.collection_engine_name=collection_engine_name
        self.questions = questions
        self.source_service = source_service
        self.search = search or WebSearch()
        self.max_calls = max(1, min(max_calls, 5))
        from app.agent.task_actions import TaskActionService
        self.actions=TaskActionService(tasks)
        self.heartbeat_seconds = max(0.01, min(heartbeat_seconds, 60))
        self.model_getter = model_getter or (lambda: model)
        self.workflow_dispatcher = None
        self._execution_control = None
        self.tools = ToolRegistry()
        from app.agent.runtime.tool_proxy import TaskToolProxy, UserProxy
        self.user_proxy = UserProxy(tasks)
        self.tools.proxy = TaskToolProxy(tasks.path.parent / 'agent-runtime.sqlite', self._tool_authority)
        knowledge = getattr(search_service, 'knowledge', None) or KnowledgeService(questions)
        register_knowledge_tools(self.tools, knowledge)
        self.improvement = ImprovementService(knowledge, tasks)
        self.practice = PracticeService(questions,knowledge,self.model_getter)
        # Host-owned memory; no group receives a raw database handle or a
        # generic memory write tool.
        self.memory = MemoryService(tasks.path.parent / 'agent-memory.sqlite')
        self.knowledge_discovery = KnowledgeDiscoveryService(knowledge, self.model_getter)
        self.tools.register('practice_summary','read',lambda _:self.practice.summary(),input_model=_DirectoryArgs)
        self.tools.register('practice_review','read',lambda _:self.practice.review_report(),input_model=_DirectoryArgs)
        self.tools.register('list_practice_sessions','read',lambda _:self.practice.list_sessions(),input_model=_DirectoryArgs)
        register_improvement_tools(self.tools,self.improvement)
        self.tools.register('analyze_collection_sources','read',lambda _:self.improvement.source_strategy(),input_model=_DirectoryArgs)
        self.tools.register('collection_feedback_history','read',lambda _:self.improvement.history(),input_model=_DirectoryArgs)
        self.tools.register('list_category_tree','read',lambda _:questions.list_categories(),input_model=_DirectoryArgs)
        self.tools.register('suggest_taxonomy_changes','read',lambda _:questions.category_suggestions(),input_model=_DirectoryArgs)
        self.tools.register('knowledge_graph_versions','read',lambda _:self.knowledge_discovery.versions.list(),input_model=_DirectoryArgs)
        self.tools.register('knowledge_candidate_summary','read',lambda _:self.knowledge_discovery.list_candidates(status='pending'),input_model=_DirectoryArgs)
        self.tools.register('discover_knowledge_candidates', 'write', self._discover_knowledge_candidates,
                            input_model=_KnowledgeDiscoveryArgs)
        self.tools.register("search_public_sources", "read", self._search_public, input_model=_SearchArgs)
        self.tools.register("collect_web_pages", "write", self._collect_web, input_model=_CollectWebArgs)
        self.tools.register("collect_keyword_source", "write", self._collect_keyword, input_model=_CollectKeywordArgs)
        if search_service is not None:
            async def answer_question(args: dict) -> dict:
                return await asyncio.to_thread(search_service.ask, args["query"], read_only=True)

            async def search_question_bank(args: dict) -> list[dict]:
                return await asyncio.to_thread(search_service.search, args["query"], read_only=True)

            self.tools.register("answer_question", "read", answer_question, input_model=_QuestionArgs)
            self.tools.register("search_question_bank", "read", search_question_bank, input_model=_QuestionArgs)

    def _tool_authority(self):
        from app.agent.runtime.tool_proxy import ToolAuthority
        session = _root_session.get()
        if session is None:
            return None
        self.execution_control.check(session)
        # Use the live repository, not a boolean or arguments supplied by a model.
        task_id = int(session.root['root_task_id'].split(':')[-1])
        task = self.tasks.get_task(task_id)
        if (task is None or task['version'] != session.root['task_revision']
                or task['approved_version'] != task['version'] or task['status'] != 'running'
                or not self.tasks.is_run_active(session.run_id)):
            raise PermissionError('任务审批、版本或运行已失效')
        request = knowledge_discovery_request(task.get('instruction',''))
        full_scan = knowledge_discovery_full_scan_request(task.get('instruction',''))
        scope = ((request.get('topic','all'),
                  50 if full_scan else min(task['plan']['limit'],request.get('limit',task['plan']['limit'])),
                  True,full_scan) if request else ())
        return ToolAuthority(session.group, task_id, task['version'], session.run_id,
                             session.root['root_task_id'], session.root['trace_id'],
                             tuple(task['plan']['sources']), task['plan']['limit'],scope)

    @property
    def execution_control(self):
        if self._execution_control is None:
            self._execution_control = ExecutionControl(self.tasks.path.parent / 'agent-runtime.sqlite')
        return self._execution_control

    async def _search_public(self, args: dict) -> dict:
        try:
            diagnostics={}
            if hasattr(self.search,'search_with_diagnostics'):
                diagnostics=await asyncio.to_thread(self.search.search_with_diagnostics,args['query'])
                hits=diagnostics['hits']
            else:hits = await asyncio.to_thread(self.search, args["query"])
        except (httpx.TimeoutException, TimeoutError) as exc:
            # A public search provider is an optional source.  Its network
            # failure must not abort the whole collection graph: the graph
            # can refine the query and then advance to Nowcoder/GitHub/etc.
            return {
                "hits": [],
                "error": "网页搜索超时，已跳过本轮网页来源",
                "error_type": type(exc).__name__,
                "error_code": "SEARCH_TIMEOUT", "retryable": True, "provider": "public_web",
            }
        except httpx.HTTPError as exc:
            return {
                "hits": [],
                "error": "网页搜索暂时不可用，已跳过本轮网页来源",
                "error_type": type(exc).__name__,
                "provider_errors":getattr(exc,"failures",[]),
                "error_code": "SEARCH_UNAVAILABLE", "retryable": not isinstance(exc,httpx.HTTPStatusError) or exc.response.status_code not in {401,403}, "provider": "public_web",
            }
        eligible = [hit for hit in hits if SourceScout._eligible(hit, args["query"])]
        if args.get('exclude_seen'):
            with self.questions._connect() as conn:
                seen={canonical_page(row[0]) for row in conn.execute('''SELECT s.keywords FROM source_configs s
                    WHERE s.platform='web' AND EXISTS (SELECT 1 FROM crawl_runs r
                    WHERE r.source_config_id=s.id AND r.status!='running')''')}
            eligible=[hit for hit in eligible if canonical_page(hit.url) not in seen]
        return {"hits": [{"url": hit.url, "title": hit.title} for hit in eligible[:10]],
                **{key:diagnostics[key] for key in ("provider","provider_errors") if key in diagnostics}}

    async def _discover_knowledge_candidates(self, args: dict) -> dict:
        scan_all = args.pop('scan_all', False)
        if scan_all:
            return await asyncio.to_thread(self.knowledge_discovery.scan_all_questions,
                topic=args['topic'], batch_size=args['limit'],
            )
        return await asyncio.to_thread(self.knowledge_discovery.scan_questions,**args)

    def _source_baseline(self, args: dict, source_id: int, platform: str) -> tuple[int | None, bool]:
        task_id, version = args.get("task_id"), args.get("plan_version")
        if not task_id or not version:
            return None, False
        key = f"v{version}:source:{platform}:{source_id}"
        attempt = next((event for event in self.tasks.list_events(task_id)
                        if event["idempotency_key"] == key), None)
        if attempt:
            return attempt["result"]["baseline_question_id"], True
        baseline = self.questions.latest_question_id()
        self.tasks.record_event(
            task_id, "source_attempt", result={"source_id": source_id, "baseline_question_id": baseline,
                                               "accounting":"committed_receipts"},
            key=key, run_id=args.get("run_id"),
        )
        return baseline, False

    def _source_committed_count(self,args,source_id,baseline):
        attempt=next((e for e in self.tasks.list_events(args.get('task_id'))
                      if e['kind']=='source_attempt' and (e.get('result') or {}).get('source_id')==source_id
                      and (e.get('idempotency_key') or '').startswith(f"v{args.get('plan_version')}:")),None)
        if attempt and attempt['result'].get('accounting')=='committed_receipts':
            return self.questions.count_task_source_publications(args['task_id'],args['plan_version'],source_id)
        return self.questions.count_source_questions_since(source_id,baseline)

    async def _collect_web(self, args: dict) -> dict:
        count = 0
        results = []
        for hit in web_hits(args):
            self._check_collection_authorization(args)
            if count >= args["remaining"]:
                break
            page, created = self.questions.create_agent_page(
                hit["url"], hit["title"], args["topic"], args["task_id"] or 0, args["query"],
            )
            baseline, _ = self._source_baseline(args, page["id"], "web")
            prior_run = self.questions.latest_source_run(page["id"])
            if not created and (page["source_type"] != "agent_page" or
                                prior_run and prior_run["status"] != "running"):
                recovered = self._source_committed_count(args,page["id"],baseline) if baseline is not None else 0
                recovered = min(recovered, args["remaining"] - count)
                count += recovered
                results.append({"url": hit["url"], "status": "recovered" if recovered else "already_seen",
                                "new_questions": recovered})
                continue
            committed = (self._source_committed_count(args,page["id"],baseline)
                         if baseline is not None else 0)
            allowance = max(0, args["remaining"] - count - committed)
            if not allowance:
                count += min(committed, args["remaining"] - count)
                continue
            run = await self.source_service.run(
                page["id"], after=args["after"],
                require_source_answer=args["require_source_answer"],
                max_questions=allowance,
                topic_filter=args["topic"], difficulty=args["difficulty"],
                **self._goal_options(args),
            )
            if run["status"] == "running":
                raise _CallLimit("来源采集尚未结束，请稍后恢复任务")
            created_count = (self._source_committed_count(args,page["id"],baseline)
                             if baseline is not None else run["question_count"])
            created_count = min(created_count, args["remaining"] - count)
            count += created_count
            results.append({
                "url": hit["url"], "status": run["status"],
                "new_questions": created_count,
                "error": run["error"],
            })
        return {"new_questions": count, "sources": results}

    async def _collect_keyword(self, args: dict) -> dict:
        self._check_collection_authorization(args)
        goal=self.improvement.goal(args['task_id'],args['plan_version'])
        if goal:
            platform = next(s for s in self.improvement.source_strategy() if s['platform']==args['platform'])
            if not platform['available']:
                return {'platform':args['platform'],'status':'cooldown','new_questions':0,'error':platform['reason']}
        # Search enough posts to absorb duplicates, unrelated content and quality rejections.
        sample_limit=min(max(10,args['remaining']*4),20) if goal else min(args['remaining'],20)
        source = self.questions.create_agent_keyword(
            args["platform"], args["query"], args["topic"],
            args["task_id"], sample_limit,
        )
        baseline, resumed = self._source_baseline(args, source["id"], args["platform"])
        prior_run = self.questions.latest_source_run(source["id"])
        if resumed and prior_run and prior_run["status"] in {"done", "no_results", "leads_only"}:
            recovered = min(self._source_committed_count(args,source["id"],baseline), args["remaining"])
            return {
                "source_id": source["id"], "platform": args["platform"],
                "status": prior_run["status"], "new_questions": recovered,
                "error": prior_run["error"],
            }
        committed = (self._source_committed_count(args,source["id"],baseline)
                     if baseline is not None else 0)
        allowance = max(0, args["remaining"] - committed)
        if not allowance:
            return {"source_id": source["id"], "platform": args["platform"],
                    "status": "recovered", "new_questions": args["remaining"], "error": None}
        run = await self.source_service.run(
            source["id"], force=True, after=args["after"],
            require_source_answer=args["require_source_answer"],
            max_questions=allowance,
            topic_filter=args["topic"], difficulty=args["difficulty"],
            **self._goal_options(args),
        )
        if run["status"] == "running":
            raise _CallLimit("来源采集尚未结束，请稍后恢复任务")
        created_count = (self._source_committed_count(args,source["id"],baseline)
                         if baseline is not None else run["question_count"])
        return {
            "source_id": source["id"], "platform": args["platform"],
            "status": run["status"], "new_questions": min(created_count, args["remaining"]),
            "error": run["error"],
        }

    def _goal_options(self, args):
        goal=self.improvement.goal(args.get('task_id'),args.get('plan_version'))
        return {'knowledge_point':goal['point_id']} if goal else {}

    def _check_collection_authorization(self, args: dict) -> None:
        if not args.get("task_id") or not args.get("plan_version"):
            return
        current = self.tasks.get_task(args["task_id"])
        if (not current or current["version"] != args["plan_version"]
                or current["approved_version"] != args["plan_version"]
                or args.get("run_id") and not self.tasks.is_run_active(args["run_id"])):
            raise _KnownCollectionStop("采集计划版本或授权已变化")
        if current["status"] != "running":
            raise _KnownCollectionPause("任务已暂停或取消，停止启动后续来源")

    async def run_next(self) -> dict | None:
        if self.workflow_dispatcher is not None:
            task_id = self.tasks.next_dispatch_task()
            return await self.workflow_dispatcher(task_id) if task_id is not None else None
        for pending in reversed(self.tasks.list_tasks(limit=1000)):
            if pending['status']=='queued':
                return await self.run_task(pending['id'])
        return None

    async def run_task(self, task_id: int, *, expected_version: int | None = None,
                       event_sink=None) -> dict | None:
        pending=self.tasks.get_task(task_id)
        if pending and pending['status']=='queued':
            state=self.actions.read_action_state(task_id)
            if not state['can_resume']:
                summary={**(pending.get('summary') or {}),'control_error':state['reason_code'],
                         'reason':state['message']}
                waiting=self.tasks.set_task_status(task_id,'needs_attention',summary)
                return {**waiting,'action_state':state}
        task = self.tasks.claim_task(task_id,expected_version)
        if task is None:
            return self.tasks.get_task(task_id)
        return await self.run_claimed(task, event_sink=event_sink)

    async def run_claimed(self, task: dict, *, event_sink=None) -> dict:
        from app.llm.settings import model_configuration_snapshot
        from app.agent.router_summary import RouterSummary
        with model_configuration_snapshot(self.tasks.path.parent), (use_event_sink(event_sink) if event_sink is not None else nullcontext()):
            result = await self._run_claimed(task, event_sink=event_sink)
            await RouterSummary(self.tasks,self.questions).summarize(task['id'])
            current=self.tasks.get_task(task['id']) or result
            return {**current,'action_state':self.actions.read_action_state(task['id'])}

    def _prepare_execution_session(self,task,run_id):
        history = self.tasks.list_events(task['id'])
        runs_with_start = {event['run_id'] for event in history if event['kind'] == 'tool_start'}
        history_ids = [event['id'] for event in history if event['kind'] == 'tool_start' or
            event['kind'] in {'tool','tool_error'} and event['run_id'] not in runs_with_start]
        engine=collection_engine(self.tasks,task,self.collection_engine_name)
        if engine != 'autogen_groupchat':
            raise LegacyExecutionBlocked('历史执行不再读取旧图检查点，请核对成果并确认剩余目标后新建计划。')
        session = self.execution_control.begin(task, run_id, tool_limit=self.max_calls,
            model_limit=(task.get('execution_budget') or {}).get('model_calls',20),
            runtime_kind=engine,
            inactive_owner=self.tasks.is_run_stopped, historical_calls=history_ids,
            group='D' if knowledge_discovery_request(task.get('instruction', '')) else 'C',
            reconciler=lambda effect: reconcile_source_call(self.tasks, self.questions,
                {**task, 'version': effect['version']}, effect['name'], json.loads(effect['args_json'])))
        return session

    async def _run_claimed(self, task: dict, *, event_sink=None) -> dict:
        from uuid import uuid4
        run_id=uuid4().hex
        drained=True
        try:
            session=self._prepare_execution_session(task,run_id)
        except (RootStateError,GuardError) as error:
            summary={**(task.get('summary') or {}),'control_error':error.code,
                     'reason':'当前会话执行权限已变化，请查看阻挡原因后继续。'}
            if isinstance(error,LegacyExecutionBlocked):summary['reason']='历史执行需先核对成果，再新建并确认剩余目标。'
            return self.tasks.set_task_status(task['id'],'needs_attention',summary)
        try:
            run = self.tasks.start_run(task["id"], task["version"],run_id=run_id)
        except ValueError:
            self.execution_control.abort_unissued(self.tasks,task,session)
            current = self.tasks.get_task(task["id"])
            if current:
                return current
            raise
        started = time.perf_counter()
        await emit_event('execution_updated',{'task_id':task['id'],'version':task['version'],'run_id':run['id'],'status':'running'})
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "reported": False}

        def record_usage(value: dict) -> None:
            if isinstance(value.get("prompt_tokens"), int) and isinstance(value.get("completion_tokens"), int):
                usage["prompt_tokens"] += value["prompt_tokens"]
                usage["completion_tokens"] += value["completion_tokens"]
                usage["reported"] = True

        try:
            with (use_event_sink(event_sink) if event_sink is not None else nullcontext()):
                with capture_model_usage(record_usage):
                    token = _root_session.set(session)
                    try:
                        self.tasks.record_event(task['id'], 'root_bound',
                            result={'root_task_id': session.root['root_task_id'], 'trace_id': session.root['trace_id'],
                                    'generation': session.lease.generation},
                            key=f"root:{run['id']}", run_id=run['id'])
                        relay = (CollectionGovernanceRelay(self.execution_control,session,self.questions,
                            self.source_service.publication,lambda:self.tasks.get_task(task['id']))
                            if self.source_service is not None and hasattr(self.source_service,'publication')
                            and not knowledge_discovery_request(task.get('instruction','')) else None)
                        roles=GroupRoleRunner(self.execution_control,session,self.model_getter,
                                              lambda:self.tasks.get_task(task['id']),self.questions,self.memory)
                        with publication_scope(task_id=task['id'], revision=task['version'], run_id=run['id']), self.execution_control.model_scope(session), governance_scope(relay), group_scope(roles):
                            if relay is not None:
                                await asyncio.to_thread(relay.resume_pending)
                            return await self._execute_claimed(task, run["id"])
                    except (BudgetExhausted, GovernanceRelayError) as control_error:
                        saved = self.tasks.list_events(task['id'])
                        accepted = sum((event['result'] or {}).get('new_questions', 0) for event in saved
                            if event['kind'] in {'tool','tool_recovered'} and
                            (event['idempotency_key'] or '').startswith(f"v{task['version']}:"))
                        return self.tasks.finish_task_run(task['id'], run['id'], task['version'], 'needs_attention',
                            self._committed_summary(task, {**self._source_diagnostics(task),'new_questions': accepted, 'tool_calls': self.execution_control.guards.budget(
                                session.root['root_task_id'])['tool_calls']['used'],
                             'control_error': getattr(control_error, 'code', 'WRITE_RECONCILIATION_REQUIRED'),
                             'budget_kind': getattr(control_error,'kind',None),
                             'required_resources':getattr(control_error,'required_resources',None),
                             'reason': (str(control_error) if isinstance(control_error,BudgetExhausted)
                                        else str(control_error) if getattr(control_error,'effect_complete',False) else '治理批次仍有未确认的写入结果，已保留候选；请先核对后继续。')}))
                    finally:
                        current = self.tasks.get_task(task['id'])
                        try:
                            self.execution_control.finish(session, current['status'], current.get('summary') or {})
                        except RootStateError:
                            # A newer revision/control may already have invalidated this lease.
                            pass
                        _root_session.reset(token)
        except (asyncio.CancelledError,GeneratorExit):
            drained=False
            raise
        finally:
            events = [event for event in self.tasks.list_events(task["id"])
                      if event["run_id"] == run["id"]]
            current = self.tasks.get_task(task["id"])
            failure_kind = next((event["result"].get("failure_kind")
                                 for event in reversed(events)
                                 if event["kind"] == "error" and event["result"]), None)
            self.tasks.finish_run(
                run["id"], current["status"] if current["status"] not in {"running", "queued"} else "interrupted",
                round((time.perf_counter() - started) * 1000),
                sum(event["kind"] == "tool_start" for event in events) or
                sum(event["kind"] in {"tool", "tool_error"} for event in events),
                failure_kind=failure_kind,
                prompt_tokens=usage["prompt_tokens"] if usage["reported"] else None,
                completion_tokens=usage["completion_tokens"] if usage["reported"] else None,
            )
            if session is not None and drained:
                self.execution_control.acknowledge_stopped(self.tasks,task,session,run['id'])

    def _committed_summary(self, task, summary):
        facts = self.questions.publication_summary(task['id'], task['version'])
        # Existing histories without receipts retain their old evidence path.
        # Once business receipts exist, they are the authority, not tool estimates.
        scoped=facts['receipt_ids'] or facts['candidate_count'] or any(e['kind']=='source_attempt'
            and (e.get('idempotency_key') or '').startswith(f"v{task['version']}:")
            and (e.get('result') or {}).get('accounting')=='committed_receipts' for e in self.tasks.list_events(task['id']))
        return ({**summary, **facts, 'accounting': 'committed_receipts'}
                if scoped else {**summary, 'accounting': 'legacy_evidence'})

    def _source_diagnostics(self, task):
        errors=[];succeeded=False;empty_web_search=False;collected_web=False
        already_seen=0;empty_sources=0
        for event in self.tasks.list_events(task['id']):
            if event['kind'] not in {'tool','tool_recovered'} or not (event.get('idempotency_key') or '').startswith(f"v{task['version']}:"):
                continue
            result=event.get('result') or {}
            if event['tool_name']=='search_public_sources':
                if result.get('error'):
                    errors.append({'source':'web','code':result.get('error_code','SEARCH_UNAVAILABLE'),
                                   'message':result['error'],'retryable':bool(result.get('retryable',False))})
                else:empty_web_search=not bool(result.get('hits'))
            elif event['tool_name'] in {'collect_web_pages','collect_keyword_source'}:
                if event['tool_name']=='collect_web_pages':collected_web=True
                for source in result.get('sources',[result]):
                    already_seen += source.get('status') == 'already_seen'
                    empty_sources += source.get('status') in {'no_results','leads_only'}
                    if source.get('status') in {'failed','blocked','login_required'}:
                        detail=str(source.get('error') or '')
                        limited=bool(re.search(r'rate.?limit|too many requests|HTTP(?: Error)? 429',detail,re.I))
                        errors.append({'source':source.get('platform','web'),
                                       'code':'RATE_LIMIT' if limited else source['status'].upper(),
                                       'message':'来源请求受到限流，请稍后重试' if limited else '来源未能正常访问或采集',
                                       'retryable':limited or source['status']=='failed'})
                    elif source.get('status') in {'done','no_results','leads_only','already_seen','recovered'}:succeeded=True
        succeeded=succeeded or empty_web_search and not collected_web
        return {'source_errors':errors,'all_sources_failed':bool(errors) and not succeeded,
                'already_seen_count':already_seen,'empty_source_count':empty_sources}

    async def _execute_claimed(self, task: dict, run_id: str) -> dict:
        plan = TaskPlan.model_validate(task["plan"])
        if knowledge_discovery_request(task.get('instruction', '')):
            from app.agent.runtime.graph_groupchat import GraphGroupChat
            from app.agent.runtime.group_teams import current_runner
            async def scan():return await self._execute_discovery_claimed(task,run_id,plan,finish_task=False)
            async def analyze():
                reports=[]
                for topic in self.improvement.knowledge.topics():
                    coverage=self.improvement.knowledge.coverage(topic['id'])
                    reports.append({key:coverage[key] for key in ('topic','total','missing','sparse','covered')})
                return {'coverage':reports,'note':'仅衡量正式题库覆盖，候选尚未审核；不表示个人掌握度。','collection_started':False}
            group=GraphGroupChat(scan_call=scan,analysis_call=analyze,runner=current_runner(),root_path=self.tasks.path.parent,run_key=run_id)
            result=await group.run()
            self.execution_control.check(_root_session.get())
            summary=result['result']
            status='needs_attention' if summary.get('failed',0) or summary.get('truncated') else 'completed'
            if status=='needs_attention':summary['reason']='部分知识抽取失败或扫描达到上限，成果已保留，请核对后决定是否继续。'
            return self.tasks.finish_task_run(task['id'],run_id,task['version'],status,summary)
        after = datetime.now(timezone.utc) - timedelta(days=30 * plan.months) if plan.months else None
        existing_events = self.tasks.list_events(task["id"])
        previous = {event["idempotency_key"]: event for event in existing_events
                    if event["idempotency_key"] and event["result"] is not None}
        runs_with_starts = {event["run_id"] for event in existing_events
                            if event["kind"] == "tool_start"}
        calls = sum(
            (event["kind"] == "tool_start" or
             event["kind"] in {"tool", "tool_error"} and event["run_id"] not in runs_with_starts) and
            (event["idempotency_key"] or "").startswith(f"v{task['version']}:")
            for event in existing_events
        )
        total = 0

        async def call(name: str, args: dict, key: str) -> dict:
            nonlocal calls
            current = self.tasks.get_task(task["id"])
            if (current is None or current["version"] != task["version"]
                    or current["approved_version"] != task["version"]
                    or not self.tasks.is_run_active(run_id)):
                raise WorkflowStopped("Task version or approval changed")
            if key in previous and current["status"] == "running":
                return previous[key]["result"]
            if current["status"] != "running":
                raise _CallLimit("任务已暂停或取消")
            session = _root_session.get()
            if session is not None:
                self.execution_control.heartbeat(session)
                self.execution_control.check(session)
            recovery = reconcile_source_call(self.tasks, self.questions, task, name, args)
            if recovery["complete"]:
                self.tasks.record_event(task["id"], "tool_recovered", tool_name=name,
                                        result=recovery["result"], reason="核对已提交的采集结果，未发起新工具调用",
                                        key=key, run_id=run_id)
                return recovery["result"]
            if recovery["pending"]:
                raise _CallLimit("来源采集尚未结束，已保留入库成果；稍后恢复不会重复消耗工具预算", recovery["new_questions"])
            try:
                reservation = self.execution_control.reserve_tool(session, key)
            except BudgetExhausted:
                raise _CallLimit('根任务工具调用预算已耗尽，已核对已提交成果；请明确追加后恢复。', recovery['new_questions'])
            calls += 1
            self.tasks.touch_task(task["id"])
            self.tasks.record_event(
                task["id"], "tool_start", tool_name=name, result={"call_key": key},
                key=f"v{task['version']}:tool_start:{run_id}:{calls}", run_id=run_id,
            )
            await emit_event('tool_started', {
                'tool': name,
                'args': {key: value for key, value in args.items() if key != 'after'},
            })
            call_started = time.perf_counter()
            try:
                self.execution_control.dispatch_tool(session, reservation, name=name, args=args,
                                                     effectful=self.tools.spec(name).access != 'read')
                pending = asyncio.create_task(self.tools.run_async(
                    name, args, mode="task", approved=task["approved_version"] == task["version"],
                ))
                try:
                    while True:
                        try:
                            result = await asyncio.wait_for(
                                asyncio.shield(pending), timeout=self.heartbeat_seconds,
                            )
                            break
                        except asyncio.TimeoutError:
                            if not self.tasks.is_run_active(run_id):
                                raise WorkflowStopped("运行已被回收，停止旧执行器")
                            self.tasks.touch_task(task["id"])
                            self.execution_control.heartbeat(session)
                            await emit_event('tool_progress', {
                                'tool': name,
                                'message': '工具仍在执行，已刷新任务心跳。',
                            })
                finally:
                    if not pending.done():
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
            except BaseException as exc:
                if getattr(exc, 'effect_complete', False):
                    self.execution_control.settle_tool(reservation)
                    self.execution_control.synchronize(self.tasks.get_task(task['id']), receipt_ref=f'tool:{run_id}:{key}')
                else:
                    self.execution_control.uncertain_tool(reservation)
                if not isinstance(exc, Exception):
                    raise
                self.tasks.record_event(
                    task["id"], "tool_error", tool_name=name, reason=str(exc)[:500],
                    key=f"v{task['version']}:attempt:{run_id}:{calls}", run_id=run_id,
                    duration_ms=round((time.perf_counter() - call_started) * 1000),
                )
                await emit_event('tool_error', {'tool': name, 'message': str(exc)[:300]})
                raise
            if not self.tasks.is_run_active(run_id):
                self.execution_control.uncertain_tool(reservation)
                raise WorkflowStopped("旧运行已被回收，不再提交工具结果")
            self.execution_control.settle_tool(reservation)
            self.execution_control.synchronize(self.tasks.get_task(task['id']), receipt_ref=f'tool:{run_id}:{key}')
            self.tasks.record_event(
                task["id"], "tool", tool_name=name,
                args={key: value for key, value in args.items() if key != "after"},
                result=result, reason=f"按已确认计划执行 {plan.topic} 采集", key=key,
                run_id=run_id,
                duration_ms=round((time.perf_counter() - call_started) * 1000),
            )
            await emit_event('tool_completed', {
                'tool': name,
                'new_questions': result.get('new_questions', 0) if isinstance(result, dict) else 0,
            })
            if session.budget_exhausted:
                raise BudgetExhausted('根任务模型调用预算已耗尽')
            return result

        self.improvement.begin(task,run_id)
        engine=collection_engine(self.tasks,task,self.collection_engine_name)
        workflow_type=CollectionGroupChatWorkflow
        workflow = workflow_type(self.tasks, task, run_id, call, self.model_getter, improvement=self.improvement)
        def summary_feedback(summary):
            summary = {**summary, **self._source_diagnostics(task)}
            summary = self._committed_summary(task, summary)
            feedback=self.improvement.assess(task,run_id)
            if feedback:
                summary['knowledge_feedback']=feedback
                self.tasks.record_event(task['id'],'knowledge_feedback',result=feedback,
                    reason=f"目标题新增 {feedback['target_new_questions']} 道，仍缺 {feedback['remaining']} 道",
                    key=f"v{task['version']}:knowledge_feedback:{run_id}",run_id=run_id)
            return summary
        try:
            result = await workflow.run(after)
            total = result.get("total", 0)
            current = self.tasks.get_task(task["id"])
            if (current["status"] == "running" and current["version"] == task["version"]
                    and self.tasks.is_run_active(run_id)):
                self.execution_control.check(_root_session.get())
                all_failed = total == 0 and self._source_diagnostics(task)['all_sources_failed']
                return self.tasks.finish_task_run(task["id"], run_id, task["version"], "failed" if all_failed else "completed", summary_feedback({
                    "new_questions": total, "tool_calls": calls,
                    **({'collection_engine':engine,
                        'outcome':'source_failed' if all_failed else 'target_reached' if total>=plan.limit else ('partial' if total else 'no_results'),
                        'target_reached':total>=plan.limit,
                        'reason':'授权来源未能正常访问，本轮未完成采集。' if all_failed else '已达到目标题量。' if total>=plan.limit else '本轮搜索与采集已结束，尚未达到目标题量。'}
                       if engine=='autogen_groupchat' else {}),
                }))
            return current
        except WorkflowStopped:
            return self.tasks.get_task(task["id"])
        except CollectionGroupPaused as exc:
            return self.tasks.finish_task_run(task['id'],run_id,task['version'],'needs_attention',summary_feedback({
                'new_questions':workflow.total,'reason':str(exc),'tool_calls':calls,'collection_engine':engine}))
        except _CallLimit as exc:
            total = workflow.total + exc.recovered
            current = self.tasks.get_task(task["id"])
            if current["status"] != "running" or not self.tasks.is_run_active(run_id):
                return current
            return self.tasks.finish_task_run(task["id"], run_id, task["version"], "needs_attention", summary_feedback({
                "new_questions": total, "reason": str(exc), "tool_calls": calls,
            }))
        except (BudgetExhausted, GovernanceRelayError):
            raise
        except Exception as exc:
            total = workflow.total
            self.tasks.record_event(
                task["id"], "error", reason=str(exc)[:500],
                result={"failure_kind": type(exc).__name__}, run_id=run_id,
            )
            current = self.tasks.get_task(task["id"])
            if current["status"] != "running" or not self.tasks.is_run_active(run_id):
                return current
            return self.tasks.finish_task_run(task["id"], run_id, task["version"], "failed", summary_feedback({
                "new_questions": total, "reason": str(exc)[:500], "tool_calls": calls,
            }))

    async def _execute_discovery_claimed(self, task: dict, run_id: str, plan: TaskPlan, *, finish_task=True) -> dict:
        instruction = task.get('instruction', '')
        request = knowledge_discovery_request(instruction) or {'topic': 'all', 'limit': plan.limit}
        full_scan = knowledge_discovery_full_scan_request(instruction)
        args = {
            'topic': request.get('topic', 'all'),
            'limit': 50 if full_scan else min(plan.limit, request.get('limit', plan.limit)),
            'only_unprocessed': True,
            'scan_all': full_scan,
        }
        key = f"v{task['version']}:knowledge_discovery"
        session = _root_session.get()
        self.execution_control.heartbeat(session)
        reservation = self.execution_control.reserve_tool(session, key)
        self.execution_control.dispatch_tool(session, reservation, name='discover_knowledge_candidates',
            args=args, effectful=True)
        self.tasks.record_event(task['id'], 'tool_start', tool_name='discover_knowledge_candidates',
                                result={'call_key': key}, key=key + ':start', run_id=run_id)
        started = time.perf_counter()
        try:
            result = await self.tools.run_async('discover_knowledge_candidates', args, mode='task', approved=True)
        except BudgetExhausted:
            self.execution_control.settle_tool(reservation)
            raise
        except BaseException as exc:
            self.execution_control.uncertain_tool(reservation)
            if not isinstance(exc, Exception):
                raise
            self.tasks.record_event(task['id'], 'tool_error', tool_name='discover_knowledge_candidates',
                                    reason=str(exc)[:500], key=key + ':error', run_id=run_id,
                                    duration_ms=round((time.perf_counter() - started) * 1000))
            current = self.tasks.get_task(task['id'])
            return self.tasks.finish_task_run(task['id'], run_id, task['version'], 'failed',
                                              {'new_questions': 0, 'candidate_count': 0, 'reason': str(exc)[:500], 'tool_calls': 1})
        self.execution_control.settle_tool(reservation)
        self.execution_control.check(session)
        current = self.tasks.get_task(task['id'])
        if current['status'] != 'running' or current['version'] != task['version']:
            return current
        self.tasks.record_event(task['id'], 'tool', tool_name='discover_knowledge_candidates', args=args,
                                result=result, reason='扫描题库并生成待审核知识候选', key=key,
                                run_id=run_id, duration_ms=round((time.perf_counter() - started) * 1000))
        summary={'new_questions': 0, 'candidate_count': result['candidate_count'],
                                           'scanned': result['scanned'], 'completed': result.get('completed', 0),
                                           'failed': result.get('failed', 0), 'skipped': result['skipped'],
                                           'batches': result.get('batches', 1),
                                           'truncated': result.get('truncated', False),
                                           'errors': result.get('errors', []), 'tool_calls': 1,
                                           'knowledge_engine':'autogen_groupchat'}
        # D never starts C implicitly. It emits a typed, bounded relay request
        # that Router/UserProxy can approve as a new C root task.
        if result.get('candidate_count', 0) or result.get('truncated'):
            relay = {
                'capability': 'questions.collect', 'target_group': 'C',
                'requires_confirmation': True, 'topic': args['topic'],
                'max_items': min(plan.limit, 50), 'reason': '知识图谱扫描发现覆盖候选或未完成扫描',
                'source_scope': list(plan.sources), 'answer_required': plan.require_source_answer,
            }
            # Persist the typed D -> Router -> C request. Creation is only a
            # pending handoff; dispatch and approval remain separate actions.
            try:
                store = HandoffStore(self.execution_control.path)
                root = session.root['root_task_id']
                revision = session.root['task_revision']
                source_run = 'legacy:' + run_id
                store.register_run(root, revision, 'D', group_run_id=source_run)
                versions = self.knowledge_discovery.versions.list(limit=1)
                graph_version = int(versions[0]['version']) if versions else 1
                constraints = store.save_artifact(
                    root_task_id=root, task_revision=revision,
                    producer_group='D', producer_run_id=source_run,
                    kind='constraints_snapshot',
                    payload={'topics': (args['topic'],), 'source_refs': tuple(plan.sources),
                             'max_items': relay['max_items'],
                             'answer_required': plan.require_source_answer,
                             'time_scope': str(plan.months or '')}, routed_groups=('C',))
                gap = store.save_artifact(
                    root_task_id=root, task_revision=revision,
                    producer_group='D', producer_run_id=source_run,
                    kind='coverage_gap',
                    payload={'graph_version': graph_version, 'topic': args['topic'],
                             'current_count': 0, 'target_count': relay['max_items'],
                             'scope_ref': constraints.ref.model_dump(mode='json')}, routed_groups=('C',))
                handoff = store.request(
                    root, revision, 'D', source_run,
                    HandoffRequest(
                        capability='questions.collect',
                        objective=f"按知识图谱缺口补充 {args['topic']} 面试题",
                        constraints_ref=constraints.ref,
                        input_artifacts=(gap.ref,),
                        continuation_key='discover.collect.' + run_id[:24],
                        idempotency_key=f'discovery.collect.v{revision}:{run_id}',
                        budget_ref=root,
                        summary='D 扫描已完成，等待用户确认后交给 C 采集'))
                from app.agent.runtime.router import RouterController
                RouterController.synchronize_handoff(store, handoff.handoff_id)
                relay['handoff_id'] = handoff.handoff_id
                relay['handoff_status'] = handoff.status
            except Exception as exc:
                relay['handoff_error'] = str(exc)[:200]
                summary['truncated'] = True
            summary['follow_up_collection'] = relay
        return self.tasks.finish_task_run(task['id'],run_id,task['version'],'completed',summary) if finish_task else summary
