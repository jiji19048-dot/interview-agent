from datetime import datetime, timezone

import httpx
import pytest

from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.browser_import import BrowserPageImporter, _download_image, capture_browser_page, validate_feishu_url


def test_douyin_page_text_becomes_source_linked_candidate(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    importer = BrowserPageImporter(DocumentProcessor(repo, store, ocr=lambda _: ""), store)

    result = importer.ingest({
        "title": "Agent 面试题 - 抖音",
        "url": "https://www.douyin.com/note/123",
        "text": "你认为 AI Agent 目前面临哪些问题？\n这里是答案内容。",
        "images": [],
    })

    assert result["candidate_count"] == 1
    candidate = repo.list_candidates()[0]
    assert candidate["source_url"] == "https://www.douyin.com/note/123"
    assert candidate["original_text"] == "你认为 AI Agent 目前面临哪些问题？"


def test_browser_creator_capture_keeps_question_image_for_normal_ingestion(tmp_path):
    store = MediaStore(tmp_path / "media")
    post, image_errors = capture_browser_page({
        "title": "Agent 面试题", "url": "https://www.douyin.com/note/123",
        "text": "图片里有一道题", "images": [{"src": "https://p3.douyinpic.com/question.webp"}],
    }, store, ocr=lambda _: "什么是 RAG？", download=lambda _: (b"question", "image/webp"))

    assert image_errors == []
    assert post.source_id == "123"
    assert len(post.assets) == 1
    repo = QuestionRepository(tmp_path / "bank.db")
    result = DocumentProcessor(repo, store, ocr=lambda _: "什么是 RAG？").ingest_post(post)
    assert result["candidate_count"] == 1
    assert repo.list_candidates()[0]["evidence_asset_sha256"] == post.assets[0].sha256


def test_browser_capture_reuses_ocr_when_post_is_ingested(tmp_path):
    store = MediaStore(tmp_path / "media")
    calls = []

    def ocr(content):
        calls.append(content)
        return "什么是 RAG？"

    post, _ = capture_browser_page({
        "title": "RAG 面试题", "url": "https://www.douyin.com/note/456",
        "text": "", "images": [{"src": "https://p3.douyinpic.com/question.webp"}],
    }, store, ocr=ocr, download=lambda _: (b"question", "image/webp"))
    repo = QuestionRepository(tmp_path / "bank.db")
    DocumentProcessor(repo, store, ocr=ocr).ingest_post(post)

    assert calls == [b"question"]


def test_security_page_is_rejected(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    importer = BrowserPageImporter(DocumentProcessor(repo, store, ocr=lambda _: ""), store)

    result = importer.ingest({
        "title": "验证码中间页", "url": "https://www.douyin.com/note/123",
        "text": "", "images": [],
    })

    assert result["status"] == "blocked"
    assert repo.list_candidates() == []


def test_image_without_question_ocr_is_not_used_as_evidence(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    importer = BrowserPageImporter(
        DocumentProcessor(repo, store, ocr=lambda _: ""),
        store,
        download=lambda _: (b"cover bytes", "image/webp"),
    )

    result = importer.ingest({
        "title": "Agent 面试题 - 抖音", "url": "https://www.douyin.com/note/123",
        "text": "什么是 Agent？",
        "images": [{"src": "https://p3-pc-sign.douyinpic.com/cover.webp", "width": 1080, "height": 1920}],
    })

    assert result["candidate_count"] == 1
    assert repo.list_candidates()[0]["evidence_asset_sha256"] is None


def test_adjacent_answer_image_is_kept_for_source_answer_pairing(tmp_path):
    class NeverCallModel:
        def answer(self, prompt):
            raise AssertionError("Source answer must not trigger AI")

    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    importer = BrowserPageImporter(
        DocumentProcessor(
            repo, store,
            ocr=lambda data: "什么是 RAG？" if data == b"question" else "答案：检索增强生成。",
            model=NeverCallModel(),
        ),
        store,
        download=lambda url: (b"question" if url.endswith("/question.webp") else b"answer", "image/webp"),
    )

    result = importer.ingest({
        "title": "Agent 面试题", "url": "https://www.douyin.com/note/paired",
        "text": "", "images": [
            {"src": "https://p3.douyinpic.com/question.webp"},
            {"src": "https://p3.douyinpic.com/answer.webp"},
        ],
    })

    assert result["image_count"] == 2
    assert result["candidate_count"] == 1
    candidate = repo.list_candidates()[0]
    assert candidate["source_answer"] == "检索增强生成。"
    assert candidate["evidence_location"] == "image 1-image 2"
    assert candidate["answer_evidence_asset_sha256"] != candidate["evidence_asset_sha256"]


def test_unrelated_thumbnail_breaks_answer_image_adjacency(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    ocr_text = {
        b"question": "什么是 RAG？",
        b"cover": "关注账号获取更多资料",
        b"answer": "答案：检索增强生成。",
    }
    importer = BrowserPageImporter(
        DocumentProcessor(repo, store, ocr=lambda data: ocr_text[data]),
        store,
        download=lambda url: (url.rsplit("/", 1)[-1].replace(".webp", "").encode(), "image/webp"),
    )

    result = importer.ingest({
        "title": "Agent 面试题", "url": "https://www.douyin.com/note/nonadjacent",
        "text": "", "images": [
            {"src": "https://p3.douyinpic.com/question.webp"},
            {"src": "https://p3.douyinpic.com/cover.webp"},
            {"src": "https://p3.douyinpic.com/answer.webp"},
        ],
    })

    assert result["image_count"] == 1
    assert repo.list_candidates()[0]["source_answer"] is None


def test_xhs_access_restriction_page_reports_platform_reason(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")
    importer = BrowserPageImporter(DocumentProcessor(repo, store, ocr=lambda _: ""), store)

    result = importer.ingest({
        "title": "小红书", "url": "https://www.xiaohongshu.com/website-login/error?error_msg=IP%E5%AD%98%E5%9C%A8%E9%A3%8E%E9%99%A9",
        "text": "", "images": [],
    })

    assert result["status"] == "blocked"
    assert result["reason"] == "IP存在风险"
    assert repo.list_candidates() == []


def test_text_question_with_failed_image_is_partial_capture(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")

    def fail_download(url):
        raise ValueError("图片链接已过期")

    importer = BrowserPageImporter(
        DocumentProcessor(repo, store, ocr=lambda _: ""), store,
        download=fail_download,
    )
    result = importer.ingest({
        "title": "Agent 面试题", "url": "https://www.douyin.com/note/123",
        "text": "什么是 Agent？",
        "images": [{"src": "https://p3.douyinpic.com/image.webp"}],
    })

    assert result["status"] == "partial"
    assert result["candidate_count"] == 1
    assert "图片链接已过期" in result["reason"]


def test_image_only_post_reports_download_failure_as_lead(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    store = MediaStore(tmp_path / "media")

    def fail_download(url):
        raise ValueError("图片链接已过期")

    importer = BrowserPageImporter(
        DocumentProcessor(repo, store, ocr=lambda _: ""), store,
        download=fail_download,
    )
    result = importer.ingest({
        "title": "Agent 面试题", "url": "https://www.douyin.com/note/456",
        "text": "图片中有面试题", "images": [{"src": "https://p3.douyinpic.com/image.webp"}],
    })

    assert result["status"] == "lead"
    assert "图片链接已过期" in result["reason"]
    assert repo.list_candidates() == []


def test_image_redirect_cannot_leave_approved_hosts():
    requested = []

    def response(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})

    with pytest.raises(ValueError, match="approved source"):
        _download_image(
            "https://p3.douyinpic.com/image.webp",
            transport=httpx.MockTransport(response),
        )

    assert requested == ["https://p3.douyinpic.com/image.webp"]


def test_feishu_wiki_url_validation():
    validate_feishu_url("https://example.feishu.cn/wiki/example")

    with pytest.raises(ValueError, match="Feishu wiki"):
        validate_feishu_url("https://evil.example/wiki/example")
