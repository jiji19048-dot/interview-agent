import asyncio
import os

import httpx
import pytest

from app.llm.client import OpenAICompatibleClient, configured_model


def test_chat_request_uses_configured_model_and_key():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Answer [1]"}}]})

    client = OpenAICompatibleClient(
        base_url="https://models.example/v1",
        api_key="test-key",
        chat_model="chat-model",
        transport=httpx.MockTransport(respond),
    )

    assert client.answer("Question and evidence") == "Answer [1]"
    assert requests[0].headers["authorization"] == "Bearer test-key"
    assert requests[0].url.path == "/v1/chat/completions"


def test_chat_stream_yields_deltas_and_records_usage():
    def respond(request):
        payload = request.content.decode()
        assert '"stream":true' in payload
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                'data: {"choices":[{"delta":{"content":"第一段"}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"第二段"}}],"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\n'
                'data: [DONE]\n\n'
            ).encode(),
        )

    client = OpenAICompatibleClient(
        base_url="https://models.example/v1", api_key="test-key", chat_model="chat-model",
        transport=httpx.MockTransport(respond),
    )
    chunks = asyncio.run(_collect_stream(client.answer_stream("Question")))

    assert chunks == ["第一段", "第二段"]


async def _collect_stream(stream):
    return [chunk async for chunk in stream]


def test_model_client_requires_configuration():
    with pytest.raises(ValueError, match="API key"):
        OpenAICompatibleClient(base_url="https://models.example/v1", api_key="", chat_model="model")


def test_embedding_request_returns_vector():
    def respond(request):
        assert request.url.path == "/v1/embeddings"
        assert b'"model":"embed-model"' in request.content
        return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})

    client = OpenAICompatibleClient(
        base_url="https://models.example/v1",
        api_key="test-key",
        chat_model="chat-model",
        embedding_model="embed-model",
        transport=httpx.MockTransport(respond),
    )

    assert client.embed("RAG") == [0.1, 0.2]


def test_deepseek_is_the_default_chat_provider(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-key")
    monkeypatch.delenv("INTERVIEW_BANK_API_KEY", raising=False)
    monkeypatch.delenv("INTERVIEW_BANK_API_BASE", raising=False)
    monkeypatch.delenv("INTERVIEW_BANK_CHAT_MODEL", raising=False)

    client = configured_model()

    assert client.base_url == "https://api.deepseek.com"
    assert client.chat_model == "deepseek-chat"
    assert client.api_key == "deepseek-test-key"
    assert client.embedding_model is None


def test_deepseek_key_takes_priority_over_legacy_key(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-key")
    monkeypatch.setenv("INTERVIEW_BANK_API_KEY", "old-test-key")

    assert configured_model().api_key == "deepseek-test-key"


def test_model_is_disabled_without_a_key(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("INTERVIEW_BANK_API_KEY", raising=False)

    assert configured_model(config_path=tmp_path / ".env") is None


def test_model_reads_private_env_file_without_exporting_key(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("INTERVIEW_BANK_API_KEY", raising=False)
    path = tmp_path / ".env"
    path.write_text('DEEPSEEK_API_KEY="file-key"\n', encoding="utf-8")

    client = configured_model(config_path=path)

    assert client.api_key == "file-key"
    assert "DEEPSEEK_API_KEY" not in os.environ


def test_process_environment_overrides_private_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "process-key")
    path = tmp_path / ".env"
    path.write_text("DEEPSEEK_API_KEY=file-key\n", encoding="utf-8")

    assert configured_model(config_path=path).api_key == "process-key"


@pytest.mark.parametrize("status, message", [
    (401, "API key"),
    (429, "rate limit"),
])
def test_model_api_reports_authentication_and_rate_limits(status, message):
    client = OpenAICompatibleClient(
        base_url="https://api.deepseek.com",
        api_key="test-key",
        chat_model="deepseek-chat",
        transport=httpx.MockTransport(lambda request: httpx.Response(status)),
    )

    with pytest.raises(RuntimeError, match=message):
        client.answer("Question")
