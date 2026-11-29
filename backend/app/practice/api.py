from fastapi import APIRouter, HTTPException, Query

from app.practice.schemas import Selection, Submission, Reflection, ReviewSelection, Dispute, DisputeResolution


def practice_router(service):
    router=APIRouter(prefix='/api/practice',tags=['practice'])

    operations={'summary':'practice.summary','review_report':'practice.review','list_sessions':'practice.list',
        'create_review_session':'practice.create_review','create_session':'practice.create',
        'get_session':'practice.get','reveal':'practice.reveal','submit':'practice.submit',
        'reflect':'practice.reflect','evaluate':'practice.evaluate','dispute':'practice.dispute'}
    def invoke(function,*args,**kwargs):
        from app.agent.runtime.learning_groupchat import invoke_learning
        try:return invoke_learning(service,operations[function.__name__],function,*args,**kwargs)
        except LookupError as exc:raise HTTPException(404,str(exc)) from exc
        except ValueError as exc:raise HTTPException(409,str(exc)) from exc

    @router.get('/summary')
    def summary():return invoke(service.summary)

    @router.get('/review')
    def review():return invoke(service.review_report)

    @router.post('/review/sessions')
    def create_review(selection: ReviewSelection):
        result=invoke(service.create_review_session,selection.model_dump())
        if result is None:raise HTTPException(409,'当前没有符合条件的到期复习题；可以先完成作答、自评，或开始普通练习')
        return result

    @router.get('/sessions')
    def sessions(limit: int=Query(default=20,ge=1,le=50)):return invoke(service.list_sessions,limit)

    @router.post('/sessions')
    def create(selection: Selection):
        result=invoke(service.create_session,selection.model_dump())
        if result is None:raise HTTPException(409,'当前范围没有可练习题目，请更换筛选条件，或取消“仅有参考答案”')
        return result

    @router.get('/sessions/{session_id}')
    def session(session_id: str):return invoke(service.get_session,session_id)

    @router.post('/sessions/{session_id}/items/{item_id}/reveal')
    def reveal(session_id: str,item_id: str):return invoke(service.reveal,session_id,item_id)

    @router.post('/sessions/{session_id}/items/{item_id}/submit')
    def submit(session_id: str,item_id: str,data: Submission):
        return invoke(service.submit,session_id,item_id,data.answer,data.give_up)

    @router.patch('/attempts/{attempt_id}/reflection')
    def reflect(attempt_id: str,data: Reflection):return invoke(service.reflect,attempt_id,data.self_assessment)

    @router.post('/attempts/{attempt_id}/evaluate')
    def evaluate(attempt_id: str):return invoke(service.evaluate,attempt_id)

    @router.post('/attempts/{attempt_id}/dispute')
    def dispute(attempt_id: str, data: Dispute):
        return invoke(service.dispute, attempt_id, data.reason)

    @router.get('/disputes/{handoff_id}')
    def dispute_status(handoff_id: str):
        return invoke(service.dispute_status, handoff_id)

    @router.post('/disputes/{handoff_id}/resolution')
    def resolution(handoff_id: str, data: DisputeResolution):
        return invoke(service.prepare_dispute_resolution, handoff_id, data.answer, data.request_id)

    return router
