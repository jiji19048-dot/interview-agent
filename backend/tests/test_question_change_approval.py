from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.questions.change_approval import QuestionChangeApproval
from test_practice import add


def setup(tmp_path):
    app=create_app(tmp_path,seed_defaults=False)
    repo=app.state.agent_executor.questions
    qid=add(repo)
    return app,repo,qid,QuestionChangeApproval(repo)


def test_preview_approve_apply_and_replay_are_distinct(tmp_path):
    app,repo,qid,s=setup(tmp_path)
    p=s.preview(qid,'delete',{},request_id='preview')
    assert p['status']=='pending' and repo.get_question(qid)
    assert s.preview(qid,'delete',{},request_id='preview')['id']==p['id']
    with pytest.raises(ValueError):s.apply(p['id'],qid,'delete',{})
    s.decide(p['id'],'approve',p['scope_hash'],request_id='approve')
    assert repo.get_question(qid)
    assert s.apply(p['id'],qid,'delete',{})=={'deleted':True}
    assert repo.get_question(qid) is None
    assert s.apply(p['id'],qid,'delete',{})=={'deleted':True}


def test_modified_question_and_changed_parameters_reject_old_approval(tmp_path):
    app,repo,qid,s=setup(tmp_path)
    payload={'text':'新的简洁答案','status':'reviewed'}
    p=s.preview(qid,'answer_overwrite',payload,request_id='p')
    s.decide(p['id'],'approve',p['scope_hash'],request_id='a')
    with pytest.raises(ValueError):s.apply(p['id'],qid,'answer_overwrite',{**payload,'text':'另一答案'})
    repo.save_answer(qid,'其他修改','reviewed')
    with pytest.raises(ValueError):s.apply(p['id'],qid,'answer_overwrite',payload)
    assert repo.get_question(qid)['answer']=='其他修改'


def test_expiry_revocation_and_conflicting_decision(tmp_path):
    app,repo,qid,s=setup(tmp_path)
    clock=[100.0];s=QuestionChangeApproval(repo,clock=lambda:clock[0])
    p=s.preview(qid,'delete',{},request_id='p')
    s.decide(p['id'],'deny',p['scope_hash'],request_id='d')
    with pytest.raises(ValueError):s.decide(p['id'],'approve',p['scope_hash'],request_id='a')
    p=s.preview(qid,'delete',{},request_id='p2')
    s.decide(p['id'],'approve',p['scope_hash'],request_id='a2')
    s.revoke(p['id'])
    with pytest.raises(ValueError):s.apply(p['id'],qid,'delete',{})
    p=s.preview(qid,'delete',{},request_id='p3')
    clock[0]+=1801
    assert s.get(p['id'])['status']=='expired'
    with pytest.raises(ValueError):s.decide(p['id'],'approve',p['scope_hash'],request_id='a3')
    assert repo.get_question(qid)


def test_concurrent_applications_share_one_receipt_and_audit(tmp_path):
    app,repo,qid,s=setup(tmp_path)
    data={'text':'新答案','status':'reviewed'}
    p=s.preview(qid,'answer_overwrite',data,request_id='p')
    s.decide(p['id'],'approve',p['scope_hash'],request_id='a')
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda _:s.apply(p['id'],qid,'answer_overwrite',data),range(2)))
    assert results==[{'updated':True}]*2
    with repo._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM question_change_audit WHERE approval_id=? AND kind='applied'",(p['id'],)).fetchone()[0]==1


def test_audit_failure_rolls_back_question_and_receipt(tmp_path):
    app,repo,qid,s=setup(tmp_path)
    p=s.preview(qid,'delete',{},request_id='p');s.decide(p['id'],'approve',p['scope_hash'],request_id='a')
    with repo._connect() as db:
        db.execute("""CREATE TRIGGER stop_apply BEFORE INSERT ON question_change_audit
                      WHEN NEW.kind='applied' BEGIN SELECT RAISE(ABORT,'audit unavailable'); END""")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):s.apply(p['id'],qid,'delete',{})
    assert repo.get_question(qid) and s.get(p['id'])['status']=='approved'


