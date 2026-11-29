from datetime import datetime, timezone

import pytest

from app.agent.repository import AgentRepository
from app.knowledge.service import KnowledgeService
from app.knowledge.improvement import ImprovementService, improvement_request
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def setup(tmp_path):
    repo = QuestionRepository(tmp_path/'questions.db')
    tasks = AgentRepository(tmp_path/'questions.db')
    service = ImprovementService(KnowledgeService(repo), tasks)
    return repo, tasks, service


def test_proposal_is_read_only_scoped_and_evidence_backed(tmp_path):
    repo, tasks, service = setup(tmp_path)
    with repo._connect() as conn:
        before = '\n'.join(conn.iterdump())
    proposal = service.propose('fastapi', 'dependency-injection', ['github', 'nowcoder'])
    assert proposal['plan']['sources'] == ['github','nowcoder']
    assert proposal['point']['id'] == 'dependency-injection'
    assert proposal['before_count'] == 0 and proposal['deficit'] == 3
    assert all('FastAPI' in q for q in proposal['queries'])
    assert '依赖注入' in proposal['plan']['query']
    with repo._connect() as conn:
        assert '\n'.join(conn.iterdump()) == before
    with pytest.raises(LookupError):
        service.propose('Redis')


def test_blocked_platform_is_cooled_and_unknown_is_not_trusted(tmp_path):
    repo, tasks, service = setup(tmp_path)
    source = repo.create_source('github','FastAPI 依赖注入 面试题',5,topic='FastAPI')
    run,_ = repo.start_run(source['id'], '2026-11-07')
    repo.finish_run(run['id'],'blocked', error='account blocked')
    report = service.source_strategy()
    assert next(r for r in report if r['platform']=='github')['available'] is False
    assert next(r for r in report if r['platform']=='nowcoder')['confidence'] == 'unmeasured'
    assert 'github' not in service.propose()['plan']['sources']
    with pytest.raises(ValueError):
        service.propose(sources=['github'])


def test_goal_binding_versions_and_reports_do_not_claim_unrelated_additions(tmp_path):
    repo, tasks, service = setup(tmp_path)
    proposal = service.propose(point_id='dependency-injection')
    conversation=tasks.create_conversation()
    from app.agent.schemas import TaskPlan
    task=tasks.create_task(conversation['id'],'按缺口补题',TaskPlan.model_validate(proposal['plan']))
    service.bind(task,proposal)
    assert service.goal(task['id'],2) is None
    tasks.approve_task(task['id'],1)
    claimed=tasks.claim_task(task['id'])
    run=tasks.start_run(task['id'],1)
    service.begin(claimed,run['id'])
    post=SourcePost(platform='web',source_id='unrelated',body_text='FastAPI 中间件是什么？',fetched_at=datetime.now(timezone.utc))
    repo.approve(repo.add_candidate(post,post.body_text,source_answer='原答案'),'Python、FastAPI 与异步编程',['FastAPI'])
    result=service.assess(claimed,run['id'])
    assert result['target_new_questions']==0 and result['fulfilled'] is False
    assert result['remaining']==3
    assert service.assess(claimed,run['id']) == result


def test_command_intent_respects_scope_and_does_not_capture_questions():
    assert improvement_request('帮我根据 FastAPI 知识缺口补题')['topic']=='fastapi'
    assert improvement_request('只从 GitHub 补齐 FastAPI 依赖注入的题目')['sources']==['github']
    assert improvement_request('帮我给 Redis 补题')['topic']=='Redis'
    for text in ('补题功能怎么用？','如何根据知识缺口补题？','不要帮我补题','查看 FastAPI 覆盖情况'):
        assert improvement_request(text) is None


