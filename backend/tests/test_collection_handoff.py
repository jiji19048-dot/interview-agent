import asyncio
from datetime import datetime, timezone

import pytest

from app.agent.runtime.collection_handoff import CollectionGovernanceRelay, governance_scope
from app.agent.runtime.execution_control import ExecutionControl
from app.processing.documents import DocumentProcessor
from app.processing.publication import AutoPublicationService
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost
from app.jobs.service import SourceService


def setup(tmp_path):
    repo=QuestionRepository(tmp_path/'questions.db')
    processor=DocumentProcessor(repo,MediaStore(tmp_path/'media'))
    publication=AutoPublicationService(repo,processor)
    control=ExecutionControl(tmp_path/'runtime.sqlite')
    task={'id':1,'version':1,'conversation_id':1,'approved_version':1,'status':'running',
          'plan':{'topic':'Redis','query':'Redis面试题','sources':['web'],'limit':3}}
    session=control.begin(task,'run',tool_limit=5)
    relay=CollectionGovernanceRelay(control,session,repo,publication,lambda:task)
    return repo,publication,control,session,relay,task


def candidate(repo,text,source_id='one'):
    post=SourcePost(platform='web',source_id=source_id,title='Redis面试题',body_text=text,
                    fetched_at=datetime.now(timezone.utc))
    return repo.add_candidate(post,text,source_answer='Redis RDB通过快照持久化数据。')


def test_governance_handoff_exists_before_actual_publication(tmp_path,monkeypatch):
    repo,pub,control,session,relay,_=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    original=pub.publish_candidates
    def publish(ids,context=None):
        state=relay.store.states(session.root['root_task_id'])[0]
        assert state.status=='running' and state.handler_claimed
        assert repo.count_questions()==0
        return original(ids,context)
    monkeypatch.setattr(pub,'publish_candidates',publish)
    receipt=relay.publish([cid],'Redis')
    assert receipt['published']==1
    state=relay.store.states(session.root['root_task_id'])[0]
    assert state.status=='completed' and state.result.output_artifacts
    assert [event.event_type for event in relay.store.events(session.root['root_task_id'])]==['requested','dispatched','result']
    assert repo.count_questions()==1


def test_exact_batch_not_all_source_history_and_no_duplicate_publication(tmp_path,monkeypatch):
    repo,pub,_,session,relay,_=setup(tmp_path)
    historical=candidate(repo,'Redis缓存穿透是什么？','old')
    cid=candidate(repo,'Redis RDB是什么？')
    calls=[]
    original=pub.publish_candidates
    monkeypatch.setattr(pub,'publish_candidates',lambda ids,context=None:calls.append(ids) or original(ids,context))
    first=relay.publish([cid],'Redis')
    second=CollectionGovernanceRelay(relay.control,session,repo,pub,relay.task_getter).publish([cid],'Redis')
    assert first==second and calls==[[cid]]
    assert repo.get_candidate(historical)['status']=='pending'
    assert repo.count_questions()==1


def test_stale_or_cancelled_task_cannot_publish(tmp_path):
    repo,_,_,_,relay,task=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    task['status']='cancelled'
    with pytest.raises(RuntimeError): relay.publish([cid],'Redis')
    assert repo.count_questions()==0


def test_source_service_uses_scoped_relay_before_publication(tmp_path):
    repo,pub,control,session,relay,_=setup(tmp_path)
    source=repo.create_agent_keyword('github','Redis面试题','Redis',1,5)
    async def collect(config):
        return [SourcePost(platform='github',source_id='test',title='Redis面试题',
            body_text='Redis RDB是什么？\n答案：Redis RDB是快照持久化。',fetched_at=datetime.now(timezone.utc))]
    service=SourceService(repo,DocumentProcessor(repo,MediaStore(tmp_path/'media')),collect)
    async def run():
        with governance_scope(relay):
            return await service.run(source['id'])
    result=asyncio.run(run())
    assert result['question_count']==1
    assert len(relay.store.states(session.root['root_task_id']))==1


