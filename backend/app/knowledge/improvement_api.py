from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal


class ProposalQuery(BaseModel):
    model_config=ConfigDict(extra='forbid')
    topic: str=Field(default='fastapi',max_length=80)
    point_id: str | None=Field(default=None,max_length=100)
    sources: list[Literal['web','nowcoder','github','douyin','xhs']] | None=Field(default=None,max_length=5)
    query: str=Field(default='',max_length=500)


def register_improvement_tools(tools,service):
    tools.register('recommend_knowledge_collection','read',lambda args:service.propose(**args),input_model=ProposalQuery)


def improvement_router(service):
    router=APIRouter(prefix='/api/knowledge/improvement',tags=['knowledge improvement'])

    @router.get('/proposal')
    def proposal(point_id: str | None=None,topic: str='fastapi'):
        try:return service.propose(topic,point_id)
        except LookupError as exc:raise HTTPException(404,str(exc)) from exc
        except ValueError as exc:raise HTTPException(409,str(exc)) from exc

    @router.get('/history')
    def history():return service.history()

    @router.get('/sources')
    def sources():return service.source_strategy()

    return router
