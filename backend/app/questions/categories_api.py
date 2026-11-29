from typing import Literal

from fastapi import APIRouter,HTTPException,Query
from pydantic import BaseModel,ConfigDict,Field


class CreateCategory(BaseModel):
    model_config=ConfigDict(extra='forbid')
    name: str=Field(min_length=1,max_length=100)
    parent_id: int | None=Field(default=None,ge=1)
    aliases: list[str]=Field(default_factory=list,max_length=30)
    keywords: list[str]=Field(default_factory=list,max_length=50)
    sort_order: int=0
    expected_revision: int | None=None


class EditCategory(BaseModel):
    model_config=ConfigDict(extra='forbid')
    name: str=Field(default='',min_length=1,max_length=100)
    parent_id: int | None=Field(default=None,ge=1)
    aliases: list[str]=Field(default_factory=list,max_length=30)
    keywords: list[str]=Field(default_factory=list,max_length=50)
    sort_order: int=0
    expected_revision: int | None=None


class MoveCategory(BaseModel):
    target_id: int | None=Field(default=None,ge=1)
    confirm: str
    expected_revision: int | None=None


class RestoreCategory(BaseModel):
    confirm: str


class QuestionType(BaseModel):
    question_type: Literal['concept','principle','implementation','design','troubleshooting','experience','unknown']


def category_router(repo):
    router=APIRouter()

    def invoke(function,*args,**kwargs):
        try:
            return function(*args,**kwargs)
        except LookupError as exc:
            raise HTTPException(404,str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc

    @router.get('/api/categories')
    def categories(include_inactive: bool=False):
        return repo.list_categories(include_inactive)

    @router.get('/api/categories/changes')
    def changes():
        return repo.category_history()

    @router.post('/api/categories/changes/{change_id}/restore')
    def restore(change_id: str,data: RestoreCategory):
        return invoke(repo.restore_category_change,change_id,data.confirm)

    @router.get('/api/categories/suggestions')
    def suggestions():
        return repo.category_suggestions()

    @router.post('/api/categories')
    def create(data: CreateCategory):
        result=invoke(repo.category_change,'create',**data.model_dump())
        return {**next(row for row in repo.list_categories() if row['id']==result['id']),**result}

    @router.patch('/api/categories/{category_id}')
    def edit(category_id: int,data: EditCategory):
        return invoke(repo.category_change,'edit',category_id,**data.model_dump(exclude_unset=True))

    @router.post('/api/categories/{category_id}/merge')
    def merge(category_id: int,data: MoveCategory):
        return invoke(repo.category_change,'merge',category_id,**data.model_dump())

    @router.post('/api/categories/{category_id}/deactivate')
    def deactivate(category_id: int,data: MoveCategory):
        return invoke(repo.category_change,'deactivate',category_id,**data.model_dump())

    @router.delete('/api/categories/{category_id}')
    def delete(category_id: int,confirm: str=Query(),expected_revision: int | None=None):
        return invoke(repo.category_change,'delete',category_id,confirm=confirm,expected_revision=expected_revision)

    @router.patch('/api/questions/{question_id}/type')
    def question_type(question_id: int,data: QuestionType):
        if not repo.update_question_type(question_id,data.question_type):
            raise HTTPException(404,'题目不存在')
        return {'updated':True}

    return router
