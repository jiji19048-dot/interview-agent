import json

from app.processing.storage import MediaStore
from app.sources.media_crawler import read_crawl_output


def test_xhs_crawl_output_requires_downloaded_image(tmp_path):
    root = tmp_path / "crawler"
    folder = root / "data" / "xhs" / "json"
    folder.mkdir(parents=True)
    (folder / "search_contents.json").write_text(json.dumps([{
        "note_id": "abc123",
        "title": "AI Agent 面试题",
        "desc": "图中有 3 道题",
        "note_url": "https://www.xiaohongshu.com/explore/abc123?xsec_token=abc",
        "image_list": "https://img.example/1.jpg",
        "time": 1720000000000,
    }]), encoding="utf-8")
    image_dir = root / "data" / "xhs" / "images" / "abc123"
    image_dir.mkdir(parents=True)
    (image_dir / "1.jpg").write_bytes(b"downloaded image")

    captures = read_crawl_output(root, "xhs", MediaStore(tmp_path / "media"))

    assert captures[0].status == "captured"
    assert captures[0].post.source_id == "abc123"
    assert captures[0].post.assets[0].sha256
    assert captures[0].post.published_at.year == 2024


def test_douyin_image_link_without_download_is_only_a_lead(tmp_path):
    root = tmp_path / "crawler"
    folder = root / "data" / "douyin" / "json"
    folder.mkdir(parents=True)
    (folder / "search_contents.json").write_text(json.dumps([{
        "aweme_id": "123",
        "title": "RAG 面试题",
        "desc": "看图片",
        "aweme_url": "https://www.douyin.com/note/123",
        "note_download_url": "https://img.example/1.jpg",
    }]), encoding="utf-8")

    captures = read_crawl_output(root, "douyin", MediaStore(tmp_path / "media"))

    assert captures[0].status == "lead"
    assert captures[0].post is None
    assert "原图" in captures[0].reason


def test_douyin_reads_installed_crawler_directory(tmp_path):
    root = tmp_path / "crawler"
    folder = root / "data" / "douyin" / "json"
    folder.mkdir(parents=True)
    (folder / "search_contents.json").write_text(json.dumps([{
        "aweme_id": "real-123", "title": "Agent 真题",
        "desc": "Agent 如何调用工具？",
    }]), encoding="utf-8")

    captures = read_crawl_output(root, "douyin", MediaStore(tmp_path / "media"))

    assert [capture.source_id for capture in captures] == ["real-123"]


def test_crawl_output_only_returns_rows_appended_by_current_search(tmp_path):
    root = tmp_path / "crawler"
    folder = root / "data" / "douyin" / "json"
    folder.mkdir(parents=True)
    path = folder / "search_contents.json"
    path.write_text(json.dumps([
        {"aweme_id": "old", "desc": "旧帖子"},
        {"aweme_id": "new", "desc": "新帖子"},
    ]), encoding="utf-8")

    captures = read_crawl_output(
        root, "douyin", MediaStore(tmp_path / "media"), row_offsets={path: 1}
    )

    assert [capture.source_id for capture in captures] == ["new"]
