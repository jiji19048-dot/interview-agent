"""Framework-neutral collection rules, authorization checks and business steps."""
import time
from datetime import datetime
from app.agent.planner import REFINE_PROMPT_VERSION, TaskPlanner
from app.agent.schemas import TaskPlan

NODE_LABELS = {'prepare_source': '准备来源', 'search': '搜索网页', 'refine': '调整搜索词',
               'collect_web': '采集网页', 'collect_keyword': '采集平台', 'advance': '切换来源', 'finish': '汇总结果'}

class WorkflowStopped(Exception):
    pass

class CollectionSteps:
    def __init__(self, tasks, task, run_id, call, model_getter, improvement=None):
        self.tasks, self.task, self.run_id = tasks, task, run_id
        self.call, self.model_getter = call, model_getter
        self.total = 0
        self.plan = TaskPlan.model_validate(task['plan'])
        self.improvement=improvement
        self.goal=improvement.goal(task['id'],task['version']) if improvement else None

    async def prepare_source(self, state):
        if self.goal:
            query=self.improvement.runtime_query(self.task,state['index'])
            self.tasks.record_event(self.task['id'],'decision',result={'query':query},
                reason='按目标有效产出决定继续使用或更换搜索词，保持原知识点',
                key=f"v{state['version']}:improvement_query:{state['index']}",run_id=self.run_id)
            return {'query':query,'hits':[],'search_round':1}
        return {'query': self.plan.query, 'hits': [], 'search_round': 1}

    def route_source(self, state):
        if self.goal and self.improvement.knowledge.detail(self.goal['point_id'])['question_count']>=self.goal['proposal']['target_count']:
            return 'finish'
        if state['index'] >= len(self.plan.sources) or state['total'] >= self.plan.limit:
            return 'finish'
        return 'search' if self.plan.sources[state['index']] == 'web' else 'collect_keyword'

    async def search(self, state):
        args={'query':state['query']}
        if self.goal:args['exclude_seen']=True
        result = await self.call('search_public_sources', args,
                                 f"v{state['version']}:search:web:{state['search_round']}")
        return {'hits': result['hits'],'search_unavailable':bool(result.get('error'))}

    def route_search(self, state):
        if state['hits']:
            return 'collect_web'
        if state.get('search_unavailable'):return 'advance'
        return 'refine' if state['search_round'] == 1 else 'advance'

    async def refine(self, state):
        key = f"v{state['version']}:refine:web"
        saved = next((e for e in self.tasks.list_events(self.task['id']) if e['idempotency_key'] == key), None)
        if saved:
            query = saved['result']['query']
        else:
            started = time.perf_counter()
            from app.agent.runtime.group_teams import current_runner
            prompt_version=('autogen-c-plan-source-v1' if not self.goal and current_runner() is not None
                            and self.model_getter() is not None else REFINE_PROMPT_VERSION)
            if self.goal:
                query=next((q for q in self.goal['proposal']['queries'] if q!=state['query']),state['query'])
                reason='网页搜索或采集未产生目标题，改用同知识点的备用搜索词'
            else:
                query, reason = await TaskPlanner(self.model_getter()).refine_query_async(self.plan)
            self.tasks.record_event(self.task['id'], 'decision', result={'query': query}, reason=reason,
                                    key=key, run_id=self.run_id,
                                    duration_ms=round((time.perf_counter()-started)*1000),
                                    prompt_version=prompt_version)
        return {'query': query, 'search_round': 2}

    def route_refine(self, state):
        return 'search' if self.goal or state['query'] != self.plan.query else 'advance'

    def collection_args(self, state):
        return {'topic': self.plan.topic, 'query': state['query'], 'remaining': self.plan.limit-state['total'],
                'after': datetime.fromisoformat(state['after']) if state['after'] else None,
                'require_source_answer': self.plan.require_source_answer, 'difficulty': self.plan.difficulty,
                'task_id': self.task['id'], 'plan_version': self.task['version'], 'run_id': self.run_id}

    async def collect_web(self, state):
        result = await self.call('collect_web_pages', {**self.collection_args(state), 'hits': state['hits']},
                                 f"v{state['version']}:collect:web" + (f":{state['search_round']}" if self.goal else ''))
        return {'total': state['total'] + result['new_questions']}

    def route_web_collection(self, state):
        if (self.goal and state['search_round']==1 and state['total']<self.plan.limit
                and self.improvement.knowledge.detail(self.goal['point_id'])['question_count']<self.goal['proposal']['target_count']):
            return 'refine'
        return 'advance'

    async def collect_keyword(self, state):
        platform = self.plan.sources[state['index']]
        result = await self.call('collect_keyword_source', {**self.collection_args(state), 'platform': platform},
                                 f"v{state['version']}:collect:{platform}")
        return {'total': state['total'] + result['new_questions']}

    async def advance(self, state):
        return {'index': state['index']+1}

    def route_advance(self, state):
        return 'finish' if state['index'] >= len(self.plan.sources) or state['total'] >= self.plan.limit else 'prepare_source'

    async def finish(self, state):
        return {}

    def guard_without_interrupt(self, state):
        current = self.tasks.get_task(self.task['id'])
        if (not current or current['status'] != 'running' or current['version'] != state['version']
                or current['approved_version'] != state['version'] or current['id'] != state['task_id']
                or not self.tasks.is_run_active(self.run_id)):
            raise WorkflowStopped('任务版本、授权或运行状态已变化')