def test_real_collection_graph_filters_off_goal_and_refines_after_empty_yield(tmp_path):
    import asyncio
    from app.agent.executor import TaskExecutor
    from app.agent.schemas import TaskPlan
    from app.agent.scout import SearchHit
    from app.jobs.service import SourceService
    from app.processing.documents import DocumentProcessor
    from app.processing.storage import MediaStore
    repo,tasks,service=setup(tmp_path)
    proposal=service.propose(point_id='dependency-injection',sources=['web'])
    conversation=tasks.create_conversation()
    task=tasks.create_task(conversation['id'],'补齐 FastAPI 依赖注入题目',TaskPlan.model_validate(proposal['plan']))
    service.bind(task,proposal);tasks.approve_task(task['id'],1)
    searches=[]
    def search(query):
        searches.append(query)
        return [SearchHit(f'https://example.com/fastapi-interview-{len(searches)}','FastAPI 面试题')]
    async def collect(config):
        title='FastAPI 中间件是什么？' if len(searches)==1 else 'FastAPI 的 Depends 依赖注入如何工作？'
        return [SourcePost(platform='web',source_id=f'post-{len(searches)}',title='FastAPI 面试题',
            body_text=title+'\n答案：通过声明依赖函数，让框架解析参数并注入到接口。',fetched_at=datetime.now(timezone.utc))]
    source_service=SourceService(repo,DocumentProcessor(repo,MediaStore(tmp_path/'media')),collect)
    executor=TaskExecutor(tasks,repo,source_service,search=search)
    result=asyncio.run(executor.run_next())
    assert result['status']=='completed',result
    assert len(searches)==2 and searches[0]!=searches[1]
    assert result['summary']['tool_calls']==4
    assert result['summary']['knowledge_feedback']['target_new_questions']==1
    assert result['summary']['knowledge_feedback']['remaining']==2
    assert len(result['summary']['knowledge_feedback']['source_results'])==2
    assert all('依赖注入' in q['title'] for q in repo.list_questions())
    assert repo.list_candidates('rejected')
    assert len(tasks.list_tasks(conversation['id']))==1, 'must not silently spawn more tasks'


