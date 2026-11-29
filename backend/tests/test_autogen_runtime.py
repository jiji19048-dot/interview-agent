"""Real AutoGen execution, fake provider, isolated budget stores."""
import asyncio

import pytest
from pydantic import ValidationError

from app.agent.runtime.contracts import RunRequest
from app.agent.runtime.autogen_adapter import AutoGenAdapter


class Provider:
    def __init__(self):
        self.calls = []

    async def answer_messages_stream(self, messages, *, max_output_tokens):
        self.calls.append((messages, max_output_tokens))
        yield "先检索"
        await asyncio.sleep(0)
        yield "，再回答。"


def request(group="A", **kwargs):
    return RunRequest(conversation_id="conversation-1", group=group, **kwargs)


def test_contract_rejects_unimplemented_groups_and_extra_authority():
    with pytest.raises(ValidationError):
        request("C")
    with pytest.raises(ValidationError):
        request(approved=True)


def test_real_agent_stream_does_not_repeat_final_text(tmp_path):
    async def run():
        model = Provider()
        adapter = AutoGenAdapter(tmp_path / "runtime.db")
        events = [event async for event in adapter.stream(request(), model, [
            {"role": "system", "content": "简洁回答"},
            {"role": "user", "content": "你好"},
        ])]
        assert [e.type for e in events] == ["run.started", "text.delta", "text.delta", "run.completed"]
        assert "".join(e.text for e in events if e.type == "text.delta") == "先检索，再回答。"
        assert events[-1].text == "先检索，再回答。"
        assert len(model.calls) == 1
        assert model.calls[0][0][0]["role"] == "system"
        assert model.calls[0][1] > 0
        assert adapter.describe()["framework"] == "autogen-agentchat"
        assert adapter.describe()["framework_version"] == "0.7.5"
        assert adapter.describe()["tools"] is False
        assert [e.sequence for e in events] == list(range(1, 5))
    asyncio.run(run())


def test_failing_provider_is_not_called_again_and_keeps_unknown_usage(tmp_path):
    class Broken:
        calls = 0
        async def answer_messages_stream(self, messages, *, max_output_tokens):
            self.calls += 1
            yield "已收到"
            raise RuntimeError("PRIVATE_API_KEY_SHOULD_NOT_LEAK")

    async def run():
        model = Broken()
        req = request()
        adapter = AutoGenAdapter(tmp_path / "runtime.db")
        with pytest.raises(RuntimeError, match="模型响应中断") as caught:
            async for _ in adapter.stream(req, model, [{"role": "user", "content": "问题"}]):
                pass
        assert "PRIVATE_API_KEY" not in str(caught.value)
        assert model.calls == 1
        budget = adapter.guards.budget(req.root_task_id)
        assert budget["model_calls"]["used"] == 1
    asyncio.run(run())


def test_instances_do_not_share_conversation_context(tmp_path):
    async def run():
        model = Provider()
        adapter = AutoGenAdapter(tmp_path / "runtime.db")
        async def one(value):
            return [e async for e in adapter.stream(request(), model, [{"role": "user", "content": value}])]
        await asyncio.gather(one("私有甲"), one("私有乙"))
        assert len(model.calls) == 2
        for messages, _ in model.calls:
            text = str(messages)
            assert not ("私有甲" in text and "私有乙" in text)
    asyncio.run(run())


def test_budget_zero_prevents_dispatch(tmp_path):
    async def run():
        model = Provider()
        adapter = AutoGenAdapter(tmp_path / "runtime.db")
        req = request(model_call_limit=0)
        with pytest.raises(RuntimeError, match="预算"):
            async for _ in adapter.stream(req, model, [{"role": "user", "content": "问题"}]):
                pass
        assert not model.calls
    asyncio.run(run())


def test_no_implicit_rerun_for_same_run_id(tmp_path):
    async def run():
        model = Provider()
        adapter = AutoGenAdapter(tmp_path / "runtime.db")
        req = request()
        original = [e async for e in adapter.stream(req, model, [{"role": "user", "content": "一"}])]
        again = [e async for e in adapter.stream(req, model, [{"role": "user", "content": "一"}])]
        assert original == again
        assert len(model.calls) == 1
        with pytest.raises(RuntimeError, match="输入"):
            async for _ in adapter.stream(req, model, [{"role": "user", "content": "二"}]):
                pass
    asyncio.run(run())


def test_closing_stream_closes_provider_and_keeps_cancelled_usage(tmp_path):
    class Slow:
        closed = False
        async def answer_messages_stream(self, messages, *, max_output_tokens):
            try:
                yield '第一片'
                await asyncio.sleep(60)
            finally:
                self.closed = True
    async def run():
        provider = Slow()
        adapter = AutoGenAdapter(tmp_path / 'runtime.db')
        req = request()
        stream = adapter.stream(req, provider, [{'role':'user','content':'问题'}])
        assert (await anext(stream)).type == 'run.started'
        assert (await anext(stream)).type == 'text.delta'
        await stream.aclose()
        assert provider.closed
        assert adapter.guards.budget(req.root_task_id)['model_calls']['used'] == 1
        with adapter._connect() as db:
            assert db.execute('SELECT status FROM runtime_text_runs').fetchone()['status'] == 'cancelled'
    asyncio.run(run())


def test_empty_answer_does_not_become_completed(tmp_path):
    class Empty:
        async def answer_messages_stream(self, messages, *, max_output_tokens):
            yield ''
    async def run():
        adapter = AutoGenAdapter(tmp_path / 'runtime.db')
        with pytest.raises(RuntimeError, match='模型响应中断'):
            async for _ in adapter.stream(request(), Empty(), [{'role':'user','content':'问题'}]):
                pass
    asyncio.run(run())


def test_closing_after_completed_does_not_change_terminal_state(tmp_path):
    async def run():
        adapter = AutoGenAdapter(tmp_path / 'runtime.db')
        stream = adapter.stream(request(), Provider(), [{'role':'user','content':'问题'}])
        while (await anext(stream)).type != 'run.completed':
            pass
        await stream.aclose()
        with adapter._connect() as db:
            assert db.execute('SELECT status FROM runtime_text_runs').fetchone()['status'] == 'completed'
    asyncio.run(run())


def test_cancellation_while_awaiting_provider_closes_owned_stream(tmp_path):
    class Waiting:
        def __init__(self):
            self.waiting = asyncio.Event()
            self.closed = False
        async def answer_messages_stream(self, messages, *, max_output_tokens):
            try:
                yield '开始'
                self.waiting.set()
                await asyncio.Event().wait()
            finally:
                self.closed = True
    async def run():
        provider = Waiting()
        adapter = AutoGenAdapter(tmp_path / 'runtime.db')
        stream = adapter.stream(request(), provider, [{'role':'user','content':'问题'}])
        await anext(stream)
        await anext(stream)
        pending = asyncio.create_task(anext(stream))
        await provider.waiting.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert provider.closed
    asyncio.run(run())
