from datetime import datetime, timezone

import fitz

from app.processing.documents import DocumentProcessor, extract_question_answers, split_questions
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def test_text_pdf_creates_candidate_with_page_evidence(tmp_path):
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "1. What is RAG?\n2. How do agents call tools?")
    content = pdf.tobytes()
    pdf.close()
    repo = QuestionRepository(tmp_path / "bank.db")
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: "")

    result = processor.ingest_upload("notes.pdf", content, "application/pdf")

    assert result["candidate_count"] == 2
    candidates = repo.list_candidates()
    assert {item["evidence_location"] for item in candidates} == {"page 1"}
    assert all(item["evidence_asset_sha256"] == result["sha256"] for item in candidates)


def test_image_uses_ocr_and_preserves_raw_text(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    processor = DocumentProcessor(
        repo, MediaStore(tmp_path / "media"), ocr=lambda _: "1. 什么是 RAG？\n2. 如何评估 RAG？"
    )

    result = processor.ingest_upload("questions.png", b"image bytes", "image/png")

    assert result["candidate_count"] == 2
    assert {item["ocr_text"] for item in repo.list_candidates()} == {"1. 什么是 RAG？\n2. 如何评估 RAG？"}


def test_same_upload_is_idempotent(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), ocr=lambda _: "What is RAG?")

    first = processor.ingest_upload("a.png", b"same bytes", "image/png")
    second = processor.ingest_upload("b.png", b"same bytes", "image/png")

    assert first["sha256"] == second["sha256"]
    assert first["candidate_count"] == 1
    assert second["candidate_count"] == 0
    assert second["skipped_count"] == 1
    assert len(repo.list_candidates()) == 1


