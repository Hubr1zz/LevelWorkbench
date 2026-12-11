// ArtPipeline 工作台前端：读 /api/state 渲染三栏，所有写操作走 API，返回新状态后整体重绘。
// 左栏是本阶段清单（含参考看板入口）；中栏是机位查看，或打开看板后的讨论 / 挑图；右栏是可活动区域，或看板上下文（画面描述、发给 agent 的图、生成简报）。两侧栏可折叠。
const $ = (id) => document.getElementById(id);
const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ESCAPES[char]);

const GEO_TEXT = { ok: "几何层已跑", skipped: "几何层未跑", unavailable: "未找到 Blender，只跑了数据层", failed: "几何层失败" };
const STAGE_GOALS = { stage1: "补齐后才能开始生成形体与空间", stage2: "补齐后才能开始生成氛围 paintover", build: "补齐后才能开始落地" };
const BOARD_STATUS = { discussing: ["讨论中", "info"], generating: ["生成中", "info"], reviewing: ["待确认", "warn"], confirmed: ["已确认", "ok"] };
const BOARD_STEPS = ["讨论", "生成", "待确认", "已确认"];
const STEP_INDEX = { discussing: 0, generating: 1, reviewing: 2, confirmed: 3 };
const PICK_STATUSES = ["reviewing", "confirmed", "generating"];
const REF_KINDS = [["background_art", "背景美术"], ["film_frame", "成片画面"], ["concept_design", "设定原画"], ["panel", "漫画分镜"], ["photo", "实景照片"], ["paintover", "灰模上的绘制"], ["text", "文字资料截图"]];
const TRUSTS = [["canon", "原作或权威"], ["secondary", "二手转译"]];
const DIMS = [["form", "形体"], ["space", "空间布局"], ["scale", "尺度"], ["composition", "构图"], ["value", "明度"], ["palette", "色彩"], ["depth", "深度介质"], ["light", "光源"], ["farVocabulary", "远景构成"]];
const LABELS = Object.fromEntries([...REF_KINDS, ...TRUSTS, ["ai_generated", "AI 生成"], ["mood", "只表意图"], ["approved", "AI 图经确认"]]);
const DIM_NAMES = Object.fromEntries(DIMS);
const PARAMS = [["maxSlopeDeg", "可站坡度上限", "°", 1], ["stepHeight", "台阶高度", "米", 0.1], ["safeFall", "可下落高度", "米", 0.5], ["jumpDistance", "跳跃距离", "米", 0.5], ["jumpHeight", "跳跃抬升", "米", 0.1]];
const MODE_NAMES = { reach: "可达性模式", stand: "可站立模式" };
const MAX_TARGETS = 6;
const MOOD_DIMS = ["value", "palette", "depth", "light", "farVocabulary"];
// space / form 看板的 AI 候选只能回答阶段一的问题（与服务端 STAGE1_DIMS 一致）。
const STAGE1_DIMS = ["form", "space", "scale", "composition"];
const AGENT_MISSING = "未找到 Codex：讨论与生成不可用（用 --codex 或环境变量 ARTPIPELINE_CODEX 指定）";
const DROP_HINT = "可直接确认为参考，也可作为生成时的输入";
const DROP_HINT_PAINTOVER = "可以直接设为 paintover（比如你自己画的），也可作为生成时的输入";
const DROP_HINT_ASSET = "可以直接设为设定图，也可作为生成时的输入";
const ASSET_PROGRESS = { missing: ["待提供", "warn"], design: ["有设定图", "info"], file: ["有文件", "ok"] };
const ASSET_DOTS = { missing: "danger", design: "warn", file: "ok" };
const REPEAT_NAMES = { single: "单个", few: "少量", many: "大量" };
const ASSET_EMPTY = "确认 paintover 后点「分析资产」，agent 会列出灰模里没有、但要还原画面需要另做的资产。";
const POLL_MS = 1500;
const MAX_ATTACHED = 6;
const STRIP_THUMBS = 4;

let state = null;
let board = null;
const ui = { cam: 0, view: "cam", layer: "zones", compare: false, wipe: 50, boardId: null, boardTab: "chat", focus: null, rejecting: null, focusWipe: 50, chatOpen: false, gridScroll: 0, mode: null, navDraft: null, confirming: null, foldOpen: false, notesFoldOpen: false, noting: false, noteDraft: null, assetEditing: null, assetDraft: null, assetsFoldOpen: false, justRendered: false, leftCollapsed: false, rightCollapsed: false, decided: new Map() };
const busy = { validate: false, render: false, nav: false };
let pollTimer = null;
let assetsTimer = null;
const htmlCache = new WeakMap();

async function api(method, url, body) {
  const options = { method, headers: {} };
  if (body instanceof FormData) options.body = body;
  else if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(url, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `请求失败（${response.status}）`);
  return data;
}

function applyState(next) {
  state = next;
  if (next.board) board = next.board;
  renderTopbar();
  renderTodo();
  renderViewer();
  renderNav();
  if (next.board && ui.boardId === next.board.id) renderBoard();
  scheduleAssetsPoll();
}

// 在触发控件附近找错误槽并显示；成功时清空。
function slotFor(element) {
  return element.closest(".todo, .card, .focus-top, .confirm-panel, .approve, .stale-line, .frame-empty, .nav-panel, .drop, .chat, .proposal, .asset-list, .asset-files")?.querySelector(".err");
}

async function act(element, work) {
  const slot = slotFor(element);
  if (slot) slot.textContent = "";
  try {
    await work();
  } catch (error) {
    if (slot && slot.isConnected) slot.textContent = error.message;
    else $("runErr").textContent = error.message;
  }
}

// 内容没变时不重写，轮询重绘不会打断正在填的表单。
function setHtml(element, html) {
  if (htmlCache.get(element) === html)
    return;
  htmlCache.set(element, html);
  element.innerHTML = html;
}

function joinTargets(targets) {
  const shown = targets.slice(0, MAX_TARGETS).join("、");
  return targets.length > MAX_TARGETS ? `${shown} 等 ${targets.length} 个` : shown;
}

// ---- 侧栏折叠：只切换 .main 上的类，不重绘 ----
function applyCollapse() {
  $("main").classList.toggle("left-collapsed", ui.leftCollapsed);
  $("main").classList.toggle("right-collapsed", ui.rightCollapsed);
}

function toggleSide(side) {
  const key = `${side}Collapsed`;
  ui[key] = !ui[key];
  applyCollapse();
}

// ---- 顶栏 ----
function stageChip(stage) {
  if (stage.status === "approved") return ["已确认", "ok"];
  if (stage.status === "future") return ["未开始", ""];
  if (stage.missing) return [`缺 ${stage.missing} 项`, "danger"];
  if (state.todo.canApprove) return ["可确认", "ok"];
  return ["进行中", "info"];
}

function stageTip(stage) {
  if (stage.status === "future") return "上一阶段确认后开放";
  if (stage.approved) return `${stage.approved.by} · ${stage.approved.date}`;
  return "";
}

function renderTopbar() {
  $("sceneName").textContent = state.scene.title;
  $("sceneName").title = state.scene.path;
  $("stepper").innerHTML = state.stages.map((stage, index) => {
    const [text, cls] = stageChip(stage);
    return `${index ? '<span class="step-sep">›</span>' : ""}<div class="step ${stage.status}" title="${esc(stageTip(stage))}"><span class="num">${index + 1}</span>${esc(stage.name)}<span class="chip ${cls}">${esc(text)}</span></div>`;
  }).join("");
  const run = state.lastRun;
  $("runState").textContent = run ? `上次校验 ${run.at} · ${GEO_TEXT[run.geometry] ?? run.geometry}` : "尚未校验";
  $("runBtn").textContent = busy.validate ? "校验中…" : "校验";
  $("runBtn").disabled = busy.validate;
}

// ---- 左栏：本阶段清单 ----
function todoItem(item, dot) {
  const lines = [item.count > 1 && !item.targets.length ? `${item.detail} 等 ${item.count} 处` : item.detail];
  if (item.targets.length) lines.push(`涉及：${joinTargets(item.targets)}`);
  const body = `<div class="t"><span class="dot ${dot}"></span><div class="body"><div class="title">${esc(item.title)}</div>${lines.map((line) => `<div class="detail">${esc(line)}</div>`).join("")}<span class="err"></span></div></div>`;
  if (!item.action) return `<div class="todo static">${body}</div>`;
  return `<button class="todo" data-action="${esc(item.action.type)}" data-target="${esc(item.action.board ?? "")}">${body}</button>`;
}

function assumptionItem(item, status) {
  const detail = item.targets.length ? `<div class="detail">影响：${esc(joinTargets(item.targets))}</div>` : "";
  let actions = `<button data-asm="${esc(item.id)}" data-v="confirmed">确认</button><button class="ghost" data-asm="${esc(item.id)}" data-v="rejected">否决</button>`;
  if (status === "confirmed") actions = `<span class="chip ok">已确认</span><button class="ghost" data-asm="${esc(item.id)}" data-v="open">撤销</button>`;
  if (status === "rejected") actions = `<span class="chip danger">已否决 · 需改为参考依据</span><button class="ghost" data-asm="${esc(item.id)}" data-v="open">撤销</button>`;
  return `<div class="todo static"><div class="t"><span class="dot warn"></span><div class="body"><div class="title">${esc(item.text)}</div>${detail}<div class="actions">${actions}</div><span class="err"></span></div></div></div>`;
}

