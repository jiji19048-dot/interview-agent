import asyncio
from datetime import datetime, timezone
import httpx

from app.agent.executor import TaskExecutor
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.jobs.service import SourceService
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def scenario(tmp_path,sources):
    questions=QuestionRepository(tmp_path/'questions.db');tasks=AgentRepository(tmp_path/'questions.db')
    task=tasks.create_task(tasks.create_conversation()['id'],'采集 Redis',TaskPlan(topic='Redis',query='Redis 面试题',sources=sources,limit=1))
    tasks.approve_task(task['id'],1)
    return questions,tasks,task


def timeout(query):raise httpx.ConnectTimeout('sensitive proxy URL must not be shown')


def test_all_authorized_sources_failed_is_not_reported_as_no_results(tmp_path):
    questions,tasks,task=scenario(tmp_path,['web'])
    result=asyncio.run(TaskExecutor(tasks,questions,None,search=timeout).run_next())
    assert result['status']=='failed'
    assert result['result']['outcome']=='source_failed'
    assert result['summary']['source_errors']
    assert 'sensitive proxy' not in str(result)


def test_successful_search_does_not_hide_failure_to_fetch_every_page(tmp_path):
    questions,tasks,task=scenario(tmp_path,['web'])
    tasks.record_event(task['id'],'tool',tool_name='search_public_sources',
        key='v1:search:web',result={'hits':[{'url':'https://example.test/page'}]})
    tasks.record_event(task['id'],'tool',tool_name='collect_web_pages',
        key='v1:collect:web',result={'sources':[{'status':'failed','platform':'web'}]})
    diagnostics=TaskExecutor(tasks,questions,None)._source_diagnostics(task)
    assert diagnostics['all_sources_failed'] is True


def test_successful_empty_search_remains_a_valid_no_results_outcome(tmp_path):
    questions,tasks,task=scenario(tmp_path,['web'])
    tasks.record_event(task['id'],'tool',tool_name='search_public_sources',
        key='v1:search:web',result={'hits':[]})
    diagnostics=TaskExecutor(tasks,questions,None)._source_diagnostics(task)
    assert diagnostics['all_sources_failed'] is False


def test_search_timeout_can_fall_back_to_an_already_authorized_source(tmp_path):
    questions,tasks,task=scenario(tmp_path,['web','github']);calls=[]
    async def collect(config):
        calls.append(config['platform'])
        return [SourcePost(platform='github',source_id='available',body_text='Redis RDB 是什么？\n答案：快照持久化。',fetched_at=datetime.now(timezone.utc))]
    service=SourceService(questions,DocumentProcessor(questions,MediaStore(tmp_path/'media')),collect)
    result=asyncio.run(TaskExecutor(tasks,questions,service,search=timeout).run_next())
    assert result['status']=='completed' and result['summary']['new_questions']==1
    assert calls==['github']
    assert result['summary']['source_errors']
