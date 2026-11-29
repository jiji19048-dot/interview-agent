from datetime import datetime,timezone

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def fixture(tmp_path):
    repo=QuestionRepository(tmp_path/'questions.db')
    return repo,TestClient(create_app(tmp_path))


def add(repo,title,category):
    post=SourcePost(platform='web',source_id=title,body_text=title,fetched_at=datetime.now(timezone.utc))
    return repo.approve(repo.add_candidate(post,title,source_answer='原始答案'),category,['原始标签'])


def create(client,name,parent_id=None,**extra):
    response=client.post('/api/categories',json={'name':name,'parent_id':parent_id,**extra})
    assert response.status_code==200,response.text
    return response.json()


def test_hierarchy_filter_ids_aliases_and_manual_question_protection(tmp_path):
    repo,client=fixture(tmp_path)
    root=create(client,'后端实验')
    python=create(client,'Python',root['id'])
    fastapi=create(client,'FastAPI',python['id'],aliases=['Fast API'],keywords=['依赖注入'])
    qid=add(repo,'什么是依赖注入？','Fast API')
    q=repo.get_question(qid)
    assert q['category_id']==fastapi['id'] and q['classification_method']=='manual'
    assert q['category']=='FastAPI'
    assert [q['id'] for q in client.get('/api/questions',params={'category_id':root['id'],'difficulty':'unknown'}).json()]==[qid]
    assert client.get('/api/questions',params={'category_id':python['id'],'query':'不存在'}).json()==[]
    assert repo.suggest_category('FastAPI 依赖注入是什么？')['category_id']==fastapi['id']
    assert repo.suggest_category('FastAPI 依赖注入是什么？')['tags']


def test_edit_cycle_merge_undo_and_preserve_question_content(tmp_path):
    repo,client=fixture(tmp_path)
    root=create(client,'数据库')
    a=create(client,'Redis',root['id'])
    b=create(client,'缓存',root['id'])
    qid=add(repo,'Redis 持久化是什么？','Redis')
    before=repo.get_question(qid)
    assert client.patch(f"/api/categories/{root['id']}",json={'parent_id':a['id']}).status_code==409
    response=client.post(f"/api/categories/{a['id']}/merge",json={'target_id':b['id'],'confirm':'确认调整分类'})
    assert response.status_code==200,response.text
    assert repo.get_question(qid)['category_id']==b['id']
    for key in ('answer','tags','difficulty','sources'):
        assert repo.get_question(qid)[key]==before[key]
    change=response.json()['change_id']
    response=client.post(f'/api/categories/changes/{change}/restore',json={'confirm':'确认恢复分类'})
    assert response.status_code==200,response.text
    assert repo.get_question(qid)['category_id']==a['id']


def test_duplicate_names_need_stable_id_and_delete_nonempty_is_blocked(tmp_path):
    repo,client=fixture(tmp_path)
    a=create(client,'目录A');b=create(client,'目录B')
    one=create(client,'基础',a['id']);two=create(client,'基础',b['id'])
    assert client.post('/api/categories',json={'name':'基础','parent_id':a['id']}).status_code==409
    with pytest.raises(ValueError):
        add(repo,'什么是 Python？','基础')
    qid=add(repo,'什么是 Redis？',one['path'])
    assert repo.get_question(qid)['category_id']==one['id']
    assert client.delete(f"/api/categories/{one['id']}",params={'confirm':'确认调整分类'}).status_code==409
    assert client.delete(f"/api/categories/{two['id']}",params={'confirm':'确认调整分类'}).status_code==200


def test_rename_keeps_id_alias_and_dynamic_matching(tmp_path):
    repo,client=fixture(tmp_path)
    cat=create(client,'Rust',keywords=['所有权','借用检查'])
    qid=add(repo,'所有权机制是什么？','Rust')
    response=client.patch(f"/api/categories/{cat['id']}",json={'name':'Rust 开发'})
    assert response.status_code==200,response.text
    assert repo.get_question(qid)['category_id']==cat['id']
    assert repo.get_question(qid)['category']=='Rust 开发'
    assert repo.suggest_category('Rust 所有权如何工作？')['category_id']==cat['id']
    assert repo.suggest_category('借用检查如何工作？')['category_id']==cat['id']


