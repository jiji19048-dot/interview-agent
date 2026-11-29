from typing import Literal,Any
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field
from app.questions.batch_change_approval import BatchQuestionApproval


class ChangePreview(BaseModel):
    model_config=ConfigDict(extra='forbid')
    action:Literal['delete','answer_overwrite']
    request_id:str=Field(min_length=1,max_length=100)
    text:str|None=Field(default=None,min_length=1,max_length=50000)
    status:Literal['reviewed']='reviewed'


class ChangeDecision(BaseModel):
    model_config=ConfigDict(extra='forbid')
    decision:Literal['approve','deny']
    scope_hash:str=Field(pattern='^[0-9a-f]{64}$')
    request_id:str=Field(min_length=1,max_length=100)


class BatchPreview(BaseModel):
    model_config=ConfigDict(extra='forbid')
    action:Literal['delete','merge']
    items:list[Any]
    request_id:str=Field(min_length=1,max_length=100)


class BatchDecision(BaseModel):
    model_config=ConfigDict(extra='forbid')
    decision:Literal['approve','deny']
    scope_hash:str=Field(pattern='^[0-9a-f]{64}$')
    request_id:str=Field(min_length=1,max_length=100)


def invoke(fn,*args,**kwargs):
    try:return fn(*args,**kwargs)
    except LookupError as error:raise HTTPException(404,str(error)) from error
    except ValueError as error:raise HTTPException(409,str(error)) from error


def change_router(service):
    router=APIRouter(prefix='/api')
    batch=BatchQuestionApproval(service.repo)
    @router.post('/questions/{question_id}/change-requests')
    def preview(question_id:int,data:ChangePreview):
        params={} if data.action=='delete' else {'text':data.text,'status':data.status}
        if data.action=='delete' and data.text is not None:raise HTTPException(422,'删除预览不接受答案正文')
        return invoke(service.preview,question_id,data.action,params,request_id=data.request_id)
    @router.get('/question-changes/{approval_id}')
    def get(approval_id:str):return invoke(service.get,approval_id)
    @router.post('/question-changes/{approval_id}/decision')
    def decide(approval_id:str,data:ChangeDecision):
        return invoke(service.decide,approval_id,data.decision,data.scope_hash,request_id=data.request_id)
    @router.post('/question-changes/{approval_id}/revoke')
    def revoke(approval_id:str):return invoke(service.revoke,approval_id)
    @router.post('/question-batch-changes')
    def batch_preview(data:BatchPreview):
        return invoke(batch.preview,data.action,data.items,request_id=data.request_id)
    @router.get('/question-batch-changes/{approval_id}')
    def batch_get(approval_id:str):return invoke(batch.get,approval_id)
    @router.post('/question-batch-changes/{approval_id}/decision')
    def batch_decide(approval_id:str,data:BatchDecision):
        return invoke(batch.decide,approval_id,data.decision,data.scope_hash,request_id=data.request_id)
    @router.post('/question-batch-changes/{approval_id}/apply')
    def batch_apply(approval_id:str):return invoke(batch.apply,approval_id)
    return router
