import asyncio
import json

import httpx
import pytest

from app.llm.client import OpenAICompatibleClient


def test_messages_keep_trusted_and_untrusted_separate_and_bound_output():
    requests = []
    def handler(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "好"}}]})
    client = OpenAICompatibleClient("https://example.test", "not-a-real-key", "deepseek-chat",
                                    transport=httpx.MockTransport(handler))
    messages = [{"role": "system", "content": "不允许写库"}, {"role": "user", "content": "资料"}]
    assert client.answer_messages(messages, max_output_tokens=128) == "好"
    assert requests == [{"model": "deepseek-chat", "messages": messages, "temperature": 0.2, "max_tokens": 128}]


def test_messages_stream_preserves_delta_and_no_retry_on_error():
    calls = []
    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"你好"}}]}\n\ndata: [DONE]\n\n')
    client = OpenAICompatibleClient("https://example.test", "not-a-real-key", "deepseek-chat",
                                    transport=httpx.MockTransport(handler))
    async def run():
        return [text async for text in client.answer_messages_stream(
            [{"role": "system", "content": "简洁"}, {"role": "user", "content": "你好"}], max_output_tokens=64)]
    assert asyncio.run(run()) == ["你好"]
    assert calls[0]["max_tokens"] == 64
    assert calls[0]["messages"][0]["role"] == "system"
    assert len(calls) == 1


@pytest.mark.parametrize('body', [
    'data: {"choices":[{"delta":{"content":"半截"}}]}\n\n',
    'data: {"choices":[{"delta":{"content":"半截"},"finish_reason":"length"}]}\n\ndata: [DONE]\n\n',
    'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\ndata: [DONE]\n\n',
])
def test_incomplete_or_non_text_completion_cannot_be_success(body):
    def handler(req):
        return httpx.Response(200, text=body)
    client = OpenAICompatibleClient("https://example.test", "not-a-real-key", "deepseek-chat",
                                    transport=httpx.MockTransport(handler))
    async def run():
        return [text async for text in client.answer_messages_stream(
            [{"role": "user", "content": "问题"}], max_output_tokens=64)]
    with pytest.raises(RuntimeError, match="complete|finish"):
        asyncio.run(run())
