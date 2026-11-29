"""Simplified quality check contracts using real disposable SQLite databases."""

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import create_app
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


class NoModel:
    def answer(self,prompt):
        raise AssertionError('Quality workflow tests must not call a model')


def setup(tmp_path):
    repo=QuestionRepository(tmp_path/'questions.db')
    return repo,TestClient(create_app(tmp_path,model=NoModel()))


def add(repo,text):
    post=SourcePost(platform='web',source_id=text,body_text=text,fetched_at=datetime.now(timezone.utc))
    return repo.approve(repo.add_candidate(post,text,source_answer='原始答案'), '待分类', [])


def scan(client,**kwargs):
    response=client.post('/api/quality/audits',json=kwargs)
    assert response.status_code==200,response.text
    run=response.json()
    while run['status']!='ready':
        response=client.post(f"/api/quality/audits/{run['id']}/continue",json={'limit':25})
        assert response.status_code==200,response.text
        run=response.json()
    return run


def overview(client,**params):
    response=client.get('/api/quality/overview',params=params)
    assert response.status_code==200,response.text
    return response.json()


def select(client,**body):
    response=client.post('/api/quality/selections',json=body)
    assert response.status_code==200,response.text
    return response.json()


def process(client,selection):
    while True:
        response=client.post(f"/api/quality/selections/{selection['id']}/apply",json={'confirm':'确认处理问题'})
        assert response.status_code==200,response.text
        result=response.json()
        if result['done']:
            return result


def test_pass_is_automatic_preserves_answer_manual_values_and_incremental_skip(tmp_path):
    repo,client=setup(tmp_path)
    qid=add(repo,'什么是 FastAPI？')
    repo.update_question_difficulty(qid,'advanced','人工难度')
    scan(client)
    q=repo.get_question(qid)
    assert q['assessment']['verdict']=='pass'
    assert q['difficulty']=='advanced' and q['difficulty_method']=='manual'
    assert q['answer']=='原始答案'
    report=overview(client)
    assert report['counts']['pending']==0 and report['counts']['needs_scan']==0
    assert report['counts']['passed']==1
    assert scan(client)['total']==0
    repo.save_answer(qid,'人工修正的答案','reviewed')
    assert overview(client)['counts']['needs_scan']==1
    assert scan(client)['total']==1
    assert repo.get_question(qid)['answer']=='人工修正的答案'


def test_old_issues_remain_visible_after_new_scan_and_keep_is_remembered(tmp_path):
    repo,client=setup(tmp_path)
    bad=add(repo,'这个怎么实现？')
    scan(client)
    add(repo,'什么是 Redis？')
    assert scan(client)['total']==1
    assert [item['question_id'] for item in overview(client)['items']]==[bad]
    result=process(client,select(client,question_ids=[bad],action='keep'))
    assert result['updated']==1
    assert overview(client)['counts']['pending']==0
    assert scan(client)['total']==0
    assert repo.get_question(bad) is not None


def test_bulk_selection_covers_all_pages_is_frozen_and_retry_is_idempotent(tmp_path):
    repo,client=setup(tmp_path)
    ids=[add(repo,f'关注我领取第 {n} 份面试资料？') for n in range(105)]
    scan(client)
    assert len(overview(client)['items'])==50
    selection=select(client,verdict='reject',action='suggested')
    assert selection['count']==105 and selection['destructive']==105
    extra=add(repo,'关注我领取额外面试资料？')
    scan(client)
    result=process(client,selection)
    assert result['updated']==105 and result['conflicts']==0
    assert all(repo.get_question(qid) is None for qid in ids)
    assert repo.get_question(extra) is not None
    assert process(client,selection)==result


def test_legacy_pass_apply_all_does_not_apply_problem_items(tmp_path):
    repo,client=setup(tmp_path)
    good=add(repo,'什么是 FastAPI？')
    bad=add(repo,'这个怎么实现？')
    scan(client,auto_pass=False,incremental=False)
    assert repo.get_question(good)['assessment'] is None
    assert overview(client)['counts']['legacy_pass']==1
    result=process(client,select(client,action='pass',verdict='pass'))
    assert result['updated']==1
    assert repo.get_question(good)['assessment']['verdict']=='pass'
    assert repo.get_question(bad)['assessment'] is None
    assert overview(client)['counts']['pending']==1


