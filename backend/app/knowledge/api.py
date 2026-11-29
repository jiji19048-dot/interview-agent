from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field


class DiscoveryExtractRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str = Field(min_length=1, max_length=100000)
    topic: str = Field(default='agent', min_length=1, max_length=80)
    source: dict = Field(default_factory=dict)


class DiscoveryScanRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    topic: str = Field(default='all', min_length=1, max_length=80)
    limit: int = Field(default=20, ge=1, le=50)
    only_unprocessed: bool = True


class CandidateReviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    reason: str | None = Field(default=None, max_length=300)


class VersionRollbackRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    confirmation: str = Field(min_length=1, max_length=80)


class HandoffDecisionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decision: str = Field(pattern='^(approve|reject)$')
    reason: str | None = Field(default=None, max_length=300)


def knowledge_router(service, discovery=None):
    router = APIRouter(prefix='/api/knowledge', tags=['knowledge'])

    def invoke(function, *args, **kwargs):
        try:
            return function(*args, **kwargs)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get('/points')
    def points(query: str = Query(default='', max_length=200), topic: str = 'fastapi'):
        return invoke(service.find, query, topic)

    @router.get('/topics')
    def topics():
        return service.topics()

    @router.get('/coverage')
    def coverage(topic: str = 'fastapi'):
        return invoke(service.coverage, topic)

    @router.get('/points/{key}')
    def detail(key: str, topic: str = 'fastapi'):
        return invoke(service.detail, key, topic)

    @router.get('/points/{key}/prerequisites')
    def prerequisites(key: str, topic: str = 'fastapi'):
        return invoke(service.prerequisites, key, topic)

    @router.get('/points/{key}/graph')
    def graph(key: str, hops: int = Query(default=1, ge=1, le=2), limit: int = Query(default=40, ge=5, le=80), topic: str = 'fastapi'):
        return invoke(service.graph, key, hops, limit, topic)

    @router.get('/questions/{question_id}')
    def question_points(question_id: int, topic: str = 'fastapi'):
        if not service.repo.get_question(question_id):
            raise HTTPException(404, '题目不存在')
        points, links, _, _ = service._snapshot(topic)
        return [p for p in points if any(q['id'] == question_id for q in links[p['id']])]

    if discovery is not None:
        versions = discovery.versions

        @router.get('/graph-versions')
        def graph_versions(limit: int = Query(default=50, ge=1, le=200)):
            return {'current': versions.current()['version'], 'items': versions.list(limit)}

        @router.get('/graph-versions/{version}/diff')
        def graph_version_diff(version: int, to_version: int = Query(..., ge=1)):
            try:
                return versions.diff(version, to_version)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc

        @router.post('/graph-versions/{version}/rollback')
        def rollback_graph(version: int, data: VersionRollbackRequest):
            try:
                return versions.rollback(version, confirmation=data.confirmation)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

        @router.post('/discovery/extract')
        def extract(data: DiscoveryExtractRequest):
            try:
                return discovery.extract(data.text, topic=data.topic, source=data.source)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(503, str(exc)) from exc

        @router.post('/discovery/scan')
        def scan(data: DiscoveryScanRequest):
            try:
                return discovery.scan_questions(topic=data.topic, limit=data.limit,
                                                only_unprocessed=data.only_unprocessed)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(422, str(exc)) from exc

        @router.get('/candidates')
        def candidates(status: str = Query(default='pending'), kind: str = Query(default='all'), limit: int = Query(default=100, ge=1, le=200)):
            return discovery.list_candidates(status=status, kind=kind, limit=limit)

        @router.get('/handoff-proposals')
        def handoff_proposals(limit: int = Query(default=100, ge=1, le=200)):
            return discovery.list_handoff_proposals(limit)

        @router.post('/handoff-proposals/{handoff_id}/decision')
        def decide_handoff(handoff_id: str, data: HandoffDecisionRequest):
            try:
                return discovery.review_handoff_proposal(handoff_id, data.decision, data.reason)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

        @router.get('/candidates/{candidate_id}')
        def candidate(candidate_id: str):
            value = discovery.candidate(candidate_id)
            if value is None:
                raise HTTPException(404, '候选不存在')
            return value

        @router.post('/candidates/{candidate_id}/approve')
        def approve(candidate_id: str):
            try:
                return discovery.approve_relation(candidate_id) if candidate_id.startswith('krc-') else discovery.approve_point(candidate_id)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

        @router.post('/candidates/{candidate_id}/reject')
        def reject(candidate_id: str, data: CandidateReviewRequest | None = None):
            try:
                reason = data.reason if data else None
                return discovery.reject_relation(candidate_id, reason) if candidate_id.startswith('krc-') else discovery.reject_point(candidate_id, reason)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

    return router