def test_social_post_ocr_creates_source_linked_candidate(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    asset = store.save(b"image bytes", "image/png")
    processor = DocumentProcessor(repo, store, ocr=lambda _: "1. Agent 如何调用工具？")
    post = SourcePost(
        platform="xhs",
        source_id="abc123",
        canonical_url="https://www.xiaohongshu.com/explore/abc123",
        title="Agent 面试题",
        body_text="图片里有题目",
        fetched_at=datetime.now(timezone.utc),
        assets=[asset],
    )

    result = processor.ingest_post(post)

    assert result["candidate_count"] == 1
    candidate = repo.list_candidates()[0]
    assert candidate["source_url"] == post.canonical_url
    assert candidate["evidence_asset_sha256"] == asset.sha256


def test_same_question_in_caption_and_image_keeps_image_evidence(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    asset = store.save(b"question image", "image/png")
    processor = DocumentProcessor(repo, store, ocr=lambda _: "什么是 RAG？")
    post = SourcePost(
        platform="xhs", source_id="with-image",
        body_text="什么是 RAG？", fetched_at=datetime.now(timezone.utc),
        assets=[asset],
    )

    result = processor.ingest_post(post)

    assert result["candidate_count"] == 1
    candidate = repo.list_candidates()[0]
    assert candidate["evidence_asset_sha256"] == asset.sha256
    assert candidate["evidence_location"] == "image 1"
    assert candidate["ocr_text"] == "什么是 RAG？"


def test_extracts_question_embedded_in_social_caption():
    caption = "真题6。# 面试原题你认为 AI Agent 目前面临哪些问题？ # 产品经理面试标准答题思路"

    assert split_questions(caption) == ["你认为 AI Agent 目前面临哪些问题？"]


def test_long_social_answer_does_not_become_question_text():
    caption = (
        "真题6。# 面试原题你认为 AI Agent 目前面临哪些问题？ "
        + "# 产品经理面试标准答题思路。Agent 的可靠性、成本和评测仍有挑战。" * 12
        + "需要我把思路精简成一分钟版本吗？"
    )

    assert split_questions(caption) == ["你认为 AI Agent 目前面临哪些问题？"]


def test_long_answer_paragraph_with_followup_is_not_a_new_question():
    text = "Agent 的规划与执行存在困难。" * 20 + "需要我再解释一次吗？"

    assert split_questions(text) == []


def test_markdown_difficulty_marker_and_number_are_removed_from_question():
    text = "- 🟢 355. 什么是 Google ADK？\n- 🔴 354. AutoGPT 如何自主决策？"

    assert split_questions(text) == ["什么是 Google ADK？", "AutoGPT 如何自主决策？"]


def test_markdown_question_link_does_not_include_urls_or_social_link():
    text = (
        "- 🟡 36. [Agent 执行过程中，用户插话怎么处理？]"
        "(https://example.com/answer) · [抖音](https://www.douyin.com/video/123)"
    )

    assert split_questions(text) == ["Agent 执行过程中，用户插话怎么处理？"]

    with_two_links = text + " · [B站](https://www.bilibili.com/video/abc)"
    assert split_questions(with_two_links) == ["Agent 执行过程中，用户插话怎么处理？"]


def test_readme_navigation_and_setup_instructions_are_not_interview_questions():
    text = (
        "📌 这是什么？\n🎯 你学完能收获什么？\n"
        "**配置 API Key** - 请查看 [申请密钥](guide.md#如何申请-key？) 并填写 `.env`"
    )

    assert split_questions(text) == []


def test_numbered_interview_prompts_can_lack_question_marks():
    text = "1. 请介绍一下 RAG\n2. 如何优化召回率？\n3. 什么是 MCP"

    assert split_questions(text) == [
        "请介绍一下 RAG", "如何优化召回率？", "什么是 MCP",
    ]


def test_wrapped_numbered_ocr_questions_keep_the_whole_prompt():
    text = (
        "6.为什么要加Reranker重排？直接拿向量检\n"
        "索出来的结果给模型会有什么问题？\n"
        "7.文档切片的时候为什么要有Overlap？它主\n"
        "要解决什么问题？\n"
        "8.在工程和Prompt设计上，有哪些常用的手\n"
        "段可以防止大模型在回答时产生幻觉？\n"
        "9.讲一下ReAct的原理，它跟单轮问答最本\n"
        "质的区别在哪？\n"
        "10.怎么保证大模型每次都能稳定输出JSON\n"
        "格式来调工具？如果输出的JSON格式不\n"
        "对，你在代码里怎么兜底？"
    )

    assert split_questions(text) == [
        "为什么要加Reranker重排？直接拿向量检索出来的结果给模型会有什么问题？",
        "文档切片的时候为什么要有Overlap？它主要解决什么问题？",
        "在工程和Prompt设计上，有哪些常用的手段可以防止大模型在回答时产生幻觉？",
        "讲一下ReAct的原理，它跟单轮问答最本质的区别在哪？",
        "怎么保证大模型每次都能稳定输出JSON格式来调工具？如果输出的JSON格式不对，你在代码里怎么兜底？",
    ]


def test_wrapped_numbered_question_does_not_absorb_source_answer():
    assert extract_question_answers(
        "1.为什么要加Reranker重排？直接拿向量检\n"
        "索出来的结果给模型会有什么问题？\n"
        "答案：重排可以提高相关性。\n"
        "2.什么是 MCP？"
    ) == [
        ("为什么要加Reranker重排？直接拿向量检索出来的结果给模型会有什么问题？", "重排可以提高相关性。"),
        ("什么是 MCP？", None),
    ]


def test_wrapped_unnumbered_ocr_questions_do_not_become_fragments():
    text = (
        "怎么保证表格不被切碎导致模型看不懂？你\n"
        "的多模态检索里，图片向量和文本向量混合\n"
        "之后，你是怎么给两路检索分配权重的？用\n"
        "Ragas评估的时候，怎么测幻觉？\n"
        "怎么把这两部分记忆喂给大模型？讲一下\n"
        "MCP在这个项目里具体解决了什么问题？不\n"
        "用它的话你怎么去实现工具调用？"
    )

    assert split_questions(text) == [
        "怎么保证表格不被切碎导致模型看不懂？",
        "你的多模态检索里，图片向量和文本向量混合之后，你是怎么给两路检索分配权重的？",
        "用Ragas评估的时候，怎么测幻觉？",
        "怎么把这两部分记忆喂给大模型？",
        "讲一下MCP在这个项目里具体解决了什么问题？",
        "不用它的话你怎么去实现工具调用？",
    ]


def test_post_preserves_explicit_answer_and_drafts_only_unanswered_question(tmp_path):
    class Model:
        prompts = []

        def answer(self, prompt):
            self.prompts.append(prompt)
            return "AI draft"

    repo = QuestionRepository(tmp_path / "bank.db")
    model = Model()
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=model)
    post = SourcePost(
        platform="nowcoder", source_id="qa-post",
        body_text="1. 什么是 RAG？\n答案：检索增强生成。\n2. 什么是 MCP？",
        fetched_at=datetime.now(timezone.utc),
    )

    result = processor.ingest_post(post)
    candidates = {item["original_text"]: item for item in repo.list_candidates()}

    assert result["candidate_count"] == 2
    assert candidates["什么是 RAG？"]["source_answer"] == "检索增强生成。"
    assert candidates["什么是 RAG？"]["answer_status"] == "source_original"
    assert candidates["什么是 MCP？"]["answer_draft"] is None
    assert model.prompts == []

    processor.enrich_candidates(result["candidate_ids"])

    candidates = {item["original_text"]: item for item in repo.list_candidates()}
    assert candidates["什么是 MCP？"]["answer_draft"] == "AI draft"
    assert candidates["什么是 MCP？"]["answer_status"] == "ai_draft"
    assert len(model.prompts) == 1
    assert "什么是 MCP？" in model.prompts[0]


def test_candidate_answer_prompt_does_not_follow_other_questions_in_long_post(tmp_path):
    class Model:
        prompt = ""

        def answer(self, prompt):
            self.prompt = prompt
            return "简短答案"

    repo = QuestionRepository(tmp_path / "bank.db")
    model = Model()
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=model)
    post = SourcePost(
        platform="nowcoder", source_id="prompt-long-post",
        body_text="为什么负载因子是 0.75？\n建议：工作中会使用 HashMap。\n参考答案：B+ 树。",
        fetched_at=datetime.now(timezone.utc),
    )
    candidate_id = repo.add_candidate(post, "为什么负载因子是 0.75？")

    processor.enrich_candidates([candidate_id])

    assert "只回答当前这一道题" in model.prompt
    assert "为什么负载因子是 0.75？" in model.prompt
    assert "简洁易懂" in model.prompt
    assert "300 字以内" in model.prompt


