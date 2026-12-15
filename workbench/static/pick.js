import { $, esc, ui, store, act, api, applyState, setHtml, htmlCache, toggleSide, redraw } from "./core.js";
import { picture, fileName, paintoverBoard, assetBoard, confirmButton, imageAction, chatHtml } from "./board-common.js";

const REF_KINDS = [["background_art", "背景美术"], ["film_frame", "成片画面"], ["concept_design", "设定原画"], ["panel", "漫画分镜"], ["photo", "实景照片"], ["paintover", "灰模上的绘制"], ["text", "文字资料截图"]];
const TRUSTS = [["canon", "原作或权威"], ["secondary", "二手转译"]];
const DIMS = [["form", "形体"], ["space", "空间布局"], ["scale", "尺度"], ["composition", "构图"], ["value", "明度"], ["palette", "色彩"], ["depth", "深度介质"], ["light", "光源"], ["farVocabulary", "远景构成"]];
const LABELS = Object.fromEntries([...REF_KINDS, ...TRUSTS, ["ai_generated", "AI 生成"], ["mood", "只表意图"], ["approved", "AI 图经确认"]]);
const DIM_NAMES = Object.fromEntries(DIMS);
const MOOD_DIMS = ["value", "palette", "depth", "light", "farVocabulary"];
// space / form 看板的 AI 候选只能回答阶段一的问题（与服务端 STAGE1_DIMS 一致）。
const STAGE1_DIMS = ["form", "space", "scale", "composition"];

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
  const busy = store.board.job?.running ? " disabled" : "";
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
  if (!store.board.rounds.length && paintoverBoard())
    return '<div class="empty">还没有候选。氛围已定时，agent 通常第一轮就会给出生成简报。</div>';
  if (!store.board.rounds.length)
    return '<div class="empty">还没有候选。和 agent 讨论清楚后，会出现生成按钮。</div>';
  return [...store.board.rounds].reverse().map((round, order) => {
    const head = order ? roundHead(round) : "";
    return `<section id="gallery-round-${round.index}">${head}<div class="cards">${round.candidates.map(candidateCard).join("")}</div></section>`;
  }).join("");
}

// ---- 看板：挑图布局（单图对比与确认） ----
function focusTarget() {
  for (const round of store.board.rounds) {
    const index = round.candidates.findIndex((item) => item.path === ui.focus);
    if (index >= 0)
      return { item: round.candidates[index], index, round, group: round.candidates };
  }
  const index = store.board.images.findIndex((item) => item.path === ui.focus);
  if (index < 0)
    return null;
  return { item: store.board.images[index], index, round: null, group: store.board.images };
}

function focusCamera(target) {
  if (!target.round || !target.item.url)
    return null;
  const camera = store.state.cameras.find((item) => item.id === target.round.camera);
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
  const mood = store.board.meta.kind === "mood";
  const checked = new Set(store.board.defaults.dims);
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

export function renderDrawer() {
  const messages = store.board.discussion;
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
export function saveGridScroll() {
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
  const asset = store.board.asset;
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
  if (paintoverBoard() && !store.board.paintover)
    return "";
  if (paintoverBoard())
    return `<div class="section-title">当前 paintover</div>${imageRow(store.board.paintover)}`;
  if (!store.board.confirmedRefs.length)
    return "";
  return `<div class="section-title">已确认的参考</div>${store.board.confirmedRefs.map(refRow).join("")}`;
}

export function renderPick() {
  const round = store.board.rounds.at(-1);
  $("pickHead").classList.toggle("hidden", !round);
  if (round)
    $("pickHead").innerHTML = pickHeadHtml(round);
  $("rounds").innerHTML = roundsHtml();
  $("images").innerHTML = store.board.images.map(imageCard).join("");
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

export function pathOf(element) { return element.closest("[data-path]").dataset.path; }

// 淘汰理由输入框里回车即提交。
document.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.ctrlKey || !event.target.matches?.("[data-reason]"))
    return;
  event.preventDefault();
  const submit = event.target.closest("[data-path]").querySelector("[data-reject-submit]");
  act(submit, () => rejectCandidate(event.target.closest("[data-path]")));
});

export const CLICKS = [
  ["[data-goto]", (element) => {
    Object.assign(ui, { boardTab: "pick", focus: null, confirming: null });
    redraw("board");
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
    redraw("board");
  }],
  ["[data-paintover-set], [data-design-set]", (element) => act(element, async () => {
    const next = await api("POST", `/api/boards/${encodeURIComponent(ui.boardId)}/confirm`, { path: pathOf(element) });
    applyState(next);
  })],
  ["[data-confirm-cancel]", () => {
    ui.confirming = null;
    redraw("board");
  }],
  ["[data-confirm-submit]", (element) => act(element, () => confirmImage(element.closest(".confirm-panel")))],
  ["[data-reject-open]", (element) => {
    ui.rejecting = pathOf(element);
    redraw("board");
    // 焦点视图打开时网格仍在（隐藏），同一路径有两份表单，只聚焦看得见的那份。
    const inputs = document.querySelectorAll(`[data-path="${CSS.escape(ui.rejecting)}"] [data-reason]`);
    [...inputs].find((input) => input.offsetParent !== null)?.focus();
  }],
  ["[data-reject-cancel]", () => {
    ui.rejecting = null;
    redraw("board");
  }],
  ["[data-reject-submit]", (element) => act(element, () => rejectCandidate(element.closest("[data-path]")))],
  ["[data-restore]", (element) => act(element, async () => applyState(await api("POST", `/api/boards/${encodeURIComponent(ui.boardId)}/restore`, { path: pathOf(element) })))],
  ["[data-focus-back]", () => {
    Object.assign(ui, { focus: null, confirming: null, rejecting: null });
    redraw("board");
  }],
  ["[data-focus]", (element) => {
    ui.focus = pathOf(element);
    redraw("board");
  }],
];
