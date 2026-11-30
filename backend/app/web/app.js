const $ = (id) => document.getElementById(id);
const titles = { inbox: "待处理", questions: "题库", knowledge: "知识地图", practice: "答题练习", interview: "模拟面试", search: "检索问答", agent: "Agent", uploads: "导入资料", sources: "采集来源" };
const state = { view: "questions", inboxStatus: "pending", candidates: [], questions: [], categories: null, selectedCandidate: null, selectedQuestion: null, tagSelection: new Set(), cleanupSelection: new Set(), agentConversationId: Number(localStorage.getItem("agentConversationId")) || null, agentTaskId: null, agentTaskStatus: null };
const difficultyLabels = { basic: "基础", advanced: "进阶", expert: "高级", unknown: "未评定" };
const questionTypeLabels = {concept:"概念解释",principle:"原理分析",implementation:"代码实现",design:"场景设计",troubleshooting:"故障排查",experience:"项目经历",unknown:"未标注"};
function orderedCategories(rows) {
  const result=[];
  function visit(parent) { for (const row of rows.filter(r=>r.parent_id===parent).sort((a,b)=>a.sort_order-b.sort_order||a.id-b.id)) { result.push(row); visit(row.id); } }
  visit(null); return result;
}
function categoryOptions(rows,selected,emptyLabel) {
  return (emptyLabel ? `<option value="">${escapeHtml(emptyLabel)}</option>` : "") + orderedCategories(rows).map(c=>`<option value="${c.id}" ${Number(selected)===c.id?"selected":""}>${escapeHtml(c.path)} (${c.question_count})</option>`).join("");
}
const qualityLabels = { pass: "检查通过", review: "需人工复核", reject: "自动入库已拦截", duplicate: "重复题" };

function assessmentHtml(item) {
  const assessment = item.assessment;
  if (!assessment) return '<p class="muted">尚未进行入库质量检查</p>';
  return `<div class="question-assessment"><strong>${qualityLabels[assessment.verdict] || "待检查"}</strong><p>${escapeHtml(assessment.reason)}</p>${assessment.topic ? `<p>采集主题：${escapeHtml(assessment.topic)}</p>` : ""}${assessment.difficulty ? `<p>难度：${difficultyLabels[assessment.difficulty.level] || "未评定"} · ${escapeHtml(assessment.difficulty.reason)}</p>` : ""}${assessment.similar_questions?.length ? `<p>疑似相似：${assessment.similar_questions.map((match) => `#${match.question_id} ${escapeHtml(match.title)}`).join("；")}</p>` : ""}<span class="muted">${escapeHtml(assessment.version)} · ${assessment.method === "model" ? "模型复核" : "规则检查"}</span></div>`;
}

function answerLabel(status) {
  return { reviewed: "已审核答案", source_original: "原帖答案", source_formatted: "整理稿", ai_draft: "AI 草稿" }[status] || "待生成";
}

function answerMediaLink(item) {
  if (!item.answer_evidence_asset_sha256) return "";
  const pdf = item.source_title?.toLowerCase().endsWith(".pdf");
  const answerPage = item.evidence_location?.match(/page \d+-page (\d+)$/);
  if (item.answer_evidence_asset_sha256 === item.evidence_asset_sha256 && !answerPage) return "";
  const page = pdf && answerPage ? `#page=${answerPage[1]}` : "";
  return `<a class="source-link" href="/api/media/${item.answer_evidence_asset_sha256}${page}" target="_blank" rel="noopener noreferrer">查看答案${pdf ? "页" : "原图"}</a>`;
}
function platformLabel(platform) { return { douyin: "抖音", xhs: "小红书", nowcoder: "牛客", github: "GitHub", web: "网页" }[platform] || platform; }
function runStatusLabel(status) {
  return {
    done: "完成", no_results: "无结果", leads_only: "仅发现线索",
    login_required: "需重新登录", blocked: "访问受限", failed: "连接器故障",
    running: "运行中",
  }[status] || "状态未知";
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
}
async function request(url, options = {}) {
  const response = await fetch(url, options);
  let data;
  try { data = await response.json(); } catch { data = null; }
  if (!response.ok) {
    const error = new Error(data?.detail?.message || (typeof data?.detail==='string' ? data.detail : `请求失败 (${response.status})`));
    error.status = response.status;
    throw error;
  }
  return data;
}
function jsonOptions(data, method = "POST") { return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) }; }
function toast(message) { const node = $("toast"); node.textContent = message; node.classList.add("visible"); clearTimeout(toast.timer); toast.timer = setTimeout(() => node.classList.remove("visible"), 3600); }
function setView(view) {
  state.view = view;
  $("top-count").hidden = view === "agent";
  window.agentWorkspace?.closeSessions();
  $("page-title").textContent = titles[view];
  document.querySelectorAll(".view").forEach((node) => node.classList.toggle("active", node.id === `${view}-view`));
  document.querySelectorAll(".nav button").forEach((node) => node.classList.toggle("active", node.dataset.view === view));
  location.hash = view;
  if (view === "inbox") loadCandidates();
  if (view === "questions") loadQuestions();
  if (view === "agent") loadAgent();
  if (view === "sources") loadSources();
  if (view === "knowledge") window.loadKnowledge?.();
  if (view === "practice") window.loadPractice?.();
  if (view === "interview") window.loadInterview?.();
}
document.querySelectorAll(".nav button").forEach((node) => node.addEventListener("click", () => setView(node.dataset.view)));
$("refresh-button").onclick = () => setView(state.view);
$("inbox-refresh").onclick = loadCandidates;
$("question-refresh").onclick = () => {state.executionQuestionIds=null;loadQuestions();};
document.querySelectorAll("[data-inbox-status]").forEach((node) => node.onclick = () => {
  state.inboxStatus = node.dataset.inboxStatus;
  state.selectedCandidate = null;
  $("candidate-detail").className = "detail-panel empty-state";
  $("candidate-detail").textContent = "选择一道题目";
  loadCandidates();
});

