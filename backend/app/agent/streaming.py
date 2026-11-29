"""Per-request Agent event sink used by the SSE transport."""

import inspect
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Awaitable, Callable


EventSink = Callable[[str, dict[str, Any]], Awaitable[None] | None]
_sink: ContextVar[EventSink | None] = ContextVar("agent_event_sink", default=None)


@contextmanager
def use_event_sink(sink: EventSink | None):
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)


async def emit_event(kind: str, data: dict[str, Any] | None = None) -> None:
    sink = _sink.get()
    if sink is None:
        return
    result = sink(kind, data or {})
    if inspect.isawaitable(result):
        await result


def event_sink_active() -> bool:
    return _sink.get() is not None
