import inspect
from contextlib import nullcontext
from copy import deepcopy
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel


Access = Literal["read", "write", "destructive"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    access: Access
    handler: Callable[[dict], Any]
    input_model: type[BaseModel] | None = None


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, ToolSpec] = {}
        self.proxy = None

    def register(
        self, name: str, access: Access, handler: Callable[[dict], Any],
        *, input_model: type[BaseModel] | None = None,
    ) -> None:
        if name in self._tools:
            raise ValueError(f"Tool already registered: {name}")
        self._tools[name] = ToolSpec(name, access, handler, input_model)

    def spec(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise ValueError(f"unknown tool: {name}") from exc

    def _authorize(self, name: str, mode: str, approved: bool) -> ToolSpec:
        tool = self.spec(name)
        if mode == "qa" and tool.access != "read":
            raise PermissionError("QA mode is read-only")
        if tool.access != "read" and not approved:
            raise PermissionError("Tool requires plan approval")
        if tool.access == "destructive":
            raise PermissionError("Destructive tools require separate confirmation")
        return tool

    def execute(self, name: str, args: dict, *, mode: str, approved: bool) -> Any:
        tool = self._authorize(name, mode, approved)
        validated = tool.input_model.model_validate(args).model_dump() if tool.input_model else args
        validated = deepcopy(validated)
        with self.proxy.invocation(tool, validated, mode=mode) if self.proxy else nullcontext():
            result = tool.handler(validated)
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("Async tool must be called with run_async")
            return result

    async def run_async(self, name: str, args: dict, *, mode: str, approved: bool) -> Any:
        tool = self._authorize(name, mode, approved)
        validated = tool.input_model.model_validate(args).model_dump() if tool.input_model else args
        validated = deepcopy(validated)
        with self.proxy.invocation(tool, validated, mode=mode) if self.proxy else nullcontext():
            result = tool.handler(validated)
            return await result if inspect.isawaitable(result) else result
