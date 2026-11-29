import pytest

from app.agent.runtime.context_builder import ContextBuilder
from app.agent.runtime.memory import MemoryService


def test_context_builder_keeps_latest_complete_records_with_provenance(tmp_path):
    memory = MemoryService(tmp_path / 'memory.sqlite')
    memory.append_context('u1', 'c1', 'root1', 'C', 'event-1', 'planner', 'old context')
    memory.append_context('u1', 'c1', 'root1', 'C', 'event-2', 'collector', 'new context')

    context = ContextBuilder(max_bytes=220).build(memory, 'u1', 'root1', 'C')

    assert context['records'] == [{'source_event_id': 'event-2', 'role': 'collector', 'content': 'new context'}]
    assert context['source_event_ids'] == ['event-2']
    assert context['omitted_count'] == 1
    assert context['complete'] is False


def test_context_builder_refuses_single_record_larger_than_budget(tmp_path):
    memory = MemoryService(tmp_path / 'memory.sqlite')
    memory.append_context('u1', 'c1', 'root1', 'C', 'event-1', 'planner', 'x' * 200)

    with pytest.raises(ValueError, match='单条组上下文超过预算'):
        ContextBuilder(max_bytes=100).build(memory, 'u1', 'root1', 'C')


def test_context_builder_never_reads_another_group_or_root(tmp_path):
    memory = MemoryService(tmp_path / 'memory.sqlite')
    memory.append_context('u1', 'c1', 'root1', 'E', 'event-e', 'reviewer', 'private')
    memory.append_context('u1', 'c1', 'root2', 'C', 'event-other', 'planner', 'other task')

    context = ContextBuilder().build(memory, 'u1', 'root1', 'C')

    assert context['records'] == []
    assert context['omitted_count'] == 0


def test_context_builder_rejects_unbounded_or_invalid_scope(tmp_path):
    memory = MemoryService(tmp_path / 'memory.sqlite')
    with pytest.raises(ValueError):
        ContextBuilder(max_bytes=0)
    with pytest.raises(ValueError):
        ContextBuilder().build(memory, 'u1', 'root1', 'router')
