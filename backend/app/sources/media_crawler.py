import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.processing.storage import MediaStore
from app.sources.contracts import SourcePost


MIME_BY_SUFFIX = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
}


@dataclass
class Capture:
    source_id: str
    status: str
    post: SourcePost | None
    reason: str = ""


def _published_at(value: object) -> datetime | None:
    if value in (None, "", 0):
        return None
    timestamp = float(value)
    if timestamp > 100_000_000_000:
        timestamp /= 1000
    return datetime.fromtimestamp(timestamp, timezone.utc)


def _output_dir(root: Path, platform: str) -> Path:
    if platform not in {"xhs", "douyin"}:
        raise ValueError("Only xhs and douyin crawl outputs are supported")
    return Path(root) / "data" / platform


def crawl_row_offsets(root: Path, platform: str) -> dict[Path, int]:
    return {
        path: len(json.loads(path.read_text(encoding="utf-8")))
        for path in (_output_dir(root, platform) / "json").glob("*contents*.json")
    }


def read_crawl_output(
    root: Path, platform: str, media_store: MediaStore,
    row_offsets: dict[Path, int] | None = None,
) -> list[Capture]:
    output_dir = _output_dir(root, platform)
    rows: dict[str, dict] = {}
    for path in sorted((output_dir / "json").glob("*contents*.json")):
        content = json.loads(path.read_text(encoding="utf-8"))
        for item in content[(row_offsets or {}).get(path, 0):]:
            source_id = str(item.get("note_id" if platform == "xhs" else "aweme_id") or "")
            if source_id:
                rows[source_id] = item

    captures = []
    for source_id, item in rows.items():
        assets = []
        for media_type in ("images", "videos"):
            media_dir = output_dir / media_type / source_id
            if not media_dir.is_dir():
                continue
            for path in sorted(media_dir.iterdir()):
                mime = MIME_BY_SUFFIX.get(path.suffix.lower())
                if path.is_file() and mime:
                    assets.append(media_store.save(path.read_bytes(), mime))

        media_urls = item.get("image_list") or item.get("note_download_url") or item.get("video_url")
        if media_urls and not assets:
            captures.append(Capture(source_id, "lead", None, "帖子有媒体链接，但原图或视频未下载"))
            continue

        post = SourcePost(
            platform=platform,
            source_id=source_id,
            canonical_url=item.get("note_url" if platform == "xhs" else "aweme_url"),
            title=item.get("title"),
            body_text=item.get("desc", ""),
            published_at=_published_at(item.get("time" if platform == "xhs" else "create_time")),
            fetched_at=datetime.now(timezone.utc),
            assets=assets,
        )
        captures.append(Capture(source_id, "captured", post))
    return captures
