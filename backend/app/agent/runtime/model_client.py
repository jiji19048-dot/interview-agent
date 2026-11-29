"""Text-only AutoGen model bridge; no provider retries or native tool bypass."""
import asyncio
import inspect
import json
from app.llm.metering import meter_request, mark_request_dispatched

from autogen_core.models import ChatCompletionClient, CreateResult, RequestUsage


class TextModelBridge(ChatCompletionClient):
    def __init__(self, provider, *, max_output_tokens=1024):
        self.provider = provider
        self.max_output_tokens = max_output_tokens
        self._active_stream = None

    @property
    def model_info(self):
        return {"vision": False, "function_calling": False, "json_output": False,
                "family": "unknown", "structured_output": False}

    @property
    def capabilities(self):
        return self.model_info

    @staticmethod
    def _messages(messages):
        result = []
        for message in messages:
            role = {"SystemMessage": "system", "UserMessage": "user",
                    "AssistantMessage": "assistant"}.get(message.type)
            if role not in {"system", "user", "assistant"} or not isinstance(message.content, str):
                raise ValueError("Only text messages are supported by this runtime")
            result.append({"role": role, "content": message.content})
        return result

    async def create_stream(self, messages, *, tools=(), json_output=None,
                            extra_create_args=None, cancellation_token=None, **kwargs):
        with meter_request(self._messages(messages),self.max_output_tokens,
                           getattr(self.provider,'chat_model','injected_provider')) as usage:
            iterator=self._create_stream(messages,tools=tools,json_output=json_output,
                    extra_create_args=extra_create_args,cancellation_token=cancellation_token,**kwargs)
            try:
                async for item in iterator:
                    if usage and isinstance(item,str):usage.output(item)
                    yield item
            finally:await iterator.aclose()

    async def _create_stream(self, messages, *, tools=(), json_output=None,
                            extra_create_args=None, cancellation_token=None, **kwargs):
        if tools or json_output or extra_create_args:
            raise ValueError("Native tools, structured generation and provider overrides are disabled")
        if cancellation_token and cancellation_token.is_cancelled():
            raise asyncio.CancelledError()
        payload = self._messages(messages)
        provider = self.provider
        from app.llm.client import OpenAICompatibleClient
        if not isinstance(provider,OpenAICompatibleClient):mark_request_dispatched()
        chunks = []
        # Legacy fake/injected providers still work; production keeps system/user separate.
        stream = getattr(provider, "answer_messages_stream", None)
        legacy_prompt = json.dumps(payload, ensure_ascii=False)
        if callable(stream):
            iterator = stream(payload, max_output_tokens=self.max_output_tokens)
        elif callable(getattr(provider, "answer_stream", None)):
            iterator = provider.answer_stream(legacy_prompt)
        else:
            iterator = None
        if inspect.isawaitable(iterator):
            iterator = await iterator
        if iterator is not None:
            self._active_stream = iterator
            try:
                if hasattr(iterator, "__aiter__"):
                    async for chunk in iterator:
                        self._check_chunk(chunk, chunks, cancellation_token)
                        if chunk:
                            chunks.append(chunk)
                            yield chunk
                else:
                    for chunk in iterator:
                        self._check_chunk(chunk, chunks, cancellation_token)
                        if chunk:
                            chunks.append(chunk)
                            yield chunk
            finally:
                close = getattr(iterator, "aclose", None)
                if callable(close):
                    await close()
                self._active_stream = None
        else:
            method = getattr(provider, "answer_messages", None)
            if callable(method):
                text = await asyncio.to_thread(method, payload, max_output_tokens=self.max_output_tokens)
            else:
                text = await asyncio.to_thread(provider.answer, legacy_prompt)
            self._check_chunk(text, chunks, cancellation_token)
            chunks.append(text)
            if text:
                yield text
        if not ''.join(chunks).strip():
            raise ValueError("Provider returned an empty answer")
        # Usage is unknown here; zero is the framework accounting placeholder, NOT billed usage.
        yield CreateResult(finish_reason="stop", content="".join(chunks),
                           usage=RequestUsage(prompt_tokens=0, completion_tokens=0), cached=False)

    def _check_chunk(self, chunk, chunks, token):
        if token and token.is_cancelled():
            raise asyncio.CancelledError()
        if not isinstance(chunk, str):
            raise ValueError("Provider returned non-text data")
        if sum(map(len, chunks)) + len(chunk) > self.max_output_tokens * 16:
            raise ValueError("Provider exceeded bounded output")

    async def create(self, messages, **kwargs):
        final = None
        async for item in self.create_stream(messages, **kwargs):
            if isinstance(item, CreateResult):
                final = item
        return final

    async def close(self):
        # The provider belongs to the application, never close shared clients here.
        iterator, self._active_stream = self._active_stream, None
        if iterator is not None:
            close = getattr(iterator, "aclose", None)
            if callable(close):
                await close()
            else:
                close = getattr(iterator, "close", None)
                if callable(close):
                    close()

    def count_tokens(self, messages, *, tools=()):
        # Conservative bounded-context estimate; not a provider invoice/tokenizer claim.
        return sum(len(message.content.encode("utf-8")) for message in messages) + 32 * len(messages)

    def remaining_tokens(self, messages, *, tools=()):
        return 32768 - self.count_tokens(messages, tools=tools) - self.max_output_tokens

    def actual_usage(self):
        return RequestUsage(prompt_tokens=0, completion_tokens=0)

    def total_usage(self):
        return self.actual_usage()
