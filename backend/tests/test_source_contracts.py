from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.sources.contracts import SourcePost


def test_post_requires_source_id():
    with pytest.raises(ValidationError):
        SourcePost(
            platform="xhs",
            canonical_url="https://example.com/post",
            body_text="What is RAG?",
            fetched_at=datetime.now(timezone.utc),
            content_kind="interview",
            assets=[],
        )


def test_remote_image_url_is_not_a_local_media_asset():
    with pytest.raises(ValidationError):
        SourcePost(
            platform="xhs",
            source_id="post-1",
            body_text="What is RAG?",
            fetched_at=datetime.now(timezone.utc),
            content_kind="interview",
            assets=[{"url": "https://example.com/image.jpg"}],
        )