function group(label, items) {
  if (!items.length) return "";
  return `<div class="group-label">${label}</div>${items.join("")}`;
}

// 资产看板从资产清单进入，不进参考看板、机位 Paintover 分组和折叠栏圆点。
function orderedBoards() {
  const boards = state.boards.filter((entry) => entry.kind !== "asset");
  return [...boards.filter((entry) => !entry.locked), ...boards.filter((entry) => entry.locked)];
}

function boardTodo(entry) {
  return [...state.todo.user, ...state.todo.ai].find((item) => item.action?.type === "board" && item.action.board === entry.id);
}

function boardDot(entry, item) {
  if (item)
    return "danger";
  if (entry.confirmed > 0)
    return "ok";
  return "";
}

function boardSub(entry, item) {
  // 锁住的看板点不开，待办里的“点击去…”不适用，改说何时开放。
  if (entry.locked)
    return entry.hint;
  if (item)
    return item.detail;
  if (entry.confirmed > 0)
    return `已确认 ${entry.confirmed} 张`;
  return entry.hint;
}

function boardChip(entry) {
  if (entry.locked && entry.kind === "paintover")
    return ["未开放", ""];
  if (entry.locked)
    return ["阶段二", ""];
  return BOARD_STATUS[entry.status] ?? ["未开始", ""];
}

function boardRow(entry) {
  const item = boardTodo(entry);
  const [text, cls] = boardChip(entry);
  // paintover 看板的标题已写明机位，不再重复“涉及”。
  const showTargets = item?.targets.length && entry.kind !== "paintover";
  const targets = showTargets ? `<div class="meta">涉及：${esc(joinTargets(item.targets))}</div>` : "";
  const body = `<span class="dot ${boardDot(entry, item)}"></span><div class="body"><div class="line"><span class="title" title="${esc(entry.title)}">${esc(entry.title)}</span><span class="chip ${cls}">${esc(text)}</span></div><div class="meta">${esc(boardSub(entry, item))}</div>${targets}</div>`;
  if (entry.locked)
    return `<div class="board-row locked">${body}</div>`;
  const on = ui.boardId === entry.id ? " on" : "";
  return `<button class="board-row${on}" data-board="${esc(entry.id)}">${body}</button>`;
}

// ---- 左栏：批注（写批注的表单值存在 ui.noteDraft，整体重绘后照原样恢复） ----
const NOTE_FIELDS = { noteText: "text", noteStage: "stage", noteTarget: "targetId" };

function defaultNoteStage() {
  if (state.scene.stage === "build")
    return "stage2";
  return state.scene.stage;
}

function noteStages() {
  const current = state.stages.findIndex((stage) => stage.id === state.scene.stage);
  return state.stages.filter((stage, index) => stage.id !== "build" && index <= current);
}

function noteTargetOptions(selected) {
  const kinds = new Map();
  for (const target of state.noteTargets) {
    if (!kinds.has(target.kind))
      kinds.set(target.kind, []);
    kinds.get(target.kind).push(target);
  }
  const option = (target) => `<option value="${esc(target.id)}"${target.id === selected ? " selected" : ""}>${esc(target.name)}</option>`;
  const groups = [...kinds].map(([kind, targets]) => `<optgroup label="${esc(kind)}">${targets.map(option).join("")}</optgroup>`).join("");
  return `<option value="">不关联对象</option>${groups}`;
}

function noteForm() {
  const draft = ui.noteDraft;
  const stages = noteStages().map((stage) => `<option value="${esc(stage.id)}"${stage.id === draft.stage ? " selected" : ""}>${esc(stage.name)}</option>`).join("");
  return `<div class="todo static note-form"><textarea data-note-text rows="3" placeholder="哪里要改，例如：远景太空，补一层中景">${esc(draft.text)}</textarea><div class="note-row"><select data-note-stage>${stages}</select><select data-note-target>${noteTargetOptions(draft.targetId)}</select></div><div class="actions"><button class="primary" data-note-submit>保存</button><button class="ghost" data-note-cancel>取消</button></div><span class="err"></span></div>`;
}

function noteItem(note) {
  let dot = "warn";
  if (note.blocking)
    dot = "danger";
  let detail = `要改：${note.stageName}`;
  if (note.target)
    detail += ` · 关联：${note.target}`;
  const actions = `<button class="ghost" data-note="${esc(note.id)}" data-v="resolved">已解决</button>`;
  return `<div class="todo static"><div class="t"><span class="dot ${dot}"></span><div class="body"><div class="title">${esc(note.text)}</div><div class="detail">${esc(detail)}</div><div class="actions">${actions}</div><span class="err"></span></div></div></div>`;
}

function notesHtml() {
  const notes = state.todo.notes;
  const button = ui.noting ? "" : '<button class="link" data-note-open>+ 写批注</button>';
  let html = `<div class="group-label notes-label">批注${button}</div>`;
  if (ui.noting)
    html += noteForm();
  html += notes.filter((note) => note.status === "open").map(noteItem).join("");
  const resolved = notes.filter((note) => note.status === "resolved");
  if (resolved.length) {
    const items = resolved.map((note) => `<li>${esc(note.text)}<button class="link" data-note="${esc(note.id)}" data-v="open">重新打开</button></li>`).join("");
    html += `<details class="fold notes-fold"${ui.notesFoldOpen ? " open" : ""}><summary>已解决的批注 ${resolved.length}</summary><ul>${items}</ul></details>`;
  }
  if (!notes.length && !ui.noting)
    html += '<div class="meta">还没有批注。阶段二发现结构要改时写一条，关闭前不能签字。</div>';
  return html;
}

// 左栏整体重绘后把焦点还给正在填的输入框（批注内容、资产名称）。
const TYPING_FIELDS = ["[data-note-text]", "[data-asset-name]"];

function focusTodoField(selector) {
  const input = $("todoPanel").querySelector(selector);
  if (!input)
    return;
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
}

function openNoteForm() {
  ui.noting = true;
  ui.noteDraft = { text: "", stage: defaultNoteStage(), targetId: "" };
  renderTodo();
  focusTodoField("[data-note-text]");
}

function closeNoteForm() {
  ui.noting = false;
  ui.noteDraft = null;
  renderTodo();
}

// 从表单读值（显示的就是提交的）；保存成功后收起表单。
async function submitNote(form) {
  const text = form.querySelector("[data-note-text]").value.trim();
  if (!text)
    throw new Error("请写下批注内容");
  const body = { text, stage: form.querySelector("[data-note-stage]").value };
  const targetId = form.querySelector("[data-note-target]").value;
  if (targetId)
    body.targetId = targetId;
  const next = await api("POST", "/api/notes", body);
  ui.noting = false;
  ui.noteDraft = null;
  applyState(next);
}

function updateDraft(element, fields, draft) {
  const key = Object.keys(fields).find((name) => name in (element.dataset ?? {}));
  if (!key || !draft)
    return false;
  draft[fields[key]] = element.value;
  return true;
}

function updateTodoDrafts(element) {
  return updateDraft(element, NOTE_FIELDS, ui.noteDraft) || updateDraft(element, ASSET_FIELDS, ui.assetDraft);
}

// ---- 左栏：资产清单（编辑名称 / 分类的值存在 ui.assetDraft，整体重绘后照原样恢复） ----
const ASSET_FIELDS = { assetName: "name", assetCategory: "category" };

function appearsText(item) {
  return item.appearsIn.map((entry) => entry.note ? `${entry.cameraName}（${entry.note}）` : entry.cameraName).join("、");
}

function assetEditForm(item) {
  const draft = ui.assetDraft;
  const options = state.assets.categories.filter(([value]) => value !== "structure").map(([value, label]) => `<option value="${esc(value)}"${value === draft.category ? " selected" : ""}>${esc(label)}</option>`).join("");
  return `<div class="asset-edit"><input type="text" data-asset-name value="${esc(draft.name)}"><div class="actions"><select data-asset-category>${options}</select><button class="primary" data-asset-save="${esc(item.id)}">保存</button><button class="ghost" data-asset-edit-cancel>取消</button></div></div>`;
}

function assetPendingItem(item) {
  const lines = [];
  if (item.description)
    lines.push(item.description);
  if (item.appearsIn.length)
    lines.push(`出现在：${appearsText(item)}`);
  if (item.attachTo.length)
    lines.push(`附着：${item.attachTo.join("、")}`);
  const id = esc(item.id);
  let actions = `<div class="actions"><button data-asset="${id}" data-v="confirmed">确认</button><button class="ghost" data-asset="${id}" data-v="rejected">否决</button><button class="ghost" data-asset-edit="${id}">编辑</button></div>`;
  if (ui.assetEditing === item.id)
    actions = assetEditForm(item);
  const details = lines.map((line) => `<div class="detail">${esc(line)}</div>`).join("");
  return `<div class="todo static"><div class="t"><span class="dot warn"></span><div class="body"><div class="title">${esc(item.name)} <span class="chip">${esc(item.categoryName)}</span></div>${details}${actions}<span class="err"></span></div></div></div>`;
}

