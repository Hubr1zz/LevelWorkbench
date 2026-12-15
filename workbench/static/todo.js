import { $, esc, ui, store, api, act, applyState, joinTargets, toggleSide, flash, focusTodoField, updateDraft } from "./core.js";
import { assetsHtml } from "./assets.js";
import { openBoard, closeBoard } from "./board.js";
import { render } from "./viewer.js";

const STAGE_GOALS = { stage1: "补齐后才能开始生成形体与空间", stage2: "补齐后才能开始生成氛围 paintover", build: "补齐后才能开始落地" };
const BOARD_STATUS = { discussing: ["讨论中", "info"], generating: ["生成中", "info"], reviewing: ["待确认", "warn"], confirmed: ["已确认", "ok"] };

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
  const boards = store.state.boards.filter((entry) => entry.kind !== "asset");
  return [...boards.filter((entry) => !entry.locked), ...boards.filter((entry) => entry.locked)];
}

function boardTodo(entry) {
  return [...store.state.todo.user, ...store.state.todo.ai].find((item) => item.action?.type === "board" && item.action.board === entry.id);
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
  if (store.state.scene.stage === "build")
    return "stage2";
  return store.state.scene.stage;
}

function noteStages() {
  const current = store.state.stages.findIndex((stage) => stage.id === store.state.scene.stage);
  return store.state.stages.filter((stage, index) => stage.id !== "build" && index <= current);
}

function noteTargetOptions(selected) {
  const kinds = new Map();
  for (const target of store.state.noteTargets) {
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
  const notes = store.state.todo.notes;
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

const TYPING_FIELDS = ["[data-note-text]", "[data-asset-name]"];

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

export function renderTodo() {
  const todo = store.state.todo;
  const stageId = store.state.scene.stage;
  const name = store.state.stages.find((stage) => stage.id === stageId).name;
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
  if (store.state.assets)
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

async function setAssumption(element) {
  const id = element.dataset.asm;
  const status = element.dataset.v;
  const item = store.state.todo.assumptions.find((entry) => entry.id === id) ?? ui.decided.get(id);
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

export const updateNoteDraft = (element) => updateDraft(element, NOTE_FIELDS, ui.noteDraft);

export const CLICKS = [
  ["[data-action]", runAction],
  ["[data-asm]", (element) => act(element, () => setAssumption(element))],
  ["[data-note-open]", openNoteForm],
  ["[data-note-cancel]", closeNoteForm],
  ["[data-note-submit]", (element) => act(element, () => submitNote(element.closest(".note-form")))],
  ["[data-note]", (element) => act(element, async () => applyState(await api("POST", `/api/notes/${encodeURIComponent(element.dataset.note)}`, { status: element.dataset.v })))],
  ["[data-approve]", (element) => act(element, async () => applyState(await api("POST", "/api/approve", { stage: element.dataset.approve })))],
];
