import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from app.agent.runtime.execution_control import ExecutionControl
from app.agent.runtime.guards import BudgetExhausted
from app.llm.client import OpenAICompatibleClient


def task(task_id=1, conversation_id=1, version=1):
    return {'id': task_id, 'conversation_id': conversation_id, 'version': version}


def test_root_tool_budget_survives_resume_and_revision(tmp_path):
    control = ExecutionControl(tmp_path / 'runtime.sqlite')
    session = control.begin(task(), 'run1', tool_limit=1)
    reservation = control.reserve_tool(session, 'call1')
    control.dispatch_tool(session, reservation)
    control.settle_tool(reservation)
    control.finish(session, 'needs_attention', {'new_questions': 0})
    trace = control.inspect(1)['root']['trace_id']
    control = ExecutionControl(tmp_path / 'runtime.sqlite')
    resumed = control.begin(task(version=2), 'run2', tool_limit=1)
    assert resumed.root['trace_id'] == trace
    with pytest.raises(BudgetExhausted):
        control.reserve_tool(resumed, 'new-call')


def test_second_task_in_same_conversation_waits_until_explicit_start(tmp_path):
    control = ExecutionControl(tmp_path / 'runtime.sqlite')
    first = control.begin(task(), 'run1', tool_limit=3)
    with pytest.raises(RuntimeError, match='会话|slot|occupied'):
        control.begin(task(2), 'run2', tool_limit=3)
    control.finish(first, 'completed', {'new_questions': 1})
    assert control.inspect(2)['root']['status'] == 'queued'
    second = control.begin(task(2), 'run2b', tool_limit=3)
    assert second.root['root_task_id'] != first.root['root_task_id']


def test_explicit_extension_idempotent_and_does_not_resume(tmp_path):
    control = ExecutionControl(tmp_path / 'runtime.sqlite')
    session = control.begin(task(), 'run', tool_limit=0)
    control.finish(session, 'needs_attention', {})
    control.extend(1, revision=1, tool_calls=2, model_calls=0, request_id='approved-one')
    control.extend(1, revision=1, tool_calls=2, model_calls=0, request_id='approved-one')
    assert control.inspect(1)['budget']['tool_calls']['limit'] == 2
    assert control.inspect(1)['root']['status'] == 'paused'
    with pytest.raises(RuntimeError):
        control.extend(1, revision=1, tool_calls=3, model_calls=0, request_id='approved-one')


def test_real_model_requests_are_counted_before_network(tmp_path):
    calls = []
    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(200, json={'choices':[{'message':{'content':'回答'}}]})
    model = OpenAICompatibleClient('https://model.test', 'test-key', 'deepseek-chat',
                                    transport=httpx.MockTransport(handler))
    control = ExecutionControl(tmp_path / 'runtime.sqlite')
    session = control.begin(task(), 'run', tool_limit=2, model_limit=1)
    with pytest.raises(BudgetExhausted), control.model_scope(session):
        assert model.answer('问题') == '回答'
        with pytest.raises(BudgetExhausted):
            model.answer('第二次问题')
    assert calls == ['/chat/completions']
    assert control.inspect(1)['budget']['model_calls']['used'] == 1


def test_unknown_model_usage_not_refunded(tmp_path):
    def handler(req):
        raise httpx.ReadTimeout('private')
    model = OpenAICompatibleClient('https://model.test', 'test-key', 'deepseek-chat',
                                    transport=httpx.MockTransport(handler))
    control = ExecutionControl(tmp_path / 'runtime.sqlite')
    session = control.begin(task(), 'run', tool_limit=1, model_limit=1)
    with control.model_scope(session), pytest.raises(RuntimeError):
        model.answer('问题')
    assert control.inspect(1)['budget']['model_calls']['used'] == 1


def test_completed_run_releases_slot_but_paused_retains(tmp_path):
    control = ExecutionControl(tmp_path / 'runtime.sqlite')
    session = control.begin(task(), 'run', tool_limit=2)
    control.finish(session, 'paused', {})
    with pytest.raises(RuntimeError):
        control.begin(task(2), 'another', tool_limit=2)


def test_cancelled_read_cost_uncertainty_keeps_slot_until_drain(tmp_path):
    control=ExecutionControl(tmp_path/'runtime.sqlite')
    session=control.begin(task(),'run',tool_limit=2)
    reservation=control.reserve_tool(session,'read-search')
    control.dispatch_tool(session,reservation,effectful=False)
    control.uncertain_tool(reservation)
    control.synchronize({**task(),'status':'cancelled'})
    root=control.inspect(1)['root']
    assert root['unknown_effects'] is False
    assert root['slot_owned'] is True  # Cancellation alone is not a drain receipt.
    assert control.inspect(1)['budget']['tool_calls']['used']==1


def test_cancellation_between_precheck_and_dispatch_is_atomic(tmp_path, monkeypatch):
    control=ExecutionControl(tmp_path/'runtime.sqlite')
    session=control.begin(task(),'run',tool_limit=2)
    reservation=control.reserve_tool(session,'write')
    check=control.check
    def cancel_after_check(value):
        check(value)
        control.synchronize({**task(),'status':'cancelled'})
    monkeypatch.setattr(control,'check',cancel_after_check)
    with pytest.raises(RuntimeError):
        control.dispatch_tool(session,reservation,name='write',effectful=True)
    assert control.guards.reservation(reservation.reservation_id).state=='reserved'
