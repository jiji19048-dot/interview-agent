import hashlib
from pathlib import Path

from app.sources.contracts import MediaAsset


EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
    "video/mp4": ".mp4",
}


class MediaStore:
    def __init__(self, root: Path, max_bytes: int = 50 * 1024 * 1024):
        self.root = Path(root)
        self.max_bytes = max_bytes

    def save(self, content: bytes, mime_type: str) -> MediaAsset:
        if mime_type not in EXTENSIONS:
            raise ValueError(f"Unsupported media type: {mime_type}")
        if not content or len(content) > self.max_bytes:
            raise ValueError("Media is empty or exceeds the size limit")

        digest = hashlib.sha256(content).hexdigest()
        relative = Path(digest[:2]) / f"{digest}{EXTENSIONS[mime_type]}"
        destination = self.root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            destination.write_bytes(content)
        return MediaAsset(local_path=relative.as_posix(), sha256=digest, mime_type=mime_type)
