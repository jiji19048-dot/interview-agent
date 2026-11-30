from app.processing.quality import _topic_result


def test_fastapi_collection_does_not_spend_reviews_on_llm_topics():
    for question in ['大模型是怎么训练出来的？','Function Call 是怎么训练的？','A2A 了解吗？']:
        assert _topic_result(question,'FastAPI')=='unrelated'
    for question in ['ASGI 为什么适合异步？','Pydantic 怎么校验请求？','依赖注入怎么实现？']:
        assert _topic_result(question,'FastAPI')=='related'


def test_budget_recommendation_is_bounded_and_explains_stage_limits():
    from app.agent.runtime.budget_policy import recommend_budget
    small=recommend_budget({'limit':1,'sources':['web'],'require_source_answer':True})
    large=recommend_budget({'limit':20,'sources':['web','github'],'require_source_answer':False})
    assert 0<small['model_calls']<large['model_calls']<=100
    assert large['stage_model_calls']['governance']<large['model_calls']
    assert large['tool_calls']==5
    assert large['answer_generation']=='after_admission'


def test_revised_scope_shows_existing_budget_instead_of_granting_new_default(tmp_path):
    from app.main import create_app
    from app.agent.schemas import TaskPlan
    from test_pause_resume_flow import paused
    app=create_app(tmp_path);tasks,executor,task,session,run=paused(app,exhausted=True)
    budget_before=executor.execution_control.inspect(task['id'])['budget']
    revised=tasks.revise_task(task['id'],'采集更多 Redis',TaskPlan(topic='Redis',query='Redis',limit=20,sources=['web']))
    assert revised['execution_budget']['model_calls']==1
    assert revised['execution_budget']['used_model_calls']==1
    assert revised['execution_budget']['budget_carried_forward']
    assert executor.execution_control.inspect(task['id'])['budget']==budget_before