def test_agent_gap_plan_is_not_executed_without_confirmation_and_reuses_retry(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    class NoModel:
        def answer(self,prompt):raise AssertionError('Gap planning should use measured data')
    app=create_app(tmp_path,model=NoModel())
    with TestClient(app) as client:
        cid=client.post('/api/agent/conversations',json={}).json()['id']
        content='只从 GitHub 补齐 FastAPI 依赖注入的题目'
        for _ in range(2):
            response=client.post(f'/api/agent/conversations/{cid}/messages',json={'content':content,'mode':'auto'})
            assert response.status_code==200,response.text
            task=response.json()['task']
            assert task['status']=='awaiting_approval' and task['approved_version'] is None
            assert task['plan']['sources']==['github']
        assert len(app.state.agent_service.repository.list_tasks(cid))==1
        assert QuestionRepository(tmp_path/'questions.db').list_questions()==[]


def test_explicit_quantity_and_unrecognized_knowledge_point(tmp_path):
    _,_,service=setup(tmp_path)
    assert service.propose(query='补齐 FastAPI 依赖注入的题目，只要 1 道')['plan']['limit']==1
    with pytest.raises(ValueError):
        service.propose(query='补齐 FastAPI WebSocket 的题目')
    with pytest.raises(ValueError):
        service.propose(query='补齐 FastAPI 消息队列的题目')


def test_external_same_point_additions_are_observed_but_not_credited(tmp_path):
    from app.agent.schemas import TaskPlan
    repo,tasks,service=setup(tmp_path)
    proposal=service.propose(point_id='dependency-injection')
    task=tasks.create_task(tasks.create_conversation()['id'],'补题',TaskPlan.model_validate(proposal['plan']))
    service.bind(task,proposal);tasks.approve_task(task['id'],1)
    task=tasks.claim_task(task['id']);run=tasks.start_run(task['id'],1);service.begin(task,run['id'])
    text='FastAPI 依赖注入为什么有用？'
    post=SourcePost(platform='web',source_id='other-task',body_text=text,fetched_at=datetime.now(timezone.utc))
    repo.approve(repo.add_candidate(post,text,source_answer='另一个任务的成果'),'Python、FastAPI 与异步编程',['FastAPI'])
    result=service.assess(task,run['id'])
    assert result['after_count']==1 and result['target_new_questions']==0
    tasks.set_task_status(task['id'],'cancelled')
    with pytest.raises(ValueError):service.begin(task,run['id'])


def test_goal_already_filled_starts_no_collection(tmp_path):
    import asyncio
    from app.agent.schemas import TaskPlan
    from app.agent.executor import TaskExecutor
    repo,tasks,service=setup(tmp_path)
    proposal=service.propose(point_id='dependency-injection')
    task=tasks.create_task(tasks.create_conversation()['id'],'补题',TaskPlan.model_validate(proposal['plan']))
    service.bind(task,proposal);tasks.approve_task(task['id'],1)
    for index in range(3):
        text=f'FastAPI 依赖注入的第 {index} 种场景如何实现？'
        post=SourcePost(platform='web',source_id=str(index),body_text=text,fetched_at=datetime.now(timezone.utc))
        repo.approve(repo.add_candidate(post,text,source_answer='其他用户已补齐'),'Python、FastAPI 与异步编程',['FastAPI'])
    def forbidden(*args,**kwargs):raise AssertionError('Already covered; must not collect')
    result=asyncio.run(TaskExecutor(tasks,repo,None,search=forbidden).run_next())
    assert result['summary']['tool_calls']==0
    assert result['summary']['knowledge_feedback']['fulfilled']


def test_read_tools_and_api_do_not_create_tasks(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    class NoModel:
        def answer(self,prompt):raise AssertionError('read tools must not call a model')
    app=create_app(tmp_path,model=NoModel())
    with TestClient(app) as client:
        assert client.get('/api/knowledge/improvement/proposal?point_id=dependency-injection').status_code==200
        assert client.get('/api/knowledge/improvement/proposal?topic=Redis').status_code==404
        cid=client.post('/api/agent/conversations',json={}).json()['id']
        for content in ('查看来源评分','查看最近补题反馈','下一轮补什么'):
            response=client.post(f'/api/agent/conversations/{cid}/messages',json={'mode':'auto','content':content})
            assert response.status_code==200,response.text
            assert response.json()['mode']=='qa' and 'task' not in response.json()
        assert app.state.agent_service.repository.list_tasks(cid)==[]


def test_goal_respects_tool_budget_and_writes_partial_feedback(tmp_path):
    import asyncio
    from app.agent.schemas import TaskPlan
    from app.agent.executor import TaskExecutor
    from app.agent.scout import SearchHit
    repo,tasks,service=setup(tmp_path)
    proposal=service.propose(point_id='dependency-injection',sources=['web'])
    task=tasks.create_task(tasks.create_conversation()['id'],'补题',TaskPlan.model_validate(proposal['plan']))
    service.bind(task,proposal);tasks.approve_task(task['id'],1)
    executor=TaskExecutor(tasks,repo,None,max_calls=1,
        search=lambda query:[SearchHit('https://example.com/fastapi-interview','FastAPI 面试题')])
    result=asyncio.run(executor.run_next())
    assert result['status']=='needs_attention'
    assert result['summary']['tool_calls']==1
    assert result['summary']['knowledge_feedback']['remaining']==3
    assert not repo.list_questions()


def test_partial_web_yield_continues_with_fresh_pages_until_target(tmp_path):
    import asyncio
    from app.agent.executor import TaskExecutor
    from app.agent.schemas import TaskPlan
    from app.agent.scout import SearchHit
    from app.jobs.service import SourceService
    from app.processing.documents import DocumentProcessor
    from app.processing.storage import MediaStore
    repo,tasks,service=setup(tmp_path)
    proposal=service.propose(point_id='dependency-injection',sources=['web'])
    task=tasks.create_task(tasks.create_conversation()['id'],'补题',TaskPlan.model_validate(proposal['plan']))
    service.bind(task,proposal);tasks.approve_task(task['id'],1)
    searches=[];captures=[]
    def search(query):
        searches.append(query)
        return [SearchHit('https://example.com/fastapi-interview-first','FastAPI 面试题')] + (
            [SearchHit('https://example.com/fastapi-interview-second','FastAPI 面试题')] if len(searches)>1 else [])
    async def collect(config):
        captures.append(config['keywords'])
        titles=['FastAPI 的 Depends 依赖注入如何工作？'] if len(captures)==1 else [
            'FastAPI 的依赖注入如何释放数据库连接？','FastAPI 的依赖注入如何覆盖测试依赖？']
        return [SourcePost(platform='web',source_id=config['keywords'],title='FastAPI 面试题',
            body_text='\n'.join(f'{i+1}. {title}\n答案：通过声明依赖函数，让框架解析参数并注入到接口。' for i,title in enumerate(titles)),
            fetched_at=datetime.now(timezone.utc))]
    sources=SourceService(repo,DocumentProcessor(repo,MediaStore(tmp_path/'media')),collect)
    result=asyncio.run(TaskExecutor(tasks,repo,sources,search=search).run_next())
    feedback=result['summary']['knowledge_feedback']
    assert feedback['target_new_questions']==3 and feedback['fulfilled'],feedback
    assert len(searches)==2 and searches[0]!=searches[1]
    assert len(captures)==2 and result['summary']['tool_calls']==4


def test_known_pages_do_not_hide_fresh_search_hits(tmp_path):
    import asyncio
    from app.agent.executor import TaskExecutor
    from app.agent.scout import SearchHit
    repo,tasks,_=setup(tmp_path)
    hits=[SearchHit(f'https://example.com/fastapi-interview-{i}','FastAPI 面试题') for i in range(4)]
    for hit in hits[:3]:
        source,_=repo.create_agent_page(hit.url,hit.title,'FastAPI',1,'FastAPI 面试题')
        run,_=repo.start_run(source['id'],'2026-11-07')
        repo.finish_run(run['id'],'done')
    executor=TaskExecutor(tasks,repo,None,search=lambda query:hits)
    result=asyncio.run(executor._search_public({'query':'FastAPI 面试题','exclude_seen':True}))
    assert [h['url'] for h in result['hits']]==[hits[3].url]
    ordinary=asyncio.run(executor._search_public({'query':'FastAPI 面试题'}))
    assert len(ordinary['hits'])==4,'ordinary search retains the existing behavior'


@pytest.mark.parametrize('same_post',[False,True])
def test_quality_skipped_candidate_does_not_consume_target_quota(tmp_path,same_post):
    import asyncio
    from app.jobs.service import SourceService
    from app.processing.documents import DocumentProcessor
    from app.processing.storage import MediaStore
    repo,_,_=setup(tmp_path)
    source=repo.create_source('github','FastAPI 依赖注入',10,topic='FastAPI')
    async def collect(config):
        if same_post:
            return [SourcePost(platform='github',source_id='combined',title='FastAPI 面试题',
                body_text='1. FastAPI 的依赖注入如何工作？\n答案：通过 Depends 注入接口。\n2. FastAPI 的依赖注入如何释放数据库连接？\n答案：通过 yield 管理连接生命周期。',
                fetched_at=datetime.now(timezone.utc))]
        return [SourcePost(platform='github',source_id=str(i),title='FastAPI 面试题',body_text=title+'\n答案：通过 Depends 声明公共逻辑，让框架解析并注入接口。',fetched_at=datetime.now(timezone.utc))
            for i,title in enumerate(['FastAPI 的依赖注入如何工作？','FastAPI 的依赖注入如何释放数据库连接？'])]
    sources=SourceService(repo,DocumentProcessor(repo,MediaStore(tmp_path/'media')),collect)
    publish=sources.publication.publish_candidates;calls=[]
    def skip_first(ids,context=None):
        calls.append(ids)
        return {'published':0,'merged':0,'skipped':len(ids)} if len(calls)==1 else publish(ids,context)
    sources.publication.publish_candidates=skip_first
    run=asyncio.run(sources.run(source['id'],max_questions=1,topic_filter='FastAPI',knowledge_point='dependency-injection'))
    assert run['question_count']==1 and len(calls)==2


def test_keyword_sample_size_is_larger_than_new_question_target(tmp_path):
    import asyncio
    from app.agent.executor import TaskExecutor
    from app.agent.schemas import TaskPlan
    from app.jobs.service import SourceService
    from app.processing.documents import DocumentProcessor
    from app.processing.storage import MediaStore
    repo,tasks,service=setup(tmp_path)
    proposal=service.propose(point_id='dependency-injection',sources=['github'])
    task=tasks.create_task(tasks.create_conversation()['id'],'补题',TaskPlan.model_validate(proposal['plan']))
    service.bind(task,proposal);tasks.approve_task(task['id'],1)
    limits=[]
    async def collect(config):
        limits.append(config['daily_limit'])
        return []
    sources=SourceService(repo,DocumentProcessor(repo,MediaStore(tmp_path/'media')),collect)
    result=asyncio.run(TaskExecutor(tasks,repo,sources).run_next())
    assert limits==[12] and result['summary']['knowledge_feedback']['remaining']==3
