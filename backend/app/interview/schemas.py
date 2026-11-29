from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

class StartInterview(BaseModel):
    model_config=ConfigDict(extra='forbid')
    category_id:int|None=Field(default=None,ge=1)
    difficulty:Literal['basic','advanced','expert','unknown']|None=None
    limit:int=Field(default=5,ge=1,le=20)
    require_answer:bool=True
    question_ids:list[int]|None=Field(default=None,min_length=1,max_length=20)

class InterviewAnswer(BaseModel):
    model_config=ConfigDict(extra='forbid')
    answer:str=Field(default='',max_length=10000)
    give_up:bool=False