def test_changed_question_conflict_is_skipped_and_not_overwritten(tmp_path):
    repo,client=setup(tmp_path)
    qid=add(repo,'关注我领取完整面试资料？')
    scan(client)
    selection=select(client,action='suggested')
    repo.save_answer(qid,'新人工答案','reviewed')
    result=process(client,selection)
    assert result['updated']==0 and result['conflicts']==1
    assert repo.get_question(qid)['answer']=='新人工答案'
    assert overview(client)['counts']['needs_scan']==1


def test_undo_restores_problem_to_queue(tmp_path):
    repo,client=setup(tmp_path)
    qid=add(repo,'这个怎么实现？')
    scan(client)
    result=process(client,select(client,action='keep'))
    response=client.post(f"/api/quality/applications/{result['application_ids'][0]}/restore",json={'confirm':'确认恢复'})
    assert response.status_code==200,response.text
    assert overview(client)['counts']['pending']==1
    assert scan(client)['total']==0


def test_auto_pass_target_can_still_receive_duplicate_merge_and_preserve_answer(tmp_path):
    repo,client=setup(tmp_path)
    first=add(repo,'什么是依赖注入？')
    second=add(repo,'请解释一下依赖注入的概念？')
    scan(client)
    assert overview(client,verdict='duplicate')['filtered_total']==1
    result=process(client,select(client,verdict='duplicate',action='suggested'))
    assert result['updated']==1 and result['conflicts']==0
    assert repo.get_question(second) is None
    assert repo.get_question(first)['answer']=='原始答案'
    assert len(repo.get_question(first)['sources'])==2
    assert client.post(f"/api/quality/applications/{result['application_ids'][0]}/restore",json={'confirm':'确认恢复'}).status_code==200
    assert overview(client)['counts']['needs_scan']==0
    assert overview(client)['counts']['pending']==1


def test_rule_upgrade_requires_check_again(tmp_path,monkeypatch):
    import app.questions.quality_queue as queue
    repo,client=setup(tmp_path)
    add(repo,'什么是 Redis？')
    scan(client)
    monkeypatch.setattr(queue,'VERSION','new-quality-rules')
    assert overview(client)['counts']['needs_scan']==1
    assert scan(client)['total']==1


def test_all_selection_can_exclude_individual_questions_across_pages(tmp_path):
    repo,client=setup(tmp_path)
    first=add(repo,'关注我领取第一份面试资料？')
    second=add(repo,'关注我领取第二份面试资料？')
    scan(client)
    selection=select(client,action='keep',exclude_question_ids=[first])
    assert selection['count']==1
    process(client,selection)
    assert [q['question_id'] for q in overview(client)['items']]==[first]


def test_older_scan_cannot_reopen_newer_keep_decision(tmp_path):
    from app.processing.governance import HistoricalAuditService
    from app.questions.governance import GovernanceRepository
    repo,client=setup(tmp_path)
    qid=add(repo,'这个怎么实现？')
    old=client.post('/api/quality/audits',json={'incremental':False}).json()
    scan(client,incremental=False)
    process(client,select(client,action='keep'))
    HistoricalAuditService(repo,GovernanceRepository(repo)).continue_scan(old['id'])
    assert overview(client)['counts']['pending']==0
    assert scan(client)['total']==0


def test_source_change_marks_receipt_stale(tmp_path):
    repo,client=setup(tmp_path)
    qid=add(repo,'什么是 Redis？')
    scan(client)
    with repo._connect() as conn:
        conn.execute("UPDATE candidates SET source_context='FastAPI' WHERE question_id=?",(qid,))
    assert overview(client)['counts']['needs_scan']==1
    assert scan(client)['total']==1


def test_explicit_full_scan_and_keep_are_reversible(tmp_path):
    repo,client=setup(tmp_path)
    add(repo,'这个怎么实现？')
    scan(client)
    process(client,select(client,action='keep'))
    assert scan(client)['total']==0
    assert scan(client,incremental=False)['total']==1
    assert overview(client)['counts']['pending']==1


def test_duplicate_merges_can_be_processed_in_separate_batches(tmp_path):
    repo,client=setup(tmp_path)
    ids=[add(repo,text) for text in ('什么是依赖注入？','请解释一下依赖注入的概念？','解释依赖注入的概念？')]
    scan(client)
    results=[]
    for qid in ids[1:]:
        result=process(client,select(client,action='suggested',question_ids=[qid]))
        assert result['updated']==1 and result['conflicts']==0
        results.append(result)
    assert len(repo.get_question(ids[0])['sources'])==3
    for result in reversed(results):
        assert client.post(f"/api/quality/applications/{result['application_ids'][0]}/restore",json={'confirm':'确认恢复'}).status_code==200
    assert len(repo.get_question(ids[0])['sources'])==1