function assetRow(item) {
  const [text, cls] = ASSET_PROGRESS[item.progress];
  let description = item.description;
  if (!description && item.origin === "structure")
    description = "结构件的最终模型";
  const where = [];
  if (item.appearsIn.length)
    where.push(`出现在：${appearsText(item)}`);
  if (item.repeat)
    where.push(REPEAT_NAMES[item.repeat]);
  let metas = where.length ? `<div class="meta">${esc(where.join(" · "))}</div>` : "";
  if (description)
    metas = `<div class="meta ellipsis" title="${esc(description)}">${esc(description)}</div>${metas}`;
  const body = `<span class="dot ${ASSET_DOTS[item.progress]}"></span><div class="body"><div class="line"><span class="title" title="${esc(item.name)}">${esc(item.name)}</span><span class="chip ${cls}">${esc(text)}</span></div>${metas}</div>`;
  if (!item.boardId)
    return `<div class="board-row">${body}</div>`;
  const on = ui.boardId === item.boardId ? " on" : "";
  return `<button class="board-row${on}" data-board="${esc(item.boardId)}">${body}</button>`;
}

function assetCategory(label, items) {
  if (!items.length)
    return "";
  return `<div class="asset-cat">${esc(label)}</div>${items.map(assetRow).join("")}`;
}

// 状态块里的 .err 是整个资产清单的错误槽（分析、撤销否决的报错都显示在这里）。
function assetStatus(assets) {
  const job = assets.job;
  const running = Boolean(job?.running);
  const lines = [];
  if (running)
    lines.push("agent 正在对比各机位的灰模与 paintover…");
  if (!running && assets.hint)
    lines.push(assets.hint);
  if (job && !running && !job.error && job.added != null)
    lines.push(`上次分析新增 ${job.added} 项`);
  if (!running && !assets.items.some((item) => item.origin === "analysis"))
    lines.push(ASSET_EMPTY);
  return `<div class="todo static assets-status">${lines.map((line) => `<div class="meta">${esc(line)}</div>`).join("")}<span class="err">${esc(job?.error ?? "")}</span></div>`;
}

function assetsHtml() {
  const assets = state.assets;
  let button = `<button class="link" data-assets-analyze${assets.canAnalyze ? "" : " disabled"}>分析资产</button>`;
  if (assets.job?.running)
    button = '<button class="link" data-assets-analyze disabled>分析中…</button>';
  let html = `<div class="group-label assets-label">资产清单${button}</div>${assetStatus(assets)}`;
  const proposed = assets.items.filter((item) => item.status === "proposed");
  if (proposed.length)
    html += `<div class="asset-cat">待确认 ${proposed.length}</div>${proposed.map(assetPendingItem).join("")}`;
  const confirmed = assets.items.filter((item) => item.status === "confirmed");
  html += assets.categories.map(([value, label]) => assetCategory(label, confirmed.filter((item) => item.category === value))).join("");
  const rejected = assets.items.filter((item) => item.status === "rejected");
  if (rejected.length) {
    const items = rejected.map((item) => `<li>${esc(item.name)}<button class="link" data-asset="${esc(item.id)}" data-v="proposed">撤销</button></li>`).join("");
    html += `<details class="fold assets-fold"${ui.assetsFoldOpen ? " open" : ""}><summary>已否决 ${rejected.length}</summary><ul>${items}</ul></details>`;
  }
  return `<div class="asset-list">${html}</div>`;
}

function openAssetEdit(element) {
  const item = state.assets.items.find((entry) => entry.id === element.dataset.assetEdit);
  if (!item)
    return;
  ui.assetEditing = item.id;
  ui.assetDraft = { name: item.name, category: item.category };
  renderTodo();
  focusTodoField("[data-asset-name]");
}

function closeAssetEdit() {
  ui.assetEditing = null;
  ui.assetDraft = null;
  renderTodo();
}

// 从表单读值（显示的就是提交的）；保存成功后退出编辑。
async function saveAsset(element) {
  const form = element.closest(".asset-edit");
  const name = form.querySelector("[data-asset-name]").value.trim();
  if (!name)
    throw new Error("名称不能为空");
  const body = { name, category: form.querySelector("[data-asset-category]").value };
  const next = await api("POST", `/api/assets/${encodeURIComponent(element.dataset.assetSave)}`, body);
  ui.assetEditing = null;
  ui.assetDraft = null;
  applyState(next);
}

// ---- 资产分析轮询：分析运行中每 1.5 秒刷新整体状态，与看板轮询各自计时 ----
function scheduleAssetsPoll() {
  if (!state.assets?.job?.running) {
    clearTimeout(assetsTimer);
    assetsTimer = null;
    return;
  }
  if (assetsTimer)
    return;
  assetsTimer = setTimeout(pollAssets, POLL_MS);
}

async function pollAssets() {
  assetsTimer = null;
  try {
    applyState(await api("GET", "/api/state"));
  } catch (error) {
    $("runErr").textContent = error.message;
    scheduleAssetsPoll();
  }
}

function renderTodo() {
  const todo = state.todo;
  const stageId = state.scene.stage;
  const name = state.stages.find((stage) => stage.id === stageId).name;
  const missing = todo.missing;
  $("todoHead").innerHTML = missing ? `<h2 class="section-title">${esc(name)}还缺</h2><span class="chip danger">${missing} 项</span>` : `<h2 class="section-title">${esc(name)}信息已齐</h2>`;
  let html = "";
  if (stageId === "build") html += '<div class="meta">两个阶段都已确认，可以开始落地。</div>';
  else if (missing) html += `<div class="meta">${STAGE_GOALS[stageId]}</div>`;
  html += group("需要修正", todo.blocking.map((item) => todoItem(item, "danger")));
  // 每个看板行展示它的第一条待办；没被看板行展示的待办留在“其他待办”。
  const boards = orderedBoards();
  const shown = new Set(boards.map(boardTodo).filter(Boolean));
  html += group("参考看板", boards.filter((entry) => entry.kind !== "paintover").map(boardRow));
  html += group("机位 Paintover", boards.filter((entry) => entry.kind === "paintover").map(boardRow));
  if (state.assets)
    html += assetsHtml();
  html += group("其他待办", [...todo.user, ...todo.ai].filter((item) => !shown.has(item)).map((item) => todoItem(item, "danger")));
  const openIds = new Set(todo.assumptions.map((item) => item.id));
  const decided = [...ui.decided.values()].filter((item) => !openIds.has(item.id));
  html += group("待你确认的假设", [...todo.assumptions.map((item) => assumptionItem(item, "open")), ...decided.map((item) => assumptionItem(item, item.status))]);
  html += notesHtml();
  if (stageId !== "build" && todo.canApprove) html += `<div class="approve"><button class="primary" data-approve="${stageId}">确认${esc(name)}</button><span class="err"></span></div>`;
  else if (stageId !== "build") html += `<div class="sign-hint">以上补齐后，这里会出现“确认${esc(name)}”。</div>`;
  const total = todo.other.reduce((sum, item) => sum + item.count, 0);
  if (total) {
    const items = todo.other.map((item) => `<li>${esc(item.title)}${item.count > 1 ? ` · ${item.count}` : ""}${item.messages.map((message) => `<div class="muted">${esc(message)}</div>`).join("")}</li>`).join("");
    html += `<details class="fold other-fold"${ui.foldOpen ? " open" : ""}><summary>其他提示 ${total}</summary><ul>${items}</ul></details>`;
  }
  // 窗口切回或轮询时也会重绘：正在写批注或改资产名称就把焦点还给输入框。
  const typing = TYPING_FIELDS.find((selector) => document.activeElement?.matches(selector));
  $("todoPanel").innerHTML = html;
  $("todoPanel").querySelector(".other-fold")?.addEventListener("toggle", (event) => { ui.foldOpen = event.target.open; });
  $("todoPanel").querySelector(".notes-fold")?.addEventListener("toggle", (event) => { ui.notesFoldOpen = event.target.open; });
  $("todoPanel").querySelector(".assets-fold")?.addEventListener("toggle", (event) => { ui.assetsFoldOpen = event.target.open; });
  if (typing)
    focusTodoField(typing);
  $("leftRail").innerHTML = boards.map((entry) => `<span class="dot ${boardDot(entry, boardTodo(entry))}" title="${esc(entry.title)}"></span>`).join("");
}

// ---- 中栏：机位与俯视 ----
function setImage(img, url) {
  if (url && img.getAttribute("src") !== url) img.src = url;
}

function frameEmptyHtml(camera) {
  if (ui.view === "cam" && ui.layer === "paintover" && camera?.clay)
    return '<div>这个机位还没有 paintover</div><div class="meta">在左栏“机位 Paintover”里选定</div>';
  if (!state.blender.available) return '<div>还没有出图</div><div class="meta">未找到 Blender：设置 ARTPIPELINE_BLENDER 后重启工作台</div>';
  return `<div>还没有出图</div><button data-render${busy.render ? " disabled" : ""}>${busy.render ? "出图中…" : "出图"}</button>`;
}

