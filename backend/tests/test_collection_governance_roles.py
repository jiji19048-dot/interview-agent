import asyncio
import json

import pytest

from app.agent.runtime.execution_control import ExecutionControl
from app.agent.runtime.group_roles import GroupRoleRunner
from app.agent.runtime.group_teams import CollectionGroup,GovernanceGroup,group_scope
from app.agent.schemas import TaskPlan


class Model:
    def __init__(self,outputs):self.outputs=outputs;self.calls=[]
    async def answer_messages_stream(self,messages,*,max_output_tokens):
        text=messages[0]['content']
        role=next(role for role in self.outputs if role in text)
        self.calls.append(role)
        yield json.dumps(self.outputs[role],ensure_ascii=False)


def setup(tmp_path,outputs):
    control=ExecutionControl(tmp_path/'runtime.sqlite')
    task={'id':1,'conversation_id':1,'version':1,'approved_version':1,'status':'running'}
    session=control.begin(task,'run',model_limit=10)
    model=Model(outputs)
    return GroupRoleRunner(control,session,lambda:model,lambda:task),model,control


def test_collection_planner_then_sourcefinder_keep_constraints(tmp_path):
    runner,model,control=setup(tmp_path,{
        'c.plan_collection.v1':{'strategy':'refine','reason':'没有相关结果'},
        'c.find_sources.v1':{'query':'Redis 持久化面试题','reason':'聚焦子主题'}})
    plan=TaskPlan(topic='Redis',query='Redis 面试题',sources=['github'],require_source_answer=True)
    result=asyncio.run(CollectionGroup(runner).refine(plan))
    assert result==('Redis 持久化面试题','聚焦子主题')
    assert model.calls==['c.plan_collection.v1','c.find_sources.v1']
    assert control.inspect(1)['budget']['model_calls']['used']==2


def test_collection_query_cannot_switch_topic_or_embed_url(tmp_path):
    runner,_,_=setup(tmp_path,{'c.plan_collection.v1':{'strategy':'refine','reason':'细化'},
        'c.find_sources.v1':{'query':'FastAPI 面试题 https://bad.test','reason':'偏移'}})
    with pytest.raises(RuntimeError):
        asyncio.run(CollectionGroup(runner).refine(TaskPlan(topic='Redis',query='Redis 面试题',sources=['web'])))


def test_e_roles_create_edit_proposal_without_applying_it(tmp_path):
    runner,model,control=setup(tmp_path,{
        'e.plan_governance.v1':{'action':'review','reason':'需要判断答案'},
        'e.review_quality.v1':{'verdict':'review','confidence':0.7,'reason':'排版需要整理',
            'duplicate_of':None,'suggest_edit':'format_only'},
        'e.edit_content.v1':{'edit_mode':'format_only','answer':'RDB：快照持久化。','reason':'调整段落'}})
    payload={'candidate_id':1,'question':'Redis RDB是什么？','topic':'Redis',
             'source_answer':'RDB快照持久化','answer_draft':None,'similar_questions':[]}
    result=GovernanceGroup(runner).review_sync(payload)
    assert result['verdict']=='review'
    assert payload['source_answer']=='RDB快照持久化'
    assert model.calls==['e.plan_governance.v1','e.review_quality.v1','e.edit_content.v1']
    assert control.inspect(1)['budget']['model_calls']['used']==3
    assert GovernanceGroup(runner).proposals()[0]['proposal']['answer']=='RDB：快照持久化。'
    snapshot=ExecutionControl.read_snapshot(control.path,1)
    assert len(snapshot['roles'])==3
    assert all('output_json' not in role for role in snapshot['roles'])
    assert snapshot['edit_proposals'][0]['proposal']['answer']=='RDB：快照持久化。'


def test_e_duplicate_must_reference_supplied_similar_candidate(tmp_path):
    runner,_,_=setup(tmp_path,{'e.plan_governance.v1':{'action':'review','reason':'复核'},
        'e.review_quality.v1':{'verdict':'duplicate','confidence':0.9,'reason':'相似',
            'duplicate_of':999,'suggest_edit':'none'}})
    with pytest.raises(RuntimeError): GovernanceGroup(runner).review_sync({
        'candidate_id':1,'question':'Redis机制','similar_questions':[]})


