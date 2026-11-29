"""Bounded knowledge-driven collection: proposals, evidence, durable goals and feedback."""
import json
import re
from datetime import datetime, timedelta, timezone

from app.agent.schemas import TaskPlan
from app.knowledge.service import mentions


def improvement_request(content):
    if re.search(r'不要|不需要|别帮|怎么|如何|是什么|能否|是否', content):
        return None
    if re.search(r'^(?:请)?(?:查看|看看|分析|检查)|补题(?:反馈|效果|建议)|下一轮补什么',content):
        return None
    if not re.search(r'补题|补齐.*题|补充.*题|根据.*缺口.*采集', content):
        return None
    topic = 'fastapi'
    if not (mentions(content, 'FastAPI') or mentions(content, 'Fast API')):
        terms = re.findall(r'(?<![A-Za-z])[A-Za-z][A-Za-z0-9+#.]*', content)
        if terms:
            topic = terms[0]
    names = [('web',r'网页|全网|网站'),('nowcoder',r'牛客|nowcoder'),('github',r'github'),
             ('douyin',r'抖音'),('xhs',r'小红书')]
    sources = [key for key, pattern in names if re.search(pattern,content,re.I)]
    return {'topic':topic, 'query':content, 'sources':sources or None}


def improvement_read_request(content):
    if improvement_request(content):return None
    if not re.search(r'查看|看看|分析|检查|最近|上次|下一轮补什么',content):return None
    if re.search(r'来源.*(评分|表现|策略)|采集源.*(评分|表现)',content):return 'analyze_collection_sources'
    if re.search(r'(补题|采集).*(反馈|效果|结果)|最近.*补题',content):return 'collection_feedback_history'
    if re.search(r'补题建议|下一轮补什么',content):return 'recommend_knowledge_collection'
    return None


