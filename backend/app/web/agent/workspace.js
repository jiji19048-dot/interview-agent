(function(root) {
  'use strict';
  const store=new root.InterviewAgentStore.ConversationStore(), api=root.InterviewAgentAPI;
  const previews=new Map(), runtimes=new Map(), eventCache=new Map(), budgetRequests=new Map();let conversations=[], pending=null, polling=null, epoch=0, streamAbort=null, busy=false, initialized=false;
  const esc=escapeHtml;
  function render() {
    const box=$('agent-messages'),follow=box.scrollHeight-box.scrollTop-box.clientHeight<110;
    const opened=new Set([...box.querySelectorAll('details[open][data-process-id]')].map(n=>n.dataset.processId));
    const drafts=[...box.querySelectorAll('form[data-budget-form],form[data-resource-form]')].map(form=>({
      kind:form.dataset.budgetForm?'budgetForm':'resourceForm',id:form.dataset.budgetForm || form.dataset.resourceForm,
      version:form.dataset.version,fields:[...form.elements].filter(e=>e.name).map(e=>[e.name,e.value]),
      focused:form.contains(document.activeElement)?document.activeElement.name:null
    }));
    box.innerHTML=root.InterviewAgentRender.renderMessages(store,previews,pending);
    for(const node of box.querySelectorAll('[data-process-id]'))if(opened.has(node.dataset.processId))node.open=true;
    for(const [id,html] of runtimes){const slot=box.querySelector(`[data-execution-details="${id}"]`);if(slot)slot.innerHTML=html;}
    for(const draft of drafts){
      const form=[...box.querySelectorAll('form[data-budget-form],form[data-resource-form]')].find(f=>f.dataset[draft.kind]===draft.id && f.dataset.version===draft.version);
      if(!form)continue;
      for(const [name,value] of draft.fields)if(form.elements.namedItem(name)?.tagName==='INPUT' || form.elements.namedItem(name)?.tagName==='SELECT')form.elements.namedItem(name).value=value;
      if(draft.focused)form.elements.namedItem(draft.focused)?.focus({preventScroll:true});
      if(budgetRequests.get(Number(draft.id))?.busy)for(const button of form.querySelectorAll('button[type="submit"]'))button.disabled=true;
    }
    if(follow)box.scrollTop=box.scrollHeight;
    else $('agent-new-messages').hidden=false;
  }
  function renderSidebar() {
    $('agent-conversation-count').textContent=String(conversations.length);
    $('agent-conversation-list').innerHTML=conversations.map(c=>`<button type="button" data-conversation-id="${Number(c.id)}" class="${c.id===state.agentConversationId?'active':''}" title="${esc(c.title || '新会话')}">${esc(c.title || '新会话')}</button>`).join('') || '<span class="muted">还没有会话</span>';
  }
  function closeSessions() {
    $('agent-view').classList.remove('agent-sessions-open');
    $('agent-mobile-menu').setAttribute('aria-expanded','false');
  }
  function layout() {
    if(state.view!=='agent')return;
    requestAnimationFrame(()=>{
      if(state.view!=='agent')return;
      const top=$('agent-view').getBoundingClientRect().top;
      $('agent-view').style.setProperty('--agent-available-height',`${Math.max(250,window.innerHeight-top-30)}px`);
    });
  }
  async function refreshList() {conversations=await request('/api/agent/conversations');renderSidebar();}
  async function refresh(id=state.agentConversationId) {
    if(!id)return;
    const token=epoch, data=await request(`/api/agent/conversations/${id}?include_events=false`);
    if(token!==epoch || id!==state.agentConversationId)return;
    const cached=eventCache.get(id) || {events:[],cursor:0};
    while(true){const page=await request(`/api/agent/conversations/${id}/events?after=${cached.cursor}`);if(!page.events.length)break;cached.events.push(...page.events);cached.cursor=page.cursor;if(page.events.length<2000)break;}
    if(token!==epoch || id!==state.agentConversationId)return;
    eventCache.set(id,cached);data.stream_events=cached.events;
    store.hydrate(data);
    $('agent-conversation-label').textContent=data.conversation.title || '新会话';
    const taskIds=[...new Set((data.summaries || []).filter(s=>s.result?.question_ids?.length).map(s=>Number(s.task_id)))];
    await Promise.all(taskIds.map(async taskId=>{if(!previews.has(taskId)){const result=await request(`/api/agent/tasks/${taskId}/questions`);previews.set(taskId,result.questions);}}));
    if(token!==epoch || id!==state.agentConversationId)return;
    if(pending && store.messageList().some(m=>m.role==='user' && m.id>pending.baseline && m.content===pending.content))pending=null;
    render();
  }
  async function open(id) {
    epoch++;streamAbort?.abort();streamAbort=null;pending=null;busy=false;$('agent-send').disabled=false;
    clearInterval(polling);state.agentConversationId=id;store.hydrate({});previews.clear();runtimes.clear();
    if(id){localStorage.setItem('agentConversationId',String(id));await refresh(id);}
    else{localStorage.removeItem('agentConversationId');$('agent-conversation-label').textContent='新会话';render();}
    renderSidebar();closeSessions();layout();
    if(id)polling=setInterval(async()=>{if(state.view!=='agent'||busy)return;try{await refresh(id);}catch(error){if(error.status===404){await refreshList();await open(conversations[0]?.id || null);}else $('agent-connection-state').textContent='连接暂时中断，正在重新读取执行记录…';}},2500);
  }
  async function load() {
    try {
      if(!initialized)bind();
      await refreshList();await root.InterviewAgentSettings.status();
      const id=conversations.some(c=>c.id===state.agentConversationId)?state.agentConversationId:conversations[0]?.id || null;
      await open(id);layout();
    }catch(error){toast(error.message);}
  }
  async function create() {const c=await request('/api/agent/conversations',{method:'POST'});await refreshList();await open(c.id);$('agent-input').focus();}
  async function consume(path,payload) {
    const cid=state.agentConversationId,token=epoch;streamAbort=new AbortController();busy=true;$('agent-send').disabled=true;
    $('agent-connection-state').textContent='正在执行，关闭页面不会取消已确认的任务。';
    try {
      await api.stream(path,{...payload,request_id:payload.request_id || api.uuid()},event=>{if(token===epoch&&cid===state.agentConversationId){store.reduce(event);render();}},streamAbort.signal);
      if(token===epoch){pending=null;await refresh(cid);await refreshList();$('agent-connection-state').textContent='结果以实际入库回执为准';}
    } catch(error) {
      if(error.name!=='AbortError' && token===epoch){$('agent-connection-state').textContent='连接已断开，正在读取已保存的执行记录；不会重复发起采集。';await refresh(cid).catch(()=>{});}
    } finally {if(token===epoch){busy=false;streamAbort=null;$('agent-send').disabled=false;}}
  }
  async function submit(content) {
    if(busy || !content.trim())return;
    if(!state.agentConversationId)await create();
    const requestId=api.uuid();pending={content:content.trim(),request_id:requestId,baseline:Math.max(0,...store.messageList().map(m=>Number(m.id)))};
    $('agent-input').value='';render();
    await consume(`/api/agent/conversations/${state.agentConversationId}/messages/stream`,{mode:'auto',content:content.trim(),request_id:requestId});
  }
  async function action(name,taskId,button) {
    const task=store.tasks.get(Number(taskId));if(!task)return;
    if(name==='modify'){$('agent-input').value=`修改刚才的采集要求：`;$('agent-input').focus();return;}
    button.disabled=true;
    try {
      if(name==='approve'){await consume(`/api/agent/tasks/${task.id}/approve/stream`,{version:task.version});return;}
      if(name==='runtime'){await showRuntime(task);return;}
      if(name==='resume'){
        const check=await request(`/api/agent/tasks/${task.id}/actions`);
        if(!check.can_resume){toast(check.message);await showRuntime(task);return;}
      }
      if(name==='cancel' && !window.confirm('取消后续执行？已入库题目和成果会保留。'))return;
      if(name==='resume')await api.json(`/api/agent/tasks/${task.id}/resume`,{version:task.version,request_id:api.uuid()});
      else await request(`/api/agent/tasks/${task.id}/${name}`,{method:'POST'});
      if(['cancel','pause'].includes(name))$('agent-connection-state').textContent='正在停止后续步骤，等待在途操作安全返回…';
      await refresh();
    }catch(error){toast(error.message);}finally{if(button.isConnected)button.disabled=false;}
  }
  async function showRuntime(task) {
    const runtime=await request(`/api/agent/tasks/${task.id}/runtime`),budget=runtime.budget;
    const unknown=runtime.unknown_effects || [],resources=runtime.resources;
    const paused=['paused','needs_attention','failed'].includes(task.status);
    const check=runtime.action_state;
    let html=`<details class="conversation-runtime" open><summary>执行额度与核对记录</summary><p>工具调用 ${Number(budget?.tool_calls?.used || 0)} / ${budget?.tool_calls?.limit ?? '未设置'} · 模型调用 ${Number(budget?.model_calls?.used || 0)} / ${budget?.model_calls?.limit ?? '未设置'}</p>${paused && check?.reason_code!=='RESOURCE_BUDGET_EXHAUSTED'?`<form data-budget-form="${task.id}" data-version="${task.version}"><label>追加工具调用<input name="tool_calls" type="number" min="0" max="100" value="0" required></label><label>追加模型调用<input name="model_calls" type="number" min="0" max="100" value="5" required></label><button class="secondary" type="submit">仅保存额度</button><button class="primary" type="submit" name="continue" value="yes">确认追加并继续</button><small>调用会产生模型费用；仅保存不会开始执行。</small></form>`:''}`;
    if(check && !check.can_resume)html+=`<p class="conversation-warning">${esc(check.message)}</p>`;
    if(check?.blocking_task?.id)html+=`<button class="conversation-link" data-execution-action="runtime" data-task-id="${Number(check.blocking_task.id)}">查看阻挡任务：${esc(check.blocking_task.title)}</button>`;
    html+=`<p>输入 Token ${Number(resources?.input_tokens?.used || 0)} · 输出 Token ${Number(resources?.output_tokens?.used || 0)} · ${resources?.cost?.currency?`费用估算 ${Number(resources.cost.used || 0)/1000000} ${esc(resources.cost.currency)}`:'尚未设置费率，不计算费用'}</p>`;
    if(paused || task.status==='queued')html+=`<details ${check?.reason_code==='RESOURCE_BUDGET_EXHAUSTED'?'open':''}><summary>Token 总上限与费用估算设置</summary><form data-resource-form="${task.id}" data-version="${task.version}"><label>输入 Token 总上限<input name="input_limit" type="number" min="0" value="${resources?.input_tokens?.limit ?? ''}" placeholder="保留当前"></label><label>输出 Token 总上限<input name="output_limit" type="number" min="0" value="${resources?.output_tokens?.limit ?? ''}" placeholder="保留当前"></label><label>费用总上限<input name="cost_limit" type="number" min="0" step="0.000001" placeholder="保留当前"></label>${!resources?.requests?`<label>币种<select name="currency"><option>CNY</option><option>USD</option></select></label><label>每百万输入 Token 价格<input name="input_rate" type="number" min="0" step="0.000001"></label><label>每百万输出 Token 价格<input name="output_rate" type="number" min="0" step="0.000001"></label>`:''}<button class="secondary" type="submit">保存预算，不自动执行</button></form></details>`;
    if(unknown.length)html+=`<p class="conversation-warning">${unknown.length} 项写入结果待核对，未重新执行。</p>${unknown.map(e=>`<p>${esc(e.name || e.operation_key || '未知写入')} · ${esc(e.state)} ${e.kind==='legacy_source'?`<button class="conversation-link" data-reconcile="${esc(e.reservation_id)}" data-task-id="${task.id}">核对结果</button>`:'需由对应服务核对'}</p>`).join('')}`;
    if(runtime.handoffs?.length)html+=`<details><summary>来源治理接力</summary>${runtime.handoffs.map(h=>`<p>C → Router → E · ${esc(h.result?.summary || h.status)}</p>`).join('')}</details>`;
    const proposals=runtime.governance_proposals || [];
    html+=proposals.map(p=>`<details><summary>候选 ${Number(p.candidate_id)} 修订建议 · ${esc(p.status)}</summary><p>${esc(p.proposal.reason)}</p><pre>${esc(p.proposal.answer)}</pre>${p.status==='pending_review'?`<button class="secondary" data-proposal="${esc(p.proposal_id)}" data-decision="approve" data-task-id="${task.id}">采纳建议</button><button class="secondary" data-proposal="${esc(p.proposal_id)}" data-decision="deny" data-task-id="${task.id}">拒绝建议</button>`:''}</details>`).join('');
    html+=`<button class="conversation-link" data-template-save="${task.id}">保存本次范围为模板</button><a class="conversation-link" href="/api/agent/tasks/${task.id}/trace" target="_blank" rel="noopener">查看脱敏执行记录</a></details>`;
    runtimes.set(Number(task.id),html);render();
  }
  async function removeConversation() {
    if(!state.agentConversationId)return;
    const active=[...store.tasks.values()].filter(t=>!['completed','cancelled'].includes(t.status));
    $('conversation-delete-explanation').textContent=active.length?`该会话还有 ${active.length} 项未结束执行。确认后先取消后续执行、停用会话定时触发，待安全停止再删除。已入库题目保留。`:'删除此会话及聊天记录，已入库题目、答案和独立模板会保留。';
    $('conversation-delete-dialog').showModal();
  }
  async function deleteConfirmed() {
    const button=$('conversation-delete-confirm'),cid=state.agentConversationId;button.disabled=true;
    try {
      let result;
      for(let attempt=0;attempt<70;attempt++) {
        result=await request(`/api/agent/conversations/${cid}?stop_active=true`,{method:'DELETE'});
        if(result.deleted)break;
        $('conversation-delete-explanation').textContent='正在等待在途操作安全停止，已入库题目保留…';
        await new Promise(resolve=>setTimeout(resolve,1000));
      }
      if(!result?.deleted)throw new Error('执行仍在停止中，暂未删除。请稍后重试。');
      $('conversation-delete-dialog').close();eventCache.delete(cid);await refreshList();await open(conversations[0]?.id || null);
    }catch(error){toast(error.message);}finally{button.disabled=false;}
  }
  async function advanced() {
    const [templates,schedules,memories]=await Promise.all([request('/api/agent/templates'),request('/api/agent/schedules'),state.agentConversationId?request(`/api/agent/conversations/${state.agentConversationId}/memories`):Promise.resolve([])]);
    $('agent-template-list').innerHTML=templates.map(t=>`<button class="conversation-link" data-use-template="${Number(t.id)}">${esc(t.name)}</button>`).join('') || '<small>暂无模板</small>';
    $('agent-schedule-list').innerHTML=schedules.map(s=>`<p>${esc(s.plan.topic)} · ${esc(s.run_at)} · ${s.enabled?'已启用':'已停用'} <button class="conversation-link" data-schedule-stop="${Number(s.id)}">停用</button></p>`).join('') || '<small>暂无定时执行</small>';
    $('agent-memory-list').textContent=memories.map(m=>`${m.key}：${JSON.stringify(m.value)}`).join('\n') || '暂无已记住的偏好';
  }
  function bind() {
    initialized=true;root.InterviewAgentSettings.bind();
    $('agent-new').onclick=()=>create().catch(error=>toast(error.message));
    $('agent-conversation-list').onclick=event=>{const b=event.target.closest('[data-conversation-id]');if(b)open(Number(b.dataset.conversationId)).catch(error=>toast(error.message));};
    $('agent-composer').onsubmit=event=>{event.preventDefault();submit($('agent-input').value).catch(error=>toast(error.message));};
    $('agent-input').addEventListener('keydown',event=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();$('agent-composer').requestSubmit();}});
    $('agent-rename').onclick=async()=>{if(!state.agentConversationId)return;const title=window.prompt('会话名称',$('agent-conversation-label').textContent);if(!title?.trim())return;try{await api.json(`/api/agent/conversations/${state.agentConversationId}`,{title:title.trim()},'PATCH');await refresh();await refreshList();}catch(error){toast(error.message);}};
    $('agent-delete').onclick=removeConversation;$('conversation-delete-confirm').onclick=deleteConfirmed;
    $('conversation-delete-cancel').onclick=()=>$('conversation-delete-dialog').close();
    $('agent-mobile-menu').onclick=()=>{const expanded=$('agent-view').classList.toggle('agent-sessions-open');$('agent-mobile-menu').setAttribute('aria-expanded',String(expanded));};
    $('agent-sidebar-backdrop').onclick=closeSessions;
    window.addEventListener('resize',layout);
    $('agent-new-messages').onclick=()=>{$('agent-messages').scrollTop=$('agent-messages').scrollHeight;$('agent-new-messages').hidden=true;};
    $('agent-attachment').onclick=()=>setView('uploads');
    $('agent-advanced').addEventListener('toggle',()=>{if($('agent-advanced').open)advanced().catch(error=>toast(error.message));});
    document.addEventListener('keydown',event=>{if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='k'&&state.view==='agent'){event.preventDefault();create().catch(error=>toast(error.message));}if(event.key==='Escape')closeSessions();});
    $('agent-messages').addEventListener('click',async event=>{
      const b=event.target.closest('button');if(!b)return;
      if(b.dataset.executionAction){await action(b.dataset.executionAction,b.dataset.taskId,b);return;}
      try {
        if(b.dataset.questionPreview){setView('questions');await openQuestion(Number(b.dataset.questionPreview));}
        if(b.dataset.showExecutionQuestions){const questions=previews.get(Number(b.dataset.showExecutionQuestions)) || [];state.executionQuestionIds=questions.map(q=>q.id);for(const id of ['question-filter','category-filter','difficulty-filter','type-filter'])$(id).value='';setView('questions');}
        if(b.hasAttribute('data-suggest-collection')){$('agent-input').value=b.textContent;$('agent-input').focus();}
        if(b.dataset.reconcile){await request(`/api/agent/tasks/${b.dataset.taskId}/unknown-effects/${encodeURIComponent(b.dataset.reconcile)}/reconcile`,{method:'POST'});await showRuntime(store.tasks.get(Number(b.dataset.taskId)));}
        if(b.dataset.proposal){await api.json(`/api/agent/tasks/${b.dataset.taskId}/edit-proposals/${encodeURIComponent(b.dataset.proposal)}/decision`,{decision:b.dataset.decision});await showRuntime(store.tasks.get(Number(b.dataset.taskId)));}
        if(b.dataset.templateSave){const task=store.tasks.get(Number(b.dataset.templateSave));const name=window.prompt('模板名称',task.plan.topic);if(name?.trim())await api.json('/api/agent/templates',{task_id:task.id,name:name.trim()});}
      }catch(error){toast(error.message);}
    });
    $('agent-messages').addEventListener('submit',async event=>{
      const form=event.target;event.preventDefault();const id=Number(form.dataset.budgetForm || form.dataset.resourceForm),task=store.tasks.get(id);if(!task)return;
      if(budgetRequests.get(id)?.busy)return;
      const button=event.submitter || form.querySelector('button[type="submit"]');for(const b of form.querySelectorAll('button[type="submit"]'))b.disabled=true;
      const intent=budgetRequests.get(id) || {requestId:api.uuid(),resumeId:api.uuid(),saved:false};
      intent.busy=true;budgetRequests.set(id,intent);
      const data={version:task.version,request_id:intent.requestId};
      try {
        if(form.dataset.budgetForm){data.tool_calls=Number(form.elements.tool_calls.value);data.model_calls=Number(form.elements.model_calls.value);if(!intent.saved){await api.json(`/api/agent/tasks/${id}/budget`,data);intent.saved=true;}}
        else {for(const key of ['input_limit','output_limit','cost_limit','input_rate','output_rate'])if(form.elements[key]?.value!==' '&&form.elements[key]?.value){data[key]=Number(form.elements[key].value)*(key==='input_limit'||key==='output_limit'?1:1000000);}if('input_rate'in data||'output_rate'in data)data.currency=form.elements.currency.value;await api.json(`/api/agent/tasks/${id}/resources`,data);}
        if(form.dataset.budgetForm && button.name==='continue'){
          const check=await request(`/api/agent/tasks/${id}/actions`);
          if(check.can_resume){await api.json(`/api/agent/tasks/${id}/resume`,{version:task.version,request_id:intent.resumeId});toast('额度已保存，任务已提交执行。');await refresh();}
          else{toast('额度已保存。'+check.message);await showRuntime(task);}
        }else{toast('预算已保存，未自动恢复执行。');await showRuntime(task);}
        budgetRequests.delete(id);
      }catch(error){toast((intent.saved?'额度已保存，未重复追加。':'')+error.message);for(const b of form.querySelectorAll('button[type="submit"]'))b.disabled=false;}
      finally{intent.busy=false;}
    });
    $('agent-advanced').addEventListener('click',async event=>{const b=event.target.closest('button');if(!b)return;try{if(b.dataset.useTemplate){if(!state.agentConversationId)await create();await api.json(`/api/agent/templates/${b.dataset.useTemplate}/use`,{conversation_id:state.agentConversationId});await refresh();}if(b.dataset.scheduleStop){await api.json(`/api/agent/schedules/${b.dataset.scheduleStop}`,{enabled:false},'PATCH');await advanced();}}catch(error){toast(error.message);}});
  }
  root.agentWorkspace={load,open,submit,store,closeSessions,layout};
})(window);
