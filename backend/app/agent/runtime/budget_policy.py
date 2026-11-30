"""Host-owned bounded budgets; generated answers use a separate admission step."""
POLICY='collection-budget-v2'


def recommend_budget(plan):
    count=max(1,min(int(plan.get('limit',10)),50))
    models=min(80,max(12,4+2*count))
    return {'policy':POLICY,'model_calls':models,'tool_calls':5,
            'stage_model_calls':{'governance':models-2},
            'source_review_calls':min(10,max(3,(count+1)//2)),
            'answer_generation':'after_admission'}