class ImprovementService:
    def __init__(self, knowledge, tasks):
        self.knowledge, self.repo, self.tasks = knowledge, knowledge.repo, tasks
        with self.repo._connect() as conn:
            conn.executescript('''CREATE TABLE IF NOT EXISTS knowledge_collection_goals (
                task_id INTEGER NOT NULL REFERENCES agent_tasks(id), version INTEGER NOT NULL,
                point_id TEXT NOT NULL REFERENCES knowledge_points(id), proposal_json TEXT NOT NULL,
                baseline_json TEXT, report_json TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(task_id,version));''')

    def source_strategy(self):
        now = datetime.now(timezone.utc)
        with self.repo._connect() as conn:
            sources = [dict(row) for row in conn.execute('''SELECT * FROM source_configs
                WHERE lower(topic) LIKE '%fastapi%' OR lower(discovery_query) LIKE '%fastapi%'
                OR lower(keywords) LIKE '%fastapi%' ''')]
            runs = [dict(row) for row in conn.execute('''SELECT r.*,s.platform FROM crawl_runs r
                JOIN source_configs s ON s.id=r.source_config_id
                WHERE r.status!='running' AND (lower(s.topic) LIKE '%fastapi%'
                OR lower(s.discovery_query) LIKE '%fastapi%' OR lower(s.keywords) LIKE '%fastapi%')
                ORDER BY r.id DESC''')]
        result = []
        for platform in ('web','nowcoder','github','douyin','xhs'):
            recent = [r for r in runs if r['platform']==platform][:20]
            count = len(recent)
            extracted = sum(r['candidate_count']+r['skipped_count'] for r in recent)
            produced = sum(r['question_count'] for r in recent)
            checked = sum(r['topic_checked_count'] for r in recent)
            relevant = checked-sum(r['off_topic_count'] for r in recent)
            success = sum(r['status'] in {'done','no_results','leads_only'} for r in recent)
            weight = .75 + (.25 if checked else 0)
            score = round(100*(.3*success/count + .45*min(1,produced/max(1,extracted))
                              + (.25*max(0,relevant)/checked if checked else 0))/weight) if count else None
            cooldown = None
            latest = recent[0] if recent else None
            if platform!='web' and latest and latest['status'] in {'blocked','login_required'}:
                timestamp = latest['finished_at'] or latest['started_at']
                when = datetime.fromisoformat(timestamp.replace('Z','+00:00'))
                when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
                until = when+timedelta(days=7 if latest['status']=='login_required' else 3)
                if until>now:
                    cooldown = until.isoformat()
            for source in sources:
                if platform!='web' and source['platform']==platform and source['cooldown_until']:
                    until=datetime.fromisoformat(source['cooldown_until'])
                    until=until if until.tzinfo else until.replace(tzinfo=timezone.utc)
                    if until>now:
                        cooldown=max(cooldown or '',until.isoformat())
            result.append({'platform':platform,'score':score,'sample_runs':count,
                'confidence':'observed' if count>=3 else 'tentative' if count else 'unmeasured',
                'available':not cooldown,'cooldown_until':cooldown,
                'metrics':{'new_questions':produced,'extracted':extracted,
                           'duplicate_skipped':sum(r['skipped_count'] for r in recent),
                           'off_topic':sum(r['off_topic_count'] for r in recent),'access_success':success},
                'reason':f'访问受限，冷却至 {cooldown}' if cooldown else
                         f'最近 {count} 次运行：新增 {produced}，重复跳过 {sum(r["skipped_count"] for r in recent)}' if count else '暂无历史，保留试采，不认定可靠'})
        return result

    def history(self, limit=20):
        with self.repo._connect() as conn:
            rows=conn.execute('''SELECT g.*,t.status FROM knowledge_collection_goals g
                JOIN agent_tasks t ON t.id=g.task_id AND t.version=g.version
                ORDER BY g.task_id DESC LIMIT ?''',(max(1,min(limit,50)),)).fetchall()
        return [{'task_id':r['task_id'],'version':r['version'],'point_id':r['point_id'],
                 'status':r['status'],'report':json.loads(r['report_json']) if r['report_json'] else None} for r in rows]

    def propose(self, topic='fastapi', point_id=None, sources=None, query=''):
        if self.knowledge._topic(topic) != 'fastapi':
            raise LookupError('知识图谱已支持该主题，但知识缺口补题目前仍只支持 FastAPI；请先在知识地图查看该主题')
        report=self.knowledge.coverage(topic)
        candidates=report['points']
        if point_id:
            candidates=[self.knowledge.detail(point_id)]
        elif query:
            matched=self.knowledge.find(query,topic)
            if matched:
                candidates=[p for p in candidates if p['id'] in {k['id'] for k in matched}]
            else:
                terms=re.findall(r'(?<![A-Za-z])[A-Za-z][A-Za-z0-9_+#.]*',query)
                if any(t.casefold() not in {'fastapi','fast','api','github','nowcoder','web'} for t in terms):
                    raise ValueError('未识别到该知识点，请从知识地图选择已建立的知识点；不会替换为其他目标')
                named=re.search(r'Fast\s*API\s*(.*?)(?:面试题|题目|缺口|补题|题)',query,re.I)
                if named:
                    fragment=re.sub(r'\d+\s*道|近\s*\d+\s*(?:个)?月|只要带答案|只要有答案|的|知识|题库|面试|相关|帮我|根据','',named[1]).strip()
                    if fragment:
                        raise ValueError('未识别到该知识点，请从知识地图选择已建立的知识点；不会替换为其他目标')
        candidates=[p for p in candidates if p['question_count']<p['target_count']]
        if not candidates:
            raise ValueError('所选知识点已达到大纲题量目标，本轮无需重复补题')
        previous=self.history(50)
        latest={}
        for row in previous:
            if row['report']:latest.setdefault(row['point_id'],row['report'])
        failures={point_id for point_id,value in latest.items() if value['target_new_questions']==0 and not value['fulfilled']}
        point=min(candidates,key=lambda p:(p['id'] in failures,p['question_count'],sum(r['point_id']==p['id'] for r in previous)))
        strategy=self.source_strategy()
        allowed=sources or ['web','nowcoder','github']
        if not allowed or len(set(allowed))!=len(allowed) or any(p not in {s['platform'] for s in strategy} for p in allowed):
            raise ValueError('采集来源无效')
        selected=[s for s in strategy if s['platform'] in allowed and s['available']]
        selected.sort(key=lambda s:(-(s['score'] if s['score'] is not None else 50),allowed.index(s['platform'])))
        if not selected:
            raise ValueError('指定来源都在访问冷却期，请更换来源或稍后重试')
        aliases=list(dict.fromkeys([point['name'],*point['aliases']]))
        alternate=next((a for a in aliases if re.search('[A-Za-z]',a)),point['name'])
        queries=list(dict.fromkeys([f"FastAPI {point['name']} 面试题",f'FastAPI {alternate} 面经 答案',f"FastAPI {point['name']} 场景题 实践"]))
        past_queries=[r['report'].get('last_query') for r in previous if r['point_id']==point['id'] and r['report']]
        if queries[0] in past_queries:
            queries=queries[1:]+queries[:1]
        deficit=point['target_count']-point['question_count']
        quantity=re.search(r'(\d+|[一二三四五六七八九十])\s*道',query)
        requested=int(quantity[1]) if quantity and quantity[1].isdigit() else '一二三四五六七八九十'.find(quantity[1])+1 if quantity else deficit
        if requested<=0:raise ValueError('采集数量至少为 1 道')
        months=re.search(r'近\s*(\d+)\s*(?:个)?月',query)
        difficulty=next((level for label,level in [('高级','expert'),('进阶','advanced'),('基础','basic')]
                         if re.search(r'(?:只要|只收|难度|仅).*'+label,query)), 'any')
        plan=TaskPlan(topic='FastAPI',query=queries[0],sources=[s['platform'] for s in selected],limit=min(deficit,requested),
                      months=int(months[1]) if months else None,difficulty=difficulty,
                      require_source_answer=bool(re.search(r'只.*(?:带|有)答案|必须.*答案',query)))
        return {'point':{'id':point['id'],'name':point['name'],'reference':point['reference']},
                'before_count':point['question_count'],'target_count':point['target_count'],'deficit':deficit,
                'queries':queries,'source_strategy':selected,'plan':plan.model_dump(),
                'reason':f"{point['name']} 当前 {point['question_count']}/{point['target_count']} 道；优先补充明确缺口，按历史表现选择来源。",
                'constraints':'仅补充该知识点；最多 5 次工具调用；无结果会换词或来源，不会自动扩大主题。'}

    def bind(self, task, proposal):
        if TaskPlan.model_validate(proposal['plan']).model_dump()!=task['plan']:
            raise ValueError('补题依据与任务计划不一致')
        with self.repo._connect() as conn:
            conn.execute('''INSERT OR IGNORE INTO knowledge_collection_goals
                (task_id,version,point_id,proposal_json) VALUES (?,?,?,?)''',
                (task['id'],task['version'],proposal['point']['id'],json.dumps(proposal,ensure_ascii=False)))

    def goal(self, task_id, version):
        with self.repo._connect() as conn:
            row=conn.execute('SELECT * FROM knowledge_collection_goals WHERE task_id=? AND version=?',(task_id,version)).fetchone()
        return {**dict(row),'proposal':json.loads(row['proposal_json']),
                'baseline':json.loads(row['baseline_json']) if row['baseline_json'] else None,
                'report':json.loads(row['report_json']) if row['report_json'] else None} if row else None

    def _guard(self, conn, task, run_id):
        current=conn.execute('SELECT * FROM agent_tasks WHERE id=?',(task['id'],)).fetchone()
        run=conn.execute('SELECT * FROM agent_runs WHERE id=?',(run_id,)).fetchone()
        if not current or current['version']!=task['version'] or current['approved_version']!=task['version'] or current['status']!='running' or not run or run['status']!='running' or run['task_id']!=task['id'] or run['plan_version']!=task['version']:
            raise ValueError('补题任务版本、授权或运行状态已变化')

    def begin(self, task, run_id):
        goal=self.goal(task['id'],task['version'])
        if not goal:return
        detail=self.knowledge.detail(goal['point_id'])
        baseline={'question_ids':[q['id'] for q in detail['questions']],'count':detail['question_count']}
        with self.repo._connect() as conn:
            conn.execute('BEGIN IMMEDIATE');self._guard(conn,task,run_id)
            conn.execute('''UPDATE knowledge_collection_goals SET baseline_json=?
                WHERE task_id=? AND version=? AND baseline_json IS NULL''',
                (json.dumps(baseline),task['id'],task['version']))

    def assess(self, task, run_id):
        goal=self.goal(task['id'],task['version'])
        if not goal or not goal['baseline']:return None
        if goal['report'] and goal['report'].get('run_id')==run_id:return goal['report']
        detail=self.knowledge.detail(goal['point_id'])
        before=set(goal['baseline']['question_ids']);after={q['id'] for q in detail['questions']}
        attempts=[e for e in self.tasks.list_events(task['id']) if e['kind']=='source_attempt'
                  and (e['idempotency_key'] or '').startswith(f"v{task['version']}:")]
        attributed=set()
        with self.repo._connect() as conn:
            for event in attempts:
                data=event['result']
                attributed.update(r[0] for r in conn.execute('''SELECT DISTINCT question_id FROM candidates
                    WHERE source_config_id=? AND question_id>?''',(data['source_id'],data['baseline_question_id'])))
        added=sorted((after-before)&attributed)
        source_results=[]
        for source_id in dict.fromkeys(event['result']['source_id'] for event in attempts):
            source=self.repo.get_source_record(source_id)
            run=self.repo.latest_source_run(source_id)
            if source and run:
                source_results.append({'source_id':source_id,'platform':source['platform'],
                    'name':source['display_name'] or source['keywords'],'run_id':run['id'],
                    **{field:run[field] for field in ('status','candidate_count','question_count',
                       'source_answer_count','skipped_count','off_topic_count','topic_checked_count')},
                    'note':'本任务来源最近一次运行的统计；有效目标题以知识关联与来源归因为准'})
        events=[e for e in self.tasks.list_events(task['id']) if (e['idempotency_key'] or '').startswith(f"v{task['version']}:")]
        queries=[e['args']['query'] for e in events if e['kind']=='tool' and e.get('args',{}).get('query')]
        remaining=max(0,goal['proposal']['target_count']-len(after))
        result={'point_id':goal['point_id'],'point_name':detail['name'],'run_id':run_id,
                'before_count':len(before),'after_count':len(after),'target_count':goal['proposal']['target_count'],
                'target_new_questions':len(added),'question_ids':added,'remaining':remaining,'fulfilled':remaining==0,
                'last_query':queries[-1] if queries else task['plan']['query'],
                'source_results':source_results,
                'source_strategy':self.source_strategy(),
                'next_action':'目标题量已满足，下轮选择其他缺口' if not remaining else
                              '仍缺题；下轮优先换关键词和来源，不自动扩大主题',
                'note':'覆盖变化为实时观察；本任务新增只计入来源记录可归因的目标题。题量达标不等于答案质量或个人掌握。'}
        with self.repo._connect() as conn:
            conn.execute('BEGIN IMMEDIATE');self._guard(conn,task,run_id)
            conn.execute('UPDATE knowledge_collection_goals SET report_json=? WHERE task_id=? AND version=?',
                         (json.dumps(result,ensure_ascii=False),task['id'],task['version']))
        return result

    def runtime_query(self, task, index):
        goal=self.goal(task['id'],task['version'])
        if not goal:return task['plan']['query']
        events=self.tasks.list_events(task['id'])
        # Reuse the exact persisted choice after checkpoint loss/restart.
        key=f"v{task['version']}:improvement_query:{index}"
        saved=next((e for e in events if e['idempotency_key']==key),None)
        if saved:return saved['result']['query']
        productive=bool(goal['baseline'] and self.knowledge.detail(goal['point_id'])['question_count']>goal['baseline']['count'])
        queries=goal['proposal']['queries']
        return queries[0] if productive else queries[min(index,len(queries)-1)]