function renderViewer() {
  const hasNav = Boolean(state.navigation);
  const hasPaintover = state.cameras.some((camera) => camera.paintover);
  if (!hasNav)
    ui.view = "cam";
  if (!hasNav && ui.layer === "zones")
    ui.layer = "clay";
  if (!hasPaintover && ui.layer === "paintover")
    ui.layer = hasNav ? "zones" : "clay";
  const cameras = state.cameras;
  ui.cam = Math.min(ui.cam, Math.max(0, cameras.length - 1));
  const camera = cameras[ui.cam];
  const isMap = ui.view === "map";
  // 对比时灰模在左，右边是选中的分区或 paintover 图层。
  const compareLayer = ui.layer === "paintover" ? "paintover" : "zones";
  const canCompare = !isMap && (compareLayer === "paintover" || hasNav);
  if (!canCompare)
    ui.compare = false;
  const comparing = ui.compare;
  $("viewSeg").classList.toggle("hidden", !hasNav);
  $("layerSeg").classList.toggle("hidden", isMap || (!hasNav && !hasPaintover));
  $("layerSeg").querySelector('[data-layer="zones"]').classList.toggle("hidden", !hasNav);
  $("paintoverLayer").classList.toggle("hidden", !hasPaintover);
  $("compareLabel").classList.toggle("hidden", !canCompare);
  $("filmstrip").classList.toggle("hidden", isMap);
  $("frame").classList.toggle("map", isMap);
  $("compare").checked = ui.compare;
  $("viewSeg").querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset.view === ui.view));
  $("layerSeg").querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset.layer === ui.layer));
  $("layerSeg").querySelector('[data-layer="clay"]').style.opacity = comparing ? ".4" : "1";
  let cameraText = "没有机位";
  if (camera) cameraText = `${camera.name} · 视场 ${camera.fovDeg}°`;
  $("camMeta").textContent = isMap ? "正交俯视 · 上方为北 · 只显示最上层表面" : cameraText;
  const showZones = hasNav && (isMap || ui.layer === "zones" || (comparing && compareLayer === "zones"));
  $("legend").classList.toggle("hidden", !hasNav);
  $("legend").style.visibility = showZones ? "visible" : "hidden";

  let urlA = state.zoneMap;
  let urlB = null;
  if (!isMap) urlA = camera ? camera[comparing ? "clay" : ui.layer] : null;
  if (comparing) urlB = camera?.[compareLayer] ?? null;
  $("tagB").textContent = compareLayer === "paintover" ? "Paintover" : "分区";
  const missing = !urlA || (comparing && !urlB);
  setImage($("imgA"), urlA);
  setImage($("imgB"), urlB);
  $("imgA").classList.toggle("hidden", missing);
  for (const id of ["imgB", "wipe", "tagA", "tagB"]) $(id).classList.toggle("hidden", missing || !comparing);
  $("imgB").style.clipPath = `inset(0 0 0 ${ui.wipe}%)`;
  $("wipe").style.left = `${ui.wipe}%`;
  $("frameEmpty").classList.toggle("hidden", !missing);
  if (missing) $("frameEmptyBody").innerHTML = frameEmptyHtml(camera);

  const stale = Boolean(state.renderInfo?.stale);
  $("staleLine").classList.toggle("hidden", !stale);
  const staleButton = $("staleLine").querySelector("button");
  staleButton.classList.toggle("hidden", !state.blender.available);
  staleButton.disabled = busy.render;
  staleButton.textContent = busy.render ? "出图中…" : "重新出图";

  $("filmstrip").innerHTML = cameras.map((item, index) => {
    const url = item[ui.layer] ?? item.clay;
    const picture = url ? `<img src="${esc(url)}" alt="">` : '<div class="shot-empty"></div>';
    return `<button class="shot ${index === ui.cam ? "on" : ""}" data-cam="${index}">${picture}<span>${esc(item.name)}</span></button>`;
  }).join("");
}

// ---- 右栏：可活动区域 ----
function defaultMode() { return state.navigation.hasSpawn ? "reach" : "stand"; }

function currentMode() {
  const mode = ui.mode ?? state.renderInfo?.mode ?? defaultMode();
  return mode === "reach" && !state.navigation.hasSpawn ? "stand" : mode;
}

function draftFrom(character) {
  return Object.fromEntries(PARAMS.map(([key]) => [key, character[key] == null ? "" : String(character[key])]));
}

function sameValue(a, b) {
  const left = String(a).trim();
  const right = String(b).trim();
  if (left === "" || right === "") return left === right;
  return Number(left) === Number(right);
}

function navDirty() {
  if (!state.navigation) return false;
  const saved = draftFrom(state.navigation.character);
  const paramsChanged = ui.navDraft && PARAMS.some(([key]) => !sameValue(ui.navDraft[key], saved[key]));
  const baseline = state.renderInfo?.mode ?? defaultMode();
  return Boolean(paramsChanged || (ui.mode && ui.mode !== baseline));
}

function navStatus() {
  const canRender = state.blender.available;
  if (busy.nav || busy.render) return canRender ? "正在判定并出图…（旧图保留到新图完成）" : "正在保存…";
  if (navDirty()) return `<span style="color:var(--warn)">${canRender ? "参数已改，图还是旧的" : "参数已改，尚未保存"}</span>`;
  if (!canRender) return "未找到 Blender：只能保存参数，不能出图";
  if (state.renderInfo?.stale) return '<span style="color:var(--warn)">图早于场景的最新修改</span>';
  if (ui.justRendered) return "当前图与参数一致 · 刚刚更新";
  if (state.renderInfo) return "当前图与参数一致";
  return "";
}

function updateNavStatus() {
  $("renderBtn")?.classList.toggle("primary", navDirty());
  if ($("renderState")) $("renderState").innerHTML = navStatus();
}

function renderNav() {
  const nav = state.navigation;
  const panel = $("navPanel");
  if (!nav) {
    panel.innerHTML = '<div class="meta">这个场景还没有设定可活动区域</div><button id="navCreate" style="width:100%;margin-top:8px">添加（使用默认参数）</button>';
    return;
  }
  const mode = currentMode();
  const values = ui.navDraft ?? draftFrom(nav.character);
  const reachAttrs = nav.hasSpawn ? "" : ' disabled title="没有出生点"';
  const params = PARAMS.map(([key, label, unit, step]) => {
    const placeholder = key === "jumpDistance" ? ' placeholder="不能跳"' : "";
    return `<label for="p_${key}">${label}</label><span><input id="p_${key}" data-param="${key}" type="number" min="0" step="${step}" value="${esc(values[key])}"${placeholder}><span class="unit">${unit}</span></span>`;
  }).join("");
  const working = busy.nav || busy.render;
  const renderedMode = state.renderInfo?.mode;
  panel.innerHTML = `<div class="seg" id="modeSeg" style="margin-bottom:4px"><button data-mode="reach" class="${mode === "reach" ? "on" : ""}"${reachAttrs}>从出生点可达</button><button data-mode="stand" class="${mode === "stand" ? "on" : ""}">只看可站立</button></div>
    <div class="meta">出生点：${esc(nav.spawnLabel ?? "未设置")}</div>
    <div class="params">${params}</div>
    <button id="renderBtn" class="${navDirty() ? "primary" : ""}" style="width:100%"${working ? " disabled" : ""}>${state.blender.available ? "保存参数并重新出图" : "保存参数"}</button>
    <div class="meta" id="renderState" style="margin-top:6px">${navStatus()}</div>
    <div class="meta">${renderedMode ? `当前图：${MODE_NAMES[renderedMode]}` : ""}</div>`;
}

function readCharacter() {
  const draft = ui.navDraft ?? draftFrom(state.navigation.character);
  const character = {};
  for (const [key, label] of PARAMS) {
    const text = String(draft[key]).trim();
    if (text === "" && key === "jumpDistance") {
      character[key] = null;
      continue;
    }
    if (text === "" || !Number.isFinite(Number(text))) throw new Error(`请填写${label}`);
    character[key] = Number(text);
  }
  return character;
}

async function saveNavigation() {
  const character = readCharacter();
  const mode = currentMode();
  busy.nav = true;
  ui.justRendered = false;
  renderNav();
  try {
    const saved = await api("POST", "/api/navigation", { character });
    ui.navDraft = null;
    applyState(saved);
    if (!state.blender.available) return;
    busy.render = true;
    renderNav();
    const next = await api("POST", "/api/render", { mode });
    ui.mode = null;
    ui.justRendered = true;
    applyState(next);
  } finally {
    busy.nav = false;
    busy.render = false;
    renderNav();
    renderViewer();
  }
}

async function render() {
  if (busy.render) return;
  busy.render = true;
  ui.justRendered = false;
  renderViewer();
  renderNav();
  try {
    const body = state.navigation ? { mode: currentMode() } : {};
    const next = await api("POST", "/api/render", body);
    ui.mode = null;
    ui.justRendered = true;
    applyState(next);
  } finally {
    busy.render = false;
    renderViewer();
    renderNav();
  }
}

async function runValidate() {
  if (busy.validate) return;
  busy.validate = true;
  $("runErr").textContent = "";
  renderTopbar();
  try {
    applyState(await api("POST", "/api/validate"));
  } catch (error) {
    $("runErr").textContent = error.message;
  } finally {
    busy.validate = false;
    renderTopbar();
  }
}

function flash(element) {
  if (!element) return;
  element.classList.add("flash");
  setTimeout(() => element.classList.remove("flash"), 900);
}

// ---- 看板：打开与关闭 ----
function initialTab(next) {
  if (PICK_STATUSES.includes(next.status) && next.rounds.length)
    return "pick";
  return "chat";
}

function showBoardView(open) {
  $("viewer").classList.toggle("hidden", open);
  $("boardView").classList.toggle("hidden", !open);
  $("navSection").classList.toggle("hidden", open);
  $("boardContext").classList.toggle("hidden", !open);
  $("confirmSlot").classList.add("hidden");
  htmlCache.delete($("confirmSlot"));
  $("rightTitle").textContent = open ? "看板上下文" : "可活动区域";
}

