"""Bounded, group-private context assembly.

The builder is intentionally deterministic. It does not summarize with a model,
change State, or turn a private record into a cross-group artifact. Callers can
pass the resulting JSON envelope to a prompt builder and retain the provenance
needed for replay.
"""
import json


GROUPS = frozenset({'A', 'B', 'C', 'D', 'E', 'F'})


class ContextBuilder:
    def __init__(self, *, max_bytes=32_000, max_records=50):
        if type(max_bytes) is not int or max_bytes < 64:
            raise ValueError('组上下文预算必须至少为64字节')
        if type(max_records) is not int or not 1 <= max_records <= 100:
            raise ValueError('组上下文记录上限无效')
        self.max_bytes = max_bytes
        self.max_records = max_records

    @staticmethod
    def _encoded(records, omitted):
        return json.dumps({'schema': 'group-context.v1', 'records': records,
                           'source_event_ids': [item['source_event_id'] for item in records],
                           'omitted_count': omitted, 'complete': omitted == 0},
                          ensure_ascii=False, separators=(',', ':')).encode('utf-8')

    def build(self, memory, owner, root_id, group, *, limit=None):
        if group not in GROUPS:
            raise ValueError('组上下文范围无效')
        records = memory.group_context(owner, root_id, group,
                                       limit=min(self.max_records, limit or self.max_records))
        normalized = [{'source_event_id': str(item['source_event_id']),
                       'role': str(item['role']), 'content': str(item['content'])}
                      for item in records]
        if normalized and len(self._encoded([normalized[-1]], 0)) > self.max_bytes:
            raise ValueError('单条组上下文超过预算，请缩小批次')
        kept = []
        for item in reversed(normalized):
            candidate = [item, *kept]
            omitted = len(normalized) - len(candidate)
            if len(self._encoded(candidate, omitted)) > self.max_bytes:
                break
            kept = candidate
        omitted = len(normalized) - len(kept)
        return json.loads(self._encoded(kept, omitted).decode('utf-8'))
