import json
import asyncio
from datetime import datetime, timezone
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.processing.documents import extract_question_answers
from app.processing.quality import QuestionQualityGate
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def test_old_quality_policy_cache_cannot_bypass_repaired_topic_rules(tmp_path,monkeypatch):
    from app.processing import quality
    repo=QuestionRepository(tmp_path/'questions.db')
    text='JVM 堆内存如何划分？'
    cid=repo.add_candidate(SourcePost(platform='github',source_id='old-policy-cache',body_text=text,
        fetched_at=datetime.now(timezone.utc)),text,source_context='LangChain')
    with monkeypatch.context() as old:
        old.setattr(quality,'VERSION','question-quality-v1')
        cached=quality.QuestionQualityGate(repo).assess(cid)
        repo.save_candidate_assessment(cid,{**cached,'verdict':'pass','reason':'旧策略曾误判为相关'})
    assert quality.QuestionQualityGate(repo).assess(cid)['verdict']=='reject'


@pytest.mark.parametrize('text',[
    '堆砌技能：写着熟悉 Java、MySQL、Redis，面试官会问“你真的都熟悉吗？”建议：技能要分层，写上去的技能要能回答基本原理。',
    '别当“八股复读机”：面试官问“说说 HashMap 的原理？”，你机械背诵却无法结合项目，建议先理解再表达。',
    '别当“背书机器”：面试官问“说说 HashMap 的原理？”，错误回答是机械复述，正确回答应结合自己的理解和使用场景。',
])
def test_old_career_advice_with_quoted_questions_is_not_an_interview_question(tmp_path,text):
    repo=QuestionRepository(tmp_path/'questions.db')
    cid=repo.add_candidate(SourcePost(platform='github',source_id='quoted-advice',body_text=text,
        fetched_at=datetime.now(timezone.utc)),text,source_context='Java 后端')
    assert QuestionQualityGate(repo).assess(cid)['verdict']=='reject'


def test_small_collection_limit_prefers_requested_topic_before_sampling(tmp_path):
    from app.agent.executor import TaskExecutor
    from app.agent.repository import AgentRepository
    from app.agent.schemas import TaskPlan
    from app.jobs.service import SourceService
    from app.processing.documents import DocumentProcessor
    from app.processing.storage import MediaStore
    questions=QuestionRepository(tmp_path/'questions.db')
    tasks=AgentRepository(tmp_path/'questions.db')
    async def collect(config):
        return [SourcePost(platform='github',source_id='mixed-interview',
            body_text='JVM 堆内存如何划分？\n答案：划分为新生代与老年代。\n\nLangChain 如何组织工具调用？\n答案：通过工具定义与调用执行器组织工具调用。',
            fetched_at=datetime.now(timezone.utc))]
    service=SourceService(questions,DocumentProcessor(questions,MediaStore(tmp_path/'media')),collect)
    task=tasks.create_task(tasks.create_conversation()['id'],'采集1道LangChain',
        TaskPlan(topic='LangChain',query='LangChain 面试题',sources=['github'],limit=1))
    tasks.approve_task(task['id'],1)
    result=asyncio.run(TaskExecutor(tasks,questions,service).run_next())
    assert result['summary']['new_questions']==1
    assert questions.get_question(result['summary']['question_ids'][0])['title'].startswith('LangChain')


def test_numbered_advice_does_not_absorb_the_following_article_as_a_question():
    samples = json.loads((Path(__file__).parent / "fixtures/synthetic_extraction.json").read_text(encoding="utf-8"))
    pairs = extract_question_answers(samples["bad_extractions"][0]["source_body"])
    questions = [q for q, _ in pairs]
    assert not any(q.startswith(("堆砌技能", "编程习惯", "别在项目", "别当", "保持信心")) for q in questions)
    assert "为什么选择我们公司/这个岗位？" in questions
    assert "你最大的优点和缺点是什么？" in questions


@pytest.mark.parametrize("question,topic,expected", [
    ("JVM 中对象从创建到回收大致经历了哪些阶段？", "LangChain", "reject"),
    ("MySQL 联合索引在哪些情况下失效？", "LangChain", "reject"),
    ("Redis 分布式锁如何避免误删？", "LangChain", "reject"),
    ("MySQL 联合索引在哪些情况下失效？", "Java 后端", "pass"),
    ("Redis 分布式锁如何避免误删？", "Java 后端", "pass"),
    ("LangChain 中工具调用失败时如何进行重试？", "LangChain", "pass"),
    ("Memcached 没有原生分布式集群怎么实现？", "Redis", "reject"),
    ("Redis 与 Memcached 的集群方式有什么区别？", "Redis", "pass"),
])
def test_relatedness_is_per_question_and_keeps_legitimate_backend_support(tmp_path, question, topic, expected):
    repo = QuestionRepository(tmp_path / "questions.db")
    post = SourcePost(platform="web", source_id=question, title=topic+" 面试题",
                      body_text=question, fetched_at=datetime.now(timezone.utc))
    cid = repo.add_candidate(post, question, source_context=topic)
    assert QuestionQualityGate(repo).assess(cid)["verdict"] == expected


def test_review_evidence_is_centered_on_current_question_not_article_prefix(tmp_path):
    class Model:
        def answer(self, prompt):
            payload = json.loads(prompt.split("待评估数据：\n", 1)[1])
            assert "如何评估跨团队协作中的技术方案？" in payload["source_excerpt"]
            return json.dumps({"verdict": "review", "confidence": .9, "reason": "保留待核对",
                               "duplicate_of": None})
    repo = QuestionRepository(tmp_path / "questions.db")
    text = "如何评估跨团队协作中的技术方案？"
    post = SourcePost(platform="web", source_id="long-article", title="面试问答",
        body_text=("文章导言与背景说明。\n" * 200) + text + "\n答案：结合目标与约束评估。",
        fetched_at=datetime.now(timezone.utc))
    cid = repo.add_candidate(post, text, source_context="专业沟通")
    assessment = QuestionQualityGate(repo, Model()).assess(cid)
    # A swallowed AssertionError would result in confidence 0 and an unavailable reason.
    assert assessment["confidence"] == .9


def test_quality_review_does_not_swallow_budget_control(tmp_path):
    from app.agent.runtime.guards import BudgetExhausted
    class Model:
        def answer(self, prompt):
            raise BudgetExhausted('stop before request')
    repo = QuestionRepository(tmp_path / 'questions.db')
    text = '如何评估跨团队协作中的技术方案？'
    cid = repo.add_candidate(SourcePost(platform='web',source_id='budget',body_text=text,
        fetched_at=datetime.now(timezone.utc)),text,source_context='专业沟通')
    with pytest.raises(BudgetExhausted):
        QuestionQualityGate(repo, Model()).assess(cid)


def test_post_sampling_prefers_answered_body_over_its_table_of_contents(tmp_path):
    from app.processing.documents import DocumentProcessor
    from app.processing.storage import MediaStore
    repo=QuestionRepository(tmp_path/'questions.db')
    post=SourcePost(platform='web',source_id='toc',body_text='目录\n1. Redis RDB 是什么？\n2. Redis AOF 有哪些优势？\n正文\n1. Redis RDB 是什么？\n答案：RDB 通过快照保存数据。\n2. Redis AOF 有哪些优势？\n答案：AOF 以日志记录写命令。',fetched_at=datetime.now(timezone.utc))
    result=DocumentProcessor(repo,MediaStore(tmp_path/'media')).ingest_post(post,limit=1)
    assert len(result['candidate_ids'])==1
    assert repo.get_candidate(result['candidate_ids'][0])['source_answer']=='RDB 通过快照保存数据。'