def test_crash_after_publish_reconciles_receipt_without_writing_again(tmp_path,monkeypatch):
    repo,pub,_,session,relay,_=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    original=relay.store.complete
    monkeypatch.setattr(relay.store,'complete',lambda *args,**kwargs:(_ for _ in ()).throw(RuntimeError('crash before receipt')))
    with pytest.raises(RuntimeError): relay.publish([cid],'Redis')
    assert repo.count_questions()==1
    monkeypatch.setattr(relay.store,'complete',original)
    monkeypatch.setattr(pub,'publish_candidates',lambda *a,**k:(_ for _ in ()).throw(AssertionError('no repeat write')))
    assert relay.publish([cid],'Redis')['published']==1
    assert repo.count_questions()==1


def test_failed_handler_with_pending_candidate_does_not_retry_blindly(tmp_path,monkeypatch):
    repo,pub,_,_,relay,_=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    calls=[]
    def crash(*args): calls.append(1);raise RuntimeError('interrupted')
    monkeypatch.setattr(pub,'publish_candidates',crash)
    with pytest.raises(RuntimeError): relay.publish([cid],'Redis')
    with pytest.raises(RuntimeError,match='核对'): relay.publish([cid],'Redis')
    assert calls==[1]


def test_duplicate_to_existing_question_not_counted_as_new_or_pending(tmp_path):
    repo,pub,_,_,relay,_=setup(tmp_path)
    old=candidate(repo,'Redis RDB是什么？','old')
    pub.publish_candidates([old],'Redis')
    new=candidate(repo,'Redis RDB是什么？','new')
    receipt=relay.publish([new],'Redis')
    assert receipt=={'published':0,'merged':1,'skipped':0}
    assert repo.count_questions()==1


def test_source_does_not_hide_failed_governance_as_finished_crawl(tmp_path,monkeypatch):
    from app.agent.runtime.collection_handoff import GovernanceRelayError
    repo,pub,_,_,relay,_=setup(tmp_path)
    source=repo.create_agent_keyword('github','Redis面试题','Redis',1,5)
    async def collect(_):
        return [SourcePost(platform='github',source_id='test',title='Redis面试题',
            body_text='Redis RDB是什么？\n答案：Redis RDB是快照持久化。',fetched_at=datetime.now(timezone.utc))]
    service=SourceService(repo,DocumentProcessor(repo,MediaStore(tmp_path/'media')),collect)
    monkeypatch.setattr(pub,'publish_candidates',lambda *args:(_ for _ in ()).throw(RuntimeError('private')))
    async def run():
        with governance_scope(relay):
            await service.run(source['id'])
    with pytest.raises(GovernanceRelayError): asyncio.run(run())
    assert repo.count_questions()==0


def test_cancel_during_review_blocks_actual_publication(tmp_path,monkeypatch):
    repo,pub,_,_,relay,task=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    assess=pub.processor.quality_gate.assess
    def cancel_after_review(value):
        result=assess(value)
        task['status']='cancelled'
        return result
    monkeypatch.setattr(pub.processor.quality_gate,'assess',cancel_after_review)
    with governance_scope(relay),pytest.raises(RuntimeError): relay.publish([cid],'Redis')
    assert repo.count_questions()==0


def test_request_commit_before_manifest_link_recovers_without_conflict(tmp_path,monkeypatch):
    repo,_,_,_,relay,_=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    request=relay.store.request
    def interrupt(*args,**kwargs):
        request(*args,**kwargs)
        raise RuntimeError('request saved before link')
    monkeypatch.setattr(relay.store,'request',interrupt)
    with pytest.raises(RuntimeError): relay.publish([cid],'Redis')
    monkeypatch.setattr(relay.store,'request',request)
    assert relay.publish([cid],'Redis')['published']==1
    assert len(relay.store.states('legacy-task:1'))==1


def test_candidate_mutation_after_dispatch_is_not_published(tmp_path,monkeypatch):
    repo,_,_,_,relay,_=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？')
    execute=relay.store.execute
    def mutate(*args,**kwargs):
        with repo._connect() as db:
            db.execute('UPDATE candidates SET normalized_text=? WHERE id=?',('Redis 被改变的问题？',cid))
        return execute(*args,**kwargs)
    monkeypatch.setattr(relay.store,'execute',mutate)
    with pytest.raises(RuntimeError,match='变化'): relay.publish([cid],'Redis')
    assert repo.count_questions()==0