async function openBoard(id) {
  $("runErr").textContent = "";
  let next;
  try {
    next = await api("GET", `/api/boards/${encodeURIComponent(id)}`);
  } catch (error) {
    $("runErr").textContent = error.message;
    return;
  }
  stopPolling();
  board = next;
  Object.assign(ui, { boardId: id, boardTab: initialTab(next), focus: null, confirming: null, rejecting: null, focusWipe: 50, chatOpen: false, gridScroll: 0 });
  $("briefSaved").textContent = "";
  $("chatInput").value = "";
  showBoardView(true);
  renderTodo();
  renderBoard();
}

function closeBoard() {
  stopPolling();
  Object.assign(ui, { boardId: null, focus: null, confirming: null, rejecting: null });
  board = null;
  showBoardView(false);
  renderTodo();
}

// ---- 看板：公共片段 ----
function picture(url, className = "") {
  return url ? `<img src="${esc(url)}" alt="">` : `<div class="img-missing ${className}"></div>`;
}

function fileName(path) { return path.split("/").pop(); }

// 讨论时服务端按 board.inputs 的顺序附图（最多 MAX_ATTACHED 张），agent 回复里的“图 N”就是这里的序号。
function inputNumbers() { return new Map(board.inputs.slice(0, MAX_ATTACHED).map((item, index) => [item.path, index + 1])); }

function numbered(html, number) {
  if (!number) return html;
  return `<span class="numbered">${html}<b class="num-badge">${number}</b></span>`;
}

function thumb(url, anchor, classes) {
  if (!url) return `<div class="${classes}" data-goto="${anchor}"></div>`;
  return `<img class="${classes}" data-goto="${anchor}" src="${esc(url)}" alt="">`;
}

function paintoverBoard() { return board.meta.kind === "paintover"; }

function assetBoard() { return board.meta.kind === "asset"; }

// paintover 看板直接选定机位的 paintover、资产看板直接设为设定图，都不走右栏的确认表单。
function confirmButton() {
  if (paintoverBoard())
    return "<button data-paintover-set>设为 paintover</button>";
  if (assetBoard())
    return "<button data-design-set>设为设定图</button>";
  return "<button data-confirm-open>确认为参考</button>";
}

// paintover 只有一张当前图；资产的设定图可以有多张。
function imagePicked(image) {
  if (paintoverBoard())
    return board.confirmed[0]?.source === image.path;
  if (assetBoard())
    return board.confirmed.some((entry) => entry.source === image.path);
  return false;
}

// 用户上传的图被选作当前 paintover 或设定图时显示“已选”，不再给设为按钮。
function imageAction(image) {
  if (imagePicked(image))
    return '<span class="chip ok">已选</span>';
  return confirmButton();
}

function isRevising() { return board.status === "reviewing" || board.status === "confirmed"; }

function agentBusy() { return !board.agent.available || Boolean(board.job?.running); }

// 资产文件的上传入口在挑图页签里，资产看板没有图时也要能进去。
function canPick() { return assetBoard() || board.rounds.length > 0 || board.images.length > 0; }

// 用户选的页签；没有任何图可挑时只能停在讨论。
function boardTab() { return canPick() ? ui.boardTab : "chat"; }

function jobText(job) {
  if (!job?.running) return "";
  if (job.kind === "discuss") return "agent 思考中…";
  if (job.phase === "自检中") return "自检中…";
  return `生成中 ${job.done}/${job.total}`;
}

function chatHtml() {
  const agentName = board.agent.name ?? "agent";
  const messages = board.discussion.map((message) => `<div class="msg ${message.role === "user" ? "user" : "agent"}"><div class="who">${message.role === "user" ? "你" : esc(agentName)}</div><div class="text">${esc(message.text)}</div></div>`).join("");
  if (!board.agent.available) return `${messages}<div class="empty">${esc(AGENT_MISSING)}</div>`;
  return messages || '<div class="empty">先说说你想要什么。agent 会按这类看板的要求追问细节，信息够了再写出生成简报。</div>';
}

function roundMeta(round) {
  const rejected = round.candidates.filter((candidate) => candidate.rejected).length;
  let meta = `${round.candidates.length} 张`;
  if (rejected) meta += ` · ${rejected} 张淘汰`;
  if (round.failed) meta += ` · ${round.failed} 张失败`;
  return meta;
}

function renderBoardTabs() {
  const count = board.images.length + board.rounds.reduce((sum, round) => sum + round.candidates.length, 0);
  const tab = boardTab();
  $("pickTab").textContent = count ? `挑图 ${count}` : "挑图";
  $("pickTab").disabled = !canPick();
  $("boardTabs").querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset.boardTab === tab));
  $("chatPane").classList.toggle("hidden", tab !== "chat");
  $("pickPane").classList.toggle("hidden", tab !== "pick");
}

function renderChat() {
  const log = $("chatLog");
  log.innerHTML = chatHtml();
  log.scrollTop = log.scrollHeight;
  const disabled = agentBusy();
  $("chatInput").disabled = disabled;
  $("chatInput").placeholder = isRevising() ? "哪里不对、想怎么改（发送即再来一轮）" : "说说你想要什么，或回答 agent 的问题";
  $("sendBtn").disabled = disabled;
  $("jobLine").textContent = jobText(board.job);
  $("chatErr").textContent = board.job?.error ?? "";
}

// ---- 看板：讨论布局的最新一轮条 ----
function renderRoundStrip() {
  const round = board.rounds.at(-1);
  if (!round) {
    $("roundStrip").innerHTML = "";
    return;
  }
  const anchor = `gallery-round-${round.index}`;
  const thumbs = round.candidates.slice(0, STRIP_THUMBS).map((candidate) => thumb(candidate.url, anchor, `strip-thumb${candidate.rejected ? " rejected" : ""}${candidate.picked ? " picked" : ""}`)).join("");
  $("roundStrip").innerHTML = `<div class="strip"><span class="strip-label"><b>第 ${round.index} 轮</b> <span class="meta">· ${roundMeta(round)}</span></span><div class="strip-thumbs">${thumbs}</div><button class="link" data-board-tab="pick">去挑图 →</button></div>`;
}

// ---- 看板：挑图布局（网格） ----
function cardName(item, chip) {
  return `<div class="card-name"><span class="meta ellipsis" title="${esc(item.path)}">${esc(fileName(item.path))}</span>${chip}</div>`;
}

function cardHtml(item, footer) {
  const dim = item.rejected ? " rejected" : "";
  return `<div class="card" data-path="${esc(item.path)}"><div class="card-img${dim}" data-focus>${picture(item.url)}</div><div class="card-foot">${footer}<span class="err"></span></div></div>`;
}

function rejectedLine(candidate) {
  if (!candidate.rejected)
    return "";
  const who = candidate.rejected.by === "agent" ? "agent" : "你";
  return `<div class="reason">淘汰（${who}）：${esc(candidate.rejected.reason)}</div>`;
}

// 用户逐张淘汰：理由必填，下一轮讨论时随图发给 agent；已确认的不能淘汰，淘汰的（含 agent 淘汰）可恢复。
function rejectForm() {
  return '<div class="reject-form"><input type="text" data-reason placeholder="为什么不要（必填，会发给 agent）"><button class="primary" data-reject-submit>不要这张</button><button class="ghost" data-reject-cancel>取消</button></div>';
}

function candidateActions(candidate, compare) {
  if (ui.rejecting === candidate.path)
    return rejectForm();
  const busy = board.job?.running ? " disabled" : "";
  let toggle = `<button class="ghost" data-reject-open${busy}>不要</button>`;
  if (candidate.rejected)
    toggle = `<button class="ghost" data-restore${busy}>恢复</button>`;
  if (candidate.picked)
    toggle = "";
  const confirm = candidate.picked ? "" : confirmButton();
  return `<div class="card-actions">${compare}${toggle}${confirm}</div>`;
}

function candidateCard(candidate) {
  const picked = candidate.picked ? '<span class="chip ok">已选</span>' : "";
  return cardHtml(candidate, `${cardName(candidate, picked)}${rejectedLine(candidate)}${candidateActions(candidate, '<button class="ghost" data-focus>对比灰模</button>')}`);
}

function imageCard(image) {
  const note = image.note ? `<div class="meta">${esc(image.note)}</div>` : "";
  return cardHtml(image, `${cardName(image, "")}${note}<div class="card-actions"><button class="ghost" data-remove>移除</button>${imageAction(image)}</div>`);
}

function refRow(ref) {
  const chips = ref.dims.map((dim) => `<span class="chip">${esc(DIM_NAMES[dim] ?? dim)}</span>`).join("");
  const note = ref.note ? `<div class="meta">${esc(ref.note)}</div>` : "";
  return `<div class="ref-row">${picture(ref.url)}<div style="min-width:0"><div class="meta">${esc(ref.refId)} · ${esc(LABELS[ref.kind] ?? ref.kind ?? "")} · ${esc(LABELS[ref.trust] ?? ref.trust ?? "")}</div>${note}<div class="chips">${chips}</div></div></div>`;
}

function pickHeadHtml(round) {
  const picked = round.candidates.filter((candidate) => candidate.picked).length;
  let meta = "选一张确认为参考";
  if (picked)
    meta = `已确认 ${picked} 张`;
  if (paintoverBoard())
    meta = "选一张作为这个机位的 paintover";
  if (paintoverBoard() && picked)
    meta = "已选定";
  if (assetBoard())
    meta = "挑选设定图，可以选多张";
  if (assetBoard() && picked)
    meta = `已选 ${picked} 张`;
  if (round.failed)
    meta += ` · ${round.failed} 张失败`;
  const summary = round.summary ? `<div class="meta clamp" title="${esc(round.summary)}">${esc(round.summary)}</div>` : "";
  const comment = round.comment ? `<div class="meta ellipsis" title="${esc(round.comment)}">批注：${esc(round.comment)}</div>` : "";
  return `<b>第 ${round.index} 轮 · ${round.candidates.length} 张候选</b> <span class="meta">${meta}</span>${summary}${comment}`;
}

