from fastapi import APIRouter,HTTPException,Query
from pydantic import BaseModel,ConfigDict,Field
from typing import Literal
class Decision(BaseModel):
 model_config=ConfigDict(extra='forbid');decision:Literal['approve','deny'];scope_hash:str=Field(pattern='^[0-9a-f]{64}$');request_id:str=Field(min_length=1,max_length=100)
def call(fn,*a,**kw):
 try:return fn(*a,**kw)
 except LookupError as e:raise HTTPException(404,str(e)) from e
 except ValueError as e:raise HTTPException(409,str(e)) from e
def router(service):
 r=APIRouter(prefix='/api')
 @r.post('/sources/{source_id}/change-requests')
 def preview(source_id:int,request_id:str=Query(min_length=1,max_length=100)):return call(service.preview,source_id,request_id=request_id)
 @r.get('/source-changes/{approval_id}')
 def get(approval_id:str):return call(service.get,approval_id)
 @r.post('/source-changes/{approval_id}/decision')
 def decide(approval_id:str,data:Decision):return call(service.decide,approval_id,data.decision,data.scope_hash,data.request_id)
 @r.post('/source-changes/{approval_id}/revoke')
 def revoke(approval_id:str):return call(service.revoke,approval_id)
 return r
