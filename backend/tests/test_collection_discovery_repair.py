"""Synthetic regressions for feed discovery, bounded web collection and summaries."""
import asyncio
import json
from datetime import datetime, timezone

import pytest

from app.agent.executor import TaskExecutor
from app.agent.repository import AgentRepository
from app.agent.router_summary import RouterSummary
from app.agent.schemas import TaskPlan
from app.jobs.service import SourceService
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from app.sources.nowcoder import NowcoderCollector, _PageParser


def test_nowcoder_feed_search_preserves_numeric_identity_and_creation_time():
    uuid = 'a' * 32
    calls = []
    data = {'id': 12345, 'uuid': uuid, 'title': 'FastAPI 面试记录',
            'content': '<p>FastAPI 依赖注入如何工作？</p>', 'createdAt': 1700000000000}

    def fetch(url):
        calls.append(url)
        if '/search?' in url:
            return (f'<a href="/feed/main/detail/{uuid}?sourceSSR=search">面经</a>'
                    f'<a href="https://evil.test/feed/main/detail/{"b" * 32}">外链</a>')
        assert url == 'https://www.nowcoder.com/feed/main/detail/' + uuid
        return 'window.__INITIAL_STATE__=' + json.dumps({
            'prefetchData': {'1': {'ssrCommonData': {'contentData': data}}}})

    posts = asyncio.run(NowcoderCollector(fetch)({
        'keywords': 'FastAPI 面试题', 'daily_limit': 1}))
    assert len(posts) == 1
    assert posts[0].source_id == '12345'
    assert posts[0].canonical_url.endswith(uuid)
    assert posts[0].published_at == datetime.fromtimestamp(1700000000, timezone.utc)
    assert len(calls) == 2


def test_nowcoder_search_links_keep_only_canonical_nowcoder_post_paths():
    uuid = 'd' * 32
    parser = _PageParser()
    parser.feed(f'<a href="/feed/main/detail/{uuid}?from=search">新帖</a>'
                '<a href="https://www.nowcoder.com/discuss/12?from=search">旧帖</a>'
                f'<a href="https://evil.test/feed/main/detail/{uuid}">外站</a>')
    assert parser.links == [f'/feed/main/detail/{uuid}', '/discuss/12']


def test_nowcoder_old_and_feed_urls_for_one_post_are_not_returned_twice():
    uuid = 'c' * 32
    data = {'id': 456, 'uuid': uuid, 'title': 'FastAPI 面试题',
            'content': '<p>FastAPI 怎么处理异步请求？</p>'}
    def fetch(url):
        if '/search?' in url:
            return f'<a href="/discuss/456">旧</a><a href="/feed/main/detail/{uuid}">新</a>'
        return 'window.__INITIAL_STATE__=' + json.dumps({
            'prefetchData': {'1': {'ssrCommonData': {'contentData': data}}}})
    posts = asyncio.run(NowcoderCollector(fetch)({'keywords': 'FastAPI 面试题', 'daily_limit': 2}))
    assert [p.source_id for p in posts] == ['456']


def test_nowcoder_unreadable_posts_are_not_reported_as_an_empty_search():
    def fetch(url):
        return '<a href="/discuss/456">FastAPI 面试题</a>' if '/search?' in url else '<html>加载中</html>'
    with pytest.raises(RuntimeError, match='正文.*解析'):
        asyncio.run(NowcoderCollector(fetch)({'keywords':'FastAPI 面试题','daily_limit':1}))


def test_web_collection_skips_three_old_hits_and_collects_the_fourth(tmp_path):
    questions = QuestionRepository(tmp_path/'questions.db')
    tasks = AgentRepository(tmp_path/'questions.db')
    calls = []
    async def collect(config):
        calls.append(config['keywords'])
        return [SourcePost(platform='web', source_id='fresh', title='FastAPI 面试题',
            canonical_url=config['keywords'], body_text='FastAPI 依赖注入是什么？\n答案：通过 Depends 声明和解析依赖。',
            fetched_at=datetime.now(timezone.utc))]
    service = SourceService(questions, DocumentProcessor(questions, MediaStore(tmp_path/'media')), collect)
    task = tasks.create_task(tasks.create_conversation()['id'], '采集 FastAPI',
        TaskPlan(topic='FastAPI',query='FastAPI 面试题',sources=['web'],limit=1))
    hits = []
    for i in range(6):
        url = f'https://example.test/fastapi/{i}'
        hits.append(type('Hit', (), {'url': url, 'title': 'FastAPI 面试题'})())
        if i < 3:
            page, _ = questions.create_agent_page(url, 'FastAPI 面试题', 'FastAPI', 999, 'FastAPI 面试题')
            old_run, _ = questions.start_run(page['id'], '2026-01-01')
            questions.finish_run(old_run['id'], 'done')
    executor = TaskExecutor(tasks, questions, service, search=lambda _: hits)
    tasks.approve_task(task['id'], 1)
    result = asyncio.run(executor.run_next())
    assert result['summary']['new_questions'] == 1
    assert calls == ['https://example.test/fastapi/3']
    asyncio.run(executor.run_task(task['id'], expected_version=1))
    assert len(calls) == 1


def test_source_diagnostics_distinguishes_rate_limit_from_empty_or_seen(tmp_path):
    questions = QuestionRepository(tmp_path/'questions.db')
    tasks = AgentRepository(tmp_path/'questions.db')
    task = tasks.create_task(tasks.create_conversation()['id'], '采集 FastAPI',
        TaskPlan(topic='FastAPI',query='FastAPI 面试题',sources=['web','github']))
    tasks.record_event(task['id'], 'tool', tool_name='collect_web_pages',
        result={'sources':[{'status':'already_seen'},{'status':'no_results'}]}, key='v1:collect:web')
    tasks.record_event(task['id'], 'tool', tool_name='collect_keyword_source',
        result={'platform':'github','status':'blocked','error':'HTTP Error 403: rate limit exceeded'},
        key='v1:collect:github')
    result = TaskExecutor(tasks, questions, None)._source_diagnostics(task)
    assert result['already_seen_count'] == result['empty_source_count'] == 1
    assert not result['all_sources_failed']
    assert result['source_errors'][0]['code'] == 'RATE_LIMIT'
    assert result['source_errors'][0]['retryable'] is True


def test_router_explains_empty_sources_and_does_not_claim_exhaustive_search():
    task = {'id': 1, 'version': 1, 'status': 'completed',
            'plan': {'topic': 'FastAPI面试题', 'limit': 20}, 'summary': {}}
    from app.agent.results import execution_result
    text = RouterSummary._format(task, execution_result(task), {
        'already_seen_count': 3, 'empty_source_count': 1,
        'source_errors': [{'source': 'github', 'code': 'RATE_LIMIT', 'message': 'GitHub API 请求受到限流'}]})
    assert '面试题 面试题' not in text
    assert '3' in text and '访问' in text
    assert '1' in text and '来源' in text
    assert '搜尽' in text and '不代表' in text
    assert '限流' in text