function roundHead(round) {
  const summary = round.summary ? ` · ${esc(round.summary)}` : "";
  const failed = round.failed ? ` · ${round.failed} 张失败` : "";
  const comment = round.comment ? `<div class="meta">批注：${esc(round.comment)}</div>` : "";
  return `<div class="round-head">第 ${round.index} 轮${summary}${failed}</div>${comment}`;
}

// 最新一轮的标题在网格上方，旧轮次（新的在前）各带自己的标题。
function roundsHtml() {
  if (!board.rounds.length && paintoverBoard())
    return '<div class="empty">还没有候选。氛围已定时，agent 通常第一轮就会给出生成简报。</div>';
  if (!board.rounds.length)
    return '<div class="empty">还没有候选。和 agent 讨论清楚后，会出现生成按钮。</div>';
  return [...board.rounds].reverse().map((round, order) => {
    const head = order ? roundHead(round) : "";
    return `<section id="gallery-round-${round.index}">${head}<div class="cards">${round.candidates.map(candidateCard).join("")}</div></section>`;
  }).join("");
}

// ---- 看板：挑图布局（单图对比与确认） ----
function focusTarget() {
  for (const round of board.rounds) {
    const index = round.candidates.findIndex((item) => item.path === ui.focus);
    if (index >= 0)
      return { item: round.candidates[index], index, round, group: round.candidates };
  }
  const index = board.images.findIndex((item) => item.path === ui.focus);
  if (index < 0)
    return null;
  return { item: board.images[index], index, round: null, group: board.images };
}

function focusCamera(target) {
  if (!target.round || !target.item.url)
    return null;
  const camera = state.cameras.find((item) => item.id === target.round.camera);
  return camera?.clay ? camera : null;
}

function candidateNumber(path, index) {
  const match = path.match(/_c(\d+)\.[a-z]+$/i);
  if (match)
    return Number(match[1]);
  return index + 1;
}

function focusActions(target) {
  const item = target.item;
  if (!target.round)
    return imageAction(item);
  const picked = item.picked ? '<span class="chip ok">已选</span>' : "";
  return `${picked}${candidateActions(item, "")}`;
}

function focusTop(target) {
  const item = target.item;
  const link = item.url ? `<a class="link" href="${esc(item.url)}" target="_blank" rel="noopener">原图 ↗</a>` : "";
  const top = `<div class="focus-bar"><button class="ghost" data-focus-back>← 返回网格</button><b class="ellipsis" title="${esc(item.path)}">${esc(fileName(item.path))}</b>${link}<div class="spacer"></div>${focusActions(target)}</div>`;
  return `<div class="focus-top" data-path="${esc(item.path)}">${top}${rejectedLine(item)}<span class="err"></span></div>`;
}

function focusFrame(target) {
  const { item, index } = target;
  const camera = focusCamera(target);
  const image = item.url ? `<img src="${esc(item.url)}" alt="">` : "";
  if (!camera)
    return `<div class="frame">${image}</div>`;
  const overlay = `<img class="wipe-b" src="${esc(item.url)}" alt="" style="clip-path:inset(0 0 0 ${ui.focusWipe}%)">`;
  return `<div class="frame"><img src="${esc(camera.clay)}" alt="">${overlay}<div class="wipe-line" data-wipe="focusWipe" style="left:${ui.focusWipe}%"></div><span class="tag" style="left:8px">灰模 · ${esc(camera.name)}</span><span class="tag" style="right:8px">候选 ${candidateNumber(item.path, index)}</span></div>`;
}

function focusNote(target) {
  if (!target.round)
    return '<div class="meta">你上传的图</div>';
  if (focusCamera(target))
    return "";
  return '<div class="meta">这一轮没有底图机位，无法对比</div>';
}

function focusStrip(target) {
  return target.group.map((entry) => {
    const classes = `cand${entry.path === target.item.path ? " on" : ""}`;
    if (!entry.url)
      return `<div class="${classes}" data-path="${esc(entry.path)}" data-focus></div>`;
    return `<img class="${classes}" data-path="${esc(entry.path)}" data-focus src="${esc(entry.url)}" alt="" title="${esc(fileName(entry.path))}">`;
  }).join("");
}

// 确认表单放在右栏（替换看板上下文），中栏的图保持全宽；外层带 data-path，confirmImage 从这里读路径与表单字段。
function confirmPanel(target) {
  return `<div class="confirm-panel" data-path="${esc(target.item.path)}"><div class="meta ellipsis" title="${esc(target.item.path)}">${esc(fileName(target.item.path))}</div>${confirmForm(Boolean(target.round))}<span class="err"></span></div>`;
}

function renderConfirmSlot(target) {
  const confirming = Boolean(target) && ui.confirming === target.item.path;
  $("confirmSlot").classList.toggle("hidden", !confirming);
  $("boardContext").classList.toggle("hidden", confirming);
  $("rightTitle").textContent = confirming ? "确认为参考" : "看板上下文";
  if (confirming) {
    setHtml($("confirmSlot"), confirmPanel(target));
    return;
  }
  htmlCache.delete($("confirmSlot"));
}

function focusHtml(target) {
  return `${focusTop(target)}<div class="focus-main"><div class="focus-left"><div class="stage">${focusFrame(target)}</div>${focusNote(target)}<div class="cands">${focusStrip(target)}</div></div></div>`;
}

// 候选图（generated）登记为经确认的 AI 图，不选来源与可信度；mood 只能选氛围维度且必须写要取什么。
function confirmForm(generated) {
  const mood = board.meta.kind === "mood";
  const checked = new Set(board.defaults.dims);
  const options = (list) => list.map(([value, label]) => `<option value="${value}">${label}</option>`).join("");
  let dimList = DIMS;
  if (mood)
    dimList = DIMS.filter(([value]) => MOOD_DIMS.includes(value));
  else if (generated)
    dimList = DIMS.filter(([value]) => STAGE1_DIMS.includes(value));
  const dims = dimList.map(([value, label]) => `<label><input type="checkbox" data-dim="${value}"${checked.has(value) ? " checked" : ""}> ${label}</label>`).join("");
  const source = generated ? "" : `<label>来源</label><select data-field="kind">${options(REF_KINDS)}</select>
    <label>可信度</label><select data-field="trust">${options(TRUSTS)}</select>`;
  return `<div class="confirm-form">
    ${source}
    <span>这张图回答</span><div class="dims">${dims}</div>
    <label>${mood ? "要取什么（必填）" : "要取什么"}</label><input type="text" data-field="note">
    <div class="buttons"><button class="primary" data-confirm-submit>确认</button><button class="ghost" data-confirm-cancel>取消</button></div>
  </div>`;
}

function renderDrawer() {
  const messages = board.discussion;
  const lastAgent = messages.findLast((message) => message.role === "agent");
  let line = `讨论 ${messages.length} 条`;
  if (lastAgent)
    line += ` · 最近：${lastAgent.text.replace(/\s+/g, " ")}`;
  const log = ui.chatOpen ? `<div class="chat-log">${chatHtml()}</div>` : "";
  const toggle = ui.chatOpen ? "收起" : "展开讨论";
  $("drawer").innerHTML = `${log}<div class="drawer-line"><span class="meta ellipsis">${esc(line)}</span><button class="link" data-chat-toggle>${toggle}</button></div>`;
  const shown = $("drawer").querySelector(".chat-log");
  if (shown)
    shown.scrollTop = shown.scrollHeight;
}

// 网格隐藏（讨论页签或单图）时读不到滚动位置，只在可见时记下。
function saveGridScroll() {
  const grid = $("pickGrid");
  if (grid.offsetParent)
    ui.gridScroll = grid.scrollTop;
}

function imageRow(image) {
  return `<div class="ref-row">${picture(image.url)}<div style="min-width:0"><div class="meta ellipsis" title="${esc(image.path)}">${esc(fileName(image.path))}</div></div></div>`;
}

function assetFileRow(file) {
  let name = `<a class="link ellipsis" href="${esc(file.url)}" target="_blank" rel="noopener" download title="${esc(file.path)}">${esc(file.name)}</a>`;
  if (!file.url)
    name = `<span class="meta ellipsis" title="${esc(file.path)}">${esc(file.name)}（文件不存在）</span>`;
  return `<div class="asset-file">${name}<button class="ghost" data-asset-file-remove data-file="${esc(file.path)}">移除</button></div>`;
}

// 资产看板：设定图（从候选或你的图里选，可多张）与资产文件（类型不限）。
function assetConfirmedHtml() {
  const asset = board.asset;
  let designs = '<div class="meta">还没有设定图</div>';
  if (asset.designs.length)
    designs = asset.designs.map(imageRow).join("");
  const files = asset.files.map(assetFileRow).join("");
  return `<div class="section-title">设定图</div>${designs}<div class="asset-files"><div class="section-title gap-top">资产文件</div><div class="meta">模型、贴图、特效序列都可以，类型不限</div>${files}<button data-asset-file-pick>上传资产文件</button><span class="err" id="assetFileErr"></span></div>`;
}