def test_enrich_pending_candidates_generates_all_unanswered_questions(tmp_path):
    class Model:
        calls = []

        def answer(self, prompt):
            self.calls.append(prompt)
            return "简短答案"

    repo = QuestionRepository(tmp_path / "bank.db")
    model = Model()
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=model)
    post = SourcePost(
        platform="nowcoder", source_id="pending-batch", body_text="",
        fetched_at=datetime.now(timezone.utc),
    )
    first = repo.add_candidate(post, "什么是 RAG？")
    second = repo.add_candidate(post, "什么是 MCP？")
    answered = repo.add_candidate(post, "什么是 Agent？", source_answer="已有答案")

    processor.enrich_pending_candidates()

    assert len(model.calls) == 2
    assert repo.get_candidate(first)["answer_status"] == "ai_draft"
    assert repo.get_candidate(second)["answer_status"] == "ai_draft"
    assert repo.get_candidate(answered)["answer_status"] == "source_original"


def test_enrich_pending_candidates_continues_after_unexpected_model_error(tmp_path):
    class Model:
        calls = 0

        def answer(self, prompt):
            self.calls += 1
            if self.calls == 1:
                raise ValueError("malformed model response")
            return "简短答案"

    repo = QuestionRepository(tmp_path / "bank.db")
    model = Model()
    processor = DocumentProcessor(repo, MediaStore(tmp_path / "media"), model=model)
    post = SourcePost(
        platform="nowcoder", source_id="pending-error", body_text="",
        fetched_at=datetime.now(timezone.utc),
    )
    first = repo.add_candidate(post, "什么是 RAG？")
    second = repo.add_candidate(post, "什么是 MCP？")

    processor.enrich_pending_candidates()

    results = [repo.get_candidate(candidate_id) for candidate_id in (first, second)]
    assert sum(result["answer_error"] == "malformed model response" for result in results) == 1
    assert sum(result["answer_draft"] == "简短答案" for result in results) == 1


