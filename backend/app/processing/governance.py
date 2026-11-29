"""Bounded, restartable audit batches; no answer generation or publication."""

import json

from app.processing.quality import QuestionQualityGate
from app.sources.relevance import collection_context


class AuditModel:
    def __init__(self, store, audit_id, model):
        self.store, self.audit_id, self.model = store, audit_id, model

    def answer(self, prompt):
        self.store.charge_model(self.audit_id)
        return self.model.answer(prompt)


class HistoricalAuditService:
    def __init__(self, repository, store):
        self.repository, self.store = repository, store

    def continue_scan(self, audit_id, limit=10, model=None):
        current = self.store.get(audit_id, limit=0)
        if current['status'] != 'ready' and current['use_model'] and current['model_calls'] < 10 and model is None:
            raise RuntimeError('本任务已启用模型复核，但模型配置当前不可用；请恢复配置后继续')
        run = self.store.reserve(audit_id)
        if run is None:
            return self.store.get(audit_id)
        try:
            corpus = json.loads(run['corpus_json'])
            audit_model = AuditModel(self.store, audit_id, model) if run['use_model'] and model is not None else None
            gate = QuestionQualityGate(self.repository, model=audit_model)
            gate.max_reviews = max(0, 10-run['model_calls'])
            for qid, saved in self.store.pending(audit_id, max(1, min(25, limit))):
                q, links = saved['question'], saved['links']
                contexts = []
                for link in links:
                    context = link.get('source_context')
                    if not context and link.get('source_config_id'):
                        source = self.repository.get_source_record(link['source_config_id'])
                        context = collection_context(source) if source else None
                    if context and context not in contexts:
                        contexts.append(context)
                candidate = {"normalized_text": q['title'], "source_context": '；'.join(contexts),
                             "evidence_confidence": 'high' if not links or any(
                                 link['evidence_confidence'] != 'low' for link in links) else 'low',
                             "source_body": links[0]['source_body'] if links else q['title']}
                comparisons = [{"id": int(key), "title": entry['question']['title']}
                               for key, entry in corpus.items() if int(key) < qid]
                assessment = gate.assess_record(candidate, comparisons)
                self.store.save_result(audit_id, qid, assessment)
            self.store.auto_apply_passes(audit_id)
        except Exception:
            self.store.release(audit_id, '扫描中断，已保存完成部分；可以继续扫描')
            raise
        self.store.release(audit_id)
        return self.store.get(audit_id)
