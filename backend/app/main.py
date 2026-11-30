import asyncio
import json
import os
import hashlib
from contextlib import asynccontextmanager
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Query, BackgroundTasks, FastAPI, File, HTTPException, UploadFile, Header, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.agent.discovery import DiscoveryAgent
from app.agent.executor import TaskExecutor
from app.agent.evaluation import SourceEvaluator
from app.agent.feedback import FeedbackService
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.agent.service import AgentService
from app.agent.scout import SearchHit, SourceScout
from app.answers.service import AnswerService
from app.config import setting
from app.jobs.service import Collector, SourceService
from app.jobs.scheduler import install_schedule, schedule_status
from app.llm.client import configured_model
from app.llm.settings import ModelSettingsStore
from app.llm.settings_api import model_settings_router
from app.processing.documents import DocumentProcessor, default_ocr
from app.processing.publication import AutoPublicationService
from app.processing.review import suggest_classification, suggest_similar
from app.questions.categories_api import category_router
from app.knowledge.service import KnowledgeService
from app.knowledge.api import knowledge_router
from app.knowledge.discovery import KnowledgeDiscoveryService
from app.knowledge.improvement_api import improvement_router
from app.practice.api import practice_router
from app.interview.api import interview_router
from app.interview.service import InterviewService
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.questions.governance_api import governance_router
from app.search.service import AnswerModel, SearchService
from app.sources.browser_import import (
    BrowserPageImporter, probe_feishu_url, probe_url, validate_feishu_url, validate_post_url,
)
from app.sources.github import GitHubCollector
from app.sources.nowcoder import NowcoderCollector
from app.sources.router import SourceCollector
from app.sources.web import WebPageCollector, fetch_web_post, post_from_feishu_page
from app.jobs.collector import MediaCrawlerCollector


class Approval(BaseModel):
    category: str = Field(min_length=1)
    category_id: int | None = Field(default=None,ge=1)
    tags: list[str] = Field(default_factory=list)


class AnswerUpdate(BaseModel):
    text: str = Field(min_length=1)
    status: str = "reviewed"


class DifficultyUpdate(BaseModel):
    difficulty: Literal["basic", "advanced", "expert", "unknown"]
    reason: str = Field(min_length=1, max_length=300)


class QuestionFeedbackRequest(BaseModel):
    kind: str
    reason: str = Field(min_length=1, max_length=300)


class CandidateRejectRequest(BaseModel):
    reason: str | None = Field(default=None, min_length=1, max_length=300)


class QualityOverrideRequest(BaseModel):
    score: int | None = Field(ge=0, le=100)


class BatchTagsPreviewRequest(BaseModel):
    question_ids: list[int] = Field(min_length=1, max_length=50)
    add_tags: list[str] = Field(min_length=1, max_length=20)


class CandidateCleanupPreviewRequest(BaseModel):
    candidate_ids: list[int] = Field(min_length=1, max_length=50)


class BatchApplyRequest(BaseModel):
    preview_id: str = Field(min_length=1)
    confirm: str


class AskRequest(BaseModel):
    query: str = Field(min_length=1)


class LinkRequest(BaseModel):
    url: str = Field(min_length=1)


class LinkBatchRequest(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=20)


class SourceCreate(BaseModel):
    platform: str
    keywords: str = Field(min_length=1)
    daily_limit: int = Field(ge=1, le=50)
    topic: str = Field(default="通用", min_length=1)


class SourceUpdate(BaseModel):
    keywords: str | None = None
    daily_limit: int | None = Field(default=None, ge=1, le=50)
    topic: str | None = None
    enabled: bool | None = None
    display_name: str | None = None


class CreatorCreate(BaseModel):
    platform: str
    profile_url: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    daily_limit: int = Field(default=10, ge=1, le=50)


class ScheduleUpdate(BaseModel):
    daily_at: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class AgentMessageRequest(BaseModel):
    mode: str
    content: str = Field(min_length=1)
    task_id: int | None = None


class AgentRouteFeedbackRequest(BaseModel):
    corrected_intent: Literal[
        "chat", "product_help", "knowledge_qa", "task_create", "task_modify",
        "task_run", "task_control", "task_status", "clarify",
    ]


class AgentApprovalRequest(BaseModel):
    version: int = Field(ge=1)


class AgentResumeRequest(BaseModel):
    version: int = Field(ge=1)
    request_id: str = Field(min_length=1,max_length=100)


class ConversationRenameRequest(BaseModel):
    title: str = Field(min_length=1, max_length=80)


class AgentTemplateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    task_id: int


class AgentTemplateUseRequest(BaseModel):
    conversation_id: int


