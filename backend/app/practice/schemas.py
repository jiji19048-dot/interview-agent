from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Selection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    category_id: int | None=Field(default=None,ge=1)
    point_id: str | None=Field(default=None,max_length=100)
    difficulty: Literal['basic','advanced','expert','unknown'] | None=None
    limit: int=Field(default=5,ge=1,le=20)
    require_answer: bool=True
    question_ids: list[int] | None=Field(default=None,min_length=1,max_length=20)


class Submission(BaseModel):
    model_config=ConfigDict(extra='forbid')
    answer: str=Field(default='',max_length=10000)
    give_up: bool=False


class ReviewSelection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    category_id: int | None=Field(default=None,ge=1)
    point_id: str | None=Field(default=None,max_length=100)
    difficulty: Literal['basic','advanced','expert','unknown'] | None=None
    limit: int=Field(default=5,ge=1,le=20)
    require_answer: bool=False


class Reflection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    self_assessment: Literal['again','partial','confident']


class Dispute(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    reason: str = Field(min_length=1, max_length=500)

class DisputeResolution(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    answer: str = Field(min_length=1, max_length=50000)
    request_id: str = Field(min_length=1, max_length=100)


class Evaluation(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    summary: str=Field(min_length=1,max_length=120)
    covered: list[str]=Field(max_length=3)
    missing: list[str]=Field(max_length=3)
    suggestion: str=Field(min_length=1,max_length=120)