async function loadCandidates() {
  try {
    state.candidates = await request(`/api/candidates?status=${state.inboxStatus}`);
    $("candidate-cleanup").hidden = state.inboxStatus !== "rejected";
    const pendingCount = state.inboxStatus === "pending" ? state.candidates.length : (await request("/api/candidates")).length;
    $("inbox-count").textContent = pendingCount;
    $("top-count").textContent = `${state.candidates.length} 道${state.inboxStatus === "pending" ? "待处理" : "已丢弃"}`;
    document.querySelectorAll("[data-inbox-status]").forEach((node) => node.classList.toggle("active", node.dataset.inboxStatus === state.inboxStatus));
    $("candidate-list").innerHTML = state.candidates.length ? state.candidates.map((item) => `
      <div class="selectable-row">${state.inboxStatus === "rejected" ? `<input type="checkbox" data-cleanup-select="${item.id}" aria-label="选择候选题 ${escapeHtml(item.original_text)}" ${state.cleanupSelection.has(item.id) ? "checked" : ""}>` : ""}<button class="list-item ${state.selectedCandidate === item.id ? "active" : ""}" data-candidate="${item.id}">
        <span class="item-title">${escapeHtml(item.original_text)}</span>
        <span class="item-meta"><span class="chip gray">${escapeHtml(item.platform)}</span><span class="chip gray">${answerLabel(item.answer_status)}</span>${item.evidence_confidence === "low" ? '<span class="chip orange">核对答案配对</span>' : ""}${escapeHtml(item.source_title || item.source_id)} · ${escapeHtml(item.evidence_location || "原文")}</span>
      </button></div>`).join("") : `<div class="empty-state">暂无${state.inboxStatus === "pending" ? "待审核" : "已丢弃"}题目</div>`;
    document.querySelectorAll("[data-candidate]").forEach((node) => node.onclick = () => openCandidate(Number(node.dataset.candidate)));
    document.querySelectorAll("[data-cleanup-select]").forEach((node) => node.onchange = () => node.checked ? state.cleanupSelection.add(Number(node.dataset.cleanupSelect)) : state.cleanupSelection.delete(Number(node.dataset.cleanupSelect)));
    if (state.selectedCandidate && !state.candidates.some((item) => item.id === state.selectedCandidate)) { state.selectedCandidate = null; $("candidate-detail").className = "detail-panel empty-state"; $("candidate-detail").textContent = "选择一道待审核题目"; }
  } catch (error) { toast(error.message); }
}
async function openCandidate(id) {
  try {
    const item = await request(`/api/candidates/${id}`);
    state.selectedCandidate = id;
    $("candidate-detail").className = "detail-panel";
    const media = item.evidence_asset_sha256 ? (item.source_title?.toLowerCase().endsWith(".pdf")
      ? `<iframe src="/api/media/${item.evidence_asset_sha256}#page=${Number((item.evidence_location || "page 1").split(" ")[1]) || 1}" title="PDF 原始页面"></iframe>`
      : `<img src="/api/media/${item.evidence_asset_sha256}" alt="题目原图">`) : "";
    const reviewControls = item.status === "pending" ? `
      <div class="field-row"><label class="field">主分类<input id="candidate-category" value="${escapeHtml(item.suggestion.category_path || item.suggestion.category)}"></label><label class="field">关键词标签（逗号分隔）<input id="candidate-tags" value="${escapeHtml(item.suggestion.tags.join(", "))}"></label></div>
      <div class="form-section"><h3>可能相似的题目</h3><div id="similar-list">${item.similar.length ? item.similar.map((match) => `<div class="upload-line">${escapeHtml(match.title)} <span class="muted">${Math.round(match.score * 100)}%</span> <button class="secondary" data-merge="${match.question_id}">合并到此题</button></div>`).join("") : '<span class="muted">未发现相似题</span>'}</div></div>
      <div class="actions"><button id="approve-button" class="primary">确认入库</button><button id="candidate-recheck" class="secondary" type="button">重新检查</button><button id="reject-button" class="secondary">丢弃候选</button></div>`
      : '<div class="actions"><button id="restore-button" class="secondary">恢复待审核</button></div>';
    $("candidate-detail").innerHTML = `
      <h2 class="detail-title">${escapeHtml(item.original_text)}</h2>
      ${assessmentHtml(item)}
      ${item.evidence_confidence === "low" ? '<p class="source-error">题目与答案来自相邻图片或页面，请对照原始材料确认配对。</p>' : ""}
      <div class="detail-meta"><span class="chip orange">${item.status === "rejected" ? "已丢弃" : "待审核"}</span><span class="chip gray">${escapeHtml(item.platform)}</span><span class="chip gray">${escapeHtml(item.content_kind)}</span></div>
      <div class="evidence-grid"><div class="evidence-panel"><h3>原始材料 · ${escapeHtml(item.evidence_location || "网页")}</h3>${media || `<p class="plain-text">${escapeHtml(item.source_body || "无媒体预览")}</p>`}</div>
      <div class="evidence-panel"><h3>识别文本</h3><pre>${escapeHtml(item.ocr_text || item.source_body)}</pre></div></div>
      <div class="form-section"><h3>${answerLabel(item.answer_status)}</h3>${item.source_answer || item.answer_draft ? `<pre class="plain-text">${escapeHtml(item.source_answer || item.answer_draft)}</pre>` : '<span class="muted">暂无答案</span>'}${answerMediaLink(item)}${item.answer_error ? `<p class="source-error">${escapeHtml(item.answer_error)}</p>` : ""}${item.status === "pending" && !item.source_answer && (!item.answer_draft || item.answer_error) ? '<div class="actions"><button id="candidate-generate" class="secondary">重试生成</button></div>' : ""}</div>
      <div class="form-section"><h3>来源</h3>${item.source_url ? `<a class="source-link" href="${escapeHtml(item.source_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(item.source_url)}</a>` : `<span class="muted">${escapeHtml(item.source_title || "本地导入")}</span>`}</div>
      ${reviewControls}`;
    if (item.status === "pending") {
      if (!item.source_answer && $("candidate-generate")) $("candidate-generate").onclick = async () => { try { $("candidate-generate").disabled = true; await request(`/api/candidates/${id}/generate-answer`, { method: "POST" }); await openCandidate(id); } catch (error) { toast(error.message); $("candidate-generate").disabled = false; } };
      $("approve-button").onclick = () => approveCandidate(id);
      $("candidate-recheck").onclick = async () => {
        $("candidate-recheck").disabled = true;
        try { await request(`/api/candidates/${id}/recheck`, { method: "POST" }); await openCandidate(id); }
        catch (error) { toast(error.message); $("candidate-recheck").disabled = false; }
      };
      $("reject-button").onclick = () => rejectCandidate(id);
      document.querySelectorAll("[data-merge]").forEach((node) => node.onclick = () => mergeCandidate(id, Number(node.dataset.merge)));
    } else {
      $("restore-button").onclick = () => restoreCandidate(id);
    }
    loadCandidates();
  } catch (error) { toast(error.message); }
}
async function approveCandidate(id) {
  try {
    const category = $("candidate-category").value.trim();
    const tags = $("candidate-tags").value.split(/[,，]/).map((tag) => tag.trim()).filter(Boolean);
    await request(`/api/candidates/${id}/approve`, jsonOptions({ category, tags }));
    toast("题目已入库"); await loadCandidates();
  } catch (error) { toast(error.message); }
}
async function rejectCandidate(id) {
  const reason = window.prompt("丢弃原因（用于改进后续采集）");
  if (reason === null) return;
  if (!reason.trim()) return toast("请填写丢弃原因");
  try {
    await request(`/api/candidates/${id}/reject`, jsonOptions({ reason: reason.trim() }));
    state.selectedCandidate = null;
    $("candidate-detail").className = "detail-panel empty-state";
    $("candidate-detail").textContent = "选择一道待审核题目";
    await loadCandidates();
  } catch (error) { toast(error.message); }
}
async function restoreCandidate(id) {
  try {
    await request(`/api/candidates/${id}/restore`, { method: "POST" });
    state.inboxStatus = "pending";
    await loadCandidates();
    await openCandidate(id);
  } catch (error) { toast(error.message); }
}
async function mergeCandidate(id, questionId) {
  try { await request(`/api/candidates/${id}/merge/${questionId}`, { method: "POST" }); toast("已合并，原始来源已保留"); await loadCandidates(); }
  catch (error) { toast(error.message); }
}
function confirmQualityPreview(title, rows) {
  const dialog = $("quality-preview-dialog");
  $("quality-preview-content").innerHTML = `<p>${escapeHtml(title)} · ${rows.length} 条</p>`
    + rows.map((row) => `<div class="quality-preview-row"><strong>#${row.id} ${escapeHtml(row.title)}</strong>${row.before ? `<span>${escapeHtml(row.before.join("、"))} → ${escapeHtml(row.after.join("、"))}</span>` : ""}</div>`).join("");
  return new Promise((resolve) => {
    $("quality-preview-cancel").onclick = () => dialog.close("cancel");
    $("quality-preview-apply").onclick = () => dialog.close("apply");
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "apply"), { once: true });
    dialog.showModal();
  });
}
$("batch-tag").onclick = async () => {
  const ids = [...state.tagSelection];
  if (!ids.length || ids.length > 50) return toast("请先选择 1 到 50 道题");
  const input = window.prompt("要添加的标签（用逗号分隔）");
  if (input === null) return;
  const tags = input.split(/[,，]/).map((tag) => tag.trim()).filter(Boolean);
  if (!tags.length) return toast("请填写标签");
  try {
    const preview = await request("/api/quality/batch-tags/preview", jsonOptions({ question_ids: ids, add_tags: tags }));
    if (!await confirmQualityPreview("批量添加标签", preview.changes)) return;
    await request("/api/quality/batch-tags/apply", jsonOptions({ preview_id: preview.preview_id, confirm: "确认修改" }));
    state.tagSelection.clear();
    toast("标签已更新");
    await loadQuestions();
    if (state.selectedQuestion) await openQuestion(state.selectedQuestion);
  } catch (error) { toast(error.message); }
};
$("candidate-cleanup").onclick = async () => {
  const ids = [...state.cleanupSelection];
  if (!ids.length || ids.length > 50) return toast("请先选择 1 到 50 条已丢弃候选");
  try {
    const preview = await request("/api/quality/candidates/cleanup/preview", jsonOptions({ candidate_ids: ids }));
    if (!await confirmQualityPreview("清理已丢弃候选", preview.candidates)) return;
    await request("/api/quality/candidates/cleanup/apply", jsonOptions({ preview_id: preview.preview_id, confirm: "确认清理" }));
    state.cleanupSelection.clear();
    toast("候选已归档，原始记录仍保留");
    await loadCandidates();
  } catch (error) { toast(error.message); }
};
async function loadQuestions() {
  try {
    state.categories = await request("/api/categories");
    const query = $("question-filter").value.trim();
    const category = state.categories.some(c=>c.id===Number($("category-filter").value)) ? $("category-filter").value : "";
    const difficulty = $("difficulty-filter").value;
    const params = new URLSearchParams(); if (query) params.set("query", query); if (category) params.set("category_id", category); if (difficulty) params.set("difficulty", difficulty);
    const questionType=$("type-filter").value;
    if (questionType) params.set("question_type",questionType);
    state.questions = await request(`/api/questions?${params}`);
    if (state.executionQuestionIds) state.questions = state.questions.filter(q=>state.executionQuestionIds.includes(q.id));
    $("top-count").textContent = `${state.questions.length} 道题`;
    $("category-filter").innerHTML=categoryOptions(state.categories,category,"所有分类（包含子分类）");
    $("question-list").innerHTML = state.questions.length ? state.questions.map((item) => `<div class="selectable-row"><input type="checkbox" data-tag-select="${item.id}" aria-label="选择题目 ${escapeHtml(item.title)}" ${state.tagSelection.has(item.id) ? "checked" : ""}><button class="list-item ${state.selectedQuestion === item.id ? "active" : ""}" data-question="${item.id}"><span class="item-title">${escapeHtml(item.title)}</span><span class="item-meta"><span class="chip gray">${difficultyLabels[item.difficulty] || "未评定"}</span><span class="chip">${escapeHtml(item.category)}</span>${item.tags.map((tag) => escapeHtml(tag)).join(" · ")}</span></button></div>`).join("") : '<div class="empty-state">暂无题目</div>';
    document.querySelectorAll("[data-question]").forEach((node) => node.onclick = () => openQuestion(Number(node.dataset.question)));
    document.querySelectorAll("[data-tag-select]").forEach((node) => node.onchange = () => node.checked ? state.tagSelection.add(Number(node.dataset.tagSelect)) : state.tagSelection.delete(Number(node.dataset.tagSelect)));
  } catch (error) { toast(error.message); }
}
$("question-filter").addEventListener("input", () => { clearTimeout(window.filterTimer); window.filterTimer = setTimeout(loadQuestions, 230); });
$("category-filter").onchange = loadQuestions;
$("difficulty-filter").onchange = loadQuestions;
$("type-filter").onchange = loadQuestions;
async function openQuestion(id) {
  try {
    const item = await request(`/api/questions/${id}`);
    state.categories = await request("/api/categories");
    state.selectedQuestion = id;
    $("question-detail").className = "detail-panel";
    const questionCategoryOptions=categoryOptions(state.categories,item.category_id);
    $("question-detail").innerHTML = `
      <h2 class="detail-title">${escapeHtml(item.title)}</h2><div class="detail-meta"><span class="chip">${escapeHtml(item.category)}</span>${item.tags.map((tag) => `<span class="chip gray">${escapeHtml(tag)}</span>`).join("")}<span class="chip ${item.answer_status === "reviewed" ? "" : "orange"}">${answerLabel(item.answer_status)}</span></div>
      <div class="form-section"><h3>难度与质量</h3><div class="field-row"><label class="field">难度<select id="question-difficulty">${Object.entries(difficultyLabels).map(([value, label]) => `<option value="${value}" ${value === (item.difficulty || "unknown") ? "selected" : ""}>${label}</option>`).join("")}</select></label><label class="field">难度依据<input id="question-difficulty-reason" maxlength="300" value="${escapeHtml(item.difficulty_reason || "")}" placeholder="填写调整理由"></label></div><p class="muted">${item.difficulty_method === "manual" ? "人工修正" : item.difficulty_method ? "自动评定" : "历史题目尚未评定"}</p><button id="save-difficulty" class="secondary" type="button">保存难度</button>${assessmentHtml(item)}</div>
      <div class="form-section"><h3>分类与关键词</h3><div class="field-row"><label class="field">主分类<select id="question-category">${questionCategoryOptions}</select></label><label class="field">关键词标签<input id="question-tags" value="${escapeHtml(item.tags.join(", "))}"></label></div><label class="field">题型<select id="question-type">${Object.entries(questionTypeLabels).map(([value,label])=>`<option value="${value}" ${value===(item.question_type || "unknown")?"selected":""}>${label}</option>`).join("")}</select></label><div class="actions"><button id="save-classification" class="secondary">保存分类</button></div></div>
      <div class="form-section"><h3>答案</h3><textarea id="answer-editor" class="answer-editor" placeholder="编辑答案">${escapeHtml(item.answer || "")}</textarea>${item.answer_error ? `<p class="source-error">${escapeHtml(item.answer_error)}</p>` : ""}<div class="actions"><button id="save-answer" class="primary">保存答案</button>${item.source_answer_raw && item.answer_status !== "reviewed" ? '<button id="format-answer" class="secondary">整理格式</button>' : ""}${!item.source_answer_raw && item.answer_status !== "reviewed" ? '<button id="generate-answer" class="secondary">生成草稿</button>' : ""}</div></div>
      ${item.source_answer_raw ? `<div class="form-section"><h3>原帖答案</h3><pre class="plain-text">${escapeHtml(item.source_answer_raw)}</pre></div>` : ""}
      <div class="form-section"><h3>原始问法与来源</h3>${item.sources.map((source) => `<div class="upload-line"><div class="plain-text">${escapeHtml(source.original_text)}</div>${source.source_answer ? `<pre class="plain-text">${escapeHtml(source.source_answer)}</pre>` : ""}${answerMediaLink(source)}<div class="item-meta">${escapeHtml(source.platform)} · ${escapeHtml(source.evidence_location || "原文")} ${source.source_url ? `<a class="source-link" href="${escapeHtml(source.source_url)}" target="_blank" rel="noopener noreferrer">打开原帖</a>` : source.evidence_asset_sha256 ? `<a class="source-link" href="/api/media/${source.evidence_asset_sha256}" target="_blank">查看原始文件</a>` : ""}</div></div>`).join("")}</div>
      <div class="form-section"><h3>质量反馈</h3><div class="actions"><button class="secondary" data-quality-feedback="good_question" type="button">题目有用</button><button class="secondary" data-quality-feedback="irrelevant_question" type="button">题目不相关</button><button class="secondary" data-quality-feedback="poor_answer" type="button">答案有误</button></div></div>
      <div id="question-knowledge" class="form-section"></div><button id="practice-question" class="secondary" type="button">练习这道题</button>
      <div class="actions detail-delete"><button id="delete-question" class="secondary danger" type="button">删除题目</button></div>`;
    window.loadQuestionKnowledge?.(id);
    $('practice-question').onclick=async()=>{try{await window.startPractice({question_ids:[id],limit:1,require_answer:false});}catch(error){toast(error.message);}};
    $("save-difficulty").onclick = async () => {
      const reason = $("question-difficulty-reason").value.trim();
      if (!reason) return toast("请填写难度调整理由");
      try {
        await request(`/api/questions/${id}/difficulty`, jsonOptions({ difficulty: $("question-difficulty").value, reason }, "PATCH"));
        toast("难度已更新"); await openQuestion(id); await loadQuestions();
      } catch (error) { toast(error.message); }
    };
    document.querySelectorAll("[data-quality-feedback]").forEach((button) => button.onclick = async () => {
      const kind = button.dataset.qualityFeedback;
      const reason = window.prompt("请简要说明原因", kind === "good_question" ? "适合复习" : "");
      if (reason === null) return;
      if (!reason.trim()) return toast("请填写原因");
      try {
        await request(`/api/questions/${id}/feedback`, jsonOptions({ kind, reason: reason.trim() }));
        toast("反馈已记录，会影响后续来源排序");
      } catch (error) { toast(error.message); }
    });
    $("save-classification").onclick = async () => {
      const tags = $("question-tags").value.split(/[,，]/).map((tag) => tag.trim()).filter(Boolean);
      if (!tags.length) return toast("至少添加一个关键词");
      try {
        await request(`/api/questions/${id}/classification`, jsonOptions({ category: state.categories.find(c=>c.id===Number($("question-category").value)).name, category_id: Number($("question-category").value), tags }, "PATCH"));
        await request(`/api/questions/${id}/type`,jsonOptions({question_type:$("question-type").value},"PATCH"));
        state.categories=null; await loadQuestions(); toast("分类与题型已更新"); await openQuestion(id);
      } catch (error) { toast(error.message); }
    };
    const beginQuestionChange = async action => {
      const existing = $("question-change-preview");
      if (existing) return toast("请先确认或取消当前修改预览");
      const editor = $("answer-editor");
      const frozen = { text: editor.value, status: "reviewed" };
      const payload = { action, request_id: crypto.randomUUID ? crypto.randomUUID() : Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, "0")).join(""), ...(action === "answer_overwrite" ? frozen : {}) };
      const saveButton = $("save-answer"), deleteButton = $("delete-question");
      saveButton.disabled = true; deleteButton.disabled = true;
      try {
        const approval = await request(`/api/questions/${id}/change-requests`, jsonOptions(payload));
        if (state.selectedQuestion !== id) return;
        const preview = document.createElement("section");
        preview.id = "question-change-preview";
        preview.className = "question-change-preview";
        preview.setAttribute("aria-live", "polite");
        preview.innerHTML = `<strong>${action === "delete" ? "确认删除这道题目" : "确认保存答案修改"}</strong><p>${escapeHtml(approval.preview.title)}</p><p class="muted">${escapeHtml(approval.preview.effect)}</p>${action === "answer_overwrite" ? `<details open><summary>当前答案</summary><pre>${escapeHtml(approval.preview.old_answer || "暂无答案")}</pre></details><details open><summary>准备保存的答案</summary><pre>${escapeHtml(approval.preview.new_answer)}</pre></details>` : ""}<small class="muted">仅授权当前题目与本次内容，有效期30分钟。题目变化后需重新预览。</small><p data-change-state class="muted"></p><div class="actions"><button type="button" data-change-confirm class="${action === "delete" ? "secondary danger" : "primary"}">${action === "delete" ? "确认删除" : "确认保存"}</button><button type="button" data-change-cancel class="secondary">取消</button></div>`;
        if (action === "answer_overwrite") saveButton.closest(".form-section").after(preview);
        else deleteButton.parentElement.before(preview);
        const confirm = preview.querySelector("[data-change-confirm]");
        const cancel = preview.querySelector("[data-change-cancel]");
        const status = preview.querySelector("[data-change-state]");
        let approved = false;
        const restore = () => { editor.readOnly = false; saveButton.disabled = false; deleteButton.disabled = false; };
        const cancelChange = async () => {
          confirm.disabled = true; cancel.disabled = true;
          try {
            await request(`/api/question-changes/${approval.id}/revoke`, { method: "POST" });
            preview.remove(); restore();
          } catch (error) { status.textContent = error.message; cancel.disabled = false; }
        };
        cancel.onclick = cancelChange;
        editor.oninput = () => {
          if (action === "answer_overwrite" && editor.value !== frozen.text) {
            confirm.disabled = true;
            status.textContent = "答案已编辑，本次预览失效。请取消后重新保存。";
          }
        };
        confirm.onclick = async () => {
          if (action === "answer_overwrite" && editor.value !== frozen.text) return;
          confirm.disabled = true; cancel.disabled = true; editor.readOnly = true;
          try {
            if (!approved) {
              await request(`/api/question-changes/${approval.id}/decision`, jsonOptions({ decision: "approve", scope_hash: approval.scope_hash, request_id: `${approval.id}:approve` }));
              approved = true;
            }
            const options = action === "delete" ? { method: "DELETE" } : jsonOptions(frozen, "PUT");
            options.headers = { ...(options.headers || {}), "X-Question-Approval": approval.id };
            await request(action === "delete" ? `/api/questions/${id}` : `/api/questions/${id}/answer`, options);
            restore();
            if (state.selectedQuestion !== id || !preview.isConnected) return;
            if (action === "delete") {
              state.selectedQuestion = null;
              $("question-detail").className = "detail-panel empty-state";
              $("question-detail").textContent = "选择一道题目";
              await loadQuestions(); toast("题目已删除");
            } else { toast("答案已保存"); await openQuestion(id); }
          } catch (error) {
            status.textContent = `${error.message}。若结果不确定，可重试读取本次执行回执；内容变化请取消后重新预览。`;
            confirm.disabled = false; cancel.disabled = false; editor.readOnly = false;
          }
        };
        preview.scrollIntoView({ behavior: "smooth", block: "nearest" });
      } catch (error) { toast(error.message); saveButton.disabled = false; deleteButton.disabled = false; }
    };
    $("save-answer").onclick = () => beginQuestionChange("answer_overwrite");
    if ($("generate-answer")) $("generate-answer").onclick = async () => { try { $("generate-answer").disabled = true; await request(`/api/questions/${id}/generate-answer`, { method: "POST" }); toast("草稿已生成"); openQuestion(id); } catch (error) { toast(error.message); $("generate-answer").disabled = false; } };
    if ($("format-answer")) $("format-answer").onclick = async () => { try { $("format-answer").disabled = true; await request(`/api/questions/${id}/format-source-answer`, { method: "POST" }); toast("格式已整理"); openQuestion(id); } catch (error) { toast(error.message); $("format-answer").disabled = false; } };
    $("delete-question").onclick = () => beginQuestionChange("delete");
    loadQuestions();
  } catch (error) { toast(error.message); }
}
$("search-form").onsubmit = async (event) => { event.preventDefault(); const query = $("search-query").value.trim(); if (!query) return; try { const results = await request(`/api/search?query=${encodeURIComponent(query)}`); renderResults(results); $("search-answer").hidden = true; } catch (error) { toast(error.message); } };
$("ask-button").onclick = async () => { const query = $("search-query").value.trim(); if (!query) return; try { $("ask-button").disabled = true; const result = await request("/api/ask", jsonOptions({ query })); $("search-answer").hidden = false; $("search-answer").textContent = result.answer; renderResults(result.citations); } catch (error) { toast(error.message); } finally { $("ask-button").disabled = false; } };
function renderResults(results) { $("result-count").textContent = `${results.length} 条`; $("search-results").className = results.length ? "results" : "results empty-state"; $("search-results").innerHTML = results.length ? results.map((item) => `<div class="result-row"><span class="chip ${item.kind === "document" ? "orange" : ""}">${item.kind === "document" ? "文档" : "题目"}</span><strong>${escapeHtml(item.title)}</strong><p>${escapeHtml(item.text)}</p>${item.kind === "question" ? `<button class="secondary" data-open-question="${item.question_id}">查看题目</button>` : `<a class="source-link" href="/api/media/${item.asset_sha256}" target="_blank">查看原始文件 · ${escapeHtml(item.location)}</a>`}</div>`).join("") : "没有找到匹配内容"; document.querySelectorAll("[data-open-question]").forEach((node) => node.onclick = () => { setView("questions"); openQuestion(Number(node.dataset.openQuestion)); }); }
$("link-form").onsubmit = async (event) => {
  event.preventDefault();
  const urls = [...new Set($("link-input").value.trim().split(/\s+/).filter(Boolean))];
  if (!urls.length) return;
  if (urls.length > 20) return toast("一次最多导入 20 条链接");
  const results = $("link-results");
  const submit = $("link-submit");
  results.className = "upload-results";
  results.textContent = `正在读取 ${urls.length} 条链接…`;
  submit.disabled = true;
  try {
    const data = await request("/api/import-links", jsonOptions({ urls }));
    results.replaceChildren();
    for (const item of data.results) {
      const row = document.createElement("div");
      row.className = "upload-line link-result";
      const label = item.status === "captured" ? `识别 ${item.candidate_count} 道题`
        : item.status === "partial" ? `部分提取 · ${item.candidate_count} 道题`
        : item.status === "blocked" ? "访问受限"
        : item.status === "lead" ? "仅发现线索"
        : item.status === "duplicate" ? "已存在" : "读取失败";
      const status = document.createElement("strong");
      status.textContent = label;
      const url = document.createElement("span");
      url.className = "link-result-url";
      url.textContent = item.url;
      row.append(status, url);
      if (item.reason) {
        const reason = document.createElement("span");
        reason.className = "link-result-reason";
        reason.textContent = item.reason;
        row.append(reason);
      }
      results.append(row);
    }
    await loadCandidates();
  } catch (error) {
    results.textContent = error.message;
  } finally {
    submit.disabled = false;
  }
};
$("upload-form").onsubmit = async (event) => { event.preventDefault(); const files = [...$("upload-input").files]; if (!files.length) return toast("请选择文件"); $("upload-results").className = "upload-results"; $("upload-results").innerHTML = ""; for (const file of files) { const row = document.createElement("div"); row.className = "upload-line"; row.textContent = `${file.name} · 处理中`; $("upload-results").append(row); try { const form = new FormData(); form.append("file", file); const result = await request("/api/uploads", { method: "POST", body: form }); row.textContent = `${file.name} · 新增 ${result.candidate_count} 道题${result.skipped_count ? `，跳过 ${result.skipped_count} 道重复题` : ""}`; } catch (error) { row.textContent = `${file.name} · ${error.message}`; } } loadCandidates(); };
async function loadSources() {
  try {
    const [sources, runs, modelStatus, schedule, agentSources, decisions, quality] = await Promise.all([
      request("/api/sources"), request("/api/source-runs"), request("/api/model-status"),
      request("/api/schedule").catch((error) => ({ error: error.message })),
      request("/api/agent/sources"), request("/api/agent/decisions"),
      request("/api/quality/sources"),
    ]);
    $("model-status").textContent = modelStatus.configured ? "DeepSeek 已配置" : "DeepSeek 未配置";
    $("schedule-status").textContent = schedule.error ? `自动采集状态不可用：${schedule.error}`
      : schedule.installed ? `自动采集${schedule.enabled ? "已启用" : "已停用"}${schedule.next_run ? ` · 下次 ${schedule.next_run.replace("T", " ")}` : ""}` : "自动采集未安装";
    if (schedule.daily_at) $("schedule-time").value = schedule.daily_at;
    const qualityById = new Map(quality.map((item) => [item.id, item]));
    const sourceScore = (item) => qualityById.get(item.id)?.effective_score ?? item.quality_score;
    const configuredSources = sources.filter((item) => !["agent_page", "agent_keyword"].includes(item.source_type));
    $("source-list").className = configuredSources.length ? "source-list" : "source-list empty-state";
    $("source-list").innerHTML = configuredSources.length ? configuredSources.map((item) => {
      const creator = item.source_type === "creator";
      return `<div class="source-row" data-source-row="${item.id}"><div class="source-content"><strong>${platformLabel(item.platform)} · ${escapeHtml(creator ? item.display_name : item.keywords)}</strong><span class="item-meta">${creator ? "博主" : escapeHtml(item.topic)} · 每日最多 ${item.daily_limit} 条${sourceScore(item) !== null ? ` · 采集评分 ${sourceScore(item)}` : ""}${item.cooldown_until ? ` · 暂停至 ${escapeHtml(item.cooldown_until)}` : ""}</span>${creator ? `<a class="source-link" href="${escapeHtml(item.keywords)}" target="_blank" rel="noopener noreferrer">打开主页</a>` : ""}
        <form class="source-edit" data-source-edit-form="${item.id}" data-source-type="${item.source_type}" hidden><label class="field">${creator ? "博主名称" : "主题"}<input name="${creator ? "display_name" : "topic"}" value="${escapeHtml(creator ? item.display_name : item.topic)}" required></label><label class="field">${creator ? "主页链接" : "关键词"}<input name="keywords" value="${escapeHtml(item.keywords)}" required></label><label class="field">每日上限<input name="daily_limit" type="number" min="1" max="50" value="${item.daily_limit}" required></label><div class="source-edit-actions"><button type="submit" class="primary">保存</button><button type="button" class="secondary" data-source-cancel="${item.id}">取消</button></div></form>
      </div><div class="source-actions"><label class="source-switch"><input type="checkbox" data-source-toggle="${item.id}" ${item.enabled ? "checked" : ""}>启用</label><button class="secondary" data-source-edit="${item.id}" type="button">编辑</button><button class="secondary" data-source-run="${item.id}" type="button">立即运行</button><button class="secondary danger" data-source-archive="${item.id}" type="button">删除来源</button></div></div>`;
    }).join("") : "暂无采集来源";
    $("agent-source-list").className = agentSources.length ? "source-list" : "source-list empty-state";
    $("agent-source-list").innerHTML = agentSources.length ? agentSources.map((item) => `
      <div class="source-row"><div class="source-content"><strong>${escapeHtml(item.display_name || item.keywords)}</strong><span class="item-meta">${item.archived ? "已归档" : "待采集"} · ${escapeHtml(item.topic)}${sourceScore(item) !== null ? ` · 采集评分 ${sourceScore(item)}` : ""}</span>${item.archived_reason ? `<div class="source-error">${escapeHtml(item.archived_reason)}</div>` : ""}</div><div class="source-actions"><a class="source-link" href="${escapeHtml(item.keywords)}" target="_blank" rel="noopener noreferrer">打开网页</a>${item.archived ? `<button class="secondary" data-agent-restore="${item.id}" type="button">恢复</button>` : `<button class="secondary" data-agent-run="${item.id}" type="button">立即试采</button>`}</div></div>`).join("") : "暂无发现的来源";
    const metricText = (item) => item.denominator ? `${Math.round(item.value * 100)}% (${item.numerator}/${item.denominator})` : "样本不足";
    $("source-quality").className = quality.length ? "source-list" : "source-list empty-state";
    $("source-quality").innerHTML = quality.length ? quality.map((item) => `
      <div class="source-row"><div class="source-content"><strong>${platformLabel(item.platform)} · ${escapeHtml(item.name)}</strong>
        <span class="item-meta">测量分 ${item.score ?? "暂无"} · 有效分 ${item.effective_score ?? "暂无"} · 最近 ${item.recent_runs} 次采集</span>
        <div class="item-meta">访问 ${metricText(item.metrics.access_success)} · 主题命中 ${metricText(item.metrics.topic_relevance)} · 新题产出 ${metricText(item.metrics.new_question_yield)} · 重复 ${metricText(item.metrics.duplicate_rate)} · 原帖答案 ${metricText(item.metrics.source_answer_coverage)} · 近 90 天内容 ${metricText(item.metrics.content_freshness)}</div>
        ${item.feedback_adjustment ? `<div class="item-meta">用户反馈调整 ${item.feedback_adjustment > 0 ? "+" : ""}${item.feedback_adjustment} 分</div>` : ""}
      </div><div class="source-actions"><label class="field">人工优先级<input data-quality-override="${item.id}" type="number" min="0" max="100" placeholder="自动" value="${item.override ?? ""}" aria-label="${escapeHtml(item.name)}人工优先级"></label><button class="secondary" data-quality-save="${item.id}" type="button">保存</button></div></div>`).join("") : "暂无评分数据";
    document.querySelectorAll("[data-quality-save]").forEach((button) => button.onclick = async () => {
      const field = document.querySelector(`[data-quality-override="${button.dataset.qualitySave}"]`);
      const raw = field.value.trim();
      if (raw && (!/^\d+$/.test(raw) || Number(raw) > 100)) return toast("优先级须在 0 到 100 之间");
      try {
        await request(`/api/quality/sources/${button.dataset.qualitySave}/override`, jsonOptions({ score: raw ? Number(raw) : null }, "PATCH"));
        await loadSources();
      } catch (error) { toast(error.message); }
    });
    $("agent-decisions").className = decisions.length ? "source-list" : "source-list empty-state";
    $("agent-decisions").innerHTML = decisions.length ? decisions.map((item) => `
      <div class="source-row"><div class="source-content"><strong>${escapeHtml({ searched: "搜索", discovered: "发现来源", evaluated: "评测", archived: "归档", cooldown: "暂停", search_failed: "搜索失败", keyword_changed: "更换搜索词", quality_override: "人工优先级", batch_tags: "批量标签", candidate_cleanup: "候选清理" }[item.action] || item.action)} · ${escapeHtml(item.display_name || item.keywords || "网页搜索")}</strong><span class="item-meta">${escapeHtml(item.created_at)}${item.query ? ` · ${escapeHtml(item.query)}` : ""}${item.score !== null ? ` · 评分 ${item.score}` : ""}</span><div class="source-error">${escapeHtml(item.reason)}</div></div></div>`).join("") : "暂无决策记录";
    document.querySelectorAll("[data-agent-restore]").forEach((node) => node.onclick = async () => {
      try { await request(`/api/agent/sources/${node.dataset.agentRestore}/restore`, { method: "POST" }); await loadSources(); }
      catch (error) { toast(error.message); }
    });
    document.querySelectorAll("[data-agent-run]").forEach((node) => node.onclick = async () => {
      node.disabled = true;
      try { await request(`/api/sources/${node.dataset.agentRun}/run`, { method: "POST" }); await loadSources(); await loadQuestions(); }
      catch (error) { toast(error.message); node.disabled = false; }
    });
    $("source-runs").className = runs.length ? "source-list" : "source-list empty-state";
    $("source-runs").innerHTML = runs.length ? runs.map((run) => `
      <div class="source-row"><div><strong>${escapeHtml(run.local_date)} · ${platformLabel(run.platform)} · ${escapeHtml(["creator", "agent_page"].includes(run.source_type) ? run.display_name : run.keywords)}</strong><span class="item-meta">${runStatusLabel(run.status)} · ${run.post_count} 条帖子 · ${run.question_count} 道入库新题 · ${run.candidate_count} 道候选题 · ${run.lead_count} 条线索</span>${run.error ? `<div class="source-error">${escapeHtml(run.error)}</div>` : ""}</div></div>`).join("") : "暂无运行记录";
    document.querySelectorAll("[data-source-toggle]").forEach((node) => node.onchange = async () => {
      try { await request(`/api/sources/${node.dataset.sourceToggle}`, jsonOptions({ enabled: node.checked }, "PATCH")); }
      catch (error) { node.checked = !node.checked; toast(error.message); }
    });
    document.querySelectorAll("[data-source-edit]").forEach((node) => node.onclick = () => {
      const form = document.querySelector(`[data-source-edit-form="${node.dataset.sourceEdit}"]`);
      form.hidden = false;
      form.elements[form.dataset.sourceType === "creator" ? "display_name" : "topic"].focus();
    });
    document.querySelectorAll("[data-source-cancel]").forEach((node) => node.onclick = () => {
      document.querySelector(`[data-source-edit-form="${node.dataset.sourceCancel}"]`).hidden = true;
    });
    document.querySelectorAll("[data-source-edit-form]").forEach((node) => node.onsubmit = async (event) => {
      event.preventDefault();
      try {
        const data = { keywords: node.elements.keywords.value.trim(), daily_limit: Number(node.elements.daily_limit.value) };
        if (node.dataset.sourceType === "creator") data.display_name = node.elements.display_name.value.trim();
        else data.topic = node.elements.topic.value.trim();
        await request(`/api/sources/${node.dataset.sourceEditForm}`, jsonOptions(data, "PATCH"));
        await loadSources();
      } catch (error) { toast(error.message); }
    });
    document.querySelectorAll("[data-source-archive]").forEach((node) => node.onclick = async () => {
      try {
        const requestId = crypto.randomUUID ? crypto.randomUUID() : String(Date.now());
        const preview = await request(`/api/sources/${node.dataset.sourceArchive}/change-requests?request_id=${encodeURIComponent(requestId)}`, { method: "POST" });
        if (!confirm(`确认归档 ${preview.preview.platform} · ${preview.preview.topic}？\n${preview.preview.effect}`)) { await request(`/api/source-changes/${preview.id}/revoke`, { method: "POST" }); return; }
        await request(`/api/source-changes/${preview.id}/decision`, jsonOptions({ decision: "approve", scope_hash: preview.scope_hash, request_id: `${preview.id}:approve` }));
        await request(`/api/sources/${node.dataset.sourceArchive}`, { method: "DELETE", headers: { "X-Source-Approval": preview.id } }); await loadSources();
      }
      catch (error) { toast(error.message); }
    });
    document.querySelectorAll("[data-source-run]").forEach((node) => node.onclick = async () => {
      node.disabled = true;
      node.textContent = "运行中…";
      try {
        const run = await request(`/api/sources/${node.dataset.sourceRun}/run`, { method: "POST" });
        toast(run.status === "done" ? `采集完成，新增 ${run.candidate_count} 道题` : `${runStatusLabel(run.status)}${run.error ? `：${run.error}` : ""}`);
        await loadSources();
        await loadCandidates();
      } catch (error) { toast(error.message); node.disabled = false; node.textContent = "立即运行"; }
    });
  } catch (error) { toast(error.message); }
}
$("source-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await request("/api/sources", jsonOptions({
      platform: $("source-platform").value,
      topic: $("source-topic").value.trim(),
      keywords: $("source-keywords").value.trim(),
      daily_limit: Number($("source-limit").value),
    }));
    $("source-keywords").value = "";
    await loadSources();
  } catch (error) { toast(error.message); }
};
$("creator-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await request("/api/creators", jsonOptions({
      platform: $("creator-platform").value, display_name: $("creator-name").value.trim(),
      profile_url: $("creator-url").value.trim(), daily_limit: Number($("creator-limit").value),
    }));
    $("creator-name").value = "";
    $("creator-url").value = "";
    await loadSources();
  } catch (error) { toast(error.message); }
};
$("model-check").onclick = async () => {
  $("model-check").disabled = true;
  try { await request("/api/model-status/check", { method: "POST" }); $("model-status").textContent = "DeepSeek 连接成功"; }
  catch (error) { $("model-status").textContent = error.message; }
  finally { $("model-check").disabled = false; }
};
$("schedule-form").onsubmit = async (event) => {
  event.preventDefault();
  $("schedule-save").disabled = true;
  try {
    await request("/api/schedule", jsonOptions({ daily_at: $("schedule-time").value }, "PUT"));
    await loadSources();
    toast("自动采集时间已更新");
  } catch (error) { toast(error.message); }
  finally { $("schedule-save").disabled = false; }
};
$("agent-discover").onclick = async () => {
  $("agent-discover").disabled = true;
  $("agent-discover").textContent = "发现中…";
  try {
    const result = await request("/api/agent/discover", { method: "POST" });
    toast(`发现并试采 ${result.source_count} 个来源，新增 ${result.new_questions} 道题`);
    await loadSources();
    await loadQuestions();
  } catch (error) { toast(error.message); }
  finally { $("agent-discover").disabled = false; $("agent-discover").textContent = "立即发现"; }
};
$("source-refresh").onclick = loadSources;
async function loadAgent(options = {}) { return window.agentWorkspace?.load(options); }
async function openAgentConversation(id) { return window.agentWorkspace?.open(id); }
window.startKnowledgeSupplement=async(name='',conversationId=state.agentConversationId)=>{
  const id=conversationId||(await request('/api/agent/conversations',jsonOptions({}))).id;
  const content=name?`帮我补齐 FastAPI ${name} 的题目`:'帮我根据 FastAPI 知识缺口补题';
  state.agentConversationId=id;
  setView('agent');
  await window.agentWorkspace.open(id);
  await window.agentWorkspace.submit(content);
};
window.addEventListener('DOMContentLoaded',()=>setView(["inbox", "questions", "knowledge", "practice", "interview", "search", "agent", "uploads", "sources"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "questions"));
