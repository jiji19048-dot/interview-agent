(function(root) {
  'use strict';
  const esc=value=>escapeHtml(value), pLabel=value=>platformLabel(value);
  const nodeLabels={context:'读取会话',route:'确认需求',plan:'规划范围',prepare_source:'采集规划',search:'查找公开来源',refine:'调整关键词',collect_web:'采集网页内容',collect_keyword:'采集内容',verify:'核对结果',advance:'检查后续来源',finish:'整理执行结果',authorize:'核验授权',execute:'执行已确认范围',feedback:'汇总实际成果',respond:'保存回复'};
  const toolLabels={search_public_sources:'搜索公开来源',collect_keyword_source:'采集来源内容',collect_web_pages:'提取网页题目',answer_question:'检索题库证据'};
  function processHtml(operation) {
    if(!operation.steps.size && !operation.error) return '';
    const rows=[...operation.steps.values()].map(step=>{
      const status={started:'正在执行',updated:'正在执行',completed:'已完成',failed:'未完成'}[step.status] || '已记录';
      const label=toolLabels[step.tool] || nodeLabels[step.node] || step.tool || step.node || '处理步骤';
      const detail=step.message || (step.new_questions ? `已核对新增 ${step.new_questions} 道` : '');
      return `<div class="conversation-step" data-step-id="${esc(step.id)}"><span class="step-mark ${esc(step.status)}" aria-hidden="true">${step.status==='completed'?'✓':step.status==='failed'?'!':'·'}</span><span>${esc(label)}<small>${esc(detail)}</small></span><span class="step-state">${status}</span></div>`;
    }).join('');
    return `<details class="conversation-process" data-process-id="${esc(operation.id)}" ${operation.done?'':'open'}><summary>${operation.done?'本轮执行过程':'正在处理'} <span>${operation.steps.size} 条记录</span></summary><div>${rows}${operation.error?`<p class="conversation-warning">${esc(operation.error)}</p>`:''}</div></details>`;
  }
  function controls(task) {
    if(!task) return '';
    const id=Number(task.id), action=(name,label,primary=false)=>`<button type="button" class="${primary?'primary':'conversation-link'}" data-execution-action="${name}" data-task-id="${id}">${label}</button>`;
    if(['completed','cancelled'].includes(task.status)){
      const current=task.status==='cancelled'?`<p class="conversation-scope">当前状态：后续执行已取消${task.action_state?.reconciliation_required===false?'，已无待核对写入。':task.action_state?.reconciliation_required?'，遗留结果仍待核对。':'。'}</p>`:'';
      return `${current}<div class="conversation-actions">${action('runtime',task.status==='cancelled'?'取消后的成果与核对记录':'成果与执行记录')}</div><div data-execution-details="${id}"></div>`;
    }
    const plan=task.plan || {};
    const scope=task.status==='awaiting_approval'?`<p class="conversation-scope">${esc(plan.topic)} · ${Number(plan.limit)} 道 · ${esc((plan.sources||[]).map(pLabel).join('、'))}<br>${plan.require_source_answer?'仅有原帖答案':'允许 AI 补充并单独标识'} · ${plan.months?`近 ${Number(plan.months)} 个月`:'不限时间'} · ${plan.schedule==='once'?'本次执行':`定时执行 ${esc(plan.run_at)}`}</p>`:'';
    let actions=task.status==='awaiting_approval'?action('approve','确认执行',true)+action('modify','修改要求'):'';
    if(['running','queued'].includes(task.status))actions+=action('pause','暂停');
    const check=task.action_state;
    if(['paused','needs_attention','failed'].includes(task.status)){
      if(check && !check.can_resume)actions+=action('runtime',check.reason_code==='RESOURCE_BUDGET_EXHAUSTED'?'调整 Token 与费用预算':check.reason_code?.endsWith('BUDGET_EXHAUSTED')?'设置追加额度':'查看阻挡原因',true);
      else actions+=action('resume','继续执行',true);
    }
    actions+=action('cancel','取消后续执行')+action('runtime','额度、来源与核对记录');
    const reason=check && !check.can_resume?`<p class="conversation-warning" data-action-reason="${id}">${esc(check.message)}</p>`:'';
    const budget=task.execution_budget;
    const budgetText=task.status==='awaiting_approval' && budget?`<p class="conversation-scope">本计划最多 ${Number(budget.model_calls)} 次模型调用、${Number(budget.tool_calls)} 次工具调用；达到上限会停止，未使用部分不产生调用费用。缺答在准入后单独处理。${budget.budget_carried_forward?`当前已用 ${Number(budget.used_model_calls)} 次模型、${Number(budget.used_tool_calls)} 次工具调用；修改范围不会清零或追加额度。`:''}</p>`:'';
    return `${scope}${budgetText}${reason}<div class="conversation-actions">${actions}</div><div data-execution-details="${id}"></div>`;
  }
  function summaryHtml(message,summary,questions) {
    const paragraphs=String(message.content || '').split(/\n\n+/), result=summary?.result || {};
    return `<div class="conversation-summary" data-summary-message="${Number(message.id)}"><div class="summary-heading">♧ <span>Router · 本轮总结</span><span class="summary-status">${{finished:'本轮已结束',paused:'已暂停',cancelled:'已取消',failed:'未完成',needs_reconciliation:'待核对'}[result.execution_status] || '已记录'}</span></div><h2>${esc(paragraphs.shift())}</h2>${paragraphs.map(p=>`<p>${esc(p)}</p>`).join('')}${questions?.length?`<div class="question-preview-heading">本轮新增题目 <button class="conversation-link" data-show-execution-questions="${Number(message.task_id)}">查看本轮 ${questions.length} 道 →</button></div><div class="conversation-questions">${questions.slice(0,3).map((q,index)=>`<button type="button" data-question-preview="${Number(q.id)}"><span>${String(index+1).padStart(2,'0')}</span><strong>${esc(q.title)}</strong><small>${esc(answerLabel(q.answer_status))}</small><span>→</span></button>`).join('')}</div>`:''}</div>`;
  }
  function renderMessages(store,questionPreviews=new Map(),pending=null) {
    const messages=store.messageList(), operations=[...store.operations.values()], placed=new Set();
    const lastTaskMessage=new Map();messages.forEach(m=>{if(m.role==='assistant' && m.task_id) lastTaskMessage.set(Number(m.task_id),String(m.id));});
    let html=messages.map(message=>{
      const ops=operations.filter(op=> op.messageId===message.id || (op.taskId && Number(message.task_id)===op.taskId && message.mode!=='summary' && !operations.some(other=>other.messageId===message.id) && message.role==='assistant'));
      const process=ops.filter(op=>!placed.has(op.id)).map(op=>{placed.add(op.id);return processHtml(op);}).join('');
      const isSummary=message.mode==='summary',summary=store.summaries.get(String(message.id));
      const task=store.tasks.get(Number(message.task_id));
      return `<article class="conversation-message ${message.role==='user'?'conversation-user':'conversation-assistant'}" data-message-id="${Number(message.id)}"><div class="conversation-speaker">${message.role==='user'?'你':'<span class="conversation-avatar" aria-hidden="true">✧</span>面试题库 Agent'}${isSummary?'':'<small>'+ (message.role==='user'?'':'协作执行')+'</small>'}</div>${isSummary?summaryHtml(message,summary,questionPreviews.get(Number(message.task_id))):`<div class="conversation-body">${esc(message.content)}</div>`}${process}${lastTaskMessage.get(Number(message.task_id))===String(message.id)?controls(task):''}</article>`;
    }).join('');
    if(pending && !messages.some(m=>m.role==='user' && m.id>pending.baseline && m.content===pending.content)) html+=`<article class="conversation-message conversation-user"><div class="conversation-speaker">你</div><div class="conversation-body">${esc(pending.content)}</div></article>`;
    html+=operations.filter(op=>!placed.has(op.id) && !op.messageId && (!op.done || op.error)).map(op=>`<article class="conversation-message conversation-assistant" data-live-operation="${esc(op.id)}"><div class="conversation-speaker"><span class="conversation-avatar">✧</span>面试题库 Agent</div>${op.text?`<div class="conversation-body">${esc(op.text)}</div>`:!op.steps.size?'<p class="conversation-waiting">正在确认需求…</p>':''}${processHtml(op)}</article>`).join('');
    return html || `<div class="conversation-empty"><span class="empty-agent-mark">✧</span><h2>今天，想准备什么？</h2><p>告诉我你的目标，采集题目、查询答案，或开始一组练习。</p><button type="button" class="conversation-suggestion" data-suggest-collection>帮我采集 10 道 Java 后端面试题，保留原帖答案。</button></div>`;
  }
  root.InterviewAgentRender={renderMessages,processHtml,controls,esc};
})(window);
