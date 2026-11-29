from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class MediaAsset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local_path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    mime_type: Literal["image/png", "image/jpeg", "image/webp", "application/pdf", "video/mp4"]
    page_or_frame: str | None = None


class SourcePost(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: Literal["nowcoder", "xhs", "douyin", "github", "web", "upload"]
    source_id: str = Field(min_length=1)
    canonical_url: str | None = None
    title: str | None = None
    body_text: str = ""
    published_at: datetime | None = None
    interview_at: date | None = None
    fetched_at: datetime
    content_kind: Literal["interview", "question_list", "prediction", "unknown"] = "unknown"
    assets: list[MediaAsset] = Field(default_factory=list)
    ocr_text_by_sha256: dict[str, str] = Field(default_factory=dict)


class ExtractedQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    original_text: str = Field(min_length=1)
    normalized_text: str = Field(min_length=1)
    evidence_asset_sha256: str | None = None
    evidence_location: str | None = None
    confidence: float = Field(ge=0, le=1)
