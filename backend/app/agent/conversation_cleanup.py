"""Idempotent cleanup after execution has been fenced and stopped."""
import sqlite3


def cleanup_conversation(repository, memory, conversation_id):
    memory.purge_conversation('local_user',str(conversation_id))
    with repository._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        db.execute("UPDATE agent_messages SET content='' WHERE conversation_id=?",(conversation_id,))
        db.execute("UPDATE agent_conversation_events SET args_json='{}',result_json=NULL,error=NULL WHERE conversation_id=?",(conversation_id,))
        db.execute("UPDATE agent_route_events SET reason='' WHERE conversation_id=?",(conversation_id,))
        db.execute("UPDATE agent_tasks SET instruction='' WHERE conversation_id=?",(conversation_id,))
        db.execute("UPDATE agent_events SET args_json=NULL,result_json=NULL,reason=NULL WHERE task_id IN (SELECT id FROM agent_tasks WHERE conversation_id=?)",(conversation_id,))
        if 'agent_stream_events' in tables:
            db.execute("UPDATE agent_stream_events SET payload_json='{}' WHERE conversation_id=?",(conversation_id,))
            db.execute("UPDATE agent_stream_operations SET status='deleted' WHERE conversation_id=?",(conversation_id,))
        if 'agent_coordinator_checkpoints' in tables:
            db.execute("UPDATE agent_coordinator_checkpoints SET state_json='{}',phase='deleted' WHERE turn_id IN (SELECT id FROM agent_workflows WHERE conversation_id=?)",(conversation_id,))
    path=repository.path.parent/'agent-runtime.sqlite'
    with sqlite3.connect(path,timeout=10) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS runtime_deleted_conversations (conversation_id TEXT PRIMARY KEY)')
        db.execute('INSERT OR IGNORE INTO runtime_deleted_conversations VALUES (?)',(str(conversation_id),))
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'runtime_text_scopes' in tables:
            db.execute('UPDATE runtime_text_scopes SET deleted=1 WHERE conversation_id=?',(str(conversation_id),))
            db.execute("UPDATE runtime_text_events SET event_json=json_set(event_json,'$.text','') WHERE run_id IN (SELECT run_id FROM runtime_text_scopes WHERE conversation_id=?)",(str(conversation_id),))
            db.execute("UPDATE runtime_text_runs SET status='deleted' WHERE run_id IN (SELECT run_id FROM runtime_text_scopes WHERE conversation_id=?)",(str(conversation_id),))
        if 'runtime_router_decisions' in tables and 'runtime_text_events' in tables:
            db.execute("UPDATE runtime_text_events SET event_json=json_set(event_json,'$.text','') WHERE json_extract(event_json,'$.trace_id') IN (SELECT trace_id FROM runtime_router_decisions WHERE conversation_id=?)",(conversation_id,))
    with repository._connect() as db:
        db.execute('UPDATE agent_conversations SET cleanup_complete=1 WHERE id=? AND deleted_at IS NOT NULL',(conversation_id,))