def test_type_filter_is_independent_and_directory_chat_has_no_side_effects(tmp_path):
    repo,client=fixture(tmp_path)
    qid=add(repo,'如何设计 Rust 服务架构？','Rust')
    assert client.patch(f'/api/questions/{qid}/type',json={'question_type':'design'}).status_code==200
    assert [q['id'] for q in client.get('/api/questions?question_type=design').json()]==[qid]
    class NoModel:
        def answer(self,prompt):
            raise AssertionError('Directory operations must not invoke the model')
    client=TestClient(create_app(tmp_path,model=NoModel()))
    conversation=client.post('/api/agent/conversations').json()['id']
    response=client.post(f'/api/agent/conversations/{conversation}/messages',json={'mode':'auto','content':'查看分类目录'})
    assert response.status_code==200,response.text
    assert 'Rust' in response.json()['answer']['answer']
    detail=client.get(f'/api/agent/conversations/{conversation}').json()
    assert detail['tasks']==[]
    assert detail['tool_events'][-1]['tool_name']=='list_category_tree'


def test_inactive_seed_does_not_reappear_or_get_used_by_publication(tmp_path):
    repo,client=fixture(tmp_path)
    seed=next(r for r in repo.list_categories() if r['name']=='Python、FastAPI 与异步编程')
    target=create(client,'Python 工程')
    result=client.post(f"/api/categories/{seed['id']}/merge",json={'target_id':target['id'],'confirm':'确认调整分类'})
    assert result.status_code==200
    repo=QuestionRepository(tmp_path/'questions.db')
    assert seed['id'] not in [r['id'] for r in repo.list_categories()]
    assert repo.suggest_category('FastAPI 的异步请求如何工作？')['category_id']==target['id']


def test_empty_deactivation_and_undo_conflicts_and_stale_revision(tmp_path):
    repo,client=fixture(tmp_path)
    cat=create(client,'临时分类')
    result=client.post(f"/api/categories/{cat['id']}/deactivate",json={'confirm':'确认调整分类','expected_revision':cat['revision']})
    assert result.status_code==200
    change=result.json()['change_id']
    create(client,'另一分类')
    assert client.post(f'/api/categories/changes/{change}/restore',json={'confirm':'确认恢复分类'}).status_code==409
    assert client.post('/api/categories',json={'name':'过期请求','expected_revision':cat['revision']}).status_code==409


def test_directory_guards_system_node_and_subtree_depth(tmp_path):
    repo,client=fixture(tmp_path)
    system=next(r for r in repo.list_categories() if r['origin']=='system')
    assert client.patch(f"/api/categories/{system['id']}",json={'name':'其他'}).status_code==409
    root=create(client,'深度根')
    child=create(client,'第一层',root['id'])
    for n in range(2,6):
        child=create(client,f'第{n}层',child['id'])
    other=create(client,'移动根')
    create(client,'移动子',other['id'])
    assert client.patch(f"/api/categories/{other['id']}",json={'parent_id':child['parent_id']}).status_code==409


def test_pre_taxonomy_quality_report_still_applies_after_metadata_migration(tmp_path):
    import json
    repo,client=fixture(tmp_path)
    qid=add(repo,'什么是 Redis？','数据库、缓存与搜索')
    audit=client.post('/api/quality/audits',json={'auto_pass':False}).json()
    client.post(f"/api/quality/audits/{audit['id']}/continue",json={'limit':25})
    fields=('category_id','original_category','classification_method','question_type')
    with repo._connect() as conn:
        conn.execute("UPDATE questions SET classification_method='legacy'")
        saved=json.loads(conn.execute('SELECT snapshot_json FROM question_audit_items WHERE question_id=?',(qid,)).fetchone()[0])
        for key in fields:
            saved['question'].pop(key,None)
        conn.execute('UPDATE question_audit_items SET snapshot_json=?',(json.dumps(saved),))
        conn.execute('UPDATE question_audits SET corpus_json=?',(json.dumps({str(qid):saved}),))
        conn.execute('UPDATE category_meta SET snapshots_initialized=0')
    QuestionRepository(tmp_path/'questions.db')
    response=client.post(f"/api/quality/audits/{audit['id']}/apply",json={'items':[{'question_id':qid,'action':'assess'}],'confirm':'确认应用'})
    assert response.status_code==200,response.text


