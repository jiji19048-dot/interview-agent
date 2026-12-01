"""Framework-independent public execution facts, shared by live and history APIs."""


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def execution_result(task):
    summary, plan = task.get("summary") or {}, task.get("plan") or {}
    status = task.get("status", "needs_attention")
    total, target = _count(summary.get("new_questions")), _count(plan.get("limit"))
    source_answers = _count(summary.get("source_answers"))
    kind='knowledge_scan' if summary.get('knowledge_engine') or 'scanned' in summary else 'collection'
    reached = target > 0 and total >= target
    if plan.get("require_source_answer"):
        reached = reached and source_answers >= total
    if kind=='knowledge_scan':
        reached=status=='completed' and not summary.get('truncated') and not summary.get('failed')
    code = summary.get("control_error")
    lifecycle = {"completed": "finished", "needs_attention": "paused",
                 "awaiting_approval": "awaiting_confirmation"}.get(status, status)
    if code == "WRITE_RECONCILIATION_REQUIRED" and status!="cancelled":
        lifecycle = "needs_reconciliation"
    if status in {"awaiting_approval", "queued"}:
        outcome = "pending"
    elif status == "running":
        outcome = "in_progress"
    elif status == "cancelled":
        outcome = "cancelled"
    elif status == "completed" and reached:
        outcome = "target_reached"
    elif total:
        outcome = "partial"
    elif status == "failed" or summary.get("outcome") == "source_failed":
        outcome = "source_failed"
    else:
        outcome = "no_results"
    return {
        "operation_kind":kind,
        "scanned":_count(summary.get('scanned')),
        "task_id": task["id"], "task_revision": task["version"],
        "execution_status": lifecycle, "outcome": outcome,
        "target": target, "target_reached": reached, "new_questions": total,
        "source_answers": source_answers, "ai_answers": _count(summary.get("ai_answers")),
        **{key:_count(summary.get(key)) for key in ('candidate_count','unrelated_count','quality_rejected_count','duplicate_count','pending_count')},
        "reviewed_answers": _count(summary.get("reviewed_answers")),
        "missing_answers": _count(summary.get("missing_answers")),
        "question_ids": summary.get("question_ids") or [],
        "control_error": code, "reason": summary.get("reason"),
        "reconciliation_required":code=="WRITE_RECONCILIATION_REQUIRED",
        "accounting": summary.get("accounting", "legacy_evidence"),
    }
