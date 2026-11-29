import hashlib
import asyncio
import inspect
import logging
import re
from math import sqrt
from pathlib import Path
from typing import Protocol

from rank_bm25 import BM25Plus

from app.questions.repository import QuestionRepository
from app.search.embeddings import LocalEmbeddings
from app.sources.relevance import TECHNICAL_TERMS, mentions_term


logger = logging.getLogger(__name__)
COMMON_TERMS = {"如何", "什么", "怎么", "哪些", "是否", "一个", "一下", "请问", "介绍", "说说", "谈谈"}


class AnswerModel(Protocol):
    def answer(self, prompt: str) -> str: ...


def _terms(text: str) -> list[str]:
    result = re.findall(r"[a-z0-9]+", text.casefold())
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        result.extend(run[index:index + 2] for index in range(max(1, len(run) - 1)))
    return [term for term in result if term not in COMMON_TERMS]


def _cosine(first: list[float], second: list[float]) -> float:
    if len(first) != len(second) or not first:
        return 0.0
    denominator = sqrt(sum(value * value for value in first)) * sqrt(sum(value * value for value in second))
    return sum(left * right for left, right in zip(first, second)) / denominator if denominator else 0.0


class SearchService:
    def __init__(
        self, repository: QuestionRepository, model: AnswerModel | None = None,
        embedder=None,
    ):
        self.repository = repository
        self.model = model
        self.embedder = embedder
        self.knowledge = None

    def _embedding_provider(self):
        if self.embedder is False:
            return None
        if self.embedder is not None:
            return self.embedder
        embed = getattr(self.model, "embed", None)
        if callable(embed) and (
            not hasattr(self.model, "embedding_model") or self.model.embedding_model
        ):
            return self.model
        root = Path(__file__).resolve().parents[3]
        return LocalEmbeddings(root / "local-data" / "models")

    def _documents(self) -> list[dict]:
        documents = []
        questions, chunks = self.repository.list_search_entries()
        for question in questions:
            content = "\n".join(filter(None, [
                question["title"], " ".join(question["tags"]),
                question["answer"] or "",
            ]))
            documents.append({
                "key": f"question:{question['id']}",
                "text": content,
                "lexical_text": f"{question['title']}\n{question['title']}\n{content}",
                "result": {
                    "kind": "question", "question_id": question["id"],
                    "title": question["title"], "text": content,
                    "url": question["source_url"],
                },
            })
        for chunk in chunks:
            documents.append({
                "key": f"document:{chunk['id']}", "text": chunk["text"],
                "lexical_text": chunk["text"],
                "result": {
                    "kind": "document", "asset_sha256": chunk["asset_sha256"],
                    "location": chunk["location"], "title": chunk["location"],
                    "text": chunk["text"],
                },
            })
        return documents

    @staticmethod
    def _model_id(provider) -> str:
        return getattr(provider, "model_id", None) or (
            f"{type(provider).__module__}.{type(provider).__qualname__}:"
            f"{getattr(provider, 'base_url', '')}:{getattr(provider, 'embedding_model', '')}"
        )

    def _document_vectors(self, provider, documents: list[dict], *, read_only: bool) -> tuple[dict, int]:
        model_id = self._model_id(provider)
        cached = self.repository.load_search_embeddings(model_id)
        vectors = {}
        missing = []
        for index, document in enumerate(documents):
            text = document["text"][:1500]
            fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
            entry = cached.get(document["key"])
            if entry and entry["fingerprint"] == fingerprint:
                vectors[index] = entry["vector"]
            elif not read_only:
                missing.append((index, document["key"], fingerprint, text))
        for offset in range(0, len(missing), 32):
            batch = missing[offset:offset + 32]
            texts = [item[3] for item in batch]
            embed_batch = getattr(provider, "embed_batch", None)
            encoded = embed_batch(texts) if callable(embed_batch) else [provider.embed(text) for text in texts]
            if len(encoded) != len(batch):
                raise ValueError("Embedding model returned an incomplete batch")
            saved = []
            for (index, key, fingerprint, _), vector in zip(batch, encoded):
                values = [float(value) for value in vector]
                vectors[index] = values
                saved.append((key, fingerprint, values))
            self.repository.save_search_embeddings(model_id, saved)
        return vectors, len(missing)

    def build_index(self) -> int:
        provider = self._embedding_provider()
        if provider is None:
            return 0
        documents = self._documents()
        if not documents:
            return 0
        _, count = self._document_vectors(provider, documents, read_only=False)
        return count

    def _semantic_scores(self, query: str, documents: list[dict], *, read_only: bool = False) -> dict[int, float]:
        provider = self._embedding_provider()
        if provider is None:
            return {}
        try:
            vectors, _ = self._document_vectors(provider, documents, read_only=read_only)
            if not vectors:
                return {}
            query_vector = provider.embed(query)
            return {
                index: similarity for index, vector in vectors.items()
                if (similarity := _cosine(query_vector, vector)) >= 0.48
            }
        except Exception as exc:
            logger.warning("Semantic retrieval unavailable; using BM25 only: %s", exc)
            return {}

    def search(self, query: str, limit: int = 10, *, read_only: bool = False) -> list[dict]:
        query_terms = _terms(query)
        if not query_terms:
            return []
        documents = self._documents()
        if not documents:
            return []
        tokenized = [_terms(item["lexical_text"]) for item in documents]
        lexical = BM25Plus(tokenized).get_scores(query_terms)
        semantic = self._semantic_scores(query, documents, read_only=read_only)
        ranks = {}
        query_set = set(query_terms)
        lexical_order = sorted(
            (index for index in range(len(documents))
             if lexical[index] > 0 and query_set.intersection(tokenized[index])),
            key=lambda index: lexical[index], reverse=True,
        )
        for rank, index in enumerate(lexical_order):
            ranks[index] = 1.1 / (60 + rank + 1)
        for rank, index in enumerate(sorted(semantic, key=semantic.get, reverse=True)):
            if len(query_set) == 1 and index not in ranks:
                continue
            ranks[index] = ranks.get(index, 0) + 1 / (60 + rank + 1)
        return [
            {**documents[index]["result"], "score": ranks[index]}
            for index in sorted(ranks, key=ranks.get, reverse=True)[:limit]
        ]

    def _prepare_answer(self, query: str, *, read_only: bool = False) -> dict:
        evidence = self.search(query, limit=5, read_only=read_only)
        explicit_topics = {term for term in TECHNICAL_TERMS if mentions_term(query, term)}
        explicit_topics.update(re.findall(r"\b[A-Z]{2,}[A-Z0-9]*\b", query))
        supported_topics = {term for item in evidence for term in explicit_topics
                            if mentions_term(item["text"], term)}
        if explicit_topics - supported_topics:
            evidence = []
        if not evidence:
            return {"answer": "没有找到足够的题目或文档依据。", "citations": []}
        if self.model is None:
            raise RuntimeError("请设置 DEEPSEEK_API_KEY 后使用 RAG 问答")
        references = "\n".join(
            f"[{index}] {item['title']} ({item.get('location') or item.get('url') or '题库'})\n{item['text']}"
            for index, item in enumerate(evidence, start=1)
        )
        prompt = (
            "请只回答当前问题，并且只根据以下证据作答，引用对应的 [编号]。"
            "答案要简洁易懂，先给直接结论，再用不超过 3 个要点解释；总长度控制在 300 字以内。"
            "证据不足时明确说明，不编造来源或其他问题的答案。\n"
            f"问题：{query}\n证据：\n{references}"
        )
        context = self.knowledge.context(query) if self.knowledge is not None else []
        if context:
            prompt += '\n学习提示（仅作导航，不是答案证据，不得作为引用或据此补造答案）：\n' + '\n'.join(
                f"{p['name']}：建议先了解{'、'.join(k['name'] for k in p['prerequisites']) or '基础请求处理'}。参考：{p['reference']}"
                for p in context)
        result = {"prompt": prompt, "citations": evidence}
        if context:
            result['knowledge_context'] = context
        return result

    def ask(self, query: str, *, read_only: bool = False) -> dict:
        prepared = self._prepare_answer(query, read_only=read_only)
        if "prompt" not in prepared:
            return prepared
        result = {"answer": self.model.answer(prepared.pop("prompt")), **prepared}
        return result

    async def _stream_model_text(self, prompt: str):
        streamer = getattr(self.model, 'answer_stream', None)
        if not callable(streamer):
            yield await asyncio.to_thread(self.model.answer, prompt)
            return
        iterator = streamer(prompt)
        if inspect.isawaitable(iterator):
            iterator = await iterator
        emitted = False
        try:
            if hasattr(iterator, '__aiter__'):
                async for chunk in iterator:
                    if chunk:
                        emitted = True
                        yield str(chunk)
            else:
                for chunk in iterator:
                    if chunk:
                        emitted = True
                        yield str(chunk)
        except RuntimeError:
            if emitted:
                raise
            yield await asyncio.to_thread(self.model.answer, prompt)

    async def ask_stream(self, query: str, *, read_only: bool = False):
        """Yield metadata, answer deltas and a final answer object."""
        prepared = self._prepare_answer(query, read_only=read_only)
        if "prompt" not in prepared:
            yield {"type": "complete", **prepared}
            return
        prompt = prepared.pop("prompt")
        yield {"type": "meta", **prepared}
        chunks = []
        async for chunk in self._stream_model_text(prompt):
            chunks.append(chunk)
            yield {"type": "delta", "text": chunk}
        yield {"type": "complete", "answer": "".join(chunks), **prepared}

    async def ask_runtime_stream(self, query: str, runtime, request, *, prepared=None, answer_style=None):
        """Agent B generation; public strict ask/ask_stream keep their existing policy."""
        from app.agent.runtime.prompts import build_messages, prompt_fingerprint
        if prepared is None:
            prepared = await asyncio.to_thread(self._prepare_answer, query, read_only=True)
        citations = prepared.get('citations', [])
        if self.model is None:
            # Existing no-model/no-evidence response remains available without a paid call.
            yield {'type': 'complete', **prepared}
            return
        grounded = bool(citations)
        origin = 'bank_grounded' if grounded else 'model_supplement'
        prefix = '' if grounded else '模型补充（非题库依据）：\n'
        evidence = [{'citation_number': index, **item} for index, item in enumerate(citations, 1)]
        style_text = {'concise': '简洁易懂，直接回答并减少解释',
                      'balanced': '简洁易懂，给出必要解释',
                      'detailed': '适当展开背景、步骤和示例'}
        answer_style_text = style_text.get(answer_style, '简洁易懂，给出必要解释')
        messages = build_messages('b.answer.v1', query, evidence=evidence, output_mode='text', state={
            'group': 'b', 'evidence_policy': 'strict_bank' if grounded else 'explain_with_model',
            'answer_style': f'只回答当前问题，{answer_style_text}；引用用对应的[编号]。',
            'knowledge_navigation': prepared.get('knowledge_context', []),
        })
        metadata = {'citations': citations, 'answer_origin': origin}
        if 'knowledge_context' in prepared:
            metadata['knowledge_context'] = prepared['knowledge_context']
        yield {'type': 'meta', **metadata}
        parts = [prefix]
        if prefix:
            yield {'type': 'delta', 'text': prefix}
        request = request.model_copy(update={
            'prompt_fingerprint': prompt_fingerprint('b.answer.v1', output_mode='text')})
        async for event in runtime.stream(request, self.model, messages):
            if event.type == 'text.delta':
                parts.append(event.text)
                yield {'type': 'delta', 'text': event.text}
        yield {'type': 'complete', 'answer': ''.join(parts), **metadata}
