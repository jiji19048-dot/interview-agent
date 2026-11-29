import hashlib

import pytest

from app.processing.storage import MediaStore


def test_same_image_bytes_have_stable_local_path(tmp_path):
    store = MediaStore(tmp_path)
    content = b"image-content"

    first = store.save(content, "image/png")
    second = store.save(content, "image/png")

    assert first == second
    assert first.sha256 == hashlib.sha256(content).hexdigest()
    assert (tmp_path / first.local_path).read_bytes() == content


def test_unsupported_media_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="Unsupported media type"):
        MediaStore(tmp_path).save(b"hello", "text/plain")
