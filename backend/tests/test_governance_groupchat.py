import asyncio
from datetime import datetime,timezone
import json
import threading

import pytest

from app.agent.runtime.execution_control import ExecutionControl
from app.agent.runtime.group_roles import GroupRoleRunner
from app.agent.runtime.group_teams import GovernanceGroup,group_scope
from app.agent.runtime.collection_handoff import CollectionGovernanceRelay
from app.agent.runtime.governance_groupchat import GovernanceGroupChat,select_speaker
from app.processing.documents import DocumentProcessor
from app.processing.publication import AutoPublicationService
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


class Model:
    def __init__(self,edit=False):self.calls=[];self.edit=edit
    async def answer_messages_stream(self,messages,*,max_output_tokens):
        text=messages[0]['content']
        if '当前角色：e.plan_governance.v1' in text:
            role='planner';value={'action':'review','reason':'复核主题'}
        elif '当前角色：e.review_quality.v1' in text:
            role='reviewer';value={'verdict':'pass','confidence':0.9,'reason':'支撑知识点','duplicate_of':None,
                'suggest_edit':'format_only' if self.edit else 'none'}
        else:
            role='editor';value={'edit_mode':'format_only','answer':'整理后的答案。','reason':'整理段落'}
        self.calls.append(role)
        yield json.dumps(value,ensure_ascii=False)


def setup(tmp_path,model=None,model_limit=10):
    repo=QuestionRepository(tmp_path/'questions.db')
    pub=AutoPublicationService(repo,DocumentProcessor(repo,MediaStore(tmp_path/'media'),model=model))
    control=ExecutionControl(tmp_path/'runtime.sqlite')
    task={'id':1,'version':1,'approved_version':1,'conversation_id':1,'status':'running',
        'plan':{'topic':'Redis','query':'Redis 面试题','sources':['web'],'limit':3}}
    session=control.begin(task,'run',model_limit=model_limit)
    runner=GroupRoleRunner(control,session,lambda:model,lambda:task)
    relay=CollectionGovernanceRelay(control,session,repo,pub,lambda:task)
    return repo,pub,runner,relay,task


def candidate(repo,text,source='one',context='Redis'):
    return repo.add_candidate(SourcePost(platform='web',source_id=source,body_text=text,
        fetched_at=datetime.now(timezone.utc)),text,source_context=context,source_answer='来源中的原始答案。')


def test_e_selector_rejects_cross_group_speaker():
    assert select_speaker('rules')=='E_QualityReviewer'
    assert select_speaker('edit')=='E_ContentEditor'
    assert select_speaker('publish')=='E_Publisher'
    with pytest.raises(ValueError):select_speaker('c_collect')


def test_real_e_team_publishes_rule_pass_without_model_call(tmp_path,monkeypatch):
    from autogen_agentchat.teams import SelectorGroupChat
    calls=[];original=SelectorGroupChat.run_stream
    async def observed(self,*args,**kwargs):
        calls.append(type(self).__name__)
        async for event in original(self,*args,**kwargs):yield event
    monkeypatch.setattr(SelectorGroupChat,'run_stream',observed)
    model=Model();repo,_,runner,relay,_=setup(tmp_path,model)
    cid=candidate(repo,'Redis RDB是什么？')
    with group_scope(runner):result=relay.publish([cid],'Redis')
    assert result['published']==1 and model.calls==[]
    assert calls==['SelectorGroupChat']
    snapshot=ExecutionControl.read_snapshot(runner.control.path,1)
    assert snapshot['governance_groups'][0]['status']=='completed'
    assert {e['speaker'] for e in snapshot['governance_events']} >= {'E_Planner','E_QualityReviewer','E_Publisher'}
    assert all('state_json' not in g for g in snapshot['governance_groups'])


def test_uncertain_candidate_runs_e_roles_and_keeps_source_answer(tmp_path):
    model=Model(edit=True);repo,_,runner,relay,_=setup(tmp_path,model)
    cid=candidate(repo,'如何避免惊群效应？')
    with group_scope(runner):result=relay.publish([cid],'Redis')
    assert result['published']==0
    assert model.calls==['planner','reviewer','editor']
    assert repo.get_candidate(cid)['source_answer']=='来源中的原始答案。'
    assert repo.get_candidate(cid)['status']=='pending'
    assert GovernanceGroup(runner).proposals()[0]['proposal']['answer']=='整理后的答案。'


def test_pending_review_cannot_trigger_answer_generation(tmp_path):
    class Pending(Model):
        async def answer_messages_stream(self,messages,*,max_output_tokens):
            text=messages[0]['content']
            if '当前角色：e.plan_governance.v1' in text:
                self.calls.append('planner');value={'action':'review','reason':'判断相关性'}
            elif '当前角色：e.review_quality.v1' in text:
                self.calls.append('reviewer');value={'verdict':'review','confidence':0.6,
                    'reason':'相关性还不明确','duplicate_of':None,'suggest_edit':'generate_missing'}
            else:
                self.calls.append('editor');value={'edit_mode':'generate_missing','answer':'未经准入的补答','reason':'补答'}
            yield json.dumps(value,ensure_ascii=False)
    model=Pending();repo,_,runner,relay,_=setup(tmp_path,model)
    cid=candidate(repo,'如何避免惊群效应？')
    with repo._connect() as db:db.execute('UPDATE candidates SET source_answer=NULL WHERE id=?',(cid,))
    with group_scope(runner):result=relay.publish([cid],'Redis')
    assert result['published']==0
    assert model.calls==['planner','reviewer']
    assert repo.get_candidate(cid)['status']=='pending'