// paintover 看板只显示机位当前的 paintover；资产看板显示设定图与资产文件；其余看板列出已确认的参考。
function confirmedHtml() {
  if (assetBoard())
    return assetConfirmedHtml();
  if (paintoverBoard() && !board.paintover)
    return "";
  if (paintoverBoard())
    return `<div class="section-title">当前 paintover</div>${imageRow(board.paintover)}`;
  if (!board.confirmedRefs.length)
    return "";
  return `<div class="section-title">已确认的参考</div>${board.confirmedRefs.map(refRow).join("")}`;
}

function renderPick() {
  const round = board.rounds.at(-1);
  $("pickHead").classList.toggle("hidden", !round);
  if (round)
    $("pickHead").innerHTML = pickHeadHtml(round);
  $("rounds").innerHTML = roundsHtml();
  $("images").innerHTML = board.images.map(imageCard).join("");
  $("confirmedRefs").innerHTML = confirmedHtml();
  const target = ui.focus ? focusTarget() : null;
  $("pickGrid").classList.toggle("hidden", Boolean(target));
  $("focusView").classList.toggle("hidden", !target);
  renderDrawer();
  renderConfirmSlot(target);
  if (target) {
    setHtml($("focusView"), focusHtml(target));
    return;
  }
  // 焦点图不在了（返回网格、图被移除或已登记）：清掉缓存，下次进入单图时重建表单。
  Object.assign(ui, { focus: null, confirming: null });
  htmlCache.delete($("focusView"));
  $("pickGrid").scrollTop = ui.gridScroll;
}

// ---- 看板：右栏上下文 ----
function renderBaseCams() {
  const row = $("baseCams");
  row.classList.toggle("hidden", !board.cameras);
  if (!board.cameras) return;
  const boxes = board.cameras.map((camera) => `<label><input type="checkbox" data-base-cam="${esc(camera.id)}"${camera.selected ? " checked" : ""}> ${esc(camera.name)}</label>`).join("");
  row.innerHTML = `<div class="meta">底图机位</div><div class="dims">${boxes}</div>`;
}

function renderBriefThumbs() {
  const numbers = inputNumbers();
  const uploads = board.images.map((image) => numbered(thumb(image.url, "gallery-yours", "thumb"), numbers.get(image.path))).join("");
  // 服务端自动附上的图（机位灰模、paintover、氛围参考等）：不在用户上传之列，悬停看标签。
  const uploaded = new Set(board.images.map((image) => image.path));
  const autos = board.inputs.filter((item) => !uploaded.has(item.path));
  const autoThumbs = autos.map((item) => numbered(`<img class="thumb static" src="${esc(item.url)}" alt="" title="${esc(item.label)}">`, numbers.get(item.path))).join("");
  $("briefThumbs").innerHTML = `${uploads}<button class="pick-tile" data-pick>+ 添加</button>${autoThumbs}`;
  $("inputCamsMeta").classList.toggle("hidden", !autos.length);
}

function renderProposal() {
  const proposal = board.proposal;
  if (!proposal) {
    $("proposal").innerHTML = "";
    return;
  }
  const numbers = inputNumbers();
  const thumbs = proposal.inputUrls.length ? `<div class="thumbs">${proposal.inputUrls.map((item) => numbered(picture(item.url), numbers.get(item.path))).join("")}</div>` : "";
  const action = proposal.ready ? `<button class="primary" data-generate${agentBusy() ? " disabled" : ""}>生成 4 张</button>` : '<div class="meta">agent 还在补充信息</div>';
  $("proposal").innerHTML = `<div class="proposal"><div class="section-title">生成简报</div><div class="proposal-summary">${esc(proposal.summary)}</div><details><summary>提示词</summary><pre>${esc(proposal.prompt)}</pre></details>${thumbs}<div class="proposal-action">${action}<span class="err"></span></div></div>`;
}

function dropHint() {
  if (paintoverBoard())
    return DROP_HINT_PAINTOVER;
  if (assetBoard())
    return DROP_HINT_ASSET;
  return DROP_HINT;
}

function renderBoard() {
  saveGridScroll();
  $("boardTitle").textContent = board.meta.title;
  const current = board.exists ? STEP_INDEX[board.status] ?? -1 : -1;
  $("boardSteps").innerHTML = BOARD_STEPS.map((step, index) => `<span class="${index === current ? "on" : ""}">${step}</span>`).join("<span>›</span>");
  renderBoardTabs();
  $("dropMeta").textContent = dropHint();
  if (document.activeElement !== $("brief")) $("brief").value = board.brief.text;
  renderBriefThumbs();
  renderBaseCams();
  renderChat();
  renderRoundStrip();
  renderProposal();
  renderPick();
  schedulePoll();
}

// ---- 看板任务轮询：任务运行中每 1.5 秒刷新看板，结束后刷新一次整体状态 ----
function stopPolling() {
  clearTimeout(pollTimer);
  pollTimer = null;
}

function schedulePoll() {
  if (pollTimer || !board?.job?.running) return;
  pollTimer = setTimeout(pollBoard, POLL_MS);
}

async function pollBoard() {
  pollTimer = null;
  const id = ui.boardId;
  if (!id) return;
  try {
    const next = await api("GET", `/api/boards/${encodeURIComponent(id)}`);
    if (ui.boardId !== id) return;
    board = next;
    renderBoard();
    if (board.job?.running) return;
    if (board.job?.restore && !$("chatInput").value) $("chatInput").value = board.job.restore;
    applyState(await api("GET", "/api/state"));
  } catch (error) {
    $("chatErr").textContent = error.message;
    schedulePoll();
  }
}

async function saveBrief() {
  const text = $("brief").value;
  if (!board || text === board.brief.text) return;
  $("briefErr").textContent = "";
  $("briefSaved").textContent = "";
  try {
    applyState(await api("PUT", `/api/boards/${encodeURIComponent(ui.boardId)}/brief`, { text }));
    $("briefSaved").textContent = "已保存";
  } catch (error) {
    $("briefErr").textContent = error.message;
  }
}

async function upload(files) {
  if (!files.length || !ui.boardId) return;
  const form = new FormData();
  for (const file of files) form.append("files", file);
  $("uploadErr").textContent = "";
  try {
    applyState(await api("POST", `/api/boards/${encodeURIComponent(ui.boardId)}/images`, form));
  } catch (error) {
    $("uploadErr").textContent = error.message;
  }
}

// 资产文件不限类型，不进“你的图”，挂在资产上。
async function uploadAssetFiles(files) {
  if (!files.length || !board?.asset)
    return;
  const form = new FormData();
  for (const file of files)
    form.append("files", file);
  $("assetFileErr").textContent = "";
  try {
    applyState(await api("POST", `/api/assets/${encodeURIComponent(board.asset.id)}/files`, form));
  } catch (error) {
    ($("assetFileErr") ?? $("runErr")).textContent = error.message;
  }
}

async function confirmImage(card) {
  const field = (name) => card.querySelector(`[data-field="${name}"]`).value;
  const dims = [...card.querySelectorAll("[data-dim]:checked")].map((input) => input.dataset.dim);
  if (!dims.length) throw new Error("至少勾选一项“这张图回答”");
  const body = { path: card.dataset.path, dims, note: field("note") };
  if (card.querySelector('[data-field="kind"]')) Object.assign(body, { kind: field("kind"), trust: field("trust") });
  const next = await api("POST", `/api/boards/${encodeURIComponent(ui.boardId)}/confirm`, body);
  ui.confirming = null;
  applyState(next);
}

async function rejectCandidate(container) {
  const reason = container.querySelector("[data-reason]").value.trim();
  if (!reason)
    throw new Error("请写下不要这张的理由");
  const next = await api("POST", `/api/boards/${encodeURIComponent(ui.boardId)}/reject`, { path: container.dataset.path, reason });
  ui.rejecting = null;
  applyState(next);
}

async function sendMessage() {
  const input = $("chatInput");
  const base = `/api/boards/${encodeURIComponent(ui.boardId)}`;
  let next;
  if (isRevising()) {
    if (!input.value.trim()) throw new Error("写下想改什么再发送");
    next = await api("POST", `${base}/revise`, { comment: input.value });
    ui.boardTab = "chat";
  } else {
    next = await api("POST", `${base}/discuss`, { message: input.value });
  }
  input.value = "";
  applyState(next);
}

async function generate() {
  const next = await api("POST", `/api/boards/${encodeURIComponent(ui.boardId)}/generate`, { count: 4 });
  Object.assign(ui, { boardTab: "pick", focus: null, confirming: null });
  applyState(next);
}

async function saveBaseCameras() {
  const baseCameras = [...document.querySelectorAll("[data-base-cam]:checked")].map((input) => input.dataset.baseCam);
  $("briefErr").textContent = "";
  try {
    applyState(await api("PUT", `/api/boards/${encodeURIComponent(ui.boardId)}/brief`, { text: $("brief").value, baseCameras }));
  } catch (error) {
    $("briefErr").textContent = error.message;
  }
}

// ---- 事件 ----
async function setAssumption(element) {
  const id = element.dataset.asm;
  const status = element.dataset.v;
  const item = state.todo.assumptions.find((entry) => entry.id === id) ?? ui.decided.get(id);
  const next = await api("POST", `/api/assumptions/${encodeURIComponent(id)}`, { status });
  if (status === "open") ui.decided.delete(id);
  else ui.decided.set(id, { ...item, status });
  applyState(next);
}

