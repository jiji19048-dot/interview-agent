"""Committed publication facts survive failures and stay scoped to their owner."""
from datetime import datetime, timezone

import pytest

from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def add(repo, question, source_id):
    post = SourcePost(platform="github", source_id=source_id, title="Redis 面试题",
                      body_text=question, fetched_at=datetime.now(timezone.utc))
    return repo.add_candidate(post, question, source_answer="Redis RDB 通过快照保存数据。")


def test_receipt_and_outbox_are_committed_with_question(tmp_path):
    from app.questions.publication_receipts import publication_scope
    repo = QuestionRepository(tmp_path / "questions.db")
    cid = add(repo, "Redis RDB 持久化是什么？", "one")
    with publication_scope(task_id=1, revision=1, run_id="run-one"):
        qid, created = repo.publish_candidate(cid, "数据库", [])
    summary = repo.publication_summary(1, 1)
    assert created and summary["question_ids"] == [qid]
    assert summary["new_questions"] == summary["source_answers"] == 1
    with repo._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM publication_outbox").fetchone()[0] == 1


def test_merges_and_other_executions_do_not_inflate_new_count(tmp_path):
    from app.questions.publication_receipts import publication_scope
    repo = QuestionRepository(tmp_path / "questions.db")
    first = add(repo, "Redis RDB 持久化是什么？", "one")
    duplicate = add(repo, "Redis RDB 持久化是什么？", "two")
    other = add(repo, "Redis AOF 持久化是什么？", "three")
    with publication_scope(task_id=1, revision=1, run_id="run-one"):
        repo.publish_candidate(first, "数据库", [])
        repo.publish_candidate(duplicate, "数据库", [])
    with publication_scope(task_id=2, revision=1, run_id="run-two"):
        repo.publish_candidate(other, "数据库", [])
    assert repo.publication_summary(1, 1)["new_questions"] == 1
    assert repo.publication_summary(1, 1)["merged"] == 1
    assert repo.publication_summary(2, 1)["new_questions"] == 1
    assert repo.publication_summary(1, 2)["new_questions"] == 0


def test_failed_receipt_insert_rolls_back_question_and_candidate(tmp_path):
    from app.questions.publication_receipts import publication_scope
    repo = QuestionRepository(tmp_path / "questions.db")
    cid = add(repo, "Redis RDB 持久化是什么？", "one")
    with repo._connect() as db:
        db.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON publication_receipts
                      BEGIN SELECT RAISE(ABORT, 'forced receipt failure'); END""")
    with publication_scope(task_id=1, revision=1, run_id="run-one"):
        with pytest.raises(Exception, match="forced receipt failure"):
            repo.publish_candidate(cid, "数据库", [])
    assert repo.count_questions() == 0
    assert repo.get_candidate(cid)["status"] == "pending"
    assert repo.publication_summary(1, 1)["new_questions"] == 0


def test_reopening_keeps_committed_publication_facts(tmp_path):
    from app.questions.publication_receipts import publication_scope
    path = tmp_path / "questions.db"
    repo = QuestionRepository(path)
    cid = add(repo, "Redis RDB 持久化是什么？", "one")
    with publication_scope(task_id=1, revision=1, run_id="run-one"):
        repo.publish_candidate(cid, "数据库", [])
    assert QuestionRepository(path).publication_summary(1, 1)["new_questions"] == 1


def test_recovery_of_shared_source_never_attributes_another_tasks_commit(tmp_path):
    import asyncio
    from app.agent.executor import TaskExecutor
    from app.agent.repository import AgentRepository
    from app.agent.schemas import TaskPlan
    from app.questions.publication_receipts import publication_scope
    repo=QuestionRepository(tmp_path/'questions.db');tasks=AgentRepository(tmp_path/'questions.db')
    source,_=repo.create_agent_page('https://example.test/redis','Redis 面试题','Redis',1,'Redis 面试题')
    candidate=repo.add_candidate(SourcePost(platform='web',source_id='shared',body_text='Redis RDB是什么？',fetched_at=datetime.now(timezone.utc)),
        'Redis RDB是什么？',source_answer='快照持久化',source_config_id=source['id'])
    with publication_scope(task_id=1,revision=1,run_id='other'):repo.publish_candidate(candidate,'Redis',[])
    run,_=repo.start_run(source['id'],'2026-11-27');repo.finish_run(run['id'],'done',question_count=1)
    task=tasks.create_task(tasks.create_conversation()['id'],'Redis',TaskPlan(topic='Redis',query='Redis 面试题',sources=['web'],limit=1))
    # This fixture's actual task id is intentionally different from receipt owner 1.
    if task['id']==1:
        task=tasks.create_task(task['conversation_id'],'Redis',TaskPlan(topic='Redis',query='Redis 面试题',sources=['web'],limit=1))
    tasks.approve_task(task['id'],1);tasks.claim_task(task['id']);active=tasks.start_run(task['id'],1)
    tasks.record_event(task['id'],'source_attempt',result={'source_id':source['id'],'baseline_question_id':0,'accounting':'committed_receipts'},key=f"v1:source:web:{source['id']}")
    executor=TaskExecutor(tasks,repo,None,search=lambda _:[])
    result=asyncio.run(executor._collect_web({'hits':[{'url':'https://example.test/redis','title':'Redis 面试题'}],
        'topic':'Redis','query':'Redis 面试题','task_id':task['id'],'plan_version':1,'run_id':active['id'],
        'remaining':1,'after':None,'require_source_answer':False,'difficulty':'any'}))
    assert result['new_questions']==0


def test_intake_and_filter_statistics_are_scoped_to_the_creating_execution(tmp_path):
    from app.processing.quality import QuestionQualityGate
    from app.questions.publication_receipts import publication_scope
    repo=QuestionRepository(tmp_path/'questions.db')
    with publication_scope(task_id=1,revision=1,run_id='one'):
        post=SourcePost(platform='web',source_id='mixed',body_text='Redis RDB是什么？\nJVM如何进行垃圾回收？',fetched_at=datetime.now(timezone.utc))
        keep=repo.add_candidate(post,'Redis RDB是什么？',source_context='Redis',source_answer='快照持久化')
        reject=repo.add_candidate(post,'JVM如何进行垃圾回收？',source_context='Redis')
        QuestionQualityGate(repo).assess(reject)
        repo.publish_candidate(keep,'Redis',[])
    with publication_scope(task_id=2,revision=1,run_id='two'):
        repo.add_candidate(post,'Redis RDB是什么？',source_context='完全不相关的新任务')
    facts=repo.publication_summary(1,1)
    assert facts['candidate_count']==2 and facts['unrelated_count']==1
    assert repo.publication_summary(2,1)['candidate_count']==0
    assert repo.get_candidate(keep)['source_context']=='Redis'
