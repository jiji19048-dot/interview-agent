/* Read-only knowledge navigation. The canvas is deliberately dependency-free so the local app works offline. */
(() => {
  const statusLabels = {missing:'待补齐', sparse:'题量较少', covered:'已覆盖'};
  const relationLabels = {prerequisite:'建议先学 → 后学', belongs_to:'属于', assesses:'考查', source_evidence:'原始证据', contrasts_with:'对比'};
  let points = [], selected = null, currentTopic = 'fastapi', hops = 1, revision = 0, loading = 0, mode = 'focus';
  let showQuestions = false, showSources = false, drawerOpen = false, lastGraph = null, lastTrigger = null;
  function safeUrl(url) { try { const u = new URL(url); return ['https:','http:'].includes(u.protocol) ? u.href : ''; } catch { return ''; } }
  function reference(url, text) { const safe = safeUrl(url); return safe ? `<a href="${escapeHtml(safe)}" target="_blank" rel="noopener noreferrer">${escapeHtml(text)}</a>` : escapeHtml(text); }
  function list() {
    const query = $('knowledge-filter').value.trim().toLowerCase(), status = $('knowledge-status').value;
    const rows = points.filter(p => (!query || [p.name, ...p.aliases].some(t => t.toLowerCase().includes(query))) && (!status || p.status === status));
    $('knowledge-list').innerHTML = rows.map(p => `<button type="button" class="knowledge-item ${selected === p.id ? 'active' : ''}" data-knowledge="${escapeHtml(p.id)}"><span>${escapeHtml(p.name)}</span><small>${p.question_count} 道 <i></i> ${statusLabels[p.status]}</small></button>`).join('') || '<p class="muted">没有匹配的知识点</p>';
    $('knowledge-list').querySelectorAll('[data-knowledge]').forEach(button => button.onclick = () => { lastTrigger = button; open(button.dataset.knowledge); });
  }
  function setCanvasStatus(text) { $('knowledge-canvas-status').textContent = text; }
  async function loadDiscovery() {
    const list = $('knowledge-discovery-list');
    if (!list) return;
    try {
      const data = await request('/api/knowledge/candidates?status=pending&kind=all&limit=40');
      const handoffs = await request('/api/knowledge/handoff-proposals?limit=20').catch(() => []);
      const rows = [...(data.items || []).map(item => ({...item, candidate_kind:'point'})), ...(data.relations || []).map(item => ({...item, candidate_kind:'relation'}))];
      const handoffMarkup = (handoffs || []).filter(item => item.status === 'pending_review').map(item => `<article class="knowledge-candidate knowledge-handoff"><div><strong>Agent 图谱变更提案</strong><small>待审核 · 基线 v${escapeHtml(String(item.baseline_version))}</small></div><p>${escapeHtml((item.proposed_topics || []).join('、'))}</p><small class="muted">接力 ${escapeHtml(item.handoff_id)}</small><div class="knowledge-candidate-actions"><button class="secondary" data-handoff-approve="${escapeHtml(item.handoff_id)}">确认接收</button><button class="ghost" data-handoff-reject="${escapeHtml(item.handoff_id)}">拒绝</button></div></article>`).join('');
      list.innerHTML = handoffMarkup + (rows.length ? rows.map(item => {
        const errors = item.validation?.errors || [];
        const title = item.candidate_kind === 'point' ? item.name : `${item.source_name} → ${item.target_name}`;
        const evidence = item.evidence?.[0]?.text || '';
        return `<article class="knowledge-candidate" data-candidate="${escapeHtml(item.id)}"><div><strong>${escapeHtml(title)}</strong><small>${item.candidate_kind === 'point' ? escapeHtml(item.topic) + ' · ' + Math.round(item.confidence * 100) + '% 置信' : escapeHtml(item.kind)}</small></div><p>“${escapeHtml(evidence)}”</p>${errors.length ? `<em class="knowledge-candidate-error">校验：${escapeHtml(errors.join('、'))}</em>` : ''}<div class="knowledge-candidate-actions"><button class="secondary" data-candidate-approve="${escapeHtml(item.id)}">批准发布</button><button class="ghost" data-candidate-reject="${escapeHtml(item.id)}">拒绝</button></div></article>`;
      }).join('') : (!handoffMarkup ? '<p class="muted">暂无待审核候选。模型抽取结果会先停留在这里，不会直接进入正式图谱。</p>' : ''));
      list.querySelectorAll('[data-candidate-approve]').forEach(button => button.onclick = () => reviewCandidate(button.dataset.candidateApprove, 'approve'));
      list.querySelectorAll('[data-candidate-reject]').forEach(button => button.onclick = () => reviewCandidate(button.dataset.candidateReject, 'reject'));
      list.querySelectorAll('[data-handoff-approve]').forEach(button => button.onclick = () => reviewHandoff(button.dataset.handoffApprove, 'approve'));
      list.querySelectorAll('[data-handoff-reject]').forEach(button => button.onclick = () => reviewHandoff(button.dataset.handoffReject, 'reject'));
    } catch (error) { list.innerHTML = `<p class="muted">候选加载失败：${escapeHtml(error.message)}</p>`; }
  }
  async function loadVersions() {
    const list = $('knowledge-version-list');
    if (!list) return;
    try {
      const data = await request('/api/knowledge/graph-versions?limit=20');
      list.innerHTML = `<div class="knowledge-version-current">当前发布版本 <strong>v${data.current}</strong></div>` + ((data.items || []).map(item => `<div class="knowledge-version-row"><div><strong>v${item.version}</strong><span>${escapeHtml(item.change?.kind === 'baseline' ? '初始化基线' : item.change?.kind === 'add_point' ? '发布知识点' : item.change?.kind === 'add_relation' ? '发布关系' : item.status)}</span><small>${escapeHtml(item.created_at || '')}</small></div>${item.version !== data.current && item.status !== 'rolled_back' ? `<button class="ghost" data-version-rollback="${item.version}">回滚</button>` : ''}</div>`).join('') || '<p class="muted">暂无版本记录。</p>');
      list.querySelectorAll('[data-version-rollback]').forEach(button => button.onclick = () => rollbackVersion(Number(button.dataset.versionRollback)));
    } catch (error) { list.innerHTML = `<p class="muted">版本加载失败：${escapeHtml(error.message)}</p>`; }
  }
  async function rollbackVersion(version) {
    const confirmation = window.prompt(`请输入“回滚到版本 ${version}”确认操作`);
    if (confirmation === null) return;
    try { await request(`/api/knowledge/graph-versions/${version}/rollback`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({confirmation})}); toast(`已回滚到版本 ${version}`); await loadVersions(); await window.loadKnowledge(); }
    catch (error) { toast(error.message); }
  }
  async function reviewCandidate(id, action) {
    try { await request(`/api/knowledge/candidates/${encodeURIComponent(id)}/${action}`, {method:'POST', body: action === 'reject' ? JSON.stringify({reason:'人工审核拒绝'}) : '{}', headers:{'Content-Type':'application/json'}}); toast(action === 'approve' ? '候选已发布到知识图谱' : '候选已拒绝'); await loadDiscovery(); await window.loadKnowledge(); }
    catch (error) { toast(error.message); }
  }
  async function reviewHandoff(id, action) {
    const reason = action === 'reject' ? (window.prompt('拒绝原因（可选）') || '') : '';
    try {
      await request(`/api/knowledge/handoff-proposals/${encodeURIComponent(id)}/decision`, {method:'POST', body:JSON.stringify({decision:action, reason}), headers:{'Content-Type':'application/json'}});
      toast(action === 'approve' ? '已记录接力回执，仍需审核具体候选' : '已拒绝图谱接力提案');
      await loadDiscovery();
    } catch (error) { toast(error.message); }
  }
  async function extractDiscovery() {
    const text = $('knowledge-discovery-text')?.value.trim();
    if (!text) return toast('请先粘贴题目、答案或文档片段');
    const button = $('knowledge-discovery-extract'); button.disabled = true;
    try { await request('/api/knowledge/discovery/extract', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({text, topic:currentTopic, source:{url:$('knowledge-discovery-source')?.value.trim() || undefined}})}); $('knowledge-discovery-text').value = ''; toast('已生成候选，请审核后发布'); await loadDiscovery(); }
    catch (error) { toast(error.message); } finally { button.disabled = false; }
  }
  function setDrawer(open) {
    drawerOpen = open;
    $('knowledge-detail-drawer').hidden = !open;
    document.querySelector('.knowledge-map-shell').classList.toggle('detail-open', open);
  }
  function setMode(next) {
    mode = next;
    document.querySelectorAll('.knowledge-mode-button').forEach(button => button.classList.toggle('active', button.dataset.mode === next));
    $('knowledge-canvas').dataset.mode = next;
    const labels = {focus:'聚焦当前知识点', path:'沿前置关系查看学习顺序', personal:'个人复习标记将在下一阶段接入'};
    setCanvasStatus(labels[next]);
  }
  window.loadKnowledge = async () => {
    const current = ++loading;
    try {
      const topicRows = await request('/api/knowledge/topics');
      const topicSelect = $('knowledge-topic');
      if (!topicSelect.options.length || topicSelect.options.length !== topicRows.length) {
        topicSelect.innerHTML = topicRows.map(topic => `<option value="${escapeHtml(topic.id)}">${escapeHtml(topic.name)}</option>`).join('');
      }
      if (!topicRows.some(topic => topic.id === currentTopic)) currentTopic = topicRows[0]?.id || 'fastapi';
      topicSelect.value = currentTopic;
      const report = await request(`/api/knowledge/coverage?topic=${encodeURIComponent(currentTopic)}`);
      if (current !== loading) return;
      points = report.points;
      $('top-count').textContent = `${points.length} 个知识点`;
      $('knowledge-summary').innerHTML = `<span><strong>${report.total}</strong><em>大纲知识点</em></span><span><strong>${report.covered}</strong><em>已覆盖</em></span><span><strong>${report.sparse}</strong><em>题量较少</em></span><span><strong>${report.missing}</strong><em>待补齐</em></span><small>每点目标 ${report.target_per_point} 道 · ${escapeHtml(report.scope)}</small>`;
      $('knowledge-domain-label').textContent = `${String(report.topic || currentTopic).toUpperCase()} · OUTLINE`;
      list();
      await open(selected || points[0]?.id, currentTopic);
      const history = await request('/api/knowledge/improvement/history');
      if (current !== loading) return;
      const reports = history.filter(r => r.report).slice(0, 5);
      $('knowledge-feedback-content').innerHTML = reports.length ? reports.map(r => `<div class="knowledge-feedback-row"><strong>${escapeHtml(r.report.point_name)}</strong><span>目标题新增 ${r.report.target_new_questions} 道 · 覆盖 ${r.report.before_count} → ${r.report.after_count}/${r.report.target_count} · ${r.report.fulfilled ? '已达题量目标' : `仍缺 ${r.report.remaining} 道`}</span><small>${escapeHtml(r.report.next_action)}</small></div>`).join('') : '<p class="muted">暂无已执行的补题报告。选择知识点后，让 Agent 规划补题；确认执行后，这里会显示真实成果。</p>';
      await loadDiscovery();
      await loadVersions();
    } catch (error) { $('knowledge-detail').textContent = `知识结构加载失败：${error.message}`; setCanvasStatus('知识结构暂时不可用'); }
  };
  document.addEventListener('DOMContentLoaded', () => { $('knowledge-discovery-extract')?.addEventListener('click', extractDiscovery); });
  async function open(key, topic = currentTopic) {
    if (!key) return;
    currentTopic = topic; selected = key; list(); const current = ++revision;
    setDrawer(true);
    $('knowledge-detail-drawer').classList.add('is-loading');
    drawerOpen = true;
    $('knowledge-detail').className = 'knowledge-detail is-loading';
    $('knowledge-detail').textContent = '正在读取知识结构…';
    $('knowledge-graph').innerHTML = '<div class="knowledge-graph-empty">正在展开关系<br><small>读取知识点、题目与来源</small></div>';
    try {
      const scope = `topic=${encodeURIComponent(currentTopic)}`;
      const [detail, graph] = await Promise.all([request(`/api/knowledge/points/${encodeURIComponent(key)}?${scope}`), request(`/api/knowledge/points/${encodeURIComponent(key)}/graph?hops=${hops}&limit=24&${scope}`)]);
      if (current !== revision) return;
      const difficulty = Object.entries(detail.difficulty).map(([level, n]) => `${difficultyLabels[level]} ${n}`).join(' · ');
      lastGraph = graph;
      $('knowledge-detail-drawer').classList.remove('is-loading');
      $('knowledge-detail').className = 'knowledge-detail';
      $('knowledge-detail').innerHTML = `<div class="knowledge-title"><div><span class="knowledge-detail-kicker">KNOWLEDGE NODE</span><h2>${escapeHtml(detail.name)}</h2><p>${escapeHtml(detail.explanation)}</p><div class="knowledge-detail-meta">${detail.category ? escapeHtml(detail.category.path) + ' · ' : ''}${detail.question_count} 道关联题 · ${difficulty}</div></div>${reference(detail.reference, '官方参考 ↗')}</div>
        <div class="knowledge-prerequisites"><span class="muted">建议先了解</span> ${detail.prerequisites.map(p => `<button type="button" class="knowledge-link" data-prerequisite="${escapeHtml(p.id)}">${escapeHtml(p.name)} ↗</button>`).join('') || '<span>基本请求处理</span>'}<button id="knowledge-supplement" type="button" class="secondary">让 Agent 补题</button></div>
        <details class="knowledge-evidence"><summary>关系与依据 <span>${graph.edges.length} 条</span></summary>${graph.edges.map(e => `<div><strong>${escapeHtml(relationLabels[e.kind] || e.kind)}</strong> · ${escapeHtml(graph.nodes.find(n => n.id === e.source)?.name || e.source)} → ${escapeHtml(graph.nodes.find(n => n.id === e.target)?.name || e.target)}<small>${escapeHtml(e.method)} · ${e.confidence === 1 ? '已记录 / 策划关系' : `规则置信 ${Math.round(e.confidence * 100)}%`}${e.matched ? ' · 命中 ' + escapeHtml(e.matched.join('、')) : ''} ${e.reference ? reference(e.reference, '参考依据 ↗') : ''}</small></div>`).join('')}<p class="muted">规则置信为关联策略标记，尚未经人工准确率评测。${escapeHtml(detail.relation_note)}</p></details>
        <div class="knowledge-questions"><div class="knowledge-section-heading"><h3>关联题目</h3><span>${detail.question_count} 道</span></div>${detail.questions.length ? detail.questions.map(q => `<div class="knowledge-question"><button class="knowledge-question-open" type="button" data-knowledge-question="${q.id}">${escapeHtml(q.title)} ↗</button><small>${difficultyLabels[q.difficulty]} · ${q.evidence.method === 'title-rule-v1' ? '题干命中' : '标签命中'}：${escapeHtml(q.evidence.matched.join('、'))}</small><details><summary>原始来源 · ${q.sources.length}${q.sources.length === 3 ? '（最多展示 3 条）' : ''}</summary>${q.sources.map(s => `<p>${reference(s.source_url, s.source_title || platformLabel(s.platform))} · ${escapeHtml(s.evidence_location || '原文')}${s.evidence_asset_sha256 ? ` · <a href="/api/media/${encodeURIComponent(s.evidence_asset_sha256)}" target="_blank" rel="noopener noreferrer">原始文件</a>` : ''}</p>`).join('') || '<p class="muted">没有已保存的原始来源</p>'}</details></div>`).join('') : '<p class="empty-state">这一知识点尚无明确关联题，可让 Agent 规划补题。</p>'}</div>`;
      draw(graph);
      setCanvasStatus(`${detail.name} · ${graph.nodes.length} 个节点 · ${graph.edges.length} 条关系`);
      const practiceButton = document.createElement('button'); practiceButton.type = 'button'; practiceButton.className = 'secondary'; practiceButton.id = 'knowledge-practice'; practiceButton.textContent = '练习相关题';
      practiceButton.disabled = !detail.question_count;
      practiceButton.onclick = async () => { practiceButton.disabled = true; try { await window.startPractice({point_id: detail.id, limit: 5}); } catch (error) { toast(error.message); } finally { practiceButton.disabled = !detail.question_count; } };
      $('knowledge-supplement').after(practiceButton);
      $('knowledge-supplement').disabled = detail.question_count >= detail.target_count;
      $('knowledge-supplement').onclick = async () => { const button = $('knowledge-supplement'); button.disabled = true; try { await window.startKnowledgeSupplement(detail.name); } catch (error) { toast(error.message); } finally { button.disabled = detail.question_count >= detail.target_count; } };
      $('knowledge-detail').querySelectorAll('[data-prerequisite]').forEach(button => button.onclick = () => open(button.dataset.prerequisite));
      $('knowledge-detail').querySelectorAll('[data-knowledge-question]').forEach(button => button.onclick = () => showQuestion(Number(button.dataset.knowledgeQuestion)));
    } catch (error) { if (current === revision) { $('knowledge-detail-drawer').classList.remove('is-loading'); $('knowledge-detail').className = 'knowledge-detail'; $('knowledge-detail').textContent = `读取失败：${error.message}`; setCanvasStatus('读取失败'); } }
  }
  function showQuestion(id) { setView('questions'); openQuestion(id); }
  function nodeShape(node) {
    if (node.kind === 'topic') return '<circle class="node-shape" r="34"></circle>';
    if (node.kind === 'source') return '<path class="node-shape" d="M0 -27 L28 0 L0 27 L-28 0 Z"></path>';
    if (node.kind === 'question') return '<rect class="node-shape" x="-78" y="-17" width="156" height="34" rx="10"></rect>';
    return '<rect class="node-shape" x="-88" y="-21" width="176" height="42" rx="16"></rect>';
  }
  function visibleGraph(graph) {
    const visible = graph.nodes.filter(node => node.kind === 'topic' || node.kind === 'knowledge' || (node.kind === 'question' && showQuestions) || (node.kind === 'source' && showSources));
    const ids = new Set(visible.map(node => node.id));
    return { ...graph, nodes: visible, edges: graph.edges.filter(edge => ids.has(edge.source) && ids.has(edge.target)) };
  }
  function draw(graph) {
    graph = visibleGraph(graph);
    const positions = {}, layers = [0, 1, 2].map(hop => graph.nodes.filter(n => n.hop === hop));
    let y = 64;
    for (const layer of layers) { const columns = Math.min(4, Math.max(1, layer.length)); layer.forEach((node, index) => { positions[node.id] = {x:145 + (index % columns) * 280 + (4 - columns) * 140, y:y + Math.floor(index / columns) * 104}; }); y += Math.ceil(layer.length / columns) * 104 + 60; }
    const width = 1260, height = Math.max(330, y);
    const edgeMarkup = graph.edges.map(edge => { const a = positions[edge.source], b = positions[edge.target]; if (!a || !b) return ''; return `<line class="knowledge-edge ${edge.kind}" data-edge-source="${escapeHtml(edge.source)}" data-edge-target="${escapeHtml(edge.target)}" x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" marker-end="url(#knowledge-arrow)"><title>${escapeHtml(relationLabels[edge.kind] || edge.kind)}</title></line>`; }).join('');
    const nodeMarkup = graph.nodes.map(node => { const p = positions[node.id], interactive = ['question','knowledge','source'].includes(node.kind), max = node.kind === 'question' ? 18 : 15, label = node.name.length > max ? node.name.slice(0, max - 1) + '…' : node.name; return `<g transform="translate(${p.x},${p.y})" class="knowledge-node ${node.kind} ${node.id === graph.center ? 'center' : ''}" data-graph-node="${escapeHtml(node.id)}" ${interactive ? 'tabindex="0" role="button"' : ''} aria-label="${escapeHtml(node.name)}"><title>${escapeHtml(node.name)}</title>${nodeShape(node)}<text text-anchor="middle" dominant-baseline="middle">${escapeHtml(label)}</text></g>`; }).join('');
    $('knowledge-graph').innerHTML = `<svg viewBox="0 0 ${width} ${height}" role="group" aria-label="知识点、题目和原始材料关系"><defs><filter id="knowledge-glow" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="4" result="blur"></feGaussianBlur><feMerge><feMergeNode in="blur"></feMergeNode><feMergeNode in="SourceGraphic"></feMerge></feMerge></filter><marker id="knowledge-arrow" markerWidth="8" markerHeight="8" refX="8" refY="4" orient="auto"><path d="M0 0 L8 4 L0 8" fill="none" stroke="#6685a4"></path></marker></defs>${edgeMarkup}${nodeMarkup}</svg>`;
    $('knowledge-graph-count').textContent = `${graph.nodes.length} 节点 · ${graph.edges.length} 关系${graph.truncated ? ' · 已限制展示' : ''}`;
    const nodeElements = [...$('knowledge-graph').querySelectorAll('[data-graph-node]')], edgeElements = [...$('knowledge-graph').querySelectorAll('[data-edge-source]')];
    nodeElements.forEach(element => { const node = graph.nodes.find(item => item.id === element.dataset.graphNode), connected = new Set([node.id]); graph.edges.forEach(edge => { if (edge.source === node.id) connected.add(edge.target); if (edge.target === node.id) connected.add(edge.source); }); const highlight = () => { nodeElements.forEach(item => item.classList.toggle('is-dim', !connected.has(item.dataset.graphNode))); edgeElements.forEach(item => item.classList.toggle('is-dim', item.dataset.edgeSource !== node.id && item.dataset.edgeTarget !== node.id)); }; const clear = () => { nodeElements.forEach(item => item.classList.remove('is-dim')); edgeElements.forEach(item => item.classList.remove('is-dim')); }; element.onmouseenter = highlight; element.onmouseleave = clear; const act = () => { lastTrigger = element; if (node.kind === 'knowledge') open(node.id); else if (node.kind === 'question') showQuestion(node.question_id); else if (node.kind === 'source' && safeUrl(node.url)) window.open(safeUrl(node.url), '_blank', 'noopener'); }; element.onclick = act; element.onkeydown = event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); act(); } }; });
  }
  window.openKnowledgePoint = key => { selected = key; setView('knowledge'); };
  window.loadQuestionKnowledge = async id => { try { const rows = await request(`/api/knowledge/questions/${id}?topic=${encodeURIComponent(currentTopic)}`); if (state.selectedQuestion !== id || !$('question-knowledge')) return; $('question-knowledge').innerHTML = rows.length ? `<h3>关联知识点</h3><div class="knowledge-question-links">${rows.map(p => `<button class="knowledge-link" data-question-point="${escapeHtml(p.id)}" type="button">${escapeHtml(p.name)} ↗</button>`).join('')}</div>` : ''; $('question-knowledge').querySelectorAll('[data-question-point]').forEach(button => button.onclick = () => window.openKnowledgePoint(button.dataset.questionPoint)); } catch { /* Optional graph data must never block question reading. */ } };
  $('knowledge-topic').onchange = event => { currentTopic = event.target.value; selected = null; setDrawer(false); loadKnowledge(); };
  $('knowledge-filter').oninput = list; $('knowledge-status').onchange = list; $('knowledge-hops').onchange = event => { hops = Number(event.target.value); open(selected, currentTopic); };
  $('knowledge-show-questions').onchange = event => { showQuestions = event.target.checked; if (lastGraph) draw(lastGraph); };
  $('knowledge-show-sources').onchange = event => { showSources = event.target.checked; if (lastGraph) draw(lastGraph); };
  $('knowledge-detail-close').onclick = () => { setDrawer(false); $('knowledge-detail-drawer').classList.remove('is-loading'); lastTrigger?.focus?.(); };
  $('knowledge-directory-toggle').onclick = event => { const shell = document.querySelector('.knowledge-map-shell'); const collapsed = shell.classList.toggle('directory-collapsed'); event.currentTarget.setAttribute('aria-expanded', String(!collapsed)); event.currentTarget.textContent = collapsed ? '›' : '‹'; event.currentTarget.setAttribute('aria-label', collapsed ? '展开知识域' : '收起知识域'); };
  document.querySelectorAll('.knowledge-mode-button').forEach(button => button.onclick = () => setMode(button.dataset.mode));
  $('knowledge-focus').onclick = () => { if (selected) open(selected); else $('knowledge-list').querySelector('[data-knowledge]')?.click(); };
  $('knowledge-fit').onclick = () => { const graph = $('knowledge-graph'); graph.scrollTo({left: Math.max(0, (graph.scrollWidth - graph.clientWidth) / 2), top: 0, behavior: 'smooth'}); };
  setMode('focus');
  if (state.view === 'knowledge') window.loadKnowledge();
})();
