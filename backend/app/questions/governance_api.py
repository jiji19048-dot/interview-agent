"""HTTP boundary for historical quality audit commands."""

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.processing.governance import HistoricalAuditService
from app.questions.governance import GovernanceRepository


class AuditCreate(BaseModel):
    question_ids: list[int] | None = Field(default=None, min_length=1, max_length=10000)
    use_model: bool = False
    incremental: bool = True
    auto_pass: bool = True


class QualitySelection(BaseModel):
    verdict: Literal['issues','pass','review','reject','duplicate'] = 'issues'
    action: Literal['suggested','keep','pass'] = 'suggested'
    question_ids: list[int] | None = Field(default=None,min_length=1,max_length=10000)

    exclude_question_ids: list[int] | None = Field(default=None,max_length=10000)


class SelectionApply(BaseModel):
    confirm: str


class AuditContinue(BaseModel):
    limit: int = Field(default=10, ge=1, le=25)


class AuditAction(BaseModel):
    question_id: int = Field(gt=0)
    action: Literal['assess', 'keep', 'quarantine', 'merge']


class AuditApply(BaseModel):
    items: list[AuditAction] = Field(min_length=1, max_length=100)
    confirm: str


class AuditRestore(BaseModel):
    confirm: str


def governance_router(repository, model_getter):
    store = GovernanceRepository(repository)
    service = HistoricalAuditService(repository, store)
    router = APIRouter(prefix='/api/quality')

    def invoke(function, *args, **kwargs):
        try:
            return function(*args, **kwargs)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @router.post('/audits')
    def create(data: AuditCreate):
        if data.use_model and model_getter() is None:
            raise HTTPException(503, '未配置模型；可先关闭模型复核进行规则扫描')
        return invoke(store.create, data.question_ids, use_model=data.use_model,
                      incremental=data.incremental,auto_pass=data.auto_pass)

    @router.get('/overview')
    def overview(offset: int = Query(default=0,ge=0), limit: int = Query(default=50,ge=1,le=10000),
                 verdict: Literal['issues','pass','review','reject','duplicate'] = 'issues'):
        return invoke(store.overview,offset=offset,limit=limit,verdict=verdict)

    @router.post('/selections')
    def selection(data: QualitySelection):
        return invoke(store.create_selection,**data.model_dump())

    @router.post('/selections/{selection_id}/apply')
    def apply_selection(selection_id: str,data: SelectionApply):
        return invoke(store.apply_selection,selection_id,data.confirm)

    @router.get('/activity')
    def activity():
        return store.activity()

    @router.get('/audits')
    def audits():
        return store.list()

    @router.get('/audits/{audit_id}')
    def get(audit_id: str, offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100),
            verdict: Literal['pass', 'review', 'reject', 'duplicate'] | None = None):
        return invoke(store.get, audit_id, offset=offset, limit=limit, verdict=verdict)

    @router.post('/audits/{audit_id}/continue')
    def continue_scan(audit_id: str, data: AuditContinue):
        return invoke(service.continue_scan, audit_id, limit=data.limit, model=model_getter())

    @router.post('/audits/{audit_id}/apply')
    def apply(audit_id: str, data: AuditApply):
        return invoke(store.apply, audit_id, [item.model_dump() for item in data.items], data.confirm)

    @router.post('/applications/{application_id}/restore')
    def restore(application_id: str, data: AuditRestore):
        return invoke(store.restore, application_id, data.confirm)

    return router