def test_one_bounded_batch_uses_one_planner_and_individual_reviews(tmp_path):
    model=Model();repo,_,runner,relay,_=setup(tmp_path,model)
    ids=[candidate(repo,text,str(index)) for index,text in enumerate((
        '如何避免惊群效应？','怎样判断线程上下文切换成本？','怎么平衡系统吞吐和响应延迟？'))]
    with group_scope(runner):result=relay.publish(ids,'Redis')
    assert result['published']==3
    assert model.calls.count('planner')==1
    assert model.calls.count('reviewer')==3


def test_collection_governance_limits_new_batches_to_five_candidates(tmp_path):
    repo,_,runner,relay,task=setup(tmp_path,None)
    task['plan']['limit']=12
    ids=[candidate(repo,f'Redis 工具{index}是什么？',str(index)) for index in range(12)]
    with group_scope(runner):relay.publish(ids,'Redis')
    with runner.control.guards._transaction() as db:
        batches=[json.loads(row[0]) for row in db.execute('SELECT manifest FROM collection_governance_batches')]
    assert sum(map(len,batches))==12
    assert max(map(len,batches))<=5


def test_e_review_replay_reuses_validated_role_results(tmp_path):
    model=Model();_,_,runner,_,_=setup(tmp_path,model)
    payload={'candidate_id':1,'question':'如何避免惊群效应？','source_answer':'原答','similar_questions':[]}
    first=GovernanceGroup(runner).review_sync(payload)
    second=GovernanceGroup(runner).review_sync(payload)
    assert first==second and model.calls==['planner','reviewer']


def test_cancelled_e_root_cannot_publish_or_dispatch_model(tmp_path):
    model=Model();repo,_,runner,relay,task=setup(tmp_path,model)
    cid=candidate(repo,'Redis RDB是什么？');task['status']='cancelled'
    with group_scope(runner),pytest.raises(RuntimeError):relay.publish([cid],'Redis')
    assert model.calls==[] and repo.count_questions()==0


def test_cross_thread_run_cancellation_prevents_next_model_and_publication(tmp_path):
    cancel=threading.Event()
    class CancelModel(Model):
        async def answer_messages_stream(self,messages,*,max_output_tokens):
            async for chunk in super().answer_messages_stream(messages,max_output_tokens=max_output_tokens):
                if self.calls==['planner']:cancel.set()
                yield chunk
    model=CancelModel();repo,_,runner,relay,_=setup(tmp_path,model)
    runner.session.cancelled=cancel
    cid=candidate(repo,'如何避免惊群效应？')
    with group_scope(runner),pytest.raises(RuntimeError):relay.publish([cid],'Redis')
    assert repo.count_questions()==0 and model.calls==['planner']


def test_undispatched_review_can_resume_after_explicit_budget_extension(tmp_path):
    model=Model();_,_,runner,_,task=setup(tmp_path,model,model_limit=0)
    payload={'candidate_id':1,'question':'如何避免惊群效应？','similar_questions':[]}
    with pytest.raises(RuntimeError):GovernanceGroup(runner).review_sync(payload)
    assert model.calls==[]
    runner.control.finish(runner.session,'needs_attention',{})
    runner.control.extend(1,revision=1,tool_calls=0,model_calls=2,request_id='explicit-user-extension')
    session=runner.control.begin(task,'resumed')
    next_runner=GroupRoleRunner(runner.control,session,lambda:model,lambda:task)
    assert GovernanceGroup(next_runner).review_sync(payload)['verdict']=='pass'
    assert model.calls==['planner','reviewer']


def test_async_review_cancel_stops_before_reviewer(tmp_path):
    async def run():
        started=asyncio.Event()
        class WaitingModel(Model):
            async def answer_messages_stream(self,messages,*,max_output_tokens):
                self.calls.append('planner');started.set()
                await asyncio.Event().wait()
                yield '{}'
        model=WaitingModel();_,_,runner,_,_=setup(tmp_path,model)
        team=GovernanceGroupChat(runner,payload={'candidate_id':1,'question':'示例','similar_questions':[]})
        worker=asyncio.create_task(team.run())
        await asyncio.wait_for(started.wait(),5)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(worker,5)
        assert model.calls==['planner']
    asyncio.run(run())


