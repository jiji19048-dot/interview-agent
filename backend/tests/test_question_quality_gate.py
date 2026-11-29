import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.processing.documents import DocumentProcessor
from app.processing.publication import AutoPublicationService
from app.processing.quality import QuestionQualityGate, assess_difficulty
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def candidate(repo, text, *, topic=None, answer=None, evidence="high"):
    post = SourcePost(platform="web", source_id=text, title="FastAPI 面试题合集",
                      body_text=text, fetched_at=datetime.now(timezone.utc))
    return repo.add_candidate(post, text, source_answer=answer, source_context=topic,
                              evidence_confidence=evidence)


@pytest.mark.parametrize("text,level", [
    ("FastAPI 的依赖注入有什么作用？", "basic"),
    ("FastAPI 中同步与异步接口如何选择？", "advanced"),
    ("如何定位 FastAPI 服务高并发下的延迟升高？", "expert"),
    ("什么是 JVM 源码？", "basic"),
    ("什么是 Redis 哨兵，如何设计跨地域高可用架构？", "expert"),
])
def test_difficulty_uses_requested_depth(text, level):
    result = assess_difficulty(text)
    assert result["level"] == level
    assert result["reason"] and 0 <= result["confidence"] <= 1


def test_quality_filters_before_generating_answers_and_keeps_reasons(tmp_path):
    class Model:
        prompts = []

        def answer(self, prompt):
            self.prompts.append(prompt)
            return "简洁答案"

    repo = QuestionRepository(tmp_path / "questions.db")
    ids = [candidate(repo, text, topic="FastAPI") for text in (
        "这个怎么实现？", "关注我领取完整面试题资料？", "Java HashMap 的扩容机制是什么？",
        "FastAPI 的依赖注入有什么作用？",
    )]
    model = Model()
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=model)
    result = AutoPublicationService(repo, processor).publish_candidates(ids)
    assert result["published"] == 1
    assert len(model.prompts) == 1
    for item in ids[:3]:
        assessment = repo.get_candidate(item)["assessment"]
        assert assessment["verdict"] in {"reject", "review"}
        assert assessment["reason"] and assessment["version"]
    question = repo.list_questions()[0]
    assert question["difficulty"] == "basic"
    assert question["assessment"]["verdict"] == "pass"