class AgentMemoryRequest(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    value: dict | list | str
    source_message_id: int = Field(ge=1)


class AgentMemoryUpdateRequest(BaseModel):
    value: dict | list | str
    expected_version: int = Field(ge=1)
    source_message_id: int = Field(ge=1)


class AgentScheduleUpdate(BaseModel):
    enabled: bool | None = None
    run_at: str | None = Field(default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    weekday: int | None = Field(default=None, ge=0, le=6)


def _agent_sse_event(stream_id: str, sequence: int, kind: str, payload: dict) -> str:
    """Serialize one ordered Agent event with a resumable SSE event id."""
    body = {"seq": sequence, "event": kind, "data": payload, "stream_id": stream_id}
    return (
        f"id: {stream_id}:{sequence}\n"
        f"event: {kind}\n"
        f"data: {json.dumps(body, ensure_ascii=False)}\n\n"
    )


def create_app(
    data_root: Path,
    ocr: Callable[[bytes], str] = default_ocr,
    model: AnswerModel | None = None,
    browser_probe: Callable[[str], Awaitable[dict]] = probe_url,
    source_collector: Collector | None = None,
    source_search: Callable[[str], list[SearchHit]] | None = None,
    seed_defaults: bool = False,
    automatic_publication: bool = True,
) -> FastAPI:
    root = Path(data_root)
    repository = QuestionRepository(root / "questions.db")
    if seed_defaults:
        repository.ensure_default_sources()
        repository.initialize_missing_difficulties()
    media_store = MediaStore(root / "media")
    model_settings = ModelSettingsStore(root)
    supplied_model = model
    if model is None:
        model = configured_model(data_root=root)

    def active_model() -> AnswerModel | None:
        nonlocal model
        if supplied_model is None:
            model = configured_model(data_root=root)
        return model

    processor = DocumentProcessor(repository, media_store, ocr=ocr, model=model, model_getter=active_model)
    publication = AutoPublicationService(repository, processor)
    browser_importer = BrowserPageImporter(processor, media_store)
    source_service = SourceService(
        repository, processor,
        source_collector or DiscoveryAgent(SourceCollector(
            MediaCrawlerCollector(root, media_store), NowcoderCollector(), GitHubCollector(),
            WebPageCollector(),
        ), model, model_getter=active_model), automatic_publication=automatic_publication,
    )
    source_scout = SourceScout(repository, source_service, search=source_search, model=model)
    search_service = SearchService(repository, model)
    knowledge_service = KnowledgeService(repository)
    knowledge_discovery = KnowledgeDiscoveryService(knowledge_service, active_model)
    search_service.knowledge = knowledge_service
    agent_repository = AgentRepository(root / "questions.db")
    agent_executor = TaskExecutor(
        agent_repository, repository, source_service,
        search=source_search, search_service=search_service, model_getter=active_model,
    )
    agent_service = AgentService(agent_repository, search_service, active_model, agent_executor.tools, agent_executor)
    @asynccontextmanager
    async def lifespan(application):
        from app.agent.router_summary import RouterSummary
        from app.agent.conversation_cleanup import cleanup_conversation
        with agent_repository._connect() as db:
            pending=[row[0] for row in db.execute('SELECT id FROM agent_conversations WHERE deleted_at IS NOT NULL AND cleanup_complete=0')]
        for conversation_id in pending:
            if agent_repository.delete_conversation(conversation_id,stop_active=True)['deleted']:
                cleanup_conversation(agent_repository,agent_executor.memory,conversation_id)
        summaries=RouterSummary(agent_repository,repository)
        for task_id in agent_service.event_store.recovered_task_ids:
            await summaries.summarize(task_id)
        yield

    application = FastAPI(title="AI Interview Bank",lifespan=lifespan)

    @application.exception_handler(RequestValidationError)
    async def redact_settings_validation(request, error):
        if request.url.path.startswith('/api/settings/model'):
            return JSONResponse(status_code=422,content={'detail':'模型设置格式无效，请核对字段长度和地址'})
        return await request_validation_exception_handler(request,error)
    application.include_router(model_settings_router(model_settings,
        lambda values: configured_model(settings=values)))
    from app.questions.change_approval import QuestionChangeApproval
    from app.questions.change_api import change_router, invoke as invoke_question_change
    question_changes=QuestionChangeApproval(repository)
    application.include_router(change_router(question_changes))
    from app.sources.change_approval import SourceChangeApproval
    from app.sources.change_api import router as source_change_router
    source_changes=SourceChangeApproval(repository)
    application.include_router(source_change_router(source_changes))
    from app.agent.runtime.control_api import control_router
    application.include_router(control_router(agent_repository, agent_executor))
    application.include_router(governance_router(repository, active_model))
    application.include_router(category_router(repository))
    application.include_router(knowledge_router(knowledge_service, knowledge_discovery))
    application.include_router(improvement_router(agent_executor.improvement))
    application.include_router(practice_router(agent_executor.practice))
    application.include_router(interview_router(InterviewService(repository,agent_executor.practice,agent_executor.model_getter)))
    application.state.agent_service = agent_service
    application.state.agent_executor = agent_executor
    application.state.model_settings = model_settings
    from app.agent.stream_api import stream_router
    agent_stream_router, agent_event_broker = stream_router(agent_repository, agent_service, agent_executor)
    application.include_router(agent_stream_router)
    application.state.agent_event_broker = agent_event_broker
    from app.agent.router_summary import RouterSummary
    router_summaries = RouterSummary(agent_repository, repository)

    def process_candidates(background_tasks: BackgroundTasks, candidate_ids: list[int]) -> None:
        processor.model = active_model()
        if automatic_publication:
            background_tasks.add_task(publication.publish_candidates, candidate_ids)
        else:
            background_tasks.add_task(processor.enrich_candidates, candidate_ids)

    @application.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get('/api/version')
    def application_version():
        return {'app_version':'2026.11.30-public.3','ui_version':'20261130-1',
                'schema_version':'execution-receipts-events-coordinator-v1',
                'model_config_revision':model_settings.public()['revision'],
                'data_root_id':hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16],
                'code_root_id':hashlib.sha256(str(Path(__file__).resolve().parents[2]).encode()).hexdigest()[:16],
                'conversation_runtime':'application_coordinator','agent_runtime':'autogen-agentchat'}

    @application.get("/api/agent/runtime")
    def agent_runtime_status() -> dict:
        from app.agent.runtime.autogen_adapter import AutoGenAdapter
        return {
            "adapter": AutoGenAdapter.describe(),
            "router": {"semantic": "autogen_assistant_agent", "dispatcher": "deterministic",
                "max_model_calls_per_message": 1, "native_tools": False,
                "business_planning": False, "handoff_relay": True,
                "conversation_checkpoint_transport": "application_sqlite"},
            "groups": {"A": "autogen_text", "B": "autogen_groupchat_readonly",
                       "C": "autogen_groupchat", "D": "autogen_groupchat",
                       "E": "autogen_groupchat", "F": "autogen_groupchat"},
            "metering": "per_text_run_and_legacy_root_call_counts",
            "resource_metering": {
                "token_ledger": True, "rate_estimates": True,
                "provider_invoice": False, "default_limits": "unset",
                "unknown_usage_holds": True, "embedding_metering": False},
            "tool_gateway": "task_registry_proxy",
            "approval_entry": "host_user_proxy_task_scope",
            "question_change_approval": {
                "actions": ["delete", "answer_overwrite"], "human_decision": True,
                "resource_fingerprint": True, "atomic_receipt": True,
                "batch_merge": False, "agent_write_tools": False},
            "source_change_approval": {"archive": True, "human_decision": True, "batch": False},
            "tool_gateway_scope": {
                "task_groups": ["C", "D"], "readonly_registry": True,
                "business_receipts": "existing_services",
                "destructive_tools": False, "all_business_writes_migrated": False,
                "group_operation_proxy": {"E": True, "F": True, "C": True, "D": True,
                                            "business_transaction_authority": "existing_services"}},
            "execution_control": {"stable_root_trace": True, "leases": True,
                "legacy_execution_budget": True, "router_handoff_service": True,
                "collection_governance_relay": True,
                "collection_groupchat": {"enabled_for_new_roots": True,
                    "legacy_checkpoint_resume": "disabled_requires_reconfirmation", "selector": "deterministic",
                    "roles": ["Planner", "SourceFinder", "Collector", "Verifier"]},
                "autogen_role_steps": {"C": ["Planner", "SourceFinder"],
                    "E": ["Planner", "QualityReviewer", "ContentEditor_proposals_only"]},
                "governance_groupchat": {"enabled_for_agent_handoffs": True,
                    "rules_first": True, "editor": "proposals_only", "selector": "deterministic"},
                "qa_groupchat": {"enabled": True, "read_only": True,
                    "roles": ["Planner", "Retriever", "EvidenceInspector", "Answerer", "CitationChecker"],
                    "max_retrieval_rounds": 2, "model_calls_per_answer": 1},
                "graph_groupchat": {"enabled": True,"formal_graph_writes":False,
                    "roles":["Planner","KnowledgeExtractor","GraphAnalyst"],"rules_first":True},
                "learning_groupchat": {"enabled":True,"explicit_actions_only":True,
                    "roles":["Planner","Interviewer","Evaluator"],"automatic_followups":False,
                    "feedback":"explicit_request_only","question_bank_writes":False},
                "autogen_collection_governance_teams": True},
        }

    @application.get("/api/model-status")
    def model_status() -> dict[str, bool]:
        return {"configured": active_model() is not None}

    @application.post("/api/model-status/check")
    def check_model_connection() -> dict[str, bool]:
        current_model = active_model()
        if current_model is None:
            raise HTTPException(503, "Set DEEPSEEK_API_KEY to use the model")
        try:
            current_model.answer("只回答 OK。")
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        return {"available": True}

    @application.post("/api/uploads")
    async def upload(background_tasks: BackgroundTasks, file: UploadFile = File(...)) -> dict:
        if file.content_type not in {"image/png", "image/jpeg", "image/webp", "application/pdf"}:
            raise HTTPException(415, "Only PNG, JPEG, WebP and PDF are supported")
        content = await file.read(50 * 1024 * 1024 + 1)
        try:
            result = await asyncio.to_thread(
                processor.ingest_upload, file.filename or "upload", content, file.content_type,
            )
            process_candidates(background_tasks, result["candidate_ids"])
            return result
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc

    async def capture_link(url: str) -> dict:
        host = (urlsplit(url).hostname or "").lower()
        if host in {"douyin.com", "xiaohongshu.com", "nowcoder.com"} or host.endswith((
            ".douyin.com", ".xiaohongshu.com", ".nowcoder.com",
        )):
            validate_post_url(url)
            page = await browser_probe(url)
            return await asyncio.to_thread(browser_importer.ingest, page)
        feishu = host == "feishu.cn" or host.endswith(".feishu.cn")
        if feishu:
            validate_feishu_url(url)
        try:
            post = await asyncio.to_thread(fetch_web_post, url)
        except RuntimeError as exc:
            if not feishu or "login" not in str(exc).lower():
                raise
            page = await probe_feishu_url(url)
            post = post_from_feishu_page(page, url)
        result = await asyncio.to_thread(processor.ingest_post, post)
        result["status"] = (
            "captured" if result["candidate_count"] else
            "duplicate" if result["skipped_count"] else "lead"
        )
        if result["status"] == "duplicate":
            result["reason"] = "题目已存在或此前已丢弃"
        elif result["status"] == "lead":
            result["reason"] = "页面中未识别到面试题"
        return result

    @application.post("/api/import-link")
    async def import_link(data: LinkRequest, background_tasks: BackgroundTasks) -> dict:
        try:
            result = await capture_link(data.url)
            process_candidates(background_tasks, result.get("candidate_ids", []))
            return result
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @application.post("/api/import-links")
    async def import_links(data: LinkBatchRequest, background_tasks: BackgroundTasks) -> dict:
        results = []
        candidate_ids = []
        for url in data.urls:
            try:
                result = await capture_link(url)
                candidate_ids.extend(result.get("candidate_ids", []))
                results.append({"url": url, **result})
            except (ValueError, RuntimeError) as exc:
                results.append({
                    "url": url, "status": "failed", "candidate_count": 0,
                    "reason": str(exc),
                })
        process_candidates(background_tasks, candidate_ids)
        return {"results": results}

    @application.get("/api/sources")
    def sources() -> list[dict]:
        return repository.list_sources()

    @application.get("/api/quality/sources")
    def source_quality() -> list[dict]:
        evaluator = SourceEvaluator(repository)
        sources = repository.list_sources()
        active_ids = {source["id"] for source in sources}
        sources.extend(source for source in repository.list_agent_sources()
                       if source["id"] not in active_ids)
        return [evaluator.report(source) for source in sources]

    @application.patch("/api/quality/sources/{source_id}/override")
    def set_quality_override(source_id: int, data: QualityOverrideRequest) -> dict:
        try:
            repository.set_source_quality_override(source_id, data.score)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return SourceEvaluator(repository).report(repository.get_source_record(source_id))

    @application.post("/api/quality/batch-tags/preview")
    def preview_batch_tags(data: BatchTagsPreviewRequest) -> dict:
        try:
            return repository.preview_batch_tags(data.question_ids, data.add_tags)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @application.post("/api/quality/batch-tags/apply")
    def apply_batch_tags(data: BatchApplyRequest) -> dict:
        try:
            return repository.apply_quality_preview(data.preview_id, data.confirm, "tags")
        except ValueError as exc:
            raise HTTPException(422 if "Confirmation" in str(exc) else 409, str(exc)) from exc

    @application.post("/api/quality/candidates/cleanup/preview")
    def preview_candidate_cleanup(data: CandidateCleanupPreviewRequest) -> dict:
        try:
            return repository.preview_candidate_cleanup(data.candidate_ids)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @application.post("/api/quality/candidates/cleanup/apply")
    def apply_candidate_cleanup(data: BatchApplyRequest) -> dict:
        try:
            return repository.apply_quality_preview(data.preview_id, data.confirm, "cleanup")
        except ValueError as exc:
            raise HTTPException(422 if "Confirmation" in str(exc) else 409, str(exc)) from exc

    @application.post("/api/sources")
    def create_source(data: SourceCreate) -> dict:
        try:
            return repository.create_source(data.platform, data.keywords, data.daily_limit, data.topic)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @application.post("/api/creators")
    def create_creator(data: CreatorCreate) -> dict:
        try:
            return repository.create_creator(
                data.platform, data.profile_url, data.display_name, data.daily_limit,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @application.patch("/api/sources/{source_id}")
    def set_source(source_id: int, data: SourceUpdate) -> dict:
        try:
            return repository.update_source(source_id, **data.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(404 if "does not exist" in str(exc) else 422, str(exc)) from exc

    @application.delete("/api/sources/{source_id}")
    def archive_source(source_id: int, x_source_approval: str | None = Header(default=None)) -> dict[str, bool]:
        if x_source_approval is None: raise HTTPException(409,'请先预览并确认来源归档')
        from app.sources.change_approval import SourceChangeApproval
        try:return SourceChangeApproval(repository).apply(x_source_approval,source_id)
        except LookupError as exc:raise HTTPException(404,str(exc)) from exc
        except ValueError as exc:raise HTTPException(409,str(exc)) from exc

    @application.post("/api/sources/{source_id}/run")
    async def run_source(source_id: int) -> dict:
        try:
            return await source_service.run(source_id, force=True)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @application.get("/api/source-runs")
    def source_runs() -> list[dict]:
        return repository.list_source_runs()

    @application.get("/api/agent/decisions")
    def agent_decisions() -> list[dict]:
        return repository.list_agent_decisions()

    @application.post("/api/agent/conversations")
    def create_agent_conversation() -> dict:
        return agent_repository.create_conversation()

    @application.get("/api/agent/conversations")
    def agent_conversations() -> list[dict]:
        return agent_repository.list_conversations()

    @application.patch("/api/agent/conversations/{conversation_id}")
    def rename_agent_conversation(conversation_id: int, data: ConversationRenameRequest) -> dict:
        try:
            return agent_repository.rename_conversation(conversation_id, data.title)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @application.delete("/api/agent/conversations/{conversation_id}")
    def delete_agent_conversation(conversation_id: int, response: Response, stop_active: bool = False) -> dict:
        try:
            result=agent_repository.delete_conversation(conversation_id,stop_active=stop_active)
            if result['deleted']:
                if result.get('status')!='absent':
                    from app.agent.conversation_cleanup import cleanup_conversation
                    cleanup_conversation(agent_repository,agent_executor.memory,conversation_id)
            else:response.status_code=202
            return result
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @application.get("/api/agent/conversations/{conversation_id}")
    def agent_conversation(conversation_id: int, include_events: bool = True) -> dict:
        conversation = agent_repository.get_conversation(conversation_id)
        if conversation is None:
            raise HTTPException(404, "Conversation does not exist")
        from app.agent.runtime.router import RouterController
        return {
            "conversation": conversation,
            "messages": agent_repository.list_messages(conversation_id),
            "stream_events": agent_event_broker.store.events(conversation_id) if include_events else [],
            "summaries": router_summaries.list(conversation_id),
            "route_events": agent_repository.list_route_events(conversation_id),
            "router_routes": RouterController.public_routes(root/'agent-runtime.sqlite',conversation_id),
            "route_feedback": agent_repository.list_route_feedback(conversation_id),
            "tool_events": agent_repository.list_conversation_tool_events(conversation_id),
            "workflows": agent_repository.list_workflows(conversation_id),
            "tasks": [{**task,'action_state':agent_executor.actions.read_action_state(task['id'])}
                      for task in agent_repository.list_tasks(conversation_id)],
            "memories": agent_executor.memory.recall_preferences('local_user', str(conversation_id)),
        }

    def _memory_source(conversation_id: int, source_message_id: int) -> dict:
        message = next((item for item in agent_repository.list_messages(conversation_id)
                        if item['id'] == source_message_id), None)
        if message is None or message['role'] != 'user':
            raise HTTPException(422, '长期记忆必须引用当前会话中的用户消息')
        text = message['content']
        if not re.search(r'记住|记一下|以后|今后|默认|长期', text):
            raise HTTPException(422, '只有明确表达记忆意图的用户消息才能写入长期偏好')
        return message

    def _validate_memory_value(message: dict, key: str, value) -> None:
        text = message['content'].lower()
        if key == 'answer.style':
            verbosity = value.get('verbosity') if isinstance(value, dict) else None
            terms = {'concise': ('简洁', '简短', '精炼', '不要太长'),
                     'balanced': ('适中', '平衡', '正常长度'),
                     'detailed': ('详细', '展开', '充分')}
            if verbosity not in terms or not any(term in text for term in terms[verbosity]):
                raise HTTPException(422, '偏好值与用户消息内容不一致')
        elif key == 'preferred_difficulty':
            difficulty = value.get('value') if isinstance(value, dict) else None
            terms = {'basic': ('基础', '简单'), 'advanced': ('进阶', '中等'),
                     'expert': ('高级', '困难'), 'any': ('不限', '任意')}
            if difficulty not in terms or not any(term in text for term in terms[difficulty]):
                raise HTTPException(422, '偏好值与用户消息内容不一致')
        elif key == 'preferred_sources':
            if not isinstance(value, list) or not value or not any(str(item).lower() in text for item in value):
                raise HTTPException(422, '来源偏好值与用户消息内容不一致')

    @application.get("/api/agent/conversations/{conversation_id}/memories")
    def agent_memories(conversation_id: int) -> list[dict]:
        if agent_repository.get_conversation(conversation_id) is None:
            raise HTTPException(404, 'Conversation does not exist')
        return agent_executor.memory.recall_preferences('local_user', str(conversation_id))

    @application.post("/api/agent/conversations/{conversation_id}/memories")
    def remember_agent_memory(conversation_id: int, data: AgentMemoryRequest) -> dict:
        message = _memory_source(conversation_id, data.source_message_id)
        _validate_memory_value(message, data.key, data.value)
        try:
            return agent_executor.memory.remember_preference(
                'local_user', data.key, data.value,
                source_message_id=str(data.source_message_id), conversation_id=str(conversation_id),
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @application.patch("/api/agent/memories/{memory_id}")
    def update_agent_memory(memory_id: str, data: AgentMemoryUpdateRequest) -> dict:
        # The source must belong to the memory's original conversation scope.
        current = agent_executor.memory.get_preference('local_user', memory_id)
        if current is None:
            raise HTTPException(404, 'Memory does not exist')
        conversation_id = current['scope'].get('conversation_id')
        if not conversation_id:
            raise HTTPException(422, '该记忆没有可验证的会话范围')
        message = _memory_source(int(conversation_id), data.source_message_id)
        _validate_memory_value(message, current['key'], data.value)
        try:
            return agent_executor.memory.update(memory_id, data.value,
                expected_version=data.expected_version, source_message_id=str(data.source_message_id))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @application.delete("/api/agent/memories/{memory_id}")
    def forget_agent_memory(memory_id: str, source_message_id: int = Query(..., ge=1)) -> dict:
        current = agent_executor.memory.get_preference('local_user', memory_id)
        if current is None:
            raise HTTPException(404, 'Memory does not exist')
        conversation_id = current['scope'].get('conversation_id')
        if not conversation_id:
            raise HTTPException(422, '该记忆没有可验证的会话范围')
        message = _memory_source(int(conversation_id), source_message_id)
        if not re.search(r'忘记|删除记忆|清除偏好|不再记住', message['content']):
            raise HTTPException(422, '撤销记忆必须引用明确的忘记或清除请求')
        result = agent_executor.memory.forget(memory_id, source_message_id=str(source_message_id))
        return result or {'memory_id': memory_id, 'status': 'revoked'}

    @application.post("/api/agent/conversations/{conversation_id}/messages")
    async def send_agent_message(conversation_id: int, data: AgentMessageRequest) -> dict:
        try:
            return await agent_service.send(conversation_id, data.mode, data.content, data.task_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @application.post("/api/agent/messages/{message_id}/route-feedback")
    def save_agent_route_feedback(message_id: int, data: AgentRouteFeedbackRequest) -> dict:
        try:
            return agent_repository.save_route_feedback(message_id, data.corrected_intent)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @application.get("/api/agent/tasks/{task_id}")
    def agent_task(task_id: int) -> dict:
        task = agent_repository.get_task(task_id)
        if task is None:
            raise HTTPException(404, "Task does not exist")
        from app.agent.runtime.router import RouterController
        task={**task,'action_state':agent_executor.actions.read_action_state(task_id)}
        return {"task": task, "events": agent_repository.list_events(task_id),
                "router_routes": RouterController.public_routes(root/'agent-runtime.sqlite',task['conversation_id']),
                "knowledge_goal": agent_executor.improvement.goal(task_id,task['version']),
                "runs": agent_repository.list_runs(task_id),
                "workflows": [turn for turn in agent_repository.list_workflows(task["conversation_id"])
                              if turn['task_id'] == task_id]}

    @application.get("/api/agent/tasks/{task_id}/trace")
    def agent_task_trace(task_id: int) -> dict:
        trace = agent_repository.export_trace(task_id)
        if trace is None:
            raise HTTPException(404, "Task does not exist")
        return trace

    @application.post("/api/agent/tasks/{task_id}/approve")
    def approve_agent_task(task_id: int, data: AgentApprovalRequest,
                           background_tasks: BackgroundTasks) -> dict:
        try:
            task = agent_executor.user_proxy.approve_task(task_id, data.version)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if task["plan"]["schedule"] != "once":
            agent_repository.ensure_schedule(task_id)
        background_tasks.add_task(agent_service.execute_approved_task, task_id)
        return task

    @application.post("/api/agent/tasks/{task_id}/pause")
    async def pause_agent_task(task_id: int) -> dict:
        try:
            task = agent_repository.set_task_status(task_id, "paused")
            if not any(run['status']=='running' for run in agent_repository.list_runs(task_id)):
                await router_summaries.summarize(task_id)
            return task
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @application.post("/api/agent/tasks/{task_id}/resume")
    def resume_agent_task(task_id: int, background_tasks: BackgroundTasks, data: AgentResumeRequest | None = None) -> dict:
        from app.agent.task_actions import ActionBlocked
        try:
            task,dispatch = agent_repository.request_resume(task_id,
                version=data.version if data else None,request_id=data.request_id if data else None)
        except ActionBlocked as exc:
            raise HTTPException(409,exc.state) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if dispatch:background_tasks.add_task(agent_service.execute_approved_task, task_id)
        return task

    @application.post("/api/agent/tasks/{task_id}/cancel")
    async def cancel_agent_task(task_id: int) -> dict:
        try:
            task = agent_repository.set_task_status(task_id, "cancelled")
            if not any(run['status']=='running' for run in agent_repository.list_runs(task_id)):
                await router_summaries.summarize(task_id)
            return task
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @application.get("/api/agent/templates")
    def agent_templates() -> list[dict]:
        return agent_repository.list_templates()

    @application.get("/api/agent/schedules")
    def agent_schedules() -> list[dict]:
        return agent_repository.list_schedules()

    @application.patch("/api/agent/schedules/{schedule_id}")
    def update_agent_schedule(schedule_id: int, data: AgentScheduleUpdate) -> dict:
        try:
            return agent_repository.update_schedule(
                schedule_id, **data.model_dump(exclude_unset=True),
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @application.delete("/api/agent/schedules/{schedule_id}")
    def delete_agent_schedule(schedule_id: int) -> dict[str, bool]:
        try:
            agent_repository.archive_schedule(schedule_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"archived": True}

    @application.post("/api/agent/templates")
    def save_agent_template(data: AgentTemplateRequest) -> dict:
        task = agent_repository.get_task(data.task_id)
        if task is None:
            raise HTTPException(404, "Task does not exist")
        return agent_repository.save_template(data.name, TaskPlan.model_validate(task["plan"]))

    @application.post("/api/agent/templates/{template_id}/use")
    def use_agent_template(template_id: int, data: AgentTemplateUseRequest) -> dict:
        template = agent_repository.get_template(template_id)
        if template is None or agent_repository.get_conversation(data.conversation_id) is None:
            raise HTTPException(404, "Template or conversation does not exist")
        instruction = f"使用模板：{template['name']}"
        task = agent_repository.create_task(
            data.conversation_id, instruction, TaskPlan.model_validate(template["plan"]),
        )
        agent_repository.add_message(data.conversation_id, "user", "task", instruction, task["id"])
        agent_repository.add_message(
            data.conversation_id, "assistant", "task", "已载入任务模板，请确认后执行。", task["id"],
        )
        return task

    @application.get("/api/agent/sources")
    def agent_sources() -> list[dict]:
        return repository.list_agent_sources()

    @application.post("/api/agent/discover")
    async def discover_sources() -> dict:
        source_scout.model = active_model()
        runs = await source_scout.run_due()
        return {"source_count": len(runs), "new_questions": sum(run["question_count"] for run in runs)}

    @application.post("/api/agent/sources/{source_id}/restore")
    def restore_agent_source(source_id: int) -> dict:
        try:
            return repository.restore_agent_source(source_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @application.get("/api/schedule")
    def get_schedule() -> dict:
        try:
            return schedule_status()
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @application.put("/api/schedule")
    def set_schedule(data: ScheduleUpdate) -> dict:
        try:
            return install_schedule(data.daily_at)
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @application.get("/api/media/{digest}")
    def media(digest: str):
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise HTTPException(404, "Media not found")
        matches = list((media_store.root / digest[:2]).glob(f"{digest}.*"))
        if not matches:
            raise HTTPException(404, "Media not found")
        return FileResponse(matches[0])

    @application.get("/api/candidates")
    def candidates(background_tasks: BackgroundTasks, status: str = "pending") -> list[dict]:
        if status == "pending" and not automatic_publication:
            processor.model = active_model()
            background_tasks.add_task(processor.enrich_pending_candidates)
        return repository.list_candidates(status)

    @application.get("/api/candidates/{candidate_id}")
    def candidate(candidate_id: int) -> dict:
        result = repository.get_candidate(candidate_id)
        if result is None:
            raise HTTPException(404, "Candidate not found")
        result["suggestion"] = repository.suggest_category(result["normalized_text"])
        result["similar"] = suggest_similar(repository, candidate_id)
        return result

    @application.post("/api/candidates/{candidate_id}/recheck")
    def recheck_candidate(candidate_id: int) -> dict:
        current = repository.get_candidate(candidate_id)
        if current is None or current["status"] != "pending":
            raise HTTPException(409, "Candidate is missing or already reviewed")
        repository.save_candidate_assessment(candidate_id, None)
        processor.model = active_model()
        processor.quality_gate.review_calls = 0
        return processor.quality_gate.assess(candidate_id)

    @application.post("/api/candidates/{candidate_id}/generate-answer")
    def generate_candidate_answer(candidate_id: int) -> dict:
        current_model = active_model()
        if current_model is None:
            raise HTTPException(503, "Set DEEPSEEK_API_KEY to generate answers")
        processor.model = current_model
        existing = repository.get_candidate(candidate_id)
        if existing is None or existing["status"] != "pending":
            raise HTTPException(409, "Candidate is missing or already reviewed")
        if processor.quality_gate.assess(candidate_id)["verdict"] != "pass":
            raise HTTPException(409, "请先审核题目质量或合并重复题，再生成答案")
        try:
            answer = AnswerService(repository, current_model).generate_candidate(candidate_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        return {"answer": answer, "status": "ai_draft"}

    @application.post("/api/candidates/{candidate_id}/approve")
    def approve(candidate_id: int, data: Approval) -> dict[str, int]:
        try:
            processor.model = active_model()
            processor.quality_gate.assess(candidate_id)
            question_id = repository.approve(candidate_id, data.category, data.tags,category_id=data.category_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        current_model = active_model()
        if current_model is not None and repository.get_question(question_id)["answer_status"] is None:
            try:
                AnswerService(repository, current_model).generate(question_id)
            except RuntimeError:
                pass
        return {"question_id": question_id}

    @application.post("/api/candidates/{candidate_id}/merge/{question_id}")
    def merge(candidate_id: int, question_id: int) -> dict[str, bool]:
        try:
            repository.merge_candidate(candidate_id, question_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"merged": True}

    @application.post("/api/candidates/{candidate_id}/reject")
    def reject_candidate(candidate_id: int, data: CandidateRejectRequest | None = None) -> dict[str, bool]:
        try:
            FeedbackService(repository).reject_candidate(candidate_id, data.reason if data else None)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"rejected": True}

    @application.post("/api/candidates/{candidate_id}/restore")
    def restore_candidate(candidate_id: int) -> dict[str, bool]:
        try:
            FeedbackService(repository).restore_candidate(candidate_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"restored": True}

    @application.get("/api/questions")
    def questions(category: str | None = None, query: str | None = None,
                  difficulty: Literal["basic", "advanced", "expert", "unknown"] | None = None,
                  category_id: int | None = Query(default=None,ge=1),
                  question_type: Literal['concept','principle','implementation','design','troubleshooting','experience','unknown'] | None = None) -> list[dict]:
        try:
            return repository.list_questions(category=category, query=query, difficulty=difficulty,category_id=category_id,question_type=question_type)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc

    @application.patch("/api/questions/{question_id}/difficulty")
    def update_difficulty(question_id: int, data: DifficultyUpdate) -> dict:
        try:
            changed = repository.update_question_difficulty(question_id, data.difficulty, data.reason)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not changed:
            raise HTTPException(404, "Question not found")
        return {"updated": True}

    @application.get("/api/questions/{question_id}")
    def question(question_id: int) -> dict:
        result = repository.get_question(question_id)
        if result is None:
            raise HTTPException(404, "Question not found")
        return result

    @application.post("/api/questions/{question_id}/feedback")
    def question_feedback(question_id: int, data: QuestionFeedbackRequest) -> dict:
        try:
            return FeedbackService(repository).record_question(question_id, data.kind, data.reason)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @application.delete("/api/questions/{question_id}")
    def delete_question(question_id: int, x_question_approval: str | None = Header(default=None)) -> dict[str, bool]:
        if x_question_approval is None:
            raise HTTPException(409,'请先预览并确认删除，再提交审批标识')
        return invoke_question_change(question_changes.apply,x_question_approval,question_id,'delete',{})

    @application.patch("/api/questions/{question_id}/classification")
    def update_classification(question_id: int, data: Approval) -> dict[str, bool]:
        try:
            changed = repository.update_question_classification(question_id, data.category, data.tags,category_id=data.category_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not changed:
            raise HTTPException(404, "Question not found")
        return {"updated": True}

    @application.put("/api/questions/{question_id}/answer")
    def update_answer(question_id: int, data: AnswerUpdate, x_question_approval: str | None = Header(default=None)) -> dict[str, bool]:
        if x_question_approval is None:
            raise HTTPException(409,'请先预览并确认答案修改，再提交审批标识')
        return invoke_question_change(question_changes.apply,x_question_approval,question_id,
            'answer_overwrite',{'text':data.text,'status':data.status})

    @application.post("/api/questions/{question_id}/generate-answer")
    def generate_answer(question_id: int) -> dict:
        current_model = active_model()
        if current_model is None:
            raise HTTPException(503, "Set DEEPSEEK_API_KEY to generate answers")
        try:
            answer = AnswerService(repository, current_model).generate(question_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        return {"answer": answer, "status": "ai_draft"}

    @application.post("/api/questions/{question_id}/format-source-answer")
    def format_source_answer(question_id: int) -> dict:
        try:
            answer = AnswerService(repository, active_model()).format_source(question_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"answer": answer, "status": "source_formatted"}

    @application.get("/api/search")
    def search(query: str) -> list[dict]:
        search_service.model = active_model()
        return search_service.search(query, read_only=True)

    @application.post("/api/ask")
    def ask(data: AskRequest) -> dict:
        try:
            search_service.model = active_model()
            return search_service.ask(data.query, read_only=True)
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    web_root = Path(__file__).with_name("web")
    application.mount("/static", StaticFiles(directory=web_root), name="static")

    @application.get("/")
    def homepage():
        return FileResponse(web_root / "index.html")

    return application


app = create_app(Path(setting("INTERVIEW_BANK_DATA", "local-data/app")), seed_defaults=True)
