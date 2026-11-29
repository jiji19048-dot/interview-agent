from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


SourceName = Literal["web", "nowcoder", "github", "douyin", "xhs"]
TaskStatus = Literal[
    "awaiting_approval", "queued", "running", "paused", "needs_attention",
    "completed", "failed", "cancelled",
]


class TaskPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=2, max_length=80)
    query: str = Field(min_length=2, max_length=160)
    sources: list[SourceName] = Field(min_length=1, max_length=5)
    limit: int = Field(default=10, ge=1, le=50)
    months: int | None = Field(default=None, ge=1, le=36)
    require_source_answer: bool = False
    difficulty: Literal["any", "basic", "advanced", "expert"] = "any"
    schedule: Literal["once", "daily", "weekly"] = "once"
    run_at: str = Field(default="09:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    weekday: int | None = Field(default=None, ge=0, le=6)

    @field_validator("topic", "query")
    @classmethod
    def strip_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Text cannot be blank")
        return value

    @field_validator("sources")
    @classmethod
    def unique_sources(cls, value: list[SourceName]) -> list[SourceName]:
        if len(value) != len(set(value)):
            raise ValueError("Sources must be unique")
        return value