def test_ocr_answer_is_linked_to_its_image_and_failed_draft_keeps_candidate(tmp_path):
    class FailingModel:
        def answer(self, prompt):
            raise RuntimeError("Model API rate limit (429)")

    repo = QuestionRepository(tmp_path / "bank.db")
    processor = DocumentProcessor(
        repo, MediaStore(tmp_path / "media"),
        ocr=lambda _: "1. 什么是 RAG？\n答：检索增强生成。\n2. 什么是 MCP？",
        model=FailingModel(),
    )

    result = processor.ingest_upload("notes.png", b"image bytes", "image/png")
    processor.enrich_candidates(result["candidate_ids"])
    candidates = {item["original_text"]: item for item in repo.list_candidates()}

    assert result["candidate_count"] == 2
    assert candidates["什么是 RAG？"]["source_answer"] == "检索增强生成。"
    assert candidates["什么是 RAG？"]["evidence_location"] == "image 1"
    assert candidates["什么是 MCP？"]["answer_error"] == "Model API rate limit (429)"
    assert candidates["什么是 MCP？"]["status"] == "pending"


def test_answer_sentence_ending_in_question_mark_is_not_a_new_question():
    pairs = extract_question_answers("什么是 RAG？\n答案：可以先检索吗？")

    assert pairs == [("什么是 RAG？", "可以先检索吗？")]


def test_orphan_answer_marker_does_not_create_a_question():
    assert extract_question_answers("答案：可以先检索吗？") == []


def test_answer_followed_by_explanation_keeps_both_sections():
    pairs = extract_question_answers("什么是 RAG？\n答案：检索增强生成。\n解析：先检索，再生成。")

    assert pairs == [("什么是 RAG？", "检索增强生成。\n解析：先检索，再生成。")]


def test_question_inside_explicit_answer_remains_answer_text():
    text = "什么是 RAG？\n答案：先检索文档。\n为什么要检索？\n因为它提供上下文。"

    assert extract_question_answers(text) == [
        ("什么是 RAG？", "先检索文档。\n为什么要检索？\n因为它提供上下文。")
    ]


def test_two_unnumbered_explicit_question_answer_pairs_stay_separate():
    text = "什么是 RAG？\n答案：检索增强生成。\n什么是 MCP？\n\n答案：模型上下文协议。"

    assert extract_question_answers(text) == [
        ("什么是 RAG？", "检索增强生成。"),
        ("什么是 MCP？", "模型上下文协议。"),
    ]


def test_final_unnumbered_question_after_an_answer_is_not_swallowed():
    assert extract_question_answers("什么是 RAG？\n答案：检索增强生成。\n什么是 MCP？") == [
        ("什么是 RAG？", "检索增强生成。"),
        ("什么是 MCP？", None),
    ]


def test_numbered_question_starts_new_pair_after_explicit_answer():
    text = "1. 什么是 RAG？\n答案：检索增强生成。\n2. 什么是 MCP？"

    assert extract_question_answers(text) == [
        ("什么是 RAG？", "检索增强生成。"),
        ("什么是 MCP？", None),
    ]


def test_distant_answer_marker_is_not_attached_to_previous_unanswered_question():
    text = (
        "HashMap 线程安全吗？\n"
        "如何保证线程安全？\n"
        "为什么负载因子是 0.75？\n"
        "建议：工作中会大量使用 HashMap。\n"
        "2. JVM 内存模型与 GC 算法\n"
        "参考答案：\n"
        "B+ 树特点：非叶子节点只存索引。"
    )

    pairs = extract_question_answers(text)

    assert pairs == [
        ("HashMap 线程安全吗？", None),
        ("如何保证线程安全？", None),
        ("为什么负载因子是 0.75？", None),
    ]


