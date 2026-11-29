import asyncio
import json
import os
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from app.processing.documents import ANSWER_START, DocumentProcessor, default_ocr, extract_question_answers
from app.processing.storage import MediaStore
from app.sources.contracts import SourcePost


ALLOWED_MEDIA_HOSTS = ("douyinpic.com", "douyin.com", "xhscdn.com", "xiaohongshu.com")
ALLOWED_POST_HOSTS = ("douyin.com", "xiaohongshu.com", "nowcoder.com")


def _matches_host(host: str, allowed: str) -> bool:
    return host == allowed or host.endswith("." + allowed)


def validate_post_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not any(_matches_host(parsed.hostname or "", host) for host in ALLOWED_POST_HOSTS):
        raise ValueError("Only HTTPS links from Douyin, Xiaohongshu and Nowcoder are supported")


def validate_feishu_url(url: str) -> None:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not _matches_host(host, "feishu.cn") or not parsed.path.startswith("/wiki/"):
        raise ValueError("Only HTTPS Feishu wiki links are supported")


async def _run_browser_probe(url: str) -> dict:
    root = Path(__file__).resolve().parents[3]
    crawler_python = Path(os.getenv(
        "INTERVIEW_BANK_BROWSER_PYTHON",
        root / "local-data" / "MediaCrawler_MCP_Server" / ".venv" / "Scripts" / "python.exe",
    ))
    if not crawler_python.is_file():
        raise RuntimeError("Browser MCP environment is not installed")
    output_dir = root / "local-data" / "probe"
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir) as temp:
        output = Path(temp) / "page.json"
        script = root / "backend" / "scripts" / "probe_browser.py"
        process = await asyncio.create_subprocess_exec(
            str(crawler_python), str(script), "--url", url, "--output", str(output),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(process.communicate(), timeout=90)
        except TimeoutError:
            process.kill()
            await process.communicate()
            raise RuntimeError("Browser MCP timed out while opening the source") from None
        if process.returncode != 0 or not output.is_file():
            raise RuntimeError("Browser MCP could not read this source; check login or platform access")
        return json.loads(output.read_text(encoding="utf-8"))


async def probe_url(url: str) -> dict:
    validate_post_url(url)
    return await _run_browser_probe(url)


async def probe_feishu_url(url: str) -> dict:
    validate_feishu_url(url)
    return await _run_browser_probe(url)


def _download_image(
    url: str, transport: httpx.BaseTransport | None = None,
) -> tuple[bytes, str]:
    with httpx.Client(timeout=20, follow_redirects=False, transport=transport) as client:
        for _ in range(5):
            parsed = urlparse(url)
            if parsed.scheme != "https" or not any(
                _matches_host(parsed.hostname or "", host) for host in ALLOWED_MEDIA_HOSTS
            ):
                raise ValueError("Image URL host is not an approved source")
            with client.stream("GET", url) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("Image redirect has no destination")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").split(";", 1)[0]
                if content_type not in {"image/jpeg", "image/png", "image/webp"}:
                    raise ValueError("Remote media is not a supported image")
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > 50 * 1024 * 1024:
                        raise ValueError("Remote image exceeds the size limit")
                return bytes(content), content_type
    raise ValueError("Image has too many redirects")


def capture_browser_page(
    page: dict, media_store: MediaStore,
    ocr: Callable[[bytes], str] = default_ocr,
    download: Callable[[str], tuple[bytes, str]] = _download_image,
) -> tuple[SourcePost, list[str]]:
    url = page.get("url", "")
    validate_post_url(url)
    parsed = urlparse(url)
    host = parsed.hostname or ""
    platform = "douyin" if _matches_host(host, "douyin.com") else (
        "xhs" if _matches_host(host, "xiaohongshu.com") else "nowcoder"
    )
    title = page.get("title", "")
    if any(marker in title for marker in ("验证码", "安全限制", "安全验证")):
        raise RuntimeError(f"平台访问受限：{title}")
    text = page.get("text", "").split("相关推荐", 1)[0]
    assets = []
    ocr_text_by_sha256 = {}
    image_errors = []
    seen_urls = set()
    text_questions = extract_question_answers(text)
    previous_unanswered_question = bool(text_questions and text_questions[-1][1] is None)
    for image in page.get("images", []):
        image_url = image.get("src", "")
        if image_url in seen_urls:
            continue
        seen_urls.add(image_url)
        try:
            content, mime_type = download(image_url)
            ocr_text = ocr(content)
            questions = extract_question_answers(ocr_text)
            first_line = next((line for line in ocr_text.splitlines() if line.strip()), "")
            answer_only = not questions and bool(ANSWER_START.match(first_line))
            if questions or (previous_unanswered_question and answer_only):
                asset = media_store.save(content, mime_type)
                assets.append(asset)
                ocr_text_by_sha256[asset.sha256] = ocr_text
            previous_unanswered_question = bool(questions and questions[-1][1] is None)
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            image_errors.append(str(exc))
            previous_unanswered_question = False

    return SourcePost(
        platform=platform,
        source_id=parsed.path.rstrip("/").split("/")[-1],
        canonical_url=url,
        title=title,
        body_text=text,
        fetched_at=datetime.now(timezone.utc),
        assets=assets,
        ocr_text_by_sha256=ocr_text_by_sha256,
    ), image_errors


class BrowserPageImporter:
    def __init__(
        self,
        processor: DocumentProcessor,
        media_store: MediaStore,
        download: Callable[[str], tuple[bytes, str]] = _download_image,
    ):
        self.processor = processor
        self.media_store = media_store
        self.download = download

    def ingest(self, page: dict) -> dict:
        url = page.get("url", "")
        validate_post_url(url)
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if _matches_host(host, "douyin.com"):
            platform = "douyin"
        elif _matches_host(host, "xiaohongshu.com"):
            platform = "xhs"
        elif _matches_host(host, "nowcoder.com"):
            platform = "nowcoder"
        else:
            raise ValueError("Unsupported source domain")
        title = page.get("title", "")
        if platform == "xhs" and parsed.path.startswith("/website-login/error"):
            reason = parse_qs(parsed.query).get("error_msg", ["小红书访问受限"])[0]
            return {"status": "blocked", "candidate_count": 0, "reason": reason}
        if any(marker in title for marker in ("验证码", "安全限制", "安全验证")):
            return {"status": "blocked", "candidate_count": 0, "reason": title}

        post, image_errors = capture_browser_page(
            page, self.media_store, self.processor.ocr, self.download,
        )
        result = self.processor.ingest_post(post)
        result["status"] = (
            "partial" if result["candidate_count"] and image_errors else
            "captured" if result["candidate_count"] else
            "duplicate" if result["skipped_count"] else "lead"
        )
        result["image_count"] = len(post.assets)
        if image_errors:
            result["reason"] = f"{len(image_errors)} 张图片读取失败：{image_errors[0][:200]}"
        elif result["status"] == "duplicate":
            result["reason"] = "题目已存在或此前已丢弃，未新增待审核题目"
        elif not result["candidate_count"]:
            result["reason"] = "页面已打开，但正文和可读取图片中未识别到面试题"
        return result