def test_legacy_pass_can_apply_after_difficulty_initialization_with_report_paused(tmp_path):
    repo,client=fixture(tmp_path)
    first=add(repo,'什么是 Redis？','数据库、缓存与搜索')
    add(repo,'什么是 FastAPI？','Python、FastAPI 与异步编程')
    audit=client.post('/api/quality/audits',json={'auto_pass':False}).json()
    result=client.post(f"/api/quality/audits/{audit['id']}/continue",json={'limit':1}).json()
    assert result['status']=='pending'
    repo.initialize_missing_difficulties()
    selection=client.post('/api/quality/selections',json={'action':'pass'}).json()
    result=client.post(f"/api/quality/selections/{selection['id']}/apply",json={'confirm':'确认处理问题'})
    assert result.status_code==200
    assert result.json()['updated']==1 and result.json()['conflicts']==0
    assert repo.get_question(first)['assessment']['verdict']=='pass'


def test_new_category_is_used_by_collection_and_manual_changes_survive_duplicates(tmp_path):
    from app.processing.documents import DocumentProcessor
    from app.processing.publication import AutoPublicationService
    from app.processing.storage import MediaStore
    repo,client=fixture(tmp_path)
    category=create(client,'FastAPI',keywords=['依赖注入'])
    processor=DocumentProcessor(repo,MediaStore(tmp_path/'media'))
    service=AutoPublicationService(repo,processor,answer_limit=0)
    text='FastAPI 依赖注入有什么作用？'
    def candidate(source):
        post=SourcePost(platform='web',source_id=source,body_text=text,fetched_at=datetime.now(timezone.utc))
        return repo.add_candidate(post,text,source_answer='原始答案')
    assert service.publish_candidates([candidate('first')])['published']==1
    q=repo.list_questions()[0]
    assert q['category_id']==category['id'] and q['classification_method']=='automatic'
    manual=create(client,'人工指定')
    repo.update_question_classification(q['id'],manual['name'],['人工标签'],category_id=manual['id'])
    assert service.publish_candidates([candidate('second')])['merged']==1
    q=repo.get_question(q['id'])
    assert q['category_id']==manual['id'] and q['tags']==['人工标签']


def test_new_type_suggestions_have_evidence_and_do_not_create_categories(tmp_path):
    repo,client=fixture(tmp_path)
    for n in range(3):
        text=f'Rust 第{n}个所有权问题如何处理？'
        post=SourcePost(platform='web',source_id=text,body_text=text,fetched_at=datetime.now(timezone.utc))
        repo.publish_candidate(repo.add_candidate(post,text,source_answer='原始答案'),'待分类',['Rust'])
    before=repo.list_categories()
    suggestion=next(s for s in client.get('/api/categories/suggestions').json() if s['name']=='Rust')
    assert suggestion['question_count']==3 and len(suggestion['examples'])==3
    assert repo.list_categories()==before


def test_repeated_existing_technical_tag_can_suggest_a_more_specific_child(tmp_path):
    repo,client=fixture(tmp_path)
    parent=next(c for c in repo.list_categories() if c['name']=='Python、FastAPI 与异步编程')
    for n in range(3):
        text=f'FastAPI 第{n}类请求参数如何验证？'
        post=SourcePost(platform='web',source_id=text,body_text=text,fetched_at=datetime.now(timezone.utc))
        repo.publish_candidate(repo.add_candidate(post,text,source_answer='原始答案'),parent['name'],['FastAPI'])
    suggestion=next(s for s in repo.category_suggestions() if s['name']=='FastAPI')
    assert suggestion['parent_id']==parent['id']


def test_matching_prefers_relevant_child_over_generic_parent(tmp_path):
    repo,client=fixture(tmp_path)
    parent=create(client,'Python')
    child=create(client,'异步编程',parent['id'],keywords=['协程'])
    assert repo.suggest_category('Python 中协程如何调度？')['category_id']==child['id']


def test_unknown_source_topic_can_suggest_new_type_without_fixed_tags(tmp_path):
    repo,client=fixture(tmp_path)
    source=repo.create_source('nowcoder','Rust 面试题',5,topic='Rust')
    for n in range(3):
        text=f'Rust 第{n}种生命周期约束如何解释？'
        post=SourcePost(platform='web',source_id=text,body_text=text,fetched_at=datetime.now(timezone.utc))
        cid=repo.add_candidate(post,text,source_answer='原始答案',source_config_id=source['id'])
        repo.publish_candidate(cid,'待分类',[])
    suggestion=next(s for s in repo.category_suggestions() if s['name']=='Rust')
    assert suggestion['question_count']==3
    assert suggestion['parent_id'] is None