def test_markdown_heading_and_bold_answer_are_paired():
    assert extract_question_answers("### 什么是 RAG？\n**答案：** 检索增强生成。") == [
        ("什么是 RAG？", "检索增强生成。")
    ]


def test_adjacent_post_images_pair_question_and_answer_without_model_call(tmp_path):
    class NeverCallModel:
        def answer(self, prompt):
            raise AssertionError("Source answer must win")

    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    first = store.save(b"question image", "image/png")
    second = store.save(b"answer image", "image/png")
    processor = DocumentProcessor(
        repo, store,
        ocr=lambda data: "什么是 RAG？" if data == b"question image" else "答案：检索增强生成。",
        model=NeverCallModel(),
    )
    post = SourcePost(
        platform="xhs", source_id="cross-image", body_text="",
        fetched_at=datetime.now(timezone.utc), assets=[first, second],
    )

    result = processor.ingest_post(post)
    candidate = repo.list_candidates()[0]

    assert result["candidate_count"] == 1
    assert candidate["source_answer"] == "检索增强生成。"
    assert candidate["evidence_location"] == "image 1-image 2"
    assert candidate["evidence_asset_sha256"] == first.sha256
    assert candidate["answer_evidence_asset_sha256"] == second.sha256
    assert "答案：检索增强生成。" in candidate["ocr_text"]
    assert candidate["evidence_confidence"] == "low"
    question_id = repo.approve(candidate["id"], "RAG", [])
    assert repo.get_question(question_id)["sources"][0]["answer_evidence_asset_sha256"] == second.sha256


def test_adjacent_pdf_pages_pair_question_and_answer_without_model_call(tmp_path):
    class NeverCallModel:
        def answer(self, prompt):
            raise AssertionError("Source answer must win")

    pdf = fitz.open()
    pdf.new_page()
    pdf.new_page()
    content = pdf.tobytes()
    pdf.close()
    texts = iter(["什么是 RAG？", "答案：检索增强生成。"])
    repo = QuestionRepository(tmp_path / "bank.db")
    processor = DocumentProcessor(
        repo, MediaStore(tmp_path / "media"), ocr=lambda _: next(texts), model=NeverCallModel(),
    )

    result = processor.ingest_upload("cross-page.pdf", content, "application/pdf")
    candidate = repo.list_candidates()[0]

    assert result["candidate_count"] == 1
    assert candidate["source_answer"] == "检索增强生成。"
    assert candidate["evidence_location"] == "page 1-page 2"
    assert candidate["answer_evidence_asset_sha256"] == result["sha256"]
    assert candidate["evidence_confidence"] == "low"


def test_cross_image_answer_waits_for_review_instead_of_auto_publication(tmp_path):
    from app.processing.publication import AutoPublicationService

    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    first = store.save(b"question image", "image/png")
    second = store.save(b"answer image", "image/png")
    processor = DocumentProcessor(
        repo, store,
        ocr=lambda data: "什么是 RAG？" if data == b"question image" else "答案：检索增强生成。",
    )
    post = SourcePost(platform="xhs", source_id="review-pair", body_text="",
                      fetched_at=datetime.now(timezone.utc), assets=[first, second])
    candidate_id = processor.ingest_post(post)["candidate_ids"][0]

    result = AutoPublicationService(repo, processor).publish_candidates([candidate_id])

    assert result["skipped"] == 1
    assert repo.get_candidate(candidate_id)["status"] == "pending"
    assert repo.list_questions() == []


def test_web_zero_width_formatting_is_removed_from_question():
    questions = extract_question_answers("FastAPI 基础 \u200b问题：FastAPI 的作用是什么？")

    assert questions == [("FastAPI 基础 问题：FastAPI 的作用是什么？", None)]