def test_public_endpoints_require_exact_approval(tmp_path):
    app,repo,qid,s=setup(tmp_path)
    with TestClient(app) as c:
        assert c.delete(f'/api/questions/{qid}').status_code==409
        assert c.put(f'/api/questions/{qid}/answer',json={'text':'新答案','status':'reviewed'}).status_code==409
        p=c.post(f'/api/questions/{qid}/change-requests',json={'action':'delete','request_id':'p'}).json()
        assert 'scope_hash' in p,p
        assert c.post(f"/api/question-changes/{p['id']}/decision",json={'decision':'approve','scope_hash':p['scope_hash'],'request_id':'a'}).status_code==200
        assert c.delete(f'/api/questions/{qid}',headers={'X-Question-Approval':p['id']}).status_code==200
        assert c.delete(f'/api/questions/{qid}',headers={'X-Question-Approval':p['id']}).status_code==200


def test_approval_cannot_be_reused_for_different_question_or_action(tmp_path):
    app,repo,qid,s=setup(tmp_path)
    other=add(repo,title='FastAPI 路由参数是什么？')
    p=s.preview(qid,'delete',{},request_id='p')
    s.decide(p['id'],'approve',p['scope_hash'],request_id='a')
    with pytest.raises(ValueError):s.apply(p['id'],other,'delete',{})
    with pytest.raises(ValueError):s.apply(p['id'],qid,'answer_overwrite',{'text':'新答案','status':'reviewed'})
    assert repo.get_question(qid) and repo.get_question(other)


def test_scope_and_request_id_are_immutable_and_audit_has_no_answers(tmp_path):
    app,repo,qid,s=setup(tmp_path)
    p=s.preview(qid,'answer_overwrite',{'text':'PRIVATE new answer','status':'reviewed'},request_id='p')
    with pytest.raises(ValueError):s.preview(qid,'delete',{},request_id='p')
    with pytest.raises(ValueError):s.decide(p['id'],'approve','0'*64,request_id='a')
    s.decide(p['id'],'deny',p['scope_hash'],request_id='d')
    with pytest.raises(ValueError):s.apply(p['id'],qid,'answer_overwrite',{'text':'PRIVATE new answer','status':'reviewed'})
    with repo._connect() as db:
        assert 'PRIVATE' not in repr([tuple(r) for r in db.execute('SELECT * FROM question_change_audit')])


def test_source_records_and_practice_snapshot_survive_approved_delete(tmp_path):
    from app.knowledge.service import KnowledgeService
    from app.practice.service import PracticeService
    app,repo,qid,s=setup(tmp_path)
    practice=PracticeService(repo,KnowledgeService(repo))
    session=practice.create_session({'question_ids':[qid],'limit':1})
    p=s.preview(qid,'delete',{},request_id='p');s.decide(p['id'],'approve',p['scope_hash'],request_id='a')
    s.apply(p['id'],qid,'delete',{})
    with repo._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM candidates WHERE question_id=?',(qid,)).fetchone()[0]==1
    assert practice.get_session(session['id'])['items'][0]['title']


def test_approval_and_revoke_cannot_undo_applied_receipt(tmp_path):
    app,repo,qid,s=setup(tmp_path)
    p=s.preview(qid,'delete',{},request_id='p')
    decision=s.decide(p['id'],'approve',p['scope_hash'],request_id='a')
    assert s.decide(p['id'],'approve',p['scope_hash'],request_id='a')==decision
    s.apply(p['id'],qid,'delete',{})
    with pytest.raises(ValueError):s.revoke(p['id'])
    assert s.get(p['id'])['status']=='applied'


def test_expired_preview_can_be_dismissed_without_applying_change(tmp_path):
    app,repo,qid,_=setup(tmp_path)
    now=[100.0];s=QuestionChangeApproval(repo,clock=lambda:now[0])
    p=s.preview(qid,'delete',{},request_id='p')
    now[0]+=1801
    assert s.revoke(p['id'])['status']=='expired'
    assert repo.get_question(qid)
