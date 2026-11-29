/* Controlled taxonomy changes; selection uses IDs rather than mutable names. */
(() => {
  const dialog=$("category-dialog");
  let rows=[],selected=null,revision=null,busy=false;
  const current=()=>rows.find(r=>r.id===selected);
  const descendants=(id)=>rows.filter(r=>r.id===id||r.path.startsWith((rows.find(x=>x.id===id)?.path||"\0")+" / "));
  function controls(value) {
    busy=value;
    dialog.querySelectorAll("button,input,select").forEach(node=>node.disabled=value);
    $("category-close").disabled=false;
    if (!value && current()?.origin==="system") $("category-save").disabled=true;
  }
  function edit(id=null,draft="") {
    selected=id;
    const row=current(),excluded=new Set(row?descendants(id).map(r=>r.id):[]);
    $("category-editor-title").textContent=row?"编辑分类":"新建分类";
    $("category-name").value=row?.name||draft;
    $("category-aliases").value=(row?.aliases||[]).join(", ");
    $("category-keywords").value=(row?.keywords||[]).join(", ");
    $("category-order").value=row?.sort_order||0;
    const available=rows.filter(r=>!excluded.has(r.id));
    $("category-parent").innerHTML=categoryOptions(available,row?.parent_id,"无（顶级分类）");
    // A subtree removed from the options must not hide unrelated branches.
    $("category-target").innerHTML='<option value="">请选择迁移目标</option>'+available.map(r=>`<option value="${r.id}">${escapeHtml(r.path)}</option>`).join("");
    $("category-impact").textContent=row?`${row.path} · 本级 ${row.direct_count} 道，含子分类 ${row.question_count} 道。${row.origin==="system"?"系统兜底分类，名称和位置受保护。":""}`:"先选择父分类，再填写名称。建议保持两到三层。";
    $("category-danger").hidden=!row||row.origin==="system";
    $("category-danger").open=false;
    renderTree();controls(busy);
  }
  function renderTree() {
    $("category-tree").innerHTML=orderedCategories(rows).map(r=>`<button type="button" data-category-node="${r.id}" class="taxonomy-node ${r.id===selected?"active":""}" style="--depth:${r.depth}"><span>${escapeHtml(r.name)}</span><small>${r.question_count}</small></button>`).join("");
    dialog.querySelectorAll("[data-category-node]").forEach(node=>node.onclick=()=>{if(!busy)edit(Number(node.dataset.categoryNode));});
  }
  async function refresh() {
    rows=await request('/api/categories');revision=rows[0]?.revision??null;
    state.categories=rows;
    const filter=$("category-filter").value;
    $("category-filter").innerHTML=categoryOptions(rows,rows.some(r=>r.id===Number(filter))?filter:null,"所有分类（包含子分类）");
    if(selected&&!rows.some(r=>r.id===selected))selected=null;
    edit(selected);
    const [history,suggestions]=await Promise.all([request('/api/categories/changes'),request('/api/categories/suggestions')]);
    $("category-suggestions").innerHTML=suggestions.length?'<h3>建议新增</h3>'+suggestions.map((s,index)=>`<div class="taxonomy-record"><div><strong>${escapeHtml(s.name)}</strong><p class="muted">${s.question_count} 道关联题 · ${escapeHtml(s.reason)}</p><p>${s.examples.map(q=>`#${q.id} ${escapeHtml(q.title)}`).join('；')}</p></div><button type="button" class="secondary" data-category-suggestion="${index}">填写新分类</button></div>`).join(''):'<p class="muted">暂未发现有足够依据的新分类候选。</p>';
    dialog.querySelectorAll('[data-category-suggestion]').forEach(node=>node.onclick=()=>{const suggestion=suggestions[Number(node.dataset.categorySuggestion)];edit(null,suggestion.name);$("category-parent").value=String(suggestion.parent_id||"");$("category-name").focus();});
    const labels={create:'新增',edit:'编辑',merge:'合并',deactivate:'停用',delete:'删除'};
    $("category-history").innerHTML='<h3>最近调整</h3>'+history.map(h=>`<div class="taxonomy-record"><span class="muted">${escapeHtml(h.created_at)} · ${labels[h.action]||escapeHtml(h.action)}${h.restored_at?' · 已撤销':''}</span>${h.restored_at?'':`<button type="button" class="secondary" data-category-undo="${escapeHtml(h.id)}">撤销</button>`}</div>`).join('');
    dialog.querySelectorAll('[data-category-undo]').forEach(node=>node.onclick=async()=>{
      if(busy||!window.confirm('撤销这次分类调整？目录或题目分类已有后续变化时会拒绝覆盖。'))return;
      await run(()=>request(`/api/categories/changes/${node.dataset.categoryUndo}/restore`,jsonOptions({confirm:'确认恢复分类'})));
    });
  }
  async function run(action) {
    controls(true);
    try{await action();await refresh();await loadQuestions();if(state.selectedQuestion&&state.questions.some(q=>q.id===state.selectedQuestion))await openQuestion(state.selectedQuestion);toast('分类目录已更新');}
    catch(error){toast(error.message);await refresh().catch(()=>{});}
    finally{controls(false);}
  }
  $("category-manage").onclick=async()=>{dialog.showModal();await refresh().catch(e=>toast(e.message));};
  $("category-close").onclick=()=>dialog.close();
  $("category-new").onclick=()=>edit();
  $("category-form").onsubmit=async(event)=>{
    event.preventDefault();if(busy)return;
    const split=id=>$(id).value.split(/[,，]/).map(s=>s.trim()).filter(Boolean);
    const data={name:$("category-name").value.trim(),parent_id:Number($("category-parent").value)||null,aliases:split('category-aliases'),keywords:split('category-keywords'),sort_order:Number($("category-order").value),expected_revision:revision};
    const row=current();
    if(row&&row.question_count&&(row.name!==data.name||row.parent_id!==data.parent_id)&&!window.confirm(`调整“${row.path}”？目录下 ${row.question_count} 道题的路径或名称将更新，答案和难度保留。`))return;
    await run(async()=>{const result=await request(selected?`/api/categories/${selected}`:'/api/categories',jsonOptions(data,selected?'PATCH':'POST'));selected=result.id;});
  };
  for(const action of ['merge','deactivate','delete'])$("category-"+action).onclick=async()=>{
    if(busy||!current())return;
    const row=current(),target=Number($("category-target").value)||null;
    if((action==='merge'||action==='deactivate'&&row.question_count)&&!target)return toast('请选择迁移目标');
    if(action==='delete'&&(row.question_count||descendants(row.id).length>1))return toast('该分类含题目或子分类，请使用合并或迁移停用');
    const targetName=rows.find(r=>r.id===target)?.path;
    if(!window.confirm(`${{merge:'合并',deactivate:'停用',delete:'删除'}[action]}“${row.path}”？影响整个子树（${descendants(row.id).length} 个分类、${row.question_count} 道有效题）。${targetName?`题目迁移到“${targetName}”。`:''}保留原题内容，支持撤销。`))return;
    await run(()=>action==='delete'?request(`/api/categories/${row.id}?${new URLSearchParams({confirm:'确认调整分类',expected_revision:revision})}`,{method:'DELETE'}):request(`/api/categories/${row.id}/${action}`,jsonOptions({target_id:target,confirm:'确认调整分类',expected_revision:revision})));
  };
})();
