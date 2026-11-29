import asyncio
from app.agent.executor import TaskExecutor
from app.agent.repository import AgentRepository
from app.agent.runtime.execution_control import ExecutionControl
from app.agent.schemas import TaskPlan
from app.questions.repository import QuestionRepository


def test_old_runtime_is_stopped_without_importing_or_replaying_its_graph(tmp_path):
    questions=QuestionRepository(tmp_path/'questions.db');tasks=AgentRepository(tmp_path/'questions.db')
    task=tasks.create_task(tasks.create_conversation()['id'],'Redis',TaskPlan(topic='Redis',query='Redis',sources=['web']))
    control=ExecutionControl(tmp_path/'agent-runtime.sqlite')
    old=control.begin(task,'historic',runtime_kind='legacy_langgraph')
    control.finish(old,'paused',{})
    tasks.approve_task(task['id'],1)
    calls=[]
    result=asyncio.run(TaskExecutor(tasks,questions,None,search=lambda query:calls.append(query) or []).run_next())
    assert result['status']=='needs_attention'
    assert result['summary']['control_error']=='LEGACY_RECONFIRMATION_REQUIRED'
    assert calls==[]
    assert control.inspect(task['id'])['root']['runtime_kind']=='legacy_langgraph'
