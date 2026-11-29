import asyncio
import json
import os
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

from app.processing.documents import default_ocr, extract_question_answers
from app.processing.storage import MediaStore
from app.sources.browser_import import _download_image, capture_browser_page
from app.sources.creator import creator_id_from_url
from app.sources.media_crawler import Capture, crawl_row_offsets, read_crawl_output


class MediaCrawlerCollector:
    batch_queries = True

    def __init__(
        self, data_root: Path, media_store: MediaStore,
        browser_creator_probe: Callable[[str, int], Awaitable[list[dict]]] | None = None,
        ocr: Callable[[bytes], str] = default_ocr,
        download: Callable[[str], tuple[bytes, str]] = _download_image,
    ):
        self.data_root = Path(data_root)
        self.media_store = media_store
        self.project_root = Path(__file__).resolve().parents[3]
        self.crawler_root = self.project_root / "local-data" / "MediaCrawler_MCP_Server"
        self.browser_creator_probe = browser_creator_probe or self._probe_browser_creator
        self.ocr = ocr
        self.download = download

    async def __call__(self, config: dict) -> list[Capture]:
        try:
            return await self._crawl_mcp(config)
        except RuntimeError as exc:
            message = str(exc).lower()
            if not (
                config["platform"] == "douyin" and config.get("source_type") == "creator"
                and any(marker in message for marker in ("account blocked", "argussecurityplugin"))
            ):
                raise
            try:
                return await self._browser_creator(config)
            except (RuntimeError, ValueError) as browser_exc:
                raise RuntimeError(f"{exc}; Browser MCP fallback failed: {browser_exc}") from browser_exc

    async def _probe_browser_creator(self, url: str, limit: int) -> list[dict]:
        crawler_python = Path(os.getenv(
            "INTERVIEW_BANK_BROWSER_PYTHON",
            self.crawler_root / ".venv" / "Scripts" / "python.exe",
        ))
        if not crawler_python.is_file():
            raise RuntimeError("Browser MCP environment is not installed")
        probe_root = self.data_root / "probe"
        probe_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=probe_root) as folder:
            output = Path(folder) / "creator.json"
            process = await asyncio.create_subprocess_exec(
                str(crawler_python), str(self.project_root / "backend" / "scripts" / "probe_browser.py"),
                "--url", url, "--creator-limit", str(limit), "--output", str(output),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=240)
            except TimeoutError:
                process.kill()
                await process.communicate()
                raise RuntimeError("Browser MCP creator read timed out") from None
            if process.returncode != 0 or not output.is_file():
                detail = stderr.decode("utf-8", errors="replace").strip().splitlines()
                raise RuntimeError((detail[-1] if detail else "Browser MCP creator read failed")[:300])
            return json.loads(output.read_text(encoding="utf-8"))["pages"]

    async def _browser_creator(self, config: dict) -> list[Capture]:
        creator_id = creator_id_from_url("douyin", config["keywords"])
        pages = await self.browser_creator_probe(config["keywords"], config["daily_limit"])
        if not pages:
            raise RuntimeError("访问受限：浏览器未读到博主作品")
        captures = []
        for page in pages:
            source_id = page.get("url", "").split("/", 4)[-1].split("?", 1)[0]
            try:
                author_id = creator_id_from_url("douyin", page.get("author_url", ""))
            except ValueError:
                author_id = None
            if author_id != creator_id:
                captures.append(Capture(source_id, "lead", None, "作品作者无法确认或与博主账号不符"))
                continue
            post, image_errors = await asyncio.to_thread(
                capture_browser_page, page, self.media_store, self.ocr, self.download,
            )
            if post.assets or extract_question_answers(post.body_text):
                reason = f"{len(image_errors)} 张图片读取失败：{image_errors[0][:150]}" if image_errors else ""
                captures.append(Capture(post.source_id, "captured", post, reason))
            else:
                reason = image_errors[0] if image_errors else "作品中未识别到题目"
                captures.append(Capture(post.source_id, "lead", None, reason))
        return captures

    async def _crawl_mcp(self, config: dict) -> list[Capture]:
        crawler_python = Path(os.getenv(
            "INTERVIEW_BANK_CRAWLER_PYTHON",
            self.crawler_root / ".venv" / "Scripts" / "python.exe",
        ))
        if not crawler_python.is_file():
            raise RuntimeError("MediaCrawler MCP environment is not installed")
        script = self.project_root / "backend" / "scripts" / "probe_sources.py"
        probe_root = self.data_root / "probe"
        probe_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=probe_root) as folder:
            output = Path(folder) / "crawl.json"
            row_offsets = crawl_row_offsets(self.crawler_root, config["platform"])
            creator_id = (
                creator_id_from_url(config["platform"], config["keywords"])
                if config.get("source_type") == "creator" else None
            )
            mode_args = ["--creator-id", creator_id] if creator_id else ["--keywords", config["keywords"]]
            process = await asyncio.create_subprocess_exec(
                str(crawler_python), str(script),
                "--platform", config["platform"],
                *mode_args,
                "--limit", str(config["daily_limit"]),
                "--output", str(output),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=240)
            except TimeoutError:
                process.kill()
                await process.communicate()
                raise RuntimeError("MediaCrawler MCP search timed out") from None
            if process.returncode != 0 or not output.is_file():
                detail = stderr.decode("utf-8", errors="replace").strip().splitlines()
                raise RuntimeError(f"MediaCrawler MCP failed: {(detail[-1] if detail else 'no output')[:300]}")
            result = json.loads(output.read_text(encoding="utf-8"))
            message = result.get("message", "")
            if result.get("is_error") or "Error occurred" in message:
                raise RuntimeError(f"{config['platform']} 采集失败：{message[:300]}")
            return read_crawl_output(
                self.crawler_root, config["platform"], self.media_store,
                row_offsets=row_offsets,
            )[:config["daily_limit"]]
