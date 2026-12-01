import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

import fitz

from app.answers.service import AnswerService
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.search.service import AnswerModel
from app.sources.contracts import SourcePost


QUESTION_LINE = re.compile(r"^\s*(?:\d+[.、)）]\s*)?([^?？\n]{4,180}[?？])\s*$")
NUMBERED_PROMPT = re.compile(
    r"^\s*\d+[.、)）]\s*((?:请(?:介绍|解释|说明|描述|谈谈|讲讲|分析|比较|设计|说说)"
    r"|什么|如何|怎么|为什么|讲讲|谈谈|介绍|解释|说明|设计|描述|比较|对比)"
    r"[^:：?？\n]{2,180}[?？]?)\s*$"
)
CAPTION_QUESTION = re.compile(r"(?:面试原题|面试题)[：:\s#]*([^?？\n]{5,180}[?？])")
NUMBERED_LINE = re.compile(r"^\s*\d+[.、)）]\s*(.+)$")
QUESTION_OPENING = re.compile(r"^(?:什么|为什么|如何|怎么|你(?:的|怎么|认为)|讲一下|请(?:介绍|解释|说明))")
ANSWER_START = re.compile(
    r"^\s*(?:\*\*)?(?:答(?:案)?|参考答案|解析)\s*(?:\*\*)?\s*[：:]\s*(?:\*\*)?\s*(.*)$"
)
INLINE_ANSWER = re.compile(
    r"^(.*?[?？])\s*(?:\*\*)?(?:答(?:案)?|参考答案|解析)\s*(?:\*\*)?\s*[：:]\s*(?:\*\*)?\s*(.*)$"
)
ADVANCED_QUESTION = re.compile(
    r"如何(?:设计|实现|优化|排查)|为什么|原理|高可用|性能|并发|事务|故障|权衡|架构|分布式|源码|如何保证"
)


def _matches_difficulty(question: str, difficulty: str) -> bool:
    if difficulty == "any":
        return True
    from app.processing.quality import assess_difficulty
    return assess_difficulty(question)["level"] == difficulty


def _without_heading(line: str) -> str:
    return re.sub(r"^\s{0,3}#{1,6}\s+", "", line)


def _logical_lines(text: str) -> list[str]:
    lines: list[str] = []
    pending = ""

    def flush() -> None:
        nonlocal pending
        if pending:
            if NUMBERED_LINE.match(pending):
                lines.append(pending)
            else:
                lines.extend(part.strip() for part in re.findall(r"[^?？]+[?？]|[^?？]+$", pending) if part.strip())
            pending = ""

    for raw_line in text.splitlines():
        line = _without_heading(re.sub(r"[\u200b-\u200d\u2060\ufeff]", "", raw_line)).strip()
        line = re.sub(r"\[([^\]\n]+)\]\([^)\s]+\)", r"\1", line)
        line = re.sub(r"(?:\s*[·•]\s*(?:抖音|小红书|B站))+\s*$", "", line)
        line = re.sub(
            r"^[-*+]\s*(?:[\U0001f7e2\U0001f7e1\U0001f534]\s*)?(?=\d+[.、)）])",
            "", line,
        )
        if not line or ANSWER_START.match(line) or NUMBERED_LINE.match(line):
            flush()
            if line:
                numbered = NUMBERED_LINE.match(line)
                # Article headings are not wrapped OCR questions. Holding an
                # arbitrary numbered heading joins every following paragraph
                # until the next number, turning advice into an invented prompt.
                can_wrap = numbered and (
                    NUMBERED_PROMPT.match(line)
                    or re.search(r"[?？]|哪些|是否|怎样|如何|怎么|为什么|原理|区别|机制", numbered.group(1))
                )
                pending = line if can_wrap else ""
                if not pending:
                    lines.append(line)
            continue
        if pending and not pending.endswith(("?", "？")) and not QUESTION_OPENING.match(line):
            pending += line
        else:
            flush()
            if QUESTION_OPENING.match(line) and not line.endswith(("?", "？")):
                pending = line
            else:
                lines.append(line)
    flush()
    return lines