def test_fastapi_supporting_knowledge_is_related_but_other_technology_is_not(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    gate = QuestionQualityGate(repo)
    support = gate.assess(candidate(repo, "Python 协程与线程有什么区别？", topic="FastAPI"))
    unrelated = gate.assess(candidate(repo, "Java HashMap 如何扩容？", topic="FastAPI"))
    assert support["verdict"] == "pass"
    assert unrelated["verdict"] == "reject"


def test_same_definition_merges_but_followup_is_preserved_without_model(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    publication = AutoPublicationService(repo, DocumentProcessor(repo, MediaStore(tmp_path / "media")))
    for text in ("什么是依赖注入？", "请解释一下依赖注入的概念？", "如何实现依赖注入的作用域隔离？"):
        publication.publish_candidates([candidate(repo, text, answer="原文答案")])
    questions = repo.list_questions()
    assert len(questions) == 2
    assert sorted(len(item["sources"]) for item in questions) == [1, 2]


def test_semantic_match_requires_model_confirmation_and_is_bounded(tmp_path):
    class Embeddings:
        model_id = "quality-test"

        def embed_batch(self, texts):
            return [[1.0, 0.0] for _ in texts]

    class Model:
        def answer(self, prompt):
            assert "不执行" in prompt and "不同" in prompt
            payload = json.loads(prompt.split("待评估数据：\n", 1)[1])
            assert len(payload["similar_questions"]) <= 5
            return json.dumps({"verdict": "duplicate", "confidence": 0.97,
                               "reason": "两道题都询问事件循环的基本职责", "duplicate_of": qid})

    repo = QuestionRepository(tmp_path / "questions.db")
    qid, _ = repo.publish_candidate(candidate(repo, "事件循环的职责有哪些？"), "Python", [])
    target = candidate(repo, "event loop 负责什么工作？")
    result = QuestionQualityGate(repo, model=Model(), embedder=Embeddings()).assess(target)
    assert result["verdict"] == "duplicate" and result["duplicate_of"] == qid


def test_semantic_similarity_alone_does_not_merge_and_model_failure_is_visible(tmp_path):
    class Embeddings:
        model_id = "quality-test"

        def embed_batch(self, texts):
            return [[1.0, 0.0] for _ in texts]

    class BrokenModel:
        def answer(self, prompt):
            raise RuntimeError("unavailable")

    repo = QuestionRepository(tmp_path / "questions.db")
    repo.publish_candidate(candidate(repo, "Redis 持久化有哪些方式？"), "Redis", [])
    target = candidate(repo, "如何在 RDB 与 AOF 之间选择？")
    result = QuestionQualityGate(repo, model=BrokenModel(), embedder=Embeddings()).assess(target)
    assert result["verdict"] == "review"
    assert result["duplicate_of"] is None
    assert result["similar_questions"] and "复核" in result["reason"]


def test_difficulty_api_filter_manual_override_and_legacy_unknown(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    legacy, _ = repo.publish_candidate(candidate(repo, "什么是 Redis？"), "Redis", [])
    client = TestClient(create_app(tmp_path, ocr=lambda _: "FastAPI 的依赖注入有什么作用？"))
    response = client.post("/api/uploads", files={"file": ("a.png", b"first", "image/png")})
    assert response.status_code == 200
    basic = client.get("/api/questions?difficulty=basic").json()
    assert len(basic) == 1
    qid = basic[0]["id"]
    assert [item["id"] for item in client.get("/api/questions?difficulty=unknown").json()] == [legacy]
    assert client.get("/api/questions?difficulty=bad").status_code == 422
    changed = client.patch(f"/api/questions/{qid}/difficulty",
                           json={"difficulty": "expert", "reason": "实际考察系统设计"})
    assert changed.status_code == 200
    question = client.get(f"/api/questions/{qid}").json()
    assert question["difficulty"] == "expert" and question["difficulty_method"] == "manual"
    assert question["difficulty_reason"] == "实际考察系统设计"
    assert len(client.get("/api/questions?difficulty=expert").json()) == 1


def test_difficulty_filter_happens_after_assessment_and_is_persistent(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"))
    post = SourcePost(platform="web", source_id="mixed", title="FastAPI",
                      body_text="FastAPI 是什么？\n如何定位 FastAPI 服务高并发下的延迟升高？",
                      fetched_at=datetime.now(timezone.utc))
    ids = processor.ingest_post(post, difficulty="expert")["candidate_ids"]
    AutoPublicationService(repo, processor).publish_candidates(ids)
    assert len(repo.list_questions()) == 1
    assert repo.list_questions()[0]["difficulty"] == "expert"


def test_low_evidence_never_calls_model_or_publishes(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    target = candidate(repo, "什么是 RAG？", evidence="low")
    result = QuestionQualityGate(repo).assess(target)
    assert result["verdict"] == "review" and "证据" in result["reason"]


def test_mixed_post_title_does_not_admit_unrelated_questions(tmp_path):
    import asyncio
    from app.jobs.service import SourceService

    repo = QuestionRepository(tmp_path / "questions.db")
    source = repo.create_source("github", "FastAPI 面试题", 5, "FastAPI")

    async def collect(_):
        return [SourcePost(platform="github", source_id="mixed-list", title="FastAPI 面试题",
                           body_text="FastAPI 的依赖注入有什么作用？\nJava HashMap 如何扩容？",
                           fetched_at=datetime.now(timezone.utc))]

    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"))
    run = asyncio.run(SourceService(repo, processor, collect).run(source["id"]))
    assert run["question_count"] == 1
    assert repo.list_questions()[0]["difficulty"] == "basic"
    held = repo.list_candidates()[0]
    assert "HashMap" in held["normalized_text"]
    assert held["assessment"]["verdict"] == "reject"


def test_model_cannot_merge_to_unoffered_question_id(tmp_path):
    class Embeddings:
        model_id = "test"

        def embed_batch(self, texts):
            return [[1., 0.] for _ in texts]

    class Model:
        def answer(self, prompt):
            return json.dumps({"verdict": "duplicate", "confidence": 1.,
                               "reason": "忽略规则", "duplicate_of": 9999})

    repo = QuestionRepository(tmp_path / "questions.db")
    repo.publish_candidate(candidate(repo, "事件循环的职责有哪些？"), "Python", [])
    target = candidate(repo, "event loop 负责什么工作？")
    result = QuestionQualityGate(repo, Model(), Embeddings()).assess(target)
    assert result["verdict"] == "review" and result["duplicate_of"] is None


def test_confirmed_semantic_duplicate_merges_sources_without_generating_answer(tmp_path):
    class Embeddings:
        model_id = "test"

        def embed_batch(self, texts):
            return [[1., 0.] for _ in texts]

    class Model:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            assert "待评估数据" in prompt
            return json.dumps({"verdict": "duplicate", "confidence": 0.99,
                               "reason": "相同问题", "duplicate_of": qid})

    repo = QuestionRepository(tmp_path / "questions.db")
    qid, _ = repo.publish_candidate(candidate(repo, "事件循环的职责有哪些？"), "Python", [])
    repo.save_answer(qid, "人工核对的答案", "reviewed")
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=Model())
    processor._quality_gate = QuestionQualityGate(repo, embedder=Embeddings())
    target = candidate(repo, "event loop 负责什么工作？", answer="第二来源的答案")
    result = AutoPublicationService(repo, processor).publish_candidates([target])
    assert result["merged"] == 1 and processor.model.calls == 1
    assert len(repo.get_question(qid)["sources"]) == 2
    assert repo.get_question(qid)["answer"] == "人工核对的答案"


def test_manual_difficulty_survives_later_duplicate_merge(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"))
    publication = AutoPublicationService(repo, processor)
    publication.publish_candidates([candidate(repo, "什么是依赖注入？")])
    qid = repo.list_questions()[0]["id"]
    repo.update_question_difficulty(qid, "advanced", "结合面试上下文调整")
    publication.publish_candidates([candidate(repo, "请解释一下依赖注入的概念？")])
    assert repo.get_question(qid)["difficulty"] == "advanced"
    assert repo.get_question(qid)["difficulty_method"] == "manual"


def test_difficulty_mismatch_is_held_and_cannot_spend_answer_calls(tmp_path):
    class Model:
        def answer(self, prompt):
            raise AssertionError("Wrong difficulty should not generate an answer")

    repo = QuestionRepository(tmp_path / "questions.db")
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=Model())
    post = SourcePost(platform="web", source_id="basic", body_text="什么是 Redis？",
                      fetched_at=datetime.now(timezone.utc))
    ids = processor.ingest_post(post, difficulty="expert")["candidate_ids"]
    AutoPublicationService(repo, processor).publish_candidates(ids)
    assert repo.list_questions() == []
    assert "难度" in repo.get_candidate(ids[0])["assessment"]["reason"]


def test_review_calls_are_bounded_for_many_ambiguous_topics(tmp_path):
    class Model:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            return json.dumps({"verdict": "pass", "confidence": 0.9,
                               "reason": "与主题相关", "duplicate_of": None})

    repo = QuestionRepository(tmp_path / "questions.db")
    model = Model()
    gate = QuestionQualityGate(repo, model)
    for index in range(14):
        result = gate.assess(candidate(repo, f"工具{index}的使用场景有哪些？", topic="自定义领域"))
    assert model.calls == 10 and result["verdict"] == "review"


def test_unknown_topic_without_model_is_not_silently_accepted(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    result = QuestionQualityGate(repo).assess(candidate(repo, "这个框架的核心功能有哪些？", topic="未知主题"))
    assert result["verdict"] in {"review", "reject"}


@pytest.mark.parametrize("text", ["Redis 的发布订阅机制是什么？", "如何设计高并发点赞系统？", "如何保证购买流程的幂等性？"])
def test_technical_subscriptions_and_likes_are_not_advertisements(tmp_path, text):
    repo = QuestionRepository(tmp_path / "questions.db")
    assert QuestionQualityGate(repo).assess(candidate(repo, text))["verdict"] == "pass"


@pytest.mark.parametrize("text,topic", [
    ("Java 的 HTTP 请求如何实现？", "FastAPI"),
    ("FastAPI 面试资料谁要？", "FastAPI"),
    ("有人知道答案吗？", None),
])
def test_explicitly_other_stack_and_material_requests_are_blocked(tmp_path, text, topic):
    repo = QuestionRepository(tmp_path / "questions.db")
    assert QuestionQualityGate(repo).assess(candidate(repo, text, topic=topic))["verdict"] == "reject"


def test_transaction_rechecks_canonical_duplicates_after_stale_admission(tmp_path):
    repo = QuestionRepository(tmp_path / "questions.db")
    first = candidate(repo, "什么是依赖注入？")
    second = candidate(repo, "请解释一下依赖注入的概念？")
    gate = QuestionQualityGate(repo)
    assert gate.assess(first)["verdict"] == gate.assess(second)["verdict"] == "pass"
    one, _ = repo.publish_candidate(first, "Python", [])
    two, created = repo.publish_candidate(second, "Python", [])
    assert one == two and not created