def test_missing_answer_is_generated_after_safe_publish_without_mutating_manifest(tmp_path):
    class AnswerModel(Model):
        def answer(self,prompt):
            self.calls.append('answer');return 'RDB通过快照持久化数据。'
    model=AnswerModel();repo,_,runner,relay,_=setup(tmp_path,model)
    cid=repo.add_candidate(SourcePost(platform='web',source_id='no-answer',body_text='Redis RDB是什么？',
        fetched_at=datetime.now(timezone.utc)),'Redis RDB是什么？',source_context='Redis')
    with group_scope(runner):
        assert relay.publish([cid],'Redis')['published']==1
        assert relay.publish([cid],'Redis')['published']==1
    row=repo.get_candidate(cid)
    assert row['answer_draft'] is None
    assert repo.get_question(row['question_id'])['answer']=='RDB通过快照持久化数据。'
    assert model.calls==['answer']
    assert runner.control.inspect(1)['budget']['model_calls']['used']==1


def test_cancel_during_missing_answer_keeps_published_question_but_no_late_answer_or_next_publish(tmp_path):
    cancel=threading.Event()
    class AnswerModel(Model):
        def answer(self,prompt):
            self.calls.append('answer');cancel.set();return '取消之后返回的答案。'
    model=AnswerModel();repo,_,runner,relay,_=setup(tmp_path,model)
    runner.session.cancelled=cancel
    cid=repo.add_candidate(SourcePost(platform='web',source_id='no-answer',body_text='Redis RDB是什么？',
        fetched_at=datetime.now(timezone.utc)),'Redis RDB是什么？',source_context='Redis')
    later=candidate(repo,'Redis AOF是什么？','later')
    with group_scope(runner),pytest.raises(RuntimeError):relay.publish([cid,later],'Redis')
    assert repo.count_questions()==1
    row=repo.get_candidate(cid)
    assert row['answer_draft'] is None
    assert repo.get_question(row['question_id'])['answer'] is None
    assert repo.get_candidate(later)['status']=='pending'


@pytest.mark.parametrize('verdict,confidence',[('reject',0.95),('review',0.9),('pass',0.5)])
def test_unadmitted_decisions_never_call_editor(tmp_path,verdict,confidence):
    class Unadmitted(Model):
        async def answer_messages_stream(self,messages,*,max_output_tokens):
            if '当前角色：e.plan_governance.v1' in messages[0]['content']:
                self.calls.append('planner');value={'action':'review','reason':'复核'}
            elif '当前角色：e.review_quality.v1' in messages[0]['content']:
                self.calls.append('reviewer');value={'verdict':verdict,'confidence':confidence,'reason':'未准入',
                    'duplicate_of':None,'suggest_edit':'format_only'}
            else:pytest.fail('unadmitted candidate reached editor')
            yield json.dumps(value,ensure_ascii=False)
    model=Unadmitted();repo,_,runner,relay,_=setup(tmp_path,model)
    cid=candidate(repo,'如何避免惊群效应？')
    with group_scope(runner):relay.publish([cid],'Redis')
    assert model.calls==['planner','reviewer']
    assert repo.count_questions()==0


def test_twenty_mixed_candidates_are_filtered_without_paid_edits(tmp_path):
    from app.agent.runtime.budget_policy import recommend_budget
    model=Model(edit=True);repo,_,runner,relay,task=setup(tmp_path,model,model_limit=44)
    task['execution_budget']=recommend_budget({'limit':20})
    irrelevant=['大模型是怎么训练出来的？','Function Call 是怎么训练的？','A2A 了解吗？']
    ids=[candidate(repo,irrelevant[i%3],source=str(i),context='FastAPI') for i in range(15)]
    relevant=['FastAPI 是什么？','ASGI 协议如何支持异步？','Pydantic 模型怎么校验数据？','依赖注入有什么作用？','Uvicorn 是什么？']
    for i,text in enumerate(relevant):ids.append(candidate(repo,text,source='valid'+str(i),context='FastAPI'))
    with group_scope(runner):result=relay.publish(ids,'FastAPI')
    assert len(ids)==20 and model.calls==[]
    assert result['published']==5 and repo.count_questions()==5


def test_source_soft_allowance_keeps_uncertain_candidates_pending(tmp_path):
    model=Model();repo,_,runner,relay,task=setup(tmp_path,model,model_limit=12)
    from app.agent.runtime.budget_policy import recommend_budget
    task['execution_budget']=recommend_budget({'limit':1})
    ids=[candidate(repo,f'如何避免惊群现象{i}？',source='same') for i in range(5)]
    with group_scope(runner):relay.publish(ids,'Redis')
    assert model.calls.count('reviewer')<=3
    assert any(repo.get_candidate(cid)['status']=='pending' for cid in ids)
    assert runner.control.guards.budget(runner.session.root['root_task_id'])['model_calls']['used']<12


def test_source_answer_requirement_also_blocks_rules_only_admission(tmp_path):
    repo,_,runner,relay,task=setup(tmp_path,model=None)
    task['plan']['require_source_answer']=True
    cid=repo.add_candidate(SourcePost(platform='web',source_id='requires-source',body_text='Redis RDB是什么？',
        fetched_at=datetime.now(timezone.utc)),'Redis RDB是什么？',source_context='Redis')
    with group_scope(runner):result=relay.publish([cid],'Redis')
    assert result['published']==0
    assert repo.count_questions()==0
    assert repo.get_candidate(cid)['assessment']['verdict']=='review'