def split_questions(text: str) -> list[str]:
    questions: list[str] = []
    for line in _logical_lines(text):
        caption_questions = [match.group(1).strip() for match in CAPTION_QUESTION.finditer(line)]
        if caption_questions:
            questions.extend(caption_questions)
            continue
        numbered = NUMBERED_PROMPT.match(line)
        if numbered:
            questions.append(numbered.group(1).strip())
            continue
        numbered_line = NUMBERED_LINE.match(line)
        if numbered_line and re.search(r"[?？]", numbered_line.group(1)):
            questions.append(numbered_line.group(1).strip())
            continue
        match = QUESTION_LINE.match(line)
        if match:
            questions.append(match.group(1).strip())
    return [
        question for question in questions
        if not re.fullmatch(r"[^\w]*(?:这|那|它)(?:是)?(?:什么|啥)[?？]", question)
        and not re.match(r"[^\w]*你学完", question)
    ]


def extract_question_answers(text: str) -> list[tuple[str, str | None]]:
    pairs: list[tuple[str, str | None]] = []
    current: str | None = None
    answer_lines: list[str] = []
    collecting_answer = False

    def finish() -> None:
        if current is not None:
            answer = "\n".join(line for line in answer_lines if line).strip()
            pairs.append((current, answer or None))

    lines = _logical_lines(text)
    next_meaningful: list[str | None] = [None] * len(lines)
    following: str | None = None
    for index in range(len(lines) - 1, -1, -1):
        next_meaningful[index] = following
        if lines[index].strip():
            following = lines[index]

    for index, line in enumerate(lines):
        plain_line = _without_heading(line)
        inline = INLINE_ANSWER.match(plain_line)
        marker = ANSWER_START.match(plain_line)
        if marker:
            if current is not None:
                if collecting_answer:
                    answer_lines.append(line.strip())
                else:
                    answer_lines = [marker.group(1).strip()]
                collecting_answer = True
            continue
        clear_next_answer = bool(ANSWER_START.match(_without_heading(next_meaningful[index] or "")))
        if collecting_answer and not (
            NUMBERED_PROMPT.match(plain_line) or CAPTION_QUESTION.search(plain_line)
            or (split_questions(plain_line) and (
                clear_next_answer or next_meaningful[index] is None
            ))
        ):
            answer_lines.append(line.strip())
            continue
        questions = split_questions(inline.group(1) if inline else plain_line)
        if questions:
            finish()
            pairs.extend((question, None) for question in questions[:-1])
            current = questions[-1]
            answer_lines = [inline.group(2).strip()] if inline else []
            collecting_answer = inline is not None
            continue
        if current is None:
            continue
        if not collecting_answer and plain_line.strip():
            # Only bind a source answer when its marker follows the question.
            # Once ordinary post content starts, a later answer marker belongs
            # to another section and must not be attached to this question.
            finish()
            current = None
            answer_lines = []
            continue
        if collecting_answer:
            answer_lines.append(line.strip())
    finish()
    return pairs


@dataclass
class EvidenceQuestion:
    question: str
    answer: str | None
    asset_sha256: str | None
    answer_asset_sha256: str | None
    location: str
    ocr_text: str | None
    segment_index: int
    confidence: str = "high"


def _leading_answer(text: str) -> str | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    marker = ANSWER_START.match(_without_heading(lines[0]))
    if marker is None:
        return None
    answer_lines = [marker.group(1).strip()]
    for line in lines[1:]:
        plain_line = _without_heading(line)
        if NUMBERED_PROMPT.match(plain_line) or CAPTION_QUESTION.search(plain_line):
            break
        answer_lines.append(line)
    return "\n".join(line for line in answer_lines if line).strip() or None


