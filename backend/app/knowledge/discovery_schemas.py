from pydantic import BaseModel, ConfigDict, Field


RELATION_KINDS = {
    'parent_of', 'prerequisite', 'related_to', 'contrasts_with',
    'implements', 'used_with', 'assesses', 'evidence_from',
}


class ExtractPoint(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=100)
    aliases: list[str] = Field(default_factory=list, max_length=10)
    topic: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=500)
    evidence: str = Field(min_length=1, max_length=800)
    confidence: float = Field(ge=0, le=1)


class ExtractRelation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_name: str = Field(min_length=1, max_length=100)
    target_name: str = Field(min_length=1, max_length=100)
    kind: str = Field(min_length=1, max_length=40)
    evidence: str = Field(min_length=1, max_length=800)
    confidence: float = Field(ge=0, le=1)


class ExtractionResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    knowledge_points: list[ExtractPoint] = Field(default_factory=list, max_length=30)
    relations: list[ExtractRelation] = Field(default_factory=list, max_length=60)


class DiscoverySource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    url: str | None = Field(default=None, max_length=2000)
    title: str | None = Field(default=None, max_length=300)
    platform: str | None = Field(default=None, max_length=80)
    location: str | None = Field(default=None, max_length=200)
