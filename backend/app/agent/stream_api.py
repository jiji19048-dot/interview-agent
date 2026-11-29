from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.event_store import AgentEventBroker, AgentEventStore, sse_event


class MessageRequest(BaseModel):
    mode: str
    content: str = Field(min_length=1)
    task_id: int | None = None
    request_id: str = Field(default_factory=lambda:uuid4().hex,min_length=1,max_length=120)


class ApproveRequest(BaseModel):
    version: int = Field(ge=1)
    request_id: str = Field(default_factory=lambda:uuid4().hex,min_length=1,max_length=120)


def stream_router(repository, service, executor):
    router=APIRouter()
    store=getattr(service,'event_store',None) or AgentEventStore(repository)
    broker=AgentEventBroker(store)
    service.event_store=store

    def response(operation, conversation_id):
        async def events():
            async for event in broker.subscribe(conversation_id,operation['id']):
                yield sse_event(event)
        return StreamingResponse(events(),media_type='text/event-stream',headers={
            'Cache-Control':'no-cache','X-Accel-Buffering':'no','X-Operation-ID':operation['id']})

    @router.post('/api/agent/conversations/{conversation_id}/messages/stream')
    async def send(conversation_id:int,data:MessageRequest):
        async def action(sink):
            result=await service.send(conversation_id,data.mode,data.content,data.task_id,sink)
            messages=repository.list_messages(conversation_id)
            message=next((m for m in reversed(messages) if m['role']=='assistant' and m['mode']!='summary'),None)
            if message:result={**result,'message_id':message['id'],'content':message['content']}
            return result
        try:
            operation=broker.start(conversation_id,'message:'+data.request_id,data.model_dump(exclude={'request_id'}),action)
        except ValueError as error:
            raise HTTPException(409,str(error)) from error
        return response(operation,conversation_id)

    @router.post('/api/agent/tasks/{task_id}/approve/stream')
    async def approve(task_id:int,data:ApproveRequest):
        task=repository.get_task(task_id)
        if task is None:raise HTTPException(404,'Task does not exist')
        async def action(sink):
            approved=executor.user_proxy.approve_task(task_id,data.version)
            if approved['plan']['schedule']!='once':repository.ensure_schedule(task_id)
            await sink('task_approved',approved)
            result=await service.execute_approved_task(task_id,sink)
            result=result or repository.get_task(task_id) or {}
            status=result.get('status','needs_attention')
            await sink('task_completed' if status=='completed' else 'task_stopped',result)
            return {'mode':'task_execute','task_id':task_id,'status':status,'summary':result.get('summary') or {}}
        try:
            operation=broker.start(task['conversation_id'],'approve:'+data.request_id,
                {'mode':'task_execute','task_id':task_id,'version':data.version},action)
        except ValueError as error:
            raise HTTPException(409,str(error)) from error
        return response(operation,task['conversation_id'])

    @router.get('/api/agent/conversations/{conversation_id}/events')
    def history(conversation_id:int,after:int=Query(default=0,ge=0)):
        if repository.get_conversation(conversation_id) is None:raise HTTPException(404,'Conversation does not exist')
        events=store.events(conversation_id,after)
        return {'events':events,'cursor':events[-1]['seq'] if events else after}

    @router.get('/api/agent/tasks/{task_id}/questions')
    def task_questions(task_id:int):
        task=repository.get_task(task_id)
        if task is None:raise HTTPException(404,'Task does not exist')
        facts=executor.questions.publication_summary(task_id,task['version'])
        questions=[]
        for qid in facts['question_ids']:
            question=executor.questions.get_question(qid)
            if question is not None:questions.append(question)
        return {'questions':questions,'question_ids':facts['question_ids'],'accounting':'committed_receipts'}

    @router.get('/api/agent/conversations/{conversation_id}/events/stream')
    async def subscribe(conversation_id:int,operation_id:str,after:int=Query(default=0,ge=0)):
        if repository.get_conversation(conversation_id) is None:raise HTTPException(404,'Conversation does not exist')
        operation=store.operation(operation_id)
        if operation is None or operation['conversation_id']!=conversation_id:raise HTTPException(404,'Operation does not exist')
        async def events():
            async for event in broker.subscribe(conversation_id,operation_id,after):yield sse_event(event)
        return StreamingResponse(events(),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})

    return router,broker
