/* Read-only analysis until the user explicitly starts a revision session. */
(() => {
  let version=0;
  const statuses={insufficient:'记录不足',needs_review:'建议重点复习',observing:'继续观察',unrated:'难度待评定'};
  const signals={gave_up:'暂时不会',again:'自评需重练',partial:'自评部分掌握',reference_first:'先看过参考',refresh:'间隔回顾',unassessed:'待补自评'};
  const date=value=>value?new Date(value).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'}):'补自评后安排';
  const recordButton=row=>`<button type="button" class="practice-text-button" data-review-session="${escapeHtml(row.session_id)}" data-review-item="${escapeHtml(row.item_id)}">查看作答与自评 ↗</button>`;
  window.loadPracticeReview=async()=>{
    const current=++version,host=$('practice-review');
    try {
      const report=await request('/api/practice/review');
      if(current!==version)return;
      const hints=report.groups.filter(g=>g.status==='needs_review'&&g.kind!=='difficulty');
      host.innerHTML=`<div class="practice-review-heading"><div><h3>复习建议 <small>全库 · 依据真实记录</small></h3><p class="muted">${report.unique_questions?`${report.due_count} 道到期 · ${report.unique_questions} 道不同题的最近记录${report.unassessed_count?` · ${report.unassessed_count} 道待补自评`:''}`:'先完成几道练习并自评，再逐步形成复习建议。'}</p></div><button type="button" class="secondary" id="practice-review-start" ${report.due_count?'':'disabled'}>练习待复习题</button></div>
        ${hints.length?`<p class="practice-review-hint">建议优先巩固：${escapeHtml(hints.slice(0,3).map(g=>g.name).join('、'))}</p>`:''}
        ${report.recommendations.length?`<div class="practice-review-priorities">${report.recommendations.slice(0,3).map(row=>`<div class="practice-review-row"><div><strong>${escapeHtml(row.title)}</strong><p class="muted">${escapeHtml(row.reason)}</p></div>${recordButton(row)}</div>`).join('')}</div>`:''}
        ${report.unique_questions?`<details class="practice-review-details"><summary>查看全部依据、知识点与难度</summary><p class="muted">${escapeHtml(report.note)}${report.excluded_count?` 有 ${report.excluded_count} 道历史题已变化或不可用，本次未参与分析。`:''}</p><div class="practice-review-groups">${report.groups.map(g=>`<div><strong>${escapeHtml(g.kind==='difficulty'?(difficultyLabels[g.id]||'未评定'):g.name)}</strong><span>${statuses[g.status]}</span><p class="muted">${escapeHtml(g.reason)}</p></div>`).join('')}</div><div class="practice-review-records">${report.questions.map(row=>`<div class="practice-review-row"><div><strong>${escapeHtml(row.title)}</strong><p class="muted">${signals[row.signal]} · ${row.due?'已到期':'建议时间'} ${escapeHtml(date(row.due_at))}</p>${row.model_feedback?`<p class="muted">AI 建议（单独参考）：${escapeHtml(row.model_feedback.suggestion)}</p>`:''}</div>${recordButton(row)}</div>`).join('')}</div><p class="muted">间隔：不会／重练／先看参考 1 天，部分掌握 3 天，盲答且自评熟悉 7 天。至少 3 道不同题、其中 2 道有巩固信号才提示重点复习，不代表能力评级。</p></details>`:`<p class="muted">${escapeHtml(report.note)}${report.excluded_count?` ${report.excluded_count} 道历史题已变化或不可用，记录仍保留在最近练习中。`:''}</p>`}`;
      host.querySelectorAll('[data-review-session]').forEach(button=>button.onclick=async()=>{
        try{await window.openPracticeRecord(button.dataset.reviewSession,button.dataset.reviewItem);}catch(error){toast(error.message);}
      });
      $('practice-review-start').onclick=async event=>{
        const button=event.currentTarget;button.disabled=true;
        try{await window.startReviewPractice();}catch(error){toast(error.message);await window.loadPracticeReview();}
        finally{if(button.isConnected)button.disabled=false;}
      };
    }catch(error){if(current===version)host.innerHTML=`<p class="muted">复习建议暂时不可用：${escapeHtml(error.message)}。普通练习仍可使用。</p>`;}
  };
})();