def test_existing_quality_gate_routes_only_uncertain_reviews_through_e(tmp_path):
    from app.processing.quality import QuestionQualityGate
    from app.questions.repository import QuestionRepository
    from app.sources.contracts import SourcePost
    from datetime import datetime,timezone
    runner,model,_=setup(tmp_path,{'e.plan_governance.v1':{'action':'review','reason':'主题需确认'},
        'e.review_quality.v1':{'verdict':'pass','confidence':0.8,'reason':'属于目标支撑知识点','duplicate_of':None}})
    repo=QuestionRepository(tmp_path/'questions.db')
    cid=repo.add_candidate(SourcePost(platform='web',source_id='x',body_text='如何避免惊群效应？',
        fetched_at=datetime.now(timezone.utc)),'如何避免惊群效应？',source_context='Redis')
    with group_scope(runner):
        result=QuestionQualityGate(repo,model=model).assess(cid)
    assert result['verdict']=='pass'
    assert model.calls==['e.plan_governance.v1','e.review_quality.v1']


def test_answer_changes_invalidate_governance_assessment_cache(tmp_path):
    from app.processing.quality import QuestionQualityGate
    runner,model,_=setup(tmp_path,{
        'e.plan_governance.v1':{'action':'review','reason':'复核主题'},
        'e.review_quality.v1':{'verdict':'pass','confidence':0.8,'reason':'支撑知识点','duplicate_of':None}})
    candidate={'id':1,'normalized_text':'如何避免惊群效应？','source_context':'Redis',
               'source_body':'如何避免惊群效应？','evidence_confidence':1,
               'source_answer':'使用互斥唤醒','answer_draft':None}
    gate=QuestionQualityGate(None,model=model)
    with group_scope(runner):
        first=gate.assess_record(candidate,[])
        candidate['assessment']=first
        assert gate.assess_record(candidate,[])==first
        assert len(model.calls)==2
        candidate['source_answer']='使用事件调度，避免全部工作线程同时唤醒。'
        second=gate.assess_record(candidate,[])
    assert first['fingerprint']!=second['fingerprint']
    assert len(model.calls)==4


def test_governance_edit_proposal_requires_human_decision_and_freezes_candidate(tmp_path):
    from app.agent.runtime.governance_proposals import GovernanceProposalService
    from app.questions.repository import QuestionRepository
    from app.sources.contracts import SourcePost
    from datetime import datetime,timezone
    repo=QuestionRepository(tmp_path/'questions.db')
    cid=repo.add_candidate(SourcePost(platform='web',source_id='p1',body_text='Redis题',
        fetched_at=datetime.now(timezone.utc)),'Redis题',source_answer='原始来源答案',source_context='Redis')
    service=GovernanceProposalService(tmp_path/'runtime.sqlite',repo)
    proposal=service.create('root',1,cid,{'edit_mode':'format_only','answer':'新答案','reason':'格式统一'})
    assert service.list('root',1)[0]['status']=='pending_review'
    assert service.decide('root',1,proposal['proposal_id'],'deny')['status']=='rejected'
    assert repo.get_candidate(cid)['answer_draft'] is None
    proposal=service.create('root',1,cid,{'edit_mode':'format_only','answer':'新答案','reason':'格式统一'})
    assert service.decide('root',1,proposal['proposal_id'],'approve')['status']=='applied'
    candidate=repo.get_candidate(cid)
    assert candidate['answer_draft']=='新答案' and candidate['source_answer']=='原始来源答案'
    question_id=repo.approve(cid,'Redis',[])
    question=repo.get_question(question_id)
    assert question['answer']=='新答案' and question['answer_status']=='reviewed'
    assert question['source_answer_raw']=='原始来源答案'


def test_governance_edit_proposal_rejects_changed_candidate_and_replays_decision(tmp_path):
    from app.agent.runtime.governance_proposals import GovernanceProposalService
    from app.questions.repository import QuestionRepository
    from app.sources.contracts import SourcePost
    from datetime import datetime,timezone
    repo=QuestionRepository(tmp_path/'questions.db')
    cid=repo.add_candidate(SourcePost(platform='web',source_id='p2',body_text='Redis题',
        fetched_at=datetime.now(timezone.utc)),'Redis题',source_context='Redis')
    service=GovernanceProposalService(tmp_path/'runtime.sqlite',repo)
    proposal=service.create('root',1,cid,{'edit_mode':'format_only','answer':'新答案','reason':'格式统一'})
    assert repo.save_candidate_draft(cid,'其他草稿')
    with pytest.raises(ValueError,match='内容已变化'):
        service.decide('root',1,proposal['proposal_id'],'approve')
    denied=service.decide('root',1,proposal['proposal_id'],'deny')
    assert denied['status']=='rejected'
    assert service.decide('root',1,proposal['proposal_id'],'deny')['status']=='rejected'