def _extract_segments(segments: list[tuple[str, str | None, str]]) -> list[EvidenceQuestion]:
    questions: list[EvidenceQuestion] = []
    for index, (text, sha256, location) in enumerate(segments):
        if questions and questions[-1].segment_index == index - 1 and questions[-1].answer is None:
            answer = _leading_answer(text)
            if answer:
                previous = questions[-1]
                previous.answer = answer
                previous.confidence = "low"
                previous.answer_asset_sha256 = sha256
                previous.location = f"{previous.location}-{location}"
                if previous.ocr_text is not None or sha256 is not None:
                    previous.ocr_text = f"{previous.ocr_text or ''}\n{location}\n{text}".strip()
                if previous.asset_sha256 is None:
                    previous.asset_sha256 = sha256
        for question, answer in extract_question_answers(text):
            questions.append(EvidenceQuestion(
                question, answer, sha256, sha256 if answer else None, location,
                text if sha256 else None, index,
            ))
    return questions


def default_ocr(content: bytes) -> str:
    from rapidocr_onnxruntime import RapidOCR

    result, _ = RapidOCR()(content)
    if not result:
        return ""
    return "\n".join(item[1] for item in result)


class DocumentProcessor:
    def __init__(
        self,
        repository: QuestionRepository,
        media_store: MediaStore,
        ocr: Callable[[bytes], str] = default_ocr,
        model: AnswerModel | None = None,
        model_getter=None,
    ):
        self.repository = repository
        self.media_store = media_store
        self.ocr = ocr
        self.model = model
        self.model_getter = model_getter
        self._quality_gate = None

    @property
    def model(self):
        return self.model_getter() if getattr(self, 'model_getter', None) is not None else self._model

    @model.setter
    def model(self, value):
        self._model = value

    def _run_ocr(self, content: bytes) -> str:
        from app.llm.metering import meter_external_call
        return meter_external_call(len(content), self.ocr, content,
                                   model='ocr', group='C')

    @property
    def quality_gate(self):
        from app.processing.quality import QuestionQualityGate, local_title_embeddings
        if self._quality_gate is None:
            self._quality_gate = QuestionQualityGate(
                self.repository, embedder=local_title_embeddings() if self.model is not None else None,
            )
        self._quality_gate.model = self.model
        return self._quality_gate

    def _candidate_result(self, candidate_ids: list[int], pending_before: set[int]) -> dict:
        unique_ids = list(dict.fromkeys(candidate_ids))
        new_ids = [
            candidate_id for candidate_id in unique_ids
            if candidate_id not in pending_before
            and self.repository.get_candidate(candidate_id)["status"] == "pending"
        ]
        return {
            "candidate_count": len(new_ids), "candidate_ids": new_ids,
            "skipped_count": len(unique_ids) - len(new_ids),
        }

    def enrich_candidates(self, candidate_ids: list[int]) -> None:
        if self.model is None:
            return
        service = AnswerService(self.repository, self.model)
        for candidate_id in dict.fromkeys(candidate_ids):
            candidate = self.repository.get_candidate(candidate_id)
            if candidate is None or candidate["status"] != "pending":
                continue
            if self.quality_gate.assess(candidate_id)["verdict"] != "pass":
                continue
            if candidate["source_answer"] or candidate["answer_draft"]:
                continue
            try:
                service.generate_candidate(candidate_id)
            except Exception as exc:
                self.repository.set_candidate_answer_error(candidate_id, str(exc))

    def enrich_pending_candidates(self, limit: int = 100) -> None:
        pending = self.repository.list_candidates("pending")
        candidate_ids = [
            item["id"] for item in pending
            if not item["source_answer"] and not item["answer_draft"]
        ][:max(1, limit)]
        self.enrich_candidates(candidate_ids)

    def ingest_upload(self, filename: str, content: bytes, mime_type: str) -> dict:
        pending_before = {item["id"] for item in self.repository.list_candidates()}
        asset = self.media_store.save(content, mime_type)
        pages: list[tuple[str, str]] = []
        if mime_type == "application/pdf":
            with fitz.open(stream=content, filetype="pdf") as document:
                for index, page in enumerate(document):
                    text = page.get_text().strip()
                    if not text:
                        pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2))
                        text = self._run_ocr(pixmap.tobytes("png"))
                    pages.append((f"page {index + 1}", text))
        elif mime_type.startswith("image/"):
            pages.append(("image 1", self._run_ocr(content)))
        else:
            raise ValueError(f"Unsupported document type: {mime_type}")

        candidate_ids: list[int] = []
        for location, text in pages:
            self.repository.add_document_chunk(asset.sha256, location, text)
        for item in _extract_segments([(text, asset.sha256, location) for location, text in pages]):
            post = SourcePost(
                platform="upload",
                source_id=asset.sha256,
                title=filename,
                body_text=item.ocr_text or "",
                fetched_at=datetime.now(timezone.utc),
                assets=[asset],
            )
            candidate_ids.append(
                self.repository.add_candidate(
                    post,
                    item.question,
                    source_answer=item.answer,
                    answer_evidence_asset_sha256=item.answer_asset_sha256,
                    evidence_asset_sha256=item.asset_sha256,
                    evidence_location=item.location,
                    evidence_confidence=item.confidence,
                    ocr_text=item.ocr_text,
                )
            )
        return {
            "sha256": asset.sha256,
            "local_path": asset.local_path,
            **self._candidate_result(candidate_ids, pending_before),
        }

    def ingest_post(
        self, post: SourcePost, *, require_source_answer: bool = False,
        limit: int | None = None, difficulty: str = "any",
        source_config_id: int | None = None,
        source_context: str | None = None,
    ) -> dict:
        pending_before = {item["id"] for item in self.repository.list_candidates()}
        candidate_ids: list[int] = []
        sources = [(post.body_text, None, "post text")]
        for index, asset in enumerate(post.assets, start=1):
            if not asset.mime_type.startswith("image/"):
                continue
            path = (self.media_store.root / asset.local_path).resolve()
            if not path.is_relative_to(self.media_store.root.resolve()):
                raise ValueError("Media path is outside local storage")
            ocr_text = (
                post.ocr_text_by_sha256[asset.sha256]
                if asset.sha256 in post.ocr_text_by_sha256 else self._run_ocr(path.read_bytes())
            )
            sources.append((ocr_text, asset.sha256, f"image {index}"))
        evidence = {}
        for item in _extract_segments(sources):
            key=' '.join(item.question.split())
            previous=evidence.get(key)
            if (previous is None or item.answer and not previous.answer
                    or bool(item.answer) == bool(previous.answer)
                    and item.asset_sha256 and not previous.asset_sha256):
                evidence[key]=item
        selected = [item for item in evidence.values() if not re.search(r"\.(?:md|markdown)(?:[)\]）]*)?$",item.question,re.I)]
        if source_context and limit is not None:
            from app.processing.quality import _topic_result
            priority = {'related': 0, 'uncertain': 1, 'unrelated': 2}
            selected.sort(key=lambda item: (priority[_topic_result(item.question, source_context)], not bool(item.answer)))
        for item in selected:
            if require_source_answer and not item.answer:
                continue
            if limit is not None and len(candidate_ids) >= limit:
                break
            candidate_ids.append(
                self.repository.add_candidate(
                    post,
                    item.question,
                    source_answer=item.answer,
                    answer_evidence_asset_sha256=item.answer_asset_sha256,
                    evidence_asset_sha256=item.asset_sha256,
                    evidence_location=item.location,
                    evidence_confidence=item.confidence,
                    ocr_text=item.ocr_text,
                    source_config_id=source_config_id,
                    source_context=source_context,
                    requested_difficulty=difficulty,
                )
            )
        return self._candidate_result(candidate_ids, pending_before)
