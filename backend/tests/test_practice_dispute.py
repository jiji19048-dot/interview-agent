from test_practice import setup, add


def test_dispute_creates_f_to_e_handoff_without_mutating_answer(tmp_path):
    repo, service = setup(tmp_path)
    qid = add(repo)
    session = service.create_session({'limit': 1})
    item = session['items'][0]
    attempt = service.submit(session['id'], item['id'], '我认为答案不完整')['attempt']
    result = service.dispute(attempt['id'], '参考答案遗漏了生命周期边界')
    assert result['source_group'] == 'F' and result['target_group'] == 'E'
    assert result['status'] == 'pending'
    saved = repo.get_question(qid)
    assert saved['answer'].startswith('把公共逻辑')
    repeated = service.dispute(attempt['id'], '参考答案遗漏了生命周期边界')
    assert repeated['handoff_id'] == result['handoff_id']
    status=service.dispute_status(result['handoff_id'])
    assert status['status']=='pending' and status['target_group']=='E'


def test_dispute_requires_existing_attempt_and_reason(tmp_path):
    _, service = setup(tmp_path)
    import pytest
    with pytest.raises(LookupError): service.dispute('missing', '有问题')
    with pytest.raises(ValueError): service.dispute('missing', '')


def test_dispute_api_uses_learning_group_and_returns_pending_handoff(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    app=create_app(tmp_path, seed_defaults=False)
    questions=app.state.agent_executor.questions
    qid=add(questions)
    session=app.state.agent_executor.practice.create_session({'limit':1})
    item=session['items'][0]
    attempt=app.state.agent_executor.practice.submit(session['id'],item['id'],'答案有争议')['attempt']
    with TestClient(app) as client:
        response=client.post(f"/api/practice/attempts/{attempt['id']}/dispute",
                             json={'reason':'参考答案与题干不一致'})
    assert response.status_code==200, response.text
    assert response.json()['target_group']=='E'
