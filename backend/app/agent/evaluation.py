from datetime import date, datetime, timedelta, timezone

from app.questions.repository import QuestionRepository


class SourceEvaluator:
    def __init__(self, repository: QuestionRepository, *, use_questions: bool = True):
        self.repository = repository
        self.use_questions = use_questions

    def report(self, source: dict) -> dict:
        recent = self.repository.recent_source_runs(source["id"])
        off_topic = sum(run["off_topic_count"] for run in recent)
        topic_checked = sum(run["topic_checked_count"] for run in recent)
        candidates = sum(run["candidate_count"] for run in recent)
        skipped = sum(run["skipped_count"] for run in recent)
        questions = sum(
            run["question_count"] if self.use_questions else run["candidate_count"]
            for run in recent
        )
        answers = sum(run["source_answer_count"] for run in recent)
        success = sum(run["status"] in {"done", "no_results", "leads_only"} for run in recent)
        now = datetime.now(timezone.utc)
        published = [datetime.fromisoformat(value) for value in self.repository.source_publication_dates(source["id"])]
        fresh = sum(
            timedelta(0) <= now - (value if value.tzinfo else value.replace(tzinfo=timezone.utc))
            <= timedelta(days=90) for value in published
        )

        def metric(numerator: int, denominator: int) -> dict:
            return {"numerator": numerator, "denominator": denominator,
                    "value": round(numerator / denominator, 4) if denominator else None}

        metrics = {
            "access_success": metric(success, len(recent)),
            "topic_relevance": metric(topic_checked - off_topic, topic_checked),
            "new_question_yield": metric(questions, candidates + skipped),
            "duplicate_rate": metric(skipped, candidates + skipped),
            "source_answer_coverage": metric(answers, candidates),
            "content_freshness": metric(fresh, len(published)),
        }
        feedback = self.repository.source_feedback_counts(source["id"])
        adjustment = min(15, 5 * feedback.get("good_question", 0)) - min(
            60, 25 * feedback.get("irrelevant_question", 0) + 20 * feedback.get("poor_answer", 0)
        )
        weighted_score = (
            25 * (metrics["access_success"]["value"] or 0)
            + 20 * (metrics["topic_relevance"]["value"] or 0)
            + 30 * (metrics["new_question_yield"]["value"] or 0)
            + 15 * (metrics["source_answer_coverage"]["value"] or 0)
            + 10 * (metrics["content_freshness"]["value"] or 0)
        )
        available_weight = (70 + 20 * (metrics["topic_relevance"]["value"] is not None)
                            + 10 * (metrics["content_freshness"]["value"] is not None))
        score = round(weighted_score * 100 / available_weight + adjustment) if recent else None
        score = max(0, min(100, score)) if score is not None else None
        displayed_score = (
            source["quality_score"] if source["source_type"] == "agent_page"
            or (recent and recent[0]["status"] in {"blocked", "login_required"})
            else score if score is not None else source["quality_score"]
        )
        return {
            "id": source["id"], "platform": source["platform"],
            "name": source["display_name"] or source["keywords"],
            "score": displayed_score,
            "measured_score": score,
            "override": source["quality_override"],
            "effective_score": source["quality_override"] if source["quality_override"] is not None else displayed_score,
            "archived": bool(source["archived"]),
            "metrics": metrics, "feedback": feedback, "recent_runs": len(recent),
            "feedback_adjustment": adjustment,
            "cooldown_until": source["cooldown_until"],
        }

    def evaluate(self, source: dict, run: dict) -> None:
        source_id = source["id"]
        feedback = self.repository.source_feedback_counts(source_id)
        feedback_adjustment = min(15, 5 * feedback.get("good_question", 0)) - min(
            60, 25 * feedback.get("irrelevant_question", 0) + 20 * feedback.get("poor_answer", 0)
        )
        if source["source_type"] == "agent_page":
            count = run["question_count"] if self.use_questions else run["candidate_count"]
            extracted = run["candidate_count"] + run["skipped_count"]
            score = min(100, round(
                20 + 50 * count / max(extracted, 1)
                + 20 * run["source_answer_count"] / max(run["candidate_count"], 1)
                + min(10, count * 2)
            )) if count else 0
            score = max(0, min(100, score + feedback_adjustment))
            reason = (
                f"已采集 {count} 道新题，页面来源归档，避免重复采集"
                if count else f"{run['status']}：没有有效新题，页面来源归档"
            )
            if feedback_adjustment:
                reason += f"；用户反馈调整 {feedback_adjustment:+d} 分"
            self.repository.assess_source(source_id, score, archived_reason=reason)
            self.repository.record_agent_decision(source_id, "evaluated", reason, score=score)
            self.repository.record_agent_decision(source_id, "archived", reason, score=score)
            return

        if run["status"] in {"blocked", "login_required"}:
            days = 7 if run["status"] == "login_required" else 3
            resume = (date.fromisoformat(run["local_date"]) + timedelta(days=days)).isoformat()
            reason = f"{run['status']}：暂停自动采集至 {resume}；可手动重试"
            self.repository.assess_source(source_id, 0, cooldown_until=resume)
            self.repository.record_agent_decision(source_id, "cooldown", reason, score=0)
            return

        report = self.report(source)
        recent = self.repository.recent_source_runs(source_id)
        score = report["measured_score"] or 0
        self.repository.assess_source(source_id, score)
        self.repository.record_agent_decision(
            source_id, "evaluated",
            f"最近 {len(recent)} 次采集：访问成功 {report['metrics']['access_success']['numerator']} 次，"
            f"主题命中 {report['metrics']['topic_relevance']['numerator']} 条，"
            f"新题 {report['metrics']['new_question_yield']['numerator']} 道，"
            f"重复跳过 {report['metrics']['duplicate_rate']['numerator']} 道，"
            f"原帖答案 {report['metrics']['source_answer_coverage']['numerator']} 道"
            + (f"；用户反馈调整 {feedback_adjustment:+d} 分" if feedback_adjustment else ""),
            score=score,
        )