function runAction(element) {
  const type = element.dataset.action;
  if (type === "board") return openBoard(element.dataset.target);
  if (type === "render") return act(element, render);
  if (type !== "navigation") return;
  if (ui.boardId)
    closeBoard();
  if (ui.rightCollapsed)
    toggleSide("right");
  $("navSection").scrollIntoView({ behavior: "smooth", block: "nearest" });
  flash($("navSection"));
}

function pathOf(element) { return element.closest("[data-path]").dataset.path; }

const CLICK_HANDLERS = [
  ["[data-toggle]", (element) => toggleSide(element.dataset.toggle)],
  ["[data-cam]", (element) => { ui.cam = Number(element.dataset.cam); renderViewer(); }],
  ["[data-view]", (element) => { ui.view = element.dataset.view; renderViewer(); }],
  ["[data-layer]", (element) => {
    // 对比时左边固定是灰模，只能切换右边对比的图层。
    if (ui.compare && element.dataset.layer === "clay")
      return;
    ui.layer = element.dataset.layer;
    renderViewer();
  }],
  ["[data-board]", (element) => openBoard(element.dataset.board)],
  ["[data-action]", runAction],
  ["[data-asm]", (element) => act(element, () => setAssumption(element))],
  ["[data-assets-analyze]", (element) => act(element, async () => applyState(await api("POST", "/api/assets/analyze")))],
  ["[data-asset]", (element) => act(element, async () => applyState(await api("POST", `/api/assets/${encodeURIComponent(element.dataset.asset)}`, { status: element.dataset.v })))],
  ["[data-asset-edit]", openAssetEdit],
  ["[data-asset-edit-cancel]", closeAssetEdit],
  ["[data-asset-save]", (element) => act(element, () => saveAsset(element))],
  ["[data-note-open]", openNoteForm],
  ["[data-note-cancel]", closeNoteForm],
  ["[data-note-submit]", (element) => act(element, () => submitNote(element.closest(".note-form")))],
  ["[data-note]", (element) => act(element, async () => applyState(await api("POST", `/api/notes/${encodeURIComponent(element.dataset.note)}`, { status: element.dataset.v })))],
  ["[data-approve]", (element) => act(element, async () => applyState(await api("POST", "/api/approve", { stage: element.dataset.approve })))],
  ["[data-render]", (element) => act(element, render)],
  ["[data-mode]", (element) => { ui.mode = element.dataset.mode; renderNav(); }],
  ["#renderBtn", (element) => act(element, saveNavigation)],
  ["#navCreate", (element) => act(element, async () => applyState(await api("POST", "/api/navigation", { create: true })))],
  ["#runBtn", runValidate],
  ["#backBtn", closeBoard],
  ["[data-pick]", () => $("fileInput").click()],
  ["[data-board-tab]", (element) => {
    ui.boardTab = element.dataset.boardTab;
    renderBoard();
  }],
  ["[data-goto]", (element) => {
    Object.assign(ui, { boardTab: "pick", focus: null, confirming: null });
    renderBoard();
    document.getElementById(element.dataset.goto)?.scrollIntoView({ block: "start" });
  }],
  ["[data-chat-toggle]", () => {
    ui.chatOpen = !ui.chatOpen;
    renderDrawer();
  }],
  ["[data-remove]", (element) => act(element, async () => applyState(await api("POST", `/api/boards/${encodeURIComponent(ui.boardId)}/images/remove`, { path: pathOf(element) })))],
  ["[data-confirm-open]", (element) => {
    const path = pathOf(element);
    Object.assign(ui, { focus: path, confirming: path });
    if (ui.rightCollapsed)
      toggleSide("right");
    renderBoard();
  }],
  ["[data-asset-file-pick]", () => $("assetFileInput").click()],
  ["[data-asset-file-remove]", (element) => act(element, async () => applyState(await api("POST", `/api/assets/${encodeURIComponent(board.asset.id)}/files/remove`, { path: element.dataset.file })))],
  ["[data-paintover-set], [data-design-set]", (element) => act(element, async () => {
    const next = await api("POST", `/api/boards/${encodeURIComponent(ui.boardId)}/confirm`, { path: pathOf(element) });
    applyState(next);
  })],
  ["[data-confirm-cancel]", () => {
    ui.confirming = null;
    renderBoard();
  }],
  ["[data-confirm-submit]", (element) => act(element, () => confirmImage(element.closest(".confirm-panel")))],
  ["[data-reject-open]", (element) => {
    ui.rejecting = pathOf(element);
    renderBoard();
    // 焦点视图打开时网格仍在（隐藏），同一路径有两份表单，只聚焦看得见的那份。
    const inputs = document.querySelectorAll(`[data-path="${CSS.escape(ui.rejecting)}"] [data-reason]`);
    [...inputs].find((input) => input.offsetParent !== null)?.focus();
  }],
  ["[data-reject-cancel]", () => {
    ui.rejecting = null;
    renderBoard();
  }],
  ["[data-reject-submit]", (element) => act(element, () => rejectCandidate(element.closest("[data-path]")))],
  ["[data-restore]", (element) => act(element, async () => applyState(await api("POST", `/api/boards/${encodeURIComponent(ui.boardId)}/restore`, { path: pathOf(element) })))],
  ["[data-focus-back]", () => {
    Object.assign(ui, { focus: null, confirming: null, rejecting: null });
    renderBoard();
  }],
  ["[data-focus]", (element) => {
    ui.focus = pathOf(element);
    renderBoard();
  }],
  ["#sendBtn", (element) => act(element, sendMessage)],
  ["[data-generate]", (element) => act(element, generate)],
];

document.addEventListener("click", (event) => {
  for (const [selector, handle] of CLICK_HANDLERS) {
    const element = event.target.closest(selector);
    if (!element) continue;
    if (!element.disabled) handle(element, event);
    return;
  }
});

document.addEventListener("input", (event) => {
  if (updateTodoDrafts(event.target))
    return;
  const key = event.target.dataset?.param;
  if (!key) return;
  ui.navDraft = ui.navDraft ?? draftFrom(state.navigation.character);
  ui.navDraft[key] = event.target.value;
  updateNavStatus();
});

// 淘汰理由输入框里回车即提交。
document.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.ctrlKey || !event.target.matches?.("[data-reason]"))
    return;
  event.preventDefault();
  const submit = event.target.closest("[data-path]").querySelector("[data-reject-submit]");
  act(submit, () => rejectCandidate(event.target.closest("[data-path]")));
});

document.addEventListener("keydown", (event) => {
  if (!event.ctrlKey || event.key !== "Enter") return;
  event.preventDefault();
  runValidate();
});

$("compare").addEventListener("change", (event) => {
  ui.compare = event.target.checked;
  renderViewer();
});
$("brief").addEventListener("blur", saveBrief);
$("chatInput").addEventListener("keydown", (event) => {
  if (!event.ctrlKey || event.key !== "Enter") return;
  event.preventDefault();
  event.stopPropagation();
  if (!$("sendBtn").disabled) act($("sendBtn"), sendMessage);
});
document.addEventListener("change", (event) => {
  if (updateTodoDrafts(event.target))
    return;
  if (event.target.dataset?.baseCam) saveBaseCameras();
});
$("fileInput").addEventListener("change", (event) => {
  upload([...event.target.files]);
  event.target.value = "";
});
$("assetFileInput").addEventListener("change", (event) => {
  uploadAssetFiles([...event.target.files]);
  event.target.value = "";
});

for (const target of [$("briefRow"), $("drop")]) {
  target.addEventListener("dragover", (event) => {
    event.preventDefault();
    event.currentTarget.classList.add("over");
  });
  target.addEventListener("dragleave", (event) => event.currentTarget.classList.remove("over"));
  target.addEventListener("drop", (event) => {
    event.preventDefault();
    event.currentTarget.classList.remove("over");
    upload([...event.dataTransfer.files]);
  });
}
// 拖到放置区以外时不让浏览器直接打开图片。
window.addEventListener("dragover", (event) => event.preventDefault());
window.addEventListener("drop", (event) => event.preventDefault());

// 擦除对比（机位查看与单图对比共用）：拖动时直接改样式，不整体重绘；data-wipe 指明写回 ui 的哪个值。
let dragLine = null;
document.addEventListener("pointerdown", (event) => {
  const line = event.target.closest(".wipe-line");
  if (!line)
    return;
  dragLine = line;
  line.setPointerCapture(event.pointerId);
});
document.addEventListener("pointermove", (event) => {
  if (!dragLine?.isConnected)
    return;
  const frame = dragLine.parentElement;
  const rect = frame.getBoundingClientRect();
  const value = Math.min(100, Math.max(0, (event.clientX - rect.left) / rect.width * 100));
  ui[dragLine.dataset.wipe] = value;
  frame.querySelector(".wipe-b").style.clipPath = `inset(0 0 0 ${value}%)`;
  dragLine.style.left = `${value}%`;
});
for (const type of ["pointerup", "pointercancel"]) document.addEventListener(type, () => { dragLine = null; });

// 切回窗口时刷新（agent 可能在外部改了场景文件）；进行中的操作完成后会自己刷新。
window.addEventListener("focus", async () => {
  if (!state || busy.validate || busy.render || busy.nav) return;
  try {
    applyState(await api("GET", "/api/state"));
  } catch (error) {
    $("runErr").textContent = error.message;
  }
});

try {
  applyState(await api("GET", "/api/state"));
} catch (error) {
  $("runErr").textContent = `无法读取工作台状态：${error.message}`;
}
