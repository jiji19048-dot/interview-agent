/* Problem-first quality checks. Paging never changes the selected server-side scope. */
(() => {
  const dialog = $("governance-dialog");
  const g = { report: null, offset: 0, selected: new Set(), excluded: new Set(), all: false, busy: false, running: false, audit: null, selection: null };
  const labels = { reject: "质量问题", duplicate: "疑似重复", review: "需要判断", pass: "检查通过" };
  const selectedCount = () => g.all ? Math.max(0, (g.report?.filtered_total || 0) - g.excluded.size) : g.selected.size;
  function controls() {
    $("governance-prev").disabled = g.busy || !g.offset;
    $("governance-next").disabled = g.busy || g.offset + 50 >= (g.report?.filtered_total || 0);
    for (const id of ["governance-start", "governance-continue", "governance-select-page", "governance-select-all", "governance-clear", "governance-apply", "governance-keep", "governance-legacy-pass", "governance-history", "governance-verdict", "governance-resume-batch"]) $(id).disabled = g.busy;
    dialog.querySelectorAll("[data-quality-action], [data-audit-select], [data-audit-restore]").forEach((node) => { node.disabled = g.busy; });
    $("governance-batch-bar").hidden = !selectedCount();
    $("governance-selection").textContent = g.all ? `已选择全部结果 ${selectedCount()} 道（跨所有页）` : `已选择 ${selectedCount()} 道`;
    $("governance-pause").hidden = !g.running;
  }
  function busy(value) { g.busy = value; controls(); }
  function clearSelection() { g.selected.clear(); g.excluded.clear(); g.all = false; }
  function details(item) {
    const a = item.assessment, target = item.duplicate_target;
    return `<details class="governance-details"><summary>${target ? "比较两道题" : "查看答案与判断依据"}</summary>${target ? `<div class="governance-comparison"><div><strong>当前题目</strong><p>${escapeHtml(item.title)}</p><div class="governance-answer">${escapeHtml(item.answer || "暂无答案")}</div></div><div><strong>保留的题目 #${target.id}</strong><p>${escapeHtml(target.title)}</p><div class="governance-answer">${escapeHtml(target.answer || "暂无答案")}</div></div></div><button class="secondary" type="button" data-quality-action="suggested" data-quality-id="${item.question_id}">合并到 #${target.id}</button>` : `<div class="governance-answer">${escapeHtml(item.answer || "暂无答案")}</div>`}<p class="muted">${escapeHtml(a.reason)} · 难度：${escapeHtml(difficultyLabels[a.difficulty.level] || a.difficulty.level)}。${escapeHtml(a.difficulty.reason || "")}</p>${a.topic ? `<p class="muted">来源主题：${escapeHtml(a.topic)}</p>` : ""}</details>`;
  }
  function render() {
    const r = g.report, c = r.counts;
    $("governance-summary").innerHTML = `<div><strong>${c.checked}</strong><span>已检查</span></div><div><strong>${c.passed}</strong><span>检查通过</span></div><div><strong>${c.pending}</strong><span>待你处理</span></div>`;
    $("governance-legacy-pass").hidden = !c.legacy_pass;
    $("governance-legacy-pass").textContent = `应用全部通过项（${c.legacy_pass}）`;
    if (!g.busy && !g.audit) $("governance-progress-text").textContent = c.needs_scan ? `${c.needs_scan} 道新增或变更题目待检查` : "题目未变化，无需重复检查";
    $("governance-items").className = r.items.length ? "governance-items" : "governance-items empty-state";
    $("governance-items").innerHTML = r.items.length ? r.items.map((item) => `<article class="governance-item"><div class="governance-item-head"><input type="checkbox" data-audit-select="${item.question_id}" aria-label="选择题目 ${escapeHtml(item.title)}" ${(g.all && !g.excluded.has(item.question_id)) || g.selected.has(item.question_id) ? "checked" : ""}><div><strong>#${item.question_id} ${escapeHtml(item.title)}</strong><p class="muted">${labels[item.assessment.verdict]} · ${escapeHtml(item.assessment.reason)}</p></div></div><div class="governance-item-actions"><button class="secondary" type="button" data-quality-action="keep" data-quality-id="${item.question_id}">确认保留</button>${item.assessment.verdict === "reject" ? `<button class="secondary" type="button" data-quality-action="suggested" data-quality-id="${item.question_id}">隔离题目</button>` : ""}</div>${details(item)}</article>`).join("") : `<div><strong>${c.pending ? "当前分类没有待处理问题" : "没有待你处理的问题"}</strong><p>${c.needs_scan ? `还有 ${c.needs_scan} 道新增或变更题目，点击上方按钮检查。` : "检查通过和已处理的题目已自动收起。"}</p></div>`;
    dialog.querySelectorAll("[data-audit-select]").forEach((node) => node.onchange = () => {
      if (g.all) { if (node.checked) g.excluded.delete(Number(node.dataset.auditSelect)); else g.excluded.add(Number(node.dataset.auditSelect)); controls(); return; }
      if (node.checked) g.selected.add(Number(node.dataset.auditSelect)); else g.selected.delete(Number(node.dataset.auditSelect));
      controls();
    });
    dialog.querySelectorAll("[data-quality-action]").forEach((node) => node.onclick = () => choose(node.dataset.qualityAction, [Number(node.dataset.qualityId)]));
    $("governance-page").textContent = r.filtered_total ? `${g.offset + 1}–${Math.min(g.offset + 50, r.filtered_total)} / ${r.filtered_total}` : "0 条";
    $("governance-prev").disabled = !g.offset || g.busy;
    $("governance-next").disabled = g.offset + 50 >= r.filtered_total || g.busy;
    controls();
  }
  async function refresh() {
    const params = new URLSearchParams({ offset: g.offset, limit: 50, verdict: $("governance-verdict").value });
    g.report = await request(`/api/quality/overview?${params}`);
    if (g.offset && !g.report.items.length) { g.offset = 0; return refresh(); }
    render();
  }
  async function records() {
    const [runs, applications] = await Promise.all([request("/api/quality/audits"), request("/api/quality/activity")]);
    $("governance-history").innerHTML = '<option value="">查看历史摘要</option>' + runs.map((r) => `<option value="${escapeHtml(r.id)}">${escapeHtml(r.created_at)} · ${r.processed}/${r.total}</option>`).join("");
    $("governance-history").onchange = () => {
      const r = runs.find((item) => item.id === $("governance-history").value);
      $("governance-history-summary").textContent = r ? `已检查 ${r.processed}/${r.total} · 通过 ${r.counts.pass} · 质量问题 ${r.counts.reject} · 重复 ${r.counts.duplicate} · 需判断 ${r.counts.review}` : "";
    };
    $("governance-applications").innerHTML = applications.length ? applications.map((a) => `<div class="governance-application"><span class="muted">${escapeHtml(a.created_at)} · ${a.automatic ? "自动通过" : "人工处理"} ${a.count} 道${a.restored_at ? " · 已撤销" : ""}</span>${a.restored_at ? "" : `<button class="secondary" type="button" data-audit-restore="${escapeHtml(a.id)}">撤销</button>`}</div>`).join("") : '<p class="muted">暂无处理记录</p>';
    dialog.querySelectorAll("[data-audit-restore]").forEach((node) => node.onclick = async () => {
      if (g.busy || !window.confirm("撤销这批处理？后续有编辑的题目会受到保护，不会被覆盖。")) return;
      busy(true);
      try { await request(`/api/quality/applications/${node.dataset.auditRestore}/restore`, jsonOptions({ confirm: "确认恢复" })); clearSelection(); await refresh(); await records(); await loadQuestions(); }
      catch (error) { toast(error.message); } finally { busy(false); }
    });
  }
  function progress(text, value, max) {
    $("governance-progress-text").textContent = text;
    $("governance-progress").hidden = false;
    $("governance-progress").max = max || 1;
    $("governance-progress").value = value;
  }
  async function continueScan() {
    if (g.busy || !g.audit) return;
    g.running = true; busy(true);
    try {
      let run;
      do {
        run = await request(`/api/quality/audits/${g.audit}/continue`, jsonOptions({ limit: 10 }));
        progress(`已检查 ${run.processed}/${run.total} · 通过项已自动保存`, run.processed, run.total);
      } while (g.running && run.status !== "ready");
      await refresh();
      if (run.status === "ready") {
        $("governance-progress-text").textContent = `检查完成 · 自动通过 ${run.counts.pass} · 跳过未变化 ${run.skipped_count} 道`;
        g.audit = null; localStorage.removeItem("qualityAuditId");
      } else $("governance-progress-text").textContent = "检查已暂停，进度已保存";
    } catch (error) { toast(error.message); }
    finally { g.running = false; busy(false); $("governance-continue").hidden = !g.audit; await records(); await loadQuestions(); }
  }
  async function runSelection() {
    if (g.busy || !g.selection) return;
    g.running = true; busy(true);
    try {
      let result;
      do {
        result = await request(`/api/quality/selections/${g.selection}/apply`, jsonOptions({ confirm: "确认处理问题" }));
        progress(`正在处理 ${result.processed}/${result.total} · 已处理 ${result.updated} · 冲突跳过 ${result.conflicts}`, result.processed, result.total);
      } while (g.running && !result.done);
      if (result.done) { g.selection = null; localStorage.removeItem("qualitySelectionId"); }
      clearSelection(); await refresh(); await records(); await loadQuestions();
      $("governance-progress-text").textContent = result.done ? `处理完成 · ${result.updated} 道已处理${result.conflicts ? `，${result.conflicts} 道已变化或需重新核查，未修改` : ""}` : "处理已暂停，可继续";
    } catch (error) { toast(error.message); }
    finally { g.running = false; busy(false); $("governance-resume-batch").hidden = !g.selection; }
  }
  async function choose(action, ids = null) {
    if (g.busy) return;
    busy(true);
    try {
      const selection = await request("/api/quality/selections", jsonOptions({ action, verdict: $("governance-verdict").value, exclude_question_ids: !ids && g.all && action !== "pass" ? [...g.excluded] : null, question_ids: ids || (g.all || action === "pass" ? null : [...g.selected]) }));
      if (!selection.count) { toast("没有可执行的建议。需要判断的题目请先核查，再选择确认保留。"); return; }
      const a = selection.actions;
      if (selection.destructive && !window.confirm(`将处理 ${selection.count} 道题（覆盖所选全部页）：隔离 ${a.quarantine} 道，合并重复 ${a.merge} 道。原数据保留，可撤销。需要判断的题目不会自动处理。`)) return;
      if (action === "keep" && selection.count > 1 && !window.confirm(`确认保留所选 ${selection.count} 道题？内容不变时将不再提示，处理记录支持撤销。`)) return;
      g.selection = selection.id; localStorage.setItem("qualitySelectionId", selection.id);
    } catch (error) { toast(error.message); return; } finally { busy(false); }
    await runSelection();
  }
  $("question-governance").onclick = async () => {
    dialog.showModal();
    try {
      await refresh(); await records();
      g.audit = g.report.active_audit_id;
      $("governance-continue").hidden = !g.audit;
      g.selection = localStorage.getItem("qualitySelectionId");
      $("governance-resume-batch").hidden = !g.selection;
    } catch (error) { toast(error.message); }
  };
  $("governance-start").onclick = async () => {
    if (g.busy) return;
    if (g.audit) { await continueScan(); return; }
    if ($("governance-model").checked && !window.confirm("启用 DeepSeek 复核？本次最多调用 10 次 API。")) return;
    busy(true);
    try {
      const ids = $("governance-scope").value === "filtered" ? state.questions.map((q) => q.id) : null;
      if (ids && !ids.length) throw new Error("当前筛选没有题目");
      const run = await request("/api/quality/audits", jsonOptions({ question_ids: ids, incremental: !$("governance-full").checked, auto_pass: true, use_model: $("governance-model").checked }));
      clearSelection(); g.offset = 0;
      if (run.status === "ready") { g.audit = null; await refresh(); $("governance-progress-text").textContent = "没有新增或变更题目，无需重复检查"; return; }
      g.audit = run.id; localStorage.setItem("qualityAuditId", run.id);
    } catch (error) { toast(error.message); return; } finally { busy(false); }
    await continueScan();
  };
  $("governance-continue").onclick = continueScan;
  $("governance-resume-batch").onclick = runSelection;
  $("governance-legacy-pass").onclick = () => choose("pass");
  $("governance-apply").onclick = () => choose("suggested");
  $("governance-keep").onclick = () => choose("keep");
  $("governance-select-page").onclick = () => { clearSelection(); for (const item of g.report.items) g.selected.add(item.question_id); render(); };
  $("governance-select-all").onclick = () => { clearSelection(); g.all = true; render(); };
  $("governance-clear").onclick = () => { clearSelection(); render(); };
  $("governance-verdict").onchange = async () => { clearSelection(); g.offset = 0; await refresh().catch((e) => toast(e.message)); };
  $("governance-prev").onclick = async () => { g.offset = Math.max(0, g.offset - 50); await refresh().catch((e) => toast(e.message)); };
  $("governance-next").onclick = async () => { g.offset += 50; await refresh().catch((e) => toast(e.message)); };
  $("governance-pause").onclick = () => { g.running = false; $("governance-progress-text").textContent = "当前批次完成后暂停，进度会保存"; };
  dialog.addEventListener("close", () => { g.running = false; });
  $("governance-close").onclick = () => dialog.close();
})();
