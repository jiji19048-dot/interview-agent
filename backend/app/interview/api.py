from fastapi import APIRouter,HTTPException,Query
from app.interview.schemas import StartInterview,InterviewAnswer

def interview_router(service):
    router=APIRouter(prefix='/api/interviews',tags=['interviews'])
    def invoke(fn,*args):
        from app.agent.runtime.learning_groupchat import invoke_learning
        try:return invoke_learning(service,'interview.'+fn.__name__,fn,*args)
        except LookupError as e:raise HTTPException(404,str(e)) from e
        except ValueError as e:raise HTTPException(409,str(e)) from e
    @router.get('')
    def sessions(limit:int=Query(20,ge=1,le=50)):return invoke(service.list,limit)
    @router.post('')
    def start(data:StartInterview):
        result=invoke(service.start,data.model_dump())
        if result is None:raise HTTPException(409,'当前筛选没有可用题目')
        return result
    @router.get('/{session_id}')
    def get(session_id):return invoke(service.get,session_id)
    @router.get('/{session_id}/summary')
    def summary(session_id):return invoke(service.summary,session_id)
    @router.post('/{session_id}/ai-summary')
    def ai_summary(session_id):return invoke(service.ai_summary,session_id)
    @router.post('/{session_id}/items/{item_id}/followup')
    def followup(session_id,item_id):return invoke(service.followup,session_id,item_id)
    @router.post('/{session_id}/items/{item_id}/answer')
    def answer(session_id,item_id,data:InterviewAnswer):return invoke(service.answer,session_id,item_id,data.answer,data.give_up)
    @router.post('/{session_id}/finish')
    def finish(session_id):return invoke(service.finish,session_id)
    return router
