from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


def new_id() -> str:
    return uuid4().hex


class RunRequest(BaseModel):
    """A/B text or Router classification; deliberately grants no tools."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    conversation_id: str = Field(min_length=1, max_length=100)
    group: Literal["A", "B", "Router", "F"]
    root_task_id: str = Field(default_factory=new_id, min_length=1, max_length=100)
    run_id: str = Field(default_factory=new_id, min_length=1, max_length=100)
    trace_id: str = Field(default_factory=new_id, min_length=1, max_length=100)
    task_revision: int = Field(default=1, ge=1)
    model_call_limit: int = Field(default=1, ge=0, le=4)
    max_output_tokens: int = Field(default=1024, ge=16, le=4096)
    prompt_fingerprint: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")


class RuntimeEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(default_factory=new_id)
    run_id: str
    trace_id: str
    sequence: int
    type: Literal["run.started", "text.delta", "run.completed", "run.failed", "run.cancelled"]
    text: str = ""
