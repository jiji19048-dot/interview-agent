"""Router-owned stop summaries, persisted before any streaming notification."""
import hashlib
import json
import re

from app.agent.results import execution_result
from app.agent.streaming import emit_event


class RouterSummary:
    def __init__(self, tasks, questions):
        self.tasks, self.questions = tasks, questions
        with tasks._connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS agent_router_summaries (
                stop_key TEXT PRIMARY KEY, task_id INTEGER NOT NULL, task_revision INTEGER NOT NULL,
                run_id TEXT NOT NULL, message_id INTEGER NOT NULL REFERENCES agent_messages(id),
                result_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')

    def list(self, conversation_id):
        with self.tasks._connect() as db:
            return [{**dict(row),'result':json.loads(row['result_json'])} for row in db.execute(
                '''SELECT s.*,m.content FROM agent_router_summaries s JOIN agent_messages m ON m.id=s.message_id
                   WHERE m.conversation_id=? ORDER BY m.id''',(conversation_id,))]

    async def summarize(self, task_id):
        task = self.tasks.get_task(task_id)
        if task is None or task['status'] not in {'completed','failed','paused','needs_attention','cancelled'}:
            return None
        if self.tasks.get_conversation(task['conversation_id']) is None:
            return None
        summary = task.get('summary') or {}
        facts = self.questions.publication_summary(task['id'],task['version'])
        if facts['receipt_ids']:
            summary = {**summary, **facts, 'accounting':'committed_receipts'}
        result = execution_result({**task,'summary':summary})
        from app.agent.runtime.execution_control import ExecutionControl
        runtime=ExecutionControl.read_snapshot(self.tasks.path.parent/'agent-runtime.sqlite',task_id)
        if runtime and runtime.get('budget'):result['budget']=runtime['budget']
        runs = self.tasks.list_runs(task_id)
        run_id = runs[-1]['id'] if runs else 'control'
        wire = json.dumps(result,ensure_ascii=False,sort_keys=True)
        identity=[task_id,task['version'],run_id,task['status'],facts['receipt_ids'] or result['new_questions'],result.get('control_error')]
        stop_key = hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
        with self.tasks._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.tasks._require_live_conversation(db,task['conversation_id'])
            live=db.execute('SELECT version,status FROM agent_tasks WHERE id=?',(task_id,)).fetchone()
            if (live['version'],live['status'])!=(task['version'],task['status']):return None
            row = db.execute('SELECT s.*,m.content FROM agent_router_summaries s JOIN agent_messages m ON m.id=s.message_id WHERE s.stop_key=?',(stop_key,)).fetchone()
            if row:
                return {'message_id':row['message_id'],'content':row['content'],'result':json.loads(row['result_json'])}
            if facts['receipt_ids']:
                db.execute('UPDATE agent_tasks SET summary_json=? WHERE id=?',
                           (json.dumps(summary,ensure_ascii=False),task_id))
            content = self._format(task,result,summary)
            cursor = db.execute("INSERT INTO agent_messages(conversation_id,role,mode,content,task_id) VALUES (?,'assistant','summary',?,?)",
                                (task['conversation_id'],content,task_id))
            message_id = cursor.lastrowid
            db.execute('INSERT INTO agent_router_summaries(stop_key,task_id,task_revision,run_id,message_id,result_json) VALUES (?,?,?,?,?,?)',
                       (stop_key,task_id,task['version'],run_id,message_id,wire))
        response = {'message_id':message_id,'content':content,'result':result,'task_id':task_id,
                    'conversation_id':task['conversation_id'],'run_id':run_id}
        await emit_event('summary_started',{'message_id':message_id,'task_id':task_id,'run_id':run_id})
        await emit_event('summary_delta',{'message_id':message_id,'text':content})
        await emit_event('summary_completed',response)
        return response

    @staticmethod
    def _format(task,result,summary):
        if result.get('operation_kind')=='knowledge_scan':
            label='已完成' if result['target_reached'] else '已暂停' if result['execution_status']=='paused' else '本轮已结束'
            text=f"{label}知识扫描。已扫描 {result['scanned']} 道题，形成 {result['candidate_count']} 条知识候选。\n\n知识候选仍需审核，未自动改动正式知识图谱。"
            if summary.get('failed'):text+=f"\n\n{summary['failed']} 项处理未完成，已有结果已保留。"
            if summary.get('follow_up_collection'):text+='\n\n后续补题范围仍需确认，不会自动开始采集。'
            if result.get('reason'):text+='\n\n'+str(result['reason'])[:400]
            return text
        count, target = result['new_questions'], result['target']
        state = result['execution_status']
        label = {'paused':'执行已暂停','needs_reconciliation':'执行需要核对','failed':'本轮未完成',
                 'cancelled':'已取消后续执行'}.get(state,'已完成' if result['target_reached'] else '本轮已结束')
        topic = task['plan'].get('topic','面试题')
        topic = re.sub(r'(?:\s*面试题)+\s*$', '', topic).strip()
        topic = (topic + ' 面试题').strip()
        lines = [f"{label}。本轮已为你入库 {count} 道 {topic}。"]
        if target:
            lines.append(f"目标 {target} 道，{'已达到目标。' if result['target_reached'] else f'还差 {max(0,target-count)} 道。'}")
        if count and result['accounting']=='committed_receipts':
            lines.append(f"其中 {result['source_answers']} 道保留原帖答案，{result['ai_answers']} 道为 AI 补充，{result['reviewed_answers']} 道为人工答案，{result['missing_answers']} 道待补答。")
        elif count:
            lines.append('此为历史执行记录，缺少执行级提交回执，答案构成未重新核验。')
        if summary.get('merged'):
            lines.append(f"{summary['merged']} 条重复内容已合并到已有题目，不计入新增。")
        if result.get('candidate_count'):
            lines.append(f"本轮采集 {result['candidate_count']} 条候选，{result['duplicate_count']} 条重复，{result['unrelated_count']} 条主题不相关，{result['quality_rejected_count']} 条其他质量问题，{result['pending_count']} 条待处理。")
        if summary.get('already_seen_count'):
            lines.append(f"已跳过 {summary['already_seen_count']} 个此前访问过的网页，不计入本轮新增。")
        if summary.get('empty_source_count'):
            lines.append(f"{summary['empty_source_count']} 个来源本轮未取得可用帖子或仅返回线索。")
        for error in summary.get('source_errors',[])[:4]:
            lines.append(f"来源情况：{error['source']} · {error['message']}")
        if result.get('reason') and state!='cancelled':
            lines.append(str(result['reason'])[:400])
        if result.get('budget'):
            budget=result['budget'];models=budget['model_calls'];tools=budget['tool_calls']
            lines.append(f"当前任务累计调用：模型 {models['used']} / {models['limit'] if models['limit'] is not None else '不限'} 次，工具 {tools['used']} / {tools['limit'] if tools['limit'] is not None else '不限'} 次。")
        if result.get('control_error') in {'BUDGET_EXHAUSTED','MODEL_BUDGET_EXHAUSTED','TOOL_BUDGET_EXHAUSTED','RESOURCE_BUDGET_EXHAUSTED'}:
            lines.append('已有成果已保留。可明确调整对应预算后继续，或取消后续执行。')
        elif result.get('reconciliation_required'):
            lines.append('后续执行已取消，遗留结果仍待核对；核对不会重新启动此任务。' if state=='cancelled' else '核对完成前不会重复写入，请先查看待核对记录。')
        elif state=='needs_reconciliation':
            lines.append('核对完成前不会重复写入，请先查看待核对记录。')
        elif not result['target_reached'] and state!='cancelled':
            lines.append('本轮结果不代表相关来源已搜尽。可调整来源或范围后继续。')
        return '\n\n'.join(lines)
