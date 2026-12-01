import asyncio
import json
import sqlite3
import pytest
from test_collection_handoff import setup, candidate
from app.agent.runtime.handoffs import HandoffRequest,HandoffError
from app.agent.runtime.collection_handoff import publish_scoped,governance_scope,GovernanceRelayError


def test_many_frozen_collection_batches_do_not_consume_dynamic_hops(tmp_path):
    repo,pub,control,session,relay,task=setup(tmp_path)
    for index in range(32):
        cid=candidate(repo,f'Redis概念{index}是什么？',str(index))
        relay.publish([cid],'Redis')
    states=relay.store.states(session.root['root_task_id'])
    assert len(states)==32
    with control.guards._transaction() as db:
        assert db.execute('SELECT hops FROM handoff_roots').fetchone()[0]==0
    before=repo.count_questions()
    relay.publish([cid],'Redis')
    assert len(relay.store.states(session.root['root_task_id']))==32
    assert repo.count_questions()==before


def test_known_handoff_limit_keeps_specific_error_and_has_safe_stop_proof(tmp_path,monkeypatch):
    repo,pub,control,session,relay,task=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    def limit(*args,**kwargs):raise HandoffError('COLLECTION_BATCH_LIMIT_REACHED')
    monkeypatch.setattr(relay.store,'request',limit)
    with governance_scope(relay),pytest.raises(GovernanceRelayError) as raised:
        publish_scoped(pub,[cid],'Redis')
    assert raised.value.code=='COLLECTION_BATCH_LIMIT_REACHED'
    assert raised.value.effect_complete is True
    assert repo.count_questions()==0


def test_unknown_handler_failure_keeps_protection(tmp_path,monkeypatch):
    repo,pub,control,session,relay,task=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    def failed(*args,**kwargs):raise RuntimeError('unproven writer stopped')
    monkeypatch.setattr(pub,'publish_candidates',failed)
    with governance_scope(relay),pytest.raises(GovernanceRelayError) as raised:
        publish_scoped(pub,[cid],'Redis')
    assert not getattr(raised.value,'effect_complete',False)
    assert raised.value.code=='WRITE_RECONCILIATION_REQUIRED'


def test_cancelled_task_keeps_readable_cancelled_result_and_diagnostics():
    from app.agent.results import execution_result
    result=execution_result({'id':1,'version':1,'status':'cancelled','plan':{'limit':20},
        'summary':{'control_error':'WRITE_RECONCILIATION_REQUIRED'}})
    assert result['execution_status']=='cancelled'
    assert result['reconciliation_required'] is True


def test_search_falls_back_and_does_not_repeat_failed_provider():
    import httpx
    from app.agent.scout import WebSearch
    calls=[]
    def broken(query):calls.append('broken');raise httpx.ConnectTimeout('offline')
    def healthy(query):calls.append('healthy');return '<h3><a href="https://example.com/docker-interview">Docker 面试题</a></h3>'
    search=WebSearch(providers=[('primary',broken,'heading'),('backup',healthy,'heading')])
    assert search('Docker 面试题')[0].title=='Docker 面试题'
    assert search('Docker 网络面试题')[0].title=='Docker 面试题'
    assert calls==['broken','healthy','healthy']


def test_search_challenge_is_unavailable_instead_of_empty_results():
    import httpx
    from app.agent.scout import WebSearch
    search=WebSearch(providers=[('blocked',lambda _: '<html><title>安全验证</title>请输入验证码</html>','heading')])
    with pytest.raises(httpx.HTTPError):search('Docker 面试题')


def test_network_failure_skips_keyword_refinement_model(tmp_path):
    from app.main import create_app
    from app.agent.schemas import TaskPlan
    import httpx
    calls=[]
    def unavailable(query):calls.append(query);raise httpx.ConnectTimeout('offline')
    app=create_app(tmp_path,source_search=unavailable)
    repo=app.state.agent_service.repository
    task=repo.create_task(repo.create_conversation()['id'],'Redis',TaskPlan(topic='Redis',query='Redis 面试题',sources=['web']))
    repo.approve_task(task['id'],1)
    result=asyncio.run(app.state.agent_executor.run_task(task['id']))
    assert calls==['Redis 面试题']
    assert result['summary']['source_errors'][0]['code']=='SEARCH_TIMEOUT'


def test_full_mixed_source_pipeline_passes_more_than_sixteen_batches(tmp_path):
    from app.main import create_app
    from app.agent.schemas import TaskPlan
    from app.sources.contracts import SourcePost
    from datetime import datetime,timezone
    class NoModel:
        def answer(self,*a,**k):raise AssertionError('Unexpected paid model')
        async def answer_messages_stream(self,*a,**k):
            raise AssertionError('Unexpected paid model')
            yield ''
    async def collect(config):
        return [SourcePost(platform='github',source_id='mixed'+str(i),title='Docker 面试题',
            body_text=f'HashMap的结构是什么？\n答案：Java中的映射结构。\n什么是 Docker 组件 {i}？\n答案：这是合成来源中的容器组件说明。',
            fetched_at=datetime.now(timezone.utc)) for i in range(17)]
    app=create_app(tmp_path,model=NoModel(),source_collector=collect,source_search=lambda _:pytest.fail('external search'))
    tasks=app.state.agent_service.repository;executor=app.state.agent_executor
    task=tasks.create_task(tasks.create_conversation()['id'],'采集Docker',TaskPlan(topic='docker',query='Docker 面试题',sources=['github'],limit=20))
    tasks.approve_task(task['id'],1)
    result=asyncio.run(executor.run_task(task['id']))
    assert result['status']=='completed',result
    assert result['summary']['new_questions']==17
    assert executor.questions.count_questions()==17
    with executor.execution_control.guards._transaction() as db:
        assert db.execute('SELECT count(*) FROM handoff_requests').fetchone()[0]==17
        assert db.execute('SELECT hops FROM handoff_roots').fetchone()[0]==0
    assert not executor.execution_control.inspect(task['id'])['root']['slot_owned']
    assert executor.execution_control.inspect(task['id'])['budget']['model_calls']['used']==0


def test_unregistered_manifest_cannot_bypass_dynamic_limit(tmp_path):
    repo,pub,control,session,relay,task=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？');relay.publish([cid],'Redis')
    state=relay.store.states(session.root['root_task_id'])[0]
    request=state.request.model_copy(update={'idempotency_key':'forged-key'})
    with pytest.raises(HandoffError,match='INVALID_COLLECTION_BATCH'):
        relay.store.request(session.root['root_task_id'],1,'C',state.source_run_id,request,collection_batch_key='forged-key')


def test_collection_work_budget_is_bounded_and_safe_on_exhaustion(tmp_path):
    repo,pub,control,session,relay,task=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？');relay.publish([cid],'Redis')
    with control.guards._transaction() as db:
        for i in range(199):db.execute('INSERT INTO handoff_collection_work VALUES (?,?,?)',(session.root['root_task_id'],'prior-'+str(i),'prior-'+str(i)))
    other=candidate(repo,'Redis哨兵是什么？','other')
    with governance_scope(relay),pytest.raises(GovernanceRelayError) as raised:publish_scoped(pub,[other],'Redis')
    assert raised.value.code=='COLLECTION_BATCH_LIMIT_REACHED' and raised.value.effect_complete
