(function (root) {
  'use strict';
  class ConversationStore {
    constructor() { this.hydrate({}); }
    hydrate(data) {
      this.messages = new Map((data.messages || []).map(m => [String(m.id), {...m}]));
      this.tasks = new Map((data.tasks || []).map(t => [Number(t.id), t]));
      this.summaries = new Map((data.summaries || []).map(s => [String(s.message_id), s]));
      this.operations = new Map(); this.seen = new Set(); this.cursor = 0;
      for (const event of data.stream_events || []) this.reduce(event);
      // Current server projections take precedence over historical stream snapshots.
      for (const task of data.tasks || []) this.tasks.set(Number(task.id),task);
    }
    reduce(event) {
      if (!event.event_id || this.seen.has(event.event_id)) return false;
      this.seen.add(event.event_id); this.cursor = Math.max(this.cursor, event.seq || 0);
      const key = event.operation_id || event.stream_id;
      if (!this.operations.has(key)) this.operations.set(key, {id:key, text:'', steps:new Map(), done:false, taskId:null, messageId:null});
      const operation = this.operations.get(key), data = event.data || {};
      const type = event.type;
      if (data.task_id) operation.taskId = Number(data.task_id);
      if (type === 'message.delta') operation.text += data.text || '';
      if (type === 'plan.approved') {operation.taskId = Number(data.id);this.tasks.set(Number(data.id),data);}
      if (type === 'plan.proposed') operation.taskId = Number(data.task_id);
      if (type?.startsWith('tool.') || type?.startsWith('step.')) {
        const id = event.tool_call_id || data.tool_call_id || event.step_id || data.step_id;
        if (id) operation.steps.set(id, {...operation.steps.get(id), ...data, id, kind:type.split('.')[0], status:type.split('.')[1]});
      }
      if (type === 'execution.stopped') {
        operation.done = true;operation.status = data.status;
        if (data.id) {operation.taskId=Number(data.id);this.tasks.set(Number(data.id),data);}
      }
      if (type === 'summary.completed' && data.message_id) {
        this.summaries.set(String(data.message_id),data);
        if (!this.messages.has(String(data.message_id))) this.messages.set(String(data.message_id), {id:data.message_id,role:'assistant',mode:'summary',content:data.content,task_id:data.task_id});
      }
      if (type === 'message.completed') {
        operation.done = true;
        if (data.task) {this.tasks.set(Number(data.task.id),data.task);operation.taskId=Number(data.task.id);}
        if (data.message_id) {
          operation.messageId = data.message_id;
          if (!this.messages.has(String(data.message_id))) this.messages.set(String(data.message_id), {id:data.message_id,role:'assistant',mode:data.mode || 'chat',content:data.content || data.answer?.answer || operation.text, ...(operation.taskId ? {task_id:operation.taskId}: {})});
        }
      }
      if (type === 'message.failed') {operation.done=true;operation.error=data.message || '连接中断，请重新读取执行记录。';}
      return true;
    }
    messageList() {return [...this.messages.values()].sort((a,b)=>Number(a.id)-Number(b.id));}
  }
  if (typeof module !== 'undefined' && module.exports) module.exports = {ConversationStore};
  root.InterviewAgentStore = {ConversationStore};
})(typeof window === 'undefined' ? globalThis : window);