def test_frozen_selection_rejects_rule_upgrade(tmp_path,monkeypatch):
    import app.questions.quality_queue as queue
    repo,client=setup(tmp_path)
    qid=add(repo,'关注我领取完整面试资料？')
    scan(client)
    selection=select(client,action='suggested')
    monkeypatch.setattr(queue,'VERSION','new-quality-rules')
    result=process(client,selection)
    assert result['updated']==0 and result['conflicts']==1
    assert repo.get_question(qid) is not None


def test_source_configuration_change_invalidates_frozen_selection(tmp_path):
    repo,client=setup(tmp_path)
    source=repo.create_source('nowcoder','FastAPI',10,topic='FastAPI')
    qid=add(repo,'Java HashMap 如何扩容？')
    with repo._connect() as conn:
        conn.execute('UPDATE candidates SET source_config_id=? WHERE question_id=?',(source['id'],qid))
    scan(client)
    selection=select(client,action='suggested')
    assert selection['count']==1
    repo.update_source(source['id'],topic='Java',keywords='Java')
    assert overview(client)['counts']['needs_scan']==1
    result=process(client,selection)
    assert result['updated']==0 and result['conflicts']==1
    assert repo.get_question(qid) is not None


def test_source_change_while_scan_pending_cannot_bless_stale_result(tmp_path):
    repo,client=setup(tmp_path)
    source=repo.create_source('nowcoder','FastAPI',10,topic='FastAPI')
    qid=add(repo,'什么是 FastAPI？')
    with repo._connect() as conn:
        conn.execute('UPDATE candidates SET source_config_id=? WHERE question_id=?',(source['id'],qid))
    run=client.post('/api/quality/audits',json={}).json()
    repo.update_source(source['id'],topic='Java',keywords='Java')
    response=client.post(f"/api/quality/audits/{run['id']}/continue",json={'limit':25})
    assert response.status_code==200
    assert overview(client)['counts']['needs_scan']==1
    assert repo.get_question(qid)['assessment'] is None


def test_duplicate_cannot_merge_into_previously_quarantined_target(tmp_path):
    repo,client=setup(tmp_path)
    first=add(repo,'Java HashMap 如何扩容？')
    second=add(repo,'请解释 Java HashMap 如何扩容？')
    with repo._connect() as conn:
        conn.execute("UPDATE candidates SET source_context='FastAPI' WHERE question_id=?",(first,))
        conn.execute("UPDATE candidates SET source_context='Java' WHERE question_id=?",(second,))
    scan(client)
    selection=select(client,question_ids=[second],action='suggested')
    assert process(client,select(client,question_ids=[first],action='suggested'))['updated']==1
    result=process(client,selection)
    assert result['updated']==0 and result['conflicts']==1
    assert repo.get_question(second) is not None
    assert overview(client)['counts']['needs_scan']==1


def test_legacy_source_configuration_report_requires_recheck(tmp_path):
    repo,client=setup(tmp_path)
    source=repo.create_source('nowcoder','FastAPI',10,topic='FastAPI')
    qid=add(repo,'Java HashMap 如何扩容？')
    with repo._connect() as conn:
        conn.execute('UPDATE candidates SET source_config_id=? WHERE question_id=?',(source['id'],qid))
    scan(client,auto_pass=False)
    with repo._connect() as conn:
        conn.execute('UPDATE question_audit_items SET fingerprint=NULL')
        conn.execute('DELETE FROM question_quality_checks')
    repo.update_source(source['id'],topic='Java',keywords='Java')
    assert overview(client)['counts']['needs_scan']==1
    assert select(client,action='suggested')['count']==0
    assert repo.get_question(qid) is not None


def test_duplicate_target_edit_triggers_incremental_recheck(tmp_path):
    repo,client=setup(tmp_path)
    first=add(repo,'什么是依赖注入？')
    second=add(repo,'请解释一下依赖注入的概念？')
    scan(client)
    repo.save_answer(first,'人工改进答案','reviewed')
    assert scan(client)['total']==2
    result=process(client,select(client,question_ids=[second],action='suggested'))
    assert result['updated']==1 and result['conflicts']==0
    assert repo.get_question(first)['answer']=='人工改进答案'