def test_duplicate_post_does_not_exhaust_new_question_allowance(tmp_path):
    repo,pub,_,_,relay,_=setup(tmp_path)
    old=candidate(repo,'Redis RDB是什么？','already')
    pub.publish_candidates([old],'Redis')
    source=repo.create_agent_keyword('github','Redis面试题','Redis',1,5)
    async def collect(_):
        return [SourcePost(platform='github',source_id='dup',title='Redis面试题',
            body_text='Redis RDB是什么？\n答案：Redis RDB是快照持久化。',fetched_at=datetime.now(timezone.utc)),
            SourcePost(platform='github',source_id='fresh',title='Redis面试题',
            body_text='Redis AOF是什么？\n答案：Redis AOF记录写命令实现持久化。',fetched_at=datetime.now(timezone.utc))]
    service=SourceService(repo,DocumentProcessor(repo,MediaStore(tmp_path/'media')),collect)
    async def run():
        with governance_scope(relay): return await service.run(source['id'],max_questions=1)
    result=asyncio.run(run())
    assert result['question_count']==1
    assert repo.count_questions()==2


def test_executor_creates_real_governance_handoffs(tmp_path):
    from app.agent.executor import TaskExecutor
    from app.agent.repository import AgentRepository
    from app.agent.schemas import TaskPlan
    from app.agent.runtime.handoffs import HandoffStore
    repo=QuestionRepository(tmp_path/'questions.db')
    tasks=AgentRepository(tmp_path/'questions.db')
    cid=tasks.create_conversation()['id']
    task=tasks.create_task(cid,'采集Redis面试题',TaskPlan(topic='Redis',query='Redis面试题',sources=['github'],limit=1))
    tasks.approve_task(task['id'],1)
    async def collect(_):
        return [SourcePost(platform='github',source_id='actual',title='Redis面试题',
            body_text='Redis RDB是什么？\n答案：Redis RDB是快照持久化。',fetched_at=datetime.now(timezone.utc))]
    service=SourceService(repo,DocumentProcessor(repo,MediaStore(tmp_path/'media')),collect)
    executor=TaskExecutor(tasks,repo,service,search=lambda _:[])
    result=asyncio.run(executor.run_task(task['id']))
    assert result['status']=='completed'
    assert result['summary']['new_questions']==1
    states=HandoffStore(tmp_path/'agent-runtime.sqlite').states(f"legacy-task:{task['id']}")
    assert len(states)==1 and states[0].status=='completed'


def test_paused_large_batch_stages_every_chunk_without_domain_mutation(tmp_path):
    import sqlite3
    repo,_,_,_,relay,task=setup(tmp_path)
    ids=[candidate(repo,f'Redis RDB机制第{i}个问题是什么？',str(i)) for i in range(21)]
    task['status']='paused'
    with pytest.raises(RuntimeError): relay.publish(ids,'Redis')
    with relay.control.guards._transaction() as db:
        batches=db.execute('SELECT manifest FROM collection_governance_batches').fetchall()
    import json
    assert sum(len(json.loads(row['manifest'])) for row in batches)==21
    assert all(repo.get_candidate(cid).get('source_context') is None for cid in ids)
    assert repo.count_questions()==0


def test_duplicate_created_after_frozen_baseline_is_still_duplicate(tmp_path,monkeypatch):
    repo,pub,_,_,relay,_=setup(tmp_path)
    cid=candidate(repo,'Redis RDB是什么？','candidate')
    other=candidate(repo,'Redis RDB是什么？','later-writer')
    publish=pub.publish_candidates
    def concurrent_writer(ids,context=None):
        # It is a separate authorized operation, without the batch's E context.
        with governance_scope(None): publish([other],context)
        return publish(ids,context)
    monkeypatch.setattr(pub,'publish_candidates',concurrent_writer)
    receipt=relay.publish([cid],'Redis')
    assert repo.get_candidate(cid)['status']=='merged'
    assert receipt=={'published':0,'merged':1,'skipped':0}
