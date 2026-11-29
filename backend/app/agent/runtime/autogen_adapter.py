"""A/B text runtime with real AutoGen AgentChat, persistent events and call guards.

This first migration slice supports no native tools, checkpoint restore, group
handoff or arbitrary component loading. Legacy C–F execution remains separate.
"""
import asyncio
import hashlib
import json
import sqlite3
from importlib.metadata import version
from pathlib import Path
from contextlib import contextmanager

from autogen_agentchat.agents import AssistantAgent
from autogen_agentchat.base import TaskResult
from autogen_agentchat.messages import ModelClientStreamingChunkEvent, TextMessage
from autogen_core import CancellationToken

from app.agent.runtime.contracts import RunRequest, RuntimeEvent
from app.agent.runtime.guards import GuardStore, BudgetExhausted
from app.agent.runtime.model_client import TextModelBridge


class AutoGenAdapter:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.guards = GuardStore(self.path)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runtime_text_runs (
                  run_id TEXT PRIMARY KEY, input_hash TEXT NOT NULL, status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runtime_text_events (
                  run_id TEXT NOT NULL REFERENCES runtime_text_runs(run_id),
                  sequence INTEGER NOT NULL, event_json TEXT NOT NULL,
                  PRIMARY KEY(run_id, sequence));
                CREATE TABLE IF NOT EXISTS runtime_text_scopes (
                  run_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS runtime_deleted_conversations (conversation_id TEXT PRIMARY KEY);
            """)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def describe():
        return {"framework": "autogen-agentchat", "framework_version": version("autogen-agentchat"),
                "groups": ["A", "B", "Router", "F"], "text_stream": True, "tools": False,
                "checkpoint_restore": False, "handoff": False, "event_replay": True}

    def _record(self, request, sequence, kind, text="", *, status=None):
        event = RuntimeEvent(run_id=request.run_id, trace_id=request.trace_id,
                             sequence=sequence, type=kind, text=text)
        with self._connect() as db:
            scope=db.execute('SELECT deleted FROM runtime_text_scopes WHERE run_id=?',(request.run_id,)).fetchone()
            deleted=db.execute('SELECT 1 FROM runtime_deleted_conversations WHERE conversation_id=?',(request.conversation_id,)).fetchone()
            if deleted or scope and scope['deleted']:raise RuntimeError('会话已删除，忽略迟到输出')
            db.execute("INSERT INTO runtime_text_events VALUES (?,?,?)",
                       (request.run_id, sequence, event.model_dump_json()))
            if status:
                db.execute("UPDATE runtime_text_runs SET status=? WHERE run_id=?", (status, request.run_id))
        return event

    async def stream(self, request: RunRequest, provider, messages):
        from app.llm.metering import resource_scope
        # A caller may request the next event from another asyncio task. Keep
        # framework/usage ContextVars in one owned producer task for its lifetime.
        queue=asyncio.Queue(maxsize=16)
        async def produce():
            try:
                with resource_scope(self.path,request.root_task_id,request.trace_id,request.group):
                    iterator=self._stream(request,provider,messages)
                    try:
                        async for event in iterator:await queue.put(('event',event))
                    finally:await iterator.aclose()
                await queue.put(('done',None))
            except asyncio.CancelledError:
                raise
            except BaseException as error:
                await queue.put(('error',error))
        pending=asyncio.create_task(produce())
        try:
            while True:
                kind,value=await queue.get()
                if kind=='done':return
                if kind=='error':raise value
                yield value
        finally:
            if not pending.done():pending.cancel()
            await asyncio.gather(pending,return_exceptions=True)

    async def _stream(self, request: RunRequest, provider, messages):
        if not messages or any(m.get("role") not in {"system", "user"} or not isinstance(m.get("content"), str)
                               for m in messages):
            raise ValueError("Invalid text context")
        fingerprint = hashlib.sha256(json.dumps(
            {"request": request.model_dump(), "messages": messages},
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        with self._connect() as db:
            if db.execute('SELECT 1 FROM runtime_deleted_conversations WHERE conversation_id=?',(request.conversation_id,)).fetchone():
                raise RuntimeError('会话已删除，不再启动模型运行')
            inserted = db.execute("INSERT OR IGNORE INTO runtime_text_runs VALUES (?,?,'running')",
                                  (request.run_id, fingerprint)).rowcount
            db.execute('INSERT OR IGNORE INTO runtime_text_scopes(run_id,conversation_id) VALUES (?,?)',(request.run_id,request.conversation_id))
            saved = db.execute("SELECT * FROM runtime_text_runs WHERE run_id=?", (request.run_id,)).fetchone()
        if not inserted:
            if saved["input_hash"] != fingerprint:
                raise RuntimeError("同一运行标识的输入发生冲突")
            if saved["status"] != "completed":
                raise RuntimeError("该运行正在执行或已中断，请先检查状态，不会自动重跑")
            with self._connect() as db:
                replay = db.execute("SELECT event_json FROM runtime_text_events WHERE run_id=? ORDER BY sequence",
                                    (request.run_id,)).fetchall()
            for row in replay:
                yield RuntimeEvent.model_validate_json(row["event_json"])
            return
        reservation = None
        started = False
        seq = 0
        bridge = TextModelBridge(provider, max_output_tokens=request.max_output_tokens)
        token = CancellationToken()
        iterator = None
        terminal_committed = False
        try:
            self.guards.create_budget(request.root_task_id, model_calls=request.model_call_limit, tool_calls=0)
            reservation = self.guards.reserve(request.root_task_id, kind="model",
                operation_key=request.run_id, task_revision=request.task_revision)
            system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
            agent = AssistantAgent('Router' if request.group=='Router' else f"{request.group}_answer", model_client=bridge,
                system_message=system or "简洁、如实回答当前用户，不调用工具。",
                model_client_stream=True, max_tool_iterations=1)
            task = [TextMessage(content=m["content"], source="user") for m in messages if m["role"] == "user"]
            if not task:
                raise ValueError("Missing user input")
            if bridge.remaining_tokens([]) < sum(len(m["content"].encode()) for m in messages):
                raise ValueError("Context exceeds the bounded model profile")
            seq += 1
            yield self._record(request, seq, "run.started")
            from app.llm.metering import meter_request
            with meter_request(messages,request.max_output_tokens,getattr(provider,'chat_model','injected_provider')) as usage:
                self.guards.dispatch(reservation.reservation_id)
                started = True
                iterator = agent.run_stream(task=task, cancellation_token=token)
                text_parts = []
                saw_final = False
                async for item in iterator:
                    if isinstance(item, ModelClientStreamingChunkEvent):
                        text_parts.append(item.content)
                        if usage:usage.output(item.content)
                        seq += 1
                        yield self._record(request, seq, "text.delta", item.content)
                    elif isinstance(item, TaskResult):
                        saw_final = True
                if not saw_final:
                    raise RuntimeError("Incomplete framework response")
            self.guards.settle(reservation.reservation_id)
            seq += 1
            completed = self._record(request, seq, "run.completed", "".join(text_parts), status="completed")
            terminal_committed = True
            yield completed
        except BudgetExhausted:
            if reservation and self.guards.reservation(reservation.reservation_id).state=='reserved':
                self.guards.release(reservation.reservation_id)
            seq += 1
            self._record(request, seq, "run.failed", "模型调用预算不足，已暂停。", status="paused")
            raise RuntimeError("模型调用预算不足，已暂停。") from None
        except BaseException as error:
            if terminal_committed:
                raise
            token.cancel()
            if reservation:
                state = self.guards.reservation(reservation.reservation_id).state
                if state == 'dispatched':
                    self.guards.hold_unknown(reservation.reservation_id)
                elif state == 'reserved':
                    self.guards.release(reservation.reservation_id)
            seq += 1
            cancelled = isinstance(error, (asyncio.CancelledError, GeneratorExit))
            self._record(request, seq, "run.cancelled" if cancelled else "run.failed",
                         "生成已停止。" if cancelled else "模型响应中断，未自动重试。",
                         status="cancelled" if cancelled else "failed")
            if cancelled:
                raise
            raise RuntimeError("模型响应中断，未自动重试。") from None
        finally:
            if iterator is not None:
                await iterator.aclose()
            await bridge.close()
