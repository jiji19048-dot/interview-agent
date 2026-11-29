from fastapi.testclient import TestClient

from app.main import create_app
from app.agent.schemas import TaskPlan


def setup(tmp_path):
    app = create_app(tmp_path, seed_defaults=False)
    client = TestClient(app)
    repo = app.state.agent_service.repository
    cid = repo.create_conversation()['id']
    task = repo.create_task(cid, '搜 Redis 面试题', TaskPlan(topic='Redis',query='Redis 面试题',sources=['web']))
    repo.approve_task(task['id'], 1)
    control = app.state.agent_executor.execution_control
    session = control.begin(task, 'manual-test-run', tool_limit=1)
    control.finish(session, 'needs_attention', {})
    return client, repo, task, control


def test_runtime_inspection_and_explicit_extension_do_not_run_task(tmp_path):
    client, repo, task, control = setup(tmp_path)
    endpoint = f"/api/agent/tasks/{task['id']}/runtime"
    before = client.get(endpoint)
    assert before.status_code == 200
    assert before.json()['root']['trace_id']
    assert 'lease_token' not in before.json()['root']
    payload = {'version':1,'tool_calls':2,'model_calls':0,'request_id':'user-click-once'}
    url = f"/api/agent/tasks/{task['id']}/budget"
    first = client.post(url,json=payload)
    assert first.status_code == 200, first.text
    assert client.post(url,json=payload).status_code == 200
    assert client.get(endpoint).json()['budget']['tool_calls']['limit'] == 3
    assert control.inspect(task['id'])['root']['status'] == 'paused'
    assert repo.get_task(task['id'])['status'] == 'queued'
    assert repo.list_runs(task['id']) == []


def test_budget_extension_rejects_stale_unknown_and_zero_requests(tmp_path):
    client, _, task, _ = setup(tmp_path)
    url = f"/api/agent/tasks/{task['id']}/budget"
    payload = {'version':2,'tool_calls':2,'model_calls':0,'request_id':'stale'}
    assert client.post(url,json=payload).status_code == 409
    assert client.post(url,json={**payload,'version':1,'approved':True}).status_code == 422
    assert client.post(url,json={**payload,'version':1,'tool_calls':0}).status_code == 422
    assert client.get('/api/agent/tasks/999999/runtime').status_code == 404


def test_not_executed_task_runtime_is_read_only(tmp_path):
    app = create_app(tmp_path, seed_defaults=False)
    client = TestClient(app)
    repo=app.state.agent_service.repository
    cid=repo.create_conversation()['id']
    task=repo.create_task(cid,'搜 Redis 面试题',TaskPlan(topic='Redis',query='Redis 面试题',sources=['web']))
    response=client.get(f"/api/agent/tasks/{task['id']}/runtime")
    assert response.status_code==200
    assert response.json()['root'] is None
    assert not (tmp_path/'agent-runtime.sqlite').exists()


def test_unknown_effects_are_visible_and_reconciled_by_server_resolver(tmp_path):
    app = create_app(tmp_path, seed_defaults=False)
    client = TestClient(app)
    repo = app.state.agent_service.repository
    cid = repo.create_conversation()['id']
    task = repo.create_task(cid, '搜 Redis 面试题', TaskPlan(topic='Redis', query='Redis 面试题', sources=['web']))
    repo.approve_task(task['id'], 1)
    control = app.state.agent_executor.execution_control
    session = control.begin(task, 'unknown-run', tool_limit=2)
    reservation = control.reserve_tool(session, 'source-call')
    control.dispatch_tool(session, reservation, name='collect_web_pages', args={
        'hits': [{'url': 'https://example.com/q', 'title': 'q'}], 'remaining': 1}, effectful=True)
    control.uncertain_tool(reservation)
    assert client.get(f"/api/agent/tasks/{task['id']}/unknown-effects").json()[0]['reservation_id'] == reservation.reservation_id
    # The public endpoint has no receipt field: resolution is performed by the host resolver.
    response = client.post(f"/api/agent/tasks/{task['id']}/unknown-effects/{reservation.reservation_id}/reconcile")
    assert response.status_code == 409
    assert client.get(f"/api/agent/tasks/{task['id']}/unknown-effects").json()[0]['state'] == 'unknown'


def test_diagnostic_does_not_migrate_an_existing_a_only_runtime(tmp_path):
    import sqlite3
    app=create_app(tmp_path, seed_defaults=False)
    client=TestClient(app)
    repo=app.state.agent_service.repository
    cid=repo.create_conversation()['id']
    task=repo.create_task(cid,'搜 Redis 面试题',TaskPlan(topic='Redis',query='Redis 面试题',sources=['web']))
    path=tmp_path/'agent-runtime.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE runtime_text_runs (run_id TEXT PRIMARY KEY)')
    response=client.get(f"/api/agent/tasks/{task['id']}/runtime")
    assert response.status_code==200
    with sqlite3.connect(path) as db:
        assert [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")] == ['runtime_text_runs']


def test_governance_proposal_api_requires_explicit_decision_and_applies_draft(tmp_path):
    from datetime import datetime,timezone
    from app.agent.runtime.governance_proposals import GovernanceProposalService
    from app.sources.contracts import SourcePost
    client, repo, task, _ = setup(tmp_path)
    candidate_id=client.app.state.agent_executor.questions.add_candidate(
        SourcePost(platform='web',source_id='proposal',body_text='Redis如何持久化？',
            fetched_at=datetime.now(timezone.utc)), 'Redis如何持久化？', source_context='Redis')
    root=client.app.state.agent_executor.execution_control.root_id(task['id'])
    service=GovernanceProposalService(tmp_path/'agent-runtime.sqlite',client.app.state.agent_executor.questions)
    proposal=service.create(root,task['version'],candidate_id,
        {'edit_mode':'format_only','answer':'RDB和AOF是两种方式。','reason':'整理格式'})
    url=f"/api/agent/tasks/{task['id']}/edit-proposals"
    assert client.get(url).json()[0]['proposal_id']==proposal['proposal_id']
    runtime=client.get(f"/api/agent/tasks/{task['id']}/runtime").json()
    assert runtime['governance_proposals'][0]['proposal_id']==proposal['proposal_id']
    assert runtime['edit_proposals']==runtime['governance_proposals']
    decision=client.post(f"{url}/{proposal['proposal_id']}/decision",json={'decision':'approve'})
    assert decision.status_code==200,decision.text
    assert decision.json()['status']=='applied'
    assert client.app.state.agent_executor.questions.get_candidate(candidate_id)['answer_status']=='reviewed'
