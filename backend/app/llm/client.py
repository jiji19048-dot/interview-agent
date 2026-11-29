from pathlib import Path
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import json

import httpx

from app.config import setting
from app.llm.metering import meter_request, observe_usage, mark_request_dispatched


_usage_sink: ContextVar[Callable[[dict], None] | None] = ContextVar("model_usage_sink", default=None)
_request_gate: ContextVar[Callable | None] = ContextVar("model_request_gate", default=None)


@contextmanager
def capture_model_gate(gate: Callable):
    """Trusted task executor scope; providers cannot grant their own call budget."""
    token = _request_gate.set(gate)
    try:
        yield
    finally:
        _request_gate.reset(token)


def _model_gate(route: str):
    factory = _request_gate.get()
    return factory() if factory is not None and route == 'chat/completions' else nullcontext()


@contextmanager
def capture_model_usage(sink: Callable[[dict], None]):
    token = _usage_sink.set(sink)
    try:
        yield
    finally:
        _usage_sink.reset(token)


class OpenAICompatibleClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        chat_model: str,
        embedding_model: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        if not api_key:
            raise ValueError("Model API key is required")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.chat_model = chat_model
        self.embedding_model = embedding_model
        self.transport = transport

    def _post(self, route: str, data: dict) -> dict:
        with meter_request(data.get('messages',[]),data.get('max_tokens',1024),data.get('model','unknown')) if route=='chat/completions' else nullcontext() as usage:
            with _model_gate(route):
                if route=='chat/completions':mark_request_dispatched()
                result=self._post_unmetered(route, data)
                if route=='chat/completions':
                    observe_usage(result.get('usage'))
                    if usage:
                        for choice in result.get('choices',[]):
                            usage.output((choice.get('message') or {}).get('content',''))
                return result

    def _post_unmetered(self, route: str, data: dict) -> dict:
        with httpx.Client(timeout=60, transport=self.transport) as client:
            try:
                response = client.post(
                    f"{self.base_url}/{route}",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=data,
                )
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status in {401, 403}:
                    reason = f"Model API key was rejected ({status})"
                elif status == 429:
                    reason = "Model API rate limit (429)"
                else:
                    reason = f"Model API returned HTTP {status}"
                raise RuntimeError(reason) from exc
            except httpx.TimeoutException as exc:
                raise RuntimeError("Model API request timed out") from exc
            except httpx.RequestError as exc:
                raise RuntimeError("Model API connection failed") from exc

    def answer(self, prompt: str) -> str:
        return self.answer_messages([{"role": "user", "content": prompt}])

    def answer_messages(self, messages: list[dict], *, max_output_tokens: int | None = None) -> str:
        data = {"model": self.chat_model, "messages": messages, "temperature": 0.2}
        data["max_tokens"] = max_output_tokens if max_output_tokens is not None else 1024
        payload = self._post(
            "chat/completions",
            data,
        )
        sink = _usage_sink.get()
        if sink is not None and isinstance(payload.get("usage"), dict):
            sink(payload["usage"])
        finish = payload["choices"][0].get("finish_reason")
        if finish is not None and finish != "stop":
            raise RuntimeError("Model response did not finish normally")
        return payload["choices"][0]["message"]["content"]

    async def answer_stream(self, prompt: str):
        """Yield chat completion deltas from an OpenAI-compatible SSE response."""
        async for delta in self.answer_messages_stream([{"role": "user", "content": prompt}]):
            yield delta

    async def answer_messages_stream(self, messages: list[dict], *, max_output_tokens: int | None = None):
        with meter_request(messages,max_output_tokens if max_output_tokens is not None else 1024,self.chat_model) as usage:
            with _model_gate('chat/completions'):
                mark_request_dispatched()
                async for delta in self._answer_messages_stream_unmetered(messages, max_output_tokens=max_output_tokens if max_output_tokens is not None else 1024):
                    if usage:usage.output(delta)
                    yield delta

    async def _answer_messages_stream_unmetered(self, messages: list[dict], *, max_output_tokens: int | None = None):
        data = {
            "model": self.chat_model,
            "messages": messages,
            "temperature": 0.2,
            "stream": True,
        }
        if max_output_tokens is not None:
            data["max_tokens"] = max_output_tokens
        completed = False
        async with httpx.AsyncClient(timeout=60, transport=self.transport) as client:
            try:
                async with client.stream(
                    "POST", f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"}, json=data,
                ) as response:
                    if response.is_error:
                        status = response.status_code
                        if status in {401, 403}:
                            reason = f"Model API key was rejected ({status})"
                        elif status == 429:
                            reason = "Model API rate limit (429)"
                        else:
                            reason = f"Model API returned HTTP {status}"
                        raise RuntimeError(reason)
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            completed = True
                            break
                        try:
                            payload = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        sink = _usage_sink.get()
                        observe_usage(payload.get('usage'))
                        if sink is not None and isinstance(payload.get("usage"), dict):
                            sink(payload["usage"])
                        choices = payload.get("choices") or []
                        if not choices:
                            continue
                        finish = choices[0].get("finish_reason")
                        if finish is not None and finish != "stop":
                            raise RuntimeError("Model response did not finish normally")
                        delta = (choices[0].get("delta") or {}).get("content")
                        if delta:
                            yield str(delta)
                    if not completed:
                        raise RuntimeError("Model stream is incomplete")
            except RuntimeError:
                raise
            except httpx.HTTPStatusError as exc:
                raise RuntimeError(f"Model API returned HTTP {exc.response.status_code}") from exc
            except httpx.RequestError as exc:
                raise RuntimeError("Model API connection failed") from exc

    def embed(self, text: str) -> list[float]:
        if not self.embedding_model:
            raise ValueError("Embedding model is not configured")
        payload = self._post("embeddings", {"model": self.embedding_model, "input": text})
        return payload["data"][0]["embedding"]


def configured_model(config_path: Path | None = None, settings: dict | None = None,
                     *, data_root: Path | None = None) -> OpenAICompatibleClient | None:
    if isinstance(config_path, dict) and settings is None:
        settings, config_path = config_path, None
    if settings is None and config_path is None:
        from app.llm.settings import scoped_configuration
        settings = scoped_configuration(data_root)
    explicit = settings is not None
    settings = settings or {}
    api_key = settings.get("api_key")
    if not api_key and not explicit:
        api_key = setting("DEEPSEEK_API_KEY", config_path=config_path) or setting(
            "INTERVIEW_BANK_API_KEY", config_path=config_path
        )
    if not api_key:
        return None
    client = OpenAICompatibleClient(
        base_url=settings.get("base_url") or setting("INTERVIEW_BANK_API_BASE", "https://api.deepseek.com", config_path=config_path),
        api_key=api_key,
        chat_model=settings.get("model") or setting("INTERVIEW_BANK_CHAT_MODEL", "deepseek-chat", config_path=config_path),
        embedding_model=setting("INTERVIEW_BANK_EMBEDDING_MODEL", config_path=config_path) or None,
    )
    client.config_revision = settings.get('revision', 0)
    return client
