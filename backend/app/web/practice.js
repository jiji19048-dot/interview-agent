/* One local practice session at a time. Model feedback is explicitly requested. */
(() => {
  let session=null,position=0,configured=false,loadVersion=0;
  const labels={again:'还需重练',partial:'部分掌握',confident:'比较熟悉'};
  const storage={get(key){try{return localStorage.getItem(key);}catch{return null;}},set(key,value){try{localStorage.setItem(key,value);}catch{}},remove(key){try{localStorage.removeItem(key);}catch{}}};
  const draftKey=item=>`practice-draft:${item.id}`;

  async function history() {
    const [summary,rows]=await Promise.all([request('/api/practice/summary'),request('/api/practice/sessions')]);
    $('practice-summary').textContent=`· 已作答 ${summary.answers} 次 · 盲答 ${summary.blind_answers} 次`;
    $('practice-history').innerHTML=rows.length?rows.map(row=>`<button type="button" class="practice-history-row ${session?.id===row.id?'active':''}" data-practice-session="${row.id}"><span>${escapeHtml(row.created_at.replace('T',' '))} · ${row.status==='completed'?'已完成':'可继续'}</span><small>${row.answered}/${row.total} 道</small></button>`).join(''):'<p class="muted">还没有练习记录。</p>';
    $('practice-history').querySelectorAll('[data-practice-session]').forEach(button=>button.onclick=()=>restore(button.dataset.practiceSession));
    await window.loadPracticeReview?.();
  }
  async function restore(id,itemId=null) {
    const version=++loadVersion;
    try {
      const saved=await request(`/api/practice/sessions/${encodeURIComponent(id)}`);
      if(version!==loadVersion)return;
      session=saved;position=Math.max(0,saved.items.findIndex(item=>itemId?item.id===itemId:!item.attempt));
      storage.set('practice-session',id);draw();await history();
    } catch(error){toast(error.message);}
  }
  window.loadPractice=async()=>{
    const version=++loadVersion;
    try {
      const [categories,points,model]=await Promise.all([request('/api/categories'),request('/api/knowledge/points'),request('/api/model-status')]);
      if(version!==loadVersion)return;
      const selected=$('practice-category').value;
      $('practice-category').innerHTML=categoryOptions(categories,selected,'所有分类');
      const point=$('practice-point').value;
      $('practice-point').innerHTML='<option value="">所有知识点</option>'+points.map(p=>`<option value="${escapeHtml(p.id)}" ${p.id===point?'selected':''}>FastAPI · ${escapeHtml(p.name)}</option>`).join('');
      configured=model.configured;
      const id=session?.id||storage.get('practice-session');
      if(id) {
        try {const restoring=!session,saved=await request(`/api/practice/sessions/${encodeURIComponent(id)}`);if(version!==loadVersion)return;session=saved;position=restoring?Math.max(0,session.items.findIndex(item=>!item.attempt)):Math.min(position,session.items.length-1);draw();}
        catch(error){if(!session)storage.remove('practice-session');toast(error.message);}
      }
      if(!session)$('top-count').textContent='自由练习';
      await history();
    } catch(error){toast(error.message);}
  };
  window.openPracticeRecord=(id,itemId)=>restore(id,itemId);
  window.startPractice=async(filters)=>{
    const saved=await request('/api/practice/sessions',jsonOptions(filters));
    ++loadVersion;session=saved;position=0;storage.set('practice-session',session.id);setView('practice');draw();
  };
  window.startReviewPractice=async()=>{
    const saved=await request('/api/practice/review/sessions',jsonOptions({limit:5}));
    ++loadVersion;session=saved;position=0;storage.set('practice-session',session.id);draw();await history();
  };
  async function act(button,handler) {
    button.disabled=true;
    try{await handler();}catch(error){toast(error.message);}finally{if(button.isConnected)button.disabled=false;}
  }
  function draw() {
    if(!session)return;
    const item=session.items[position],attempt=item.attempt;
    $('practice-workspace').className='practice-workspace';
    $('top-count').textContent=`${session.answered}/${session.total} 道已作答`;
    $('practice-workspace').innerHTML=`<div class="practice-progress"><span>第 ${position+1} / ${session.total} 道 · ${session.status==='completed'?'本组已完成':'按自己的节奏'}</span><div><button id="practice-prev" class="icon-button" type="button" aria-label="上一题" ${position===0?'disabled':''}>←</button><button id="practice-next" class="icon-button" type="button" aria-label="下一题" ${position===session.total-1?'disabled':''}>→</button></div></div>
      <div class="practice-question-meta">${escapeHtml(item.category_path)} · ${difficultyLabels[item.difficulty]||'未评定'}${item.knowledge_points.length?' · '+escapeHtml(item.knowledge_points.map(p=>p.name).join('、')):''}</div><h2 class="practice-question-title">${escapeHtml(item.title)}</h2>
      ${item.quality_verdict==='review'?'<p class="muted">此题仍有质量待复核标记，参考答案需自行核对。</p>':''}
      ${attempt?`<div class="practice-answer-saved"><span class="muted">你的作答 · ${attempt.gave_up?'暂时不会':attempt.saw_reference?'先看过参考':'提交前未在本练习查看参考'}</span><p>${escapeHtml(attempt.answer||'暂时不会，先了解关键思路。')}</p></div>`:`<label class="sr-only" for="practice-answer">你的答案</label><textarea id="practice-answer" rows="7" maxlength="10000" placeholder="试着像面试时一样，用自己的话回答。草稿会保存在本机。">${escapeHtml(storage.get(draftKey(item))||'')}</textarea><div class="practice-actions"><button id="practice-submit" class="primary" type="button">提交作答</button><button id="practice-give-up" class="secondary" type="button">暂时不会</button>${!item.reference?'<button id="practice-reveal" class="practice-text-button" type="button">先看参考答案（会记录）</button>':''}</div>`}
      ${item.reference?`<section class="practice-reference"><h3>当时的参考答案 <span class="muted">${answerLabel(item.reference.status)}</span></h3>${!attempt?'<p class="muted">已记录提前查看参考，之后提交会标记为“先看过参考”。</p>':''}<div class="plain-text">${escapeHtml(item.reference.text||'这道题尚无参考答案，可以先自评；本次不会自动生成答案。')}</div><p class="muted">参考内容可能来自原帖或 AI 草稿，不是标准判卷依据。</p></section>`:''}
      ${attempt?`<section class="practice-reflection"><h3>这次感觉如何？ <small class="muted">自评，可随时调整</small></h3><div class="practice-ratings">${Object.entries(labels).map(([value,label])=>`<button type="button" class="secondary ${attempt.self_assessment===value?'selected':''}" data-practice-rating="${value}" aria-pressed="${attempt.self_assessment===value}">${label}</button>`).join('')}</div></section><section id="practice-feedback" class="practice-feedback"><div class="practice-feedback-heading"><h3>简洁点评 <small class="muted">按需调用 DeepSeek</small></h3>${attempt.evaluation_status!=='completed'?`<button id="practice-evaluate" type="button" class="secondary" ${!configured||!item.has_reference||(attempt.evaluation_tries>=3&&attempt.evaluation_status!=='running')?'disabled':''}>${attempt.evaluation_status==='running'?'检查点评状态':attempt.evaluation_status==='failed'?'重试点评':'AI 点评'}</button>`:''}</div>${feedbackHtml(attempt,item)}</section><div class="practice-actions">${position<session.total-1?'<button id="practice-continue" type="button" class="primary">下一题</button>':`<span class="muted">${session.status==='completed'?'本组已完成，记录已保存。':'还有未作答题目，可用上方箭头返回。'}</span>`}</div>`:''}`;
    $('practice-prev').onclick=()=>{position--;draw();};$('practice-next').onclick=()=>{position++;draw();};
    if($('practice-continue'))$('practice-continue').onclick=()=>{position++;draw();};
    if(!attempt) {
      $('practice-answer').oninput=event=>storage.set(draftKey(item),event.target.value);
      $('practice-submit').onclick=event=>submit(event.currentTarget,false);
      $('practice-give-up').onclick=event=>submit(event.currentTarget,true);
      if($('practice-reveal'))$('practice-reveal').onclick=event=>act(event.currentTarget,async()=>{
        const id=session.id,result=await request(`/api/practice/sessions/${id}/items/${item.id}/reveal`,{method:'POST'});
        if(session?.id===id){const index=session.items.findIndex(row=>row.id===item.id);session.items[index]=result;draw();}
      });
    } else {
      $('practice-workspace').querySelectorAll('[data-practice-rating]').forEach(button=>button.onclick=()=>act(button,async()=>{
        const result=await request(`/api/practice/attempts/${attempt.id}/reflection`,jsonOptions({self_assessment:button.dataset.practiceRating},'PATCH'));
        item.attempt=result;if(session.items[position]?.id===item.id)draw();await history();
      }));
      if($('practice-evaluate'))$('practice-evaluate').onclick=event=>act(event.currentTarget,async()=>{
        event.currentTarget.textContent='正在对照参考…';
        const result=await request(`/api/practice/attempts/${attempt.id}/evaluate`,{method:'POST'});
        item.attempt=result;if(session.items[position]?.id===item.id)draw();
        await window.loadPracticeReview?.();
      });
    }
  }
  function feedbackHtml(attempt,item) {
    const feedback=attempt.evaluation;
    if(feedback)return `<p>${escapeHtml(feedback.summary)}</p>${feedback.covered.length?`<p>已答到：${escapeHtml(feedback.covered.join('；'))}</p>`:''}${feedback.missing.length?`<p>可补充：${escapeHtml(feedback.missing.join('；'))}</p>`:''}<p>${escapeHtml(feedback.suggestion)}</p><small class="muted">模型基于当时参考的建议，可能有误；不会直接记作你的能力分数。</small>`;
    if(!item.has_reference)return '<p class="muted">没有参考答案，不强行评价对错。你仍可自评。</p>';
    if(!configured)return '<p class="muted">配置 DeepSeek 后可请求点评，当前作答与自评已保存。</p>';
    if(attempt.evaluation_status==='failed')return `<p class="muted">${escapeHtml(attempt.evaluation_error)} 已尝试 ${attempt.evaluation_tries}/3 次。</p>`;
    if(attempt.evaluation_status==='running')return '<p class="muted">点评正在进行。可稍后检查；中断超过两分钟时支持手动重试，最多三次。</p>';
    return '<p class="muted">先自行对照，再决定是否需要模型反馈。</p>';
  }
  async function submit(button,giveUp) {
    await act(button,async()=>{
      const id=session.id,item=session.items[position],text=$('practice-answer').value;
      const result=await request(`/api/practice/sessions/${id}/items/${item.id}/submit`,jsonOptions({answer:giveUp?'':text,give_up:giveUp}));
      storage.remove(draftKey(item));
      if(session?.id===id){const index=session.items.findIndex(row=>row.id===item.id);session.items[index]=result;session.answered=session.items.filter(row=>row.attempt).length;session.status=session.answered===session.total?'completed':'active';draw();}
      await history();
    });
  }
  $('practice-start').onsubmit=event=>{event.preventDefault();act($('practice-create'),()=>window.startPractice({category_id:Number($('practice-category').value)||null,point_id:$('practice-point').value||null,difficulty:$('practice-difficulty').value||null,limit:Number($('practice-limit').value),require_answer:$('practice-require-reference').checked}));};
  if(state.view==='practice')window.loadPractice();
})();
