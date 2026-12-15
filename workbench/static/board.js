import { $, esc, ui, store, api, act, applyState, redraw, showView, createPoller } from "./core.js";
import { picture, thumb, numbered, inputNumbers, agentBusy, isRevising, canPick, boardTab, jobText, chatHtml, roundMeta, paintoverBoard, assetBoard } from "./board-common.js";
import { renderPick, saveGridScroll } from "./pick.js";

const BOARD_STEPS = ["讨论", "生成", "待确认", "已确认"];
const STEP_INDEX = { discussing: 0, generating: 1, reviewing: 2, confirmed: 3 };
const PICK_STATUSES = ["reviewing", "confirmed", "generating"];
const DROP_HINT = "可直接确认为参考，也可作为生成时的输入";
const DROP_HINT_PAINTOVER = "可以直接设为 paintover（比如你自己画的），也可作为生成时的输入";
const DROP_HINT_ASSET = "可以直接设为设定图，也可作为生成时的输入";
const STRIP_THUMBS = 4;

// ---- 看板：打开与关闭 ----
function initialTab(next) {
  if (PICK_STATUSES.includes(next.status) && next.rounds.length)
    return "pick";
  return "chat";
}

export async function openBoard(id) {
  $("runErr").textContent = "";
  let next;
  try {
    next = await api("GET", `/api/boards/${encodeURIComponent(id)}`);
  } catch (error) {
    $("runErr").textContent = error.message;
    return;
  }
  boardPoller.stop();
  store.board = next;
  Object.assign(ui, { boardId: id, boardTab: initialTab(next), focus: null, confirming: null, rejecting: null, focusWipe: 50, chatOpen: false, gridScroll: 0 });
  $("briefSaved").textContent = "";
  $("chatInput").value = "";
  showView("board");
  redraw("todo");
  redraw("level");
  renderBoard();
}

export function closeBoard() {
  boardPoller.stop();
  Object.assign(ui, { boardId: null, focus: null, confirming: null, rejecting: null });
  store.board = null;
  showView("cam");
  redraw("todo");
  // 回到中栏时恢复关卡视图（右栏面板、视口渲染）。
  redraw("viewer");
  redraw("level");
}

function renderBoardTabs() {
  const count = store.board.images.length + store.board.rounds.reduce((sum, round) => sum + round.candidates.length, 0);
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
  $("jobLine").textContent = jobText(store.board.job);
  $("chatErr").textContent = store.board.job?.error ?? "";
}

// ---- 看板：讨论布局的最新一轮条 ----
function renderRoundStrip() {
  const round = store.board.rounds.at(-1);
  if (!round) {
    $("roundStrip").innerHTML = "";
    return;
  }
  const anchor = `gallery-round-${round.index}`;
  const thumbs = round.candidates.slice(0, STRIP_THUMBS).map((candidate) => thumb(candidate.url, anchor, `strip-thumb${candidate.rejected ? " rejected" : ""}${candidate.picked ? " picked" : ""}`)).join("");
  $("roundStrip").innerHTML = `<div class="strip"><span class="strip-label"><b>第 ${round.index} 轮</b> <span class="meta">· ${roundMeta(round)}</span></span><div class="strip-thumbs">${thumbs}</div><button class="link" data-board-tab="pick">去挑图 →</button></div>`;
}

// ---- 看板：右栏上下文 ----
function renderBaseCams() {
  const row = $("baseCams");
  row.classList.toggle("hidden", !store.board.cameras);
  if (!store.board.cameras) return;
  const boxes = store.board.cameras.map((camera) => `<label><input type="checkbox" data-base-cam="${esc(camera.id)}"${camera.selected ? " checked" : ""}> ${esc(camera.name)}</label>`).join("");
  row.innerHTML = `<div class="meta">底图机位</div><div class="dims">${boxes}</div>`;
}

function renderBriefThumbs() {
  const numbers = inputNumbers();
  const uploads = store.board.images.map((image) => numbered(thumb(image.url, "gallery-yours", "thumb"), numbers.get(image.path))).join("");
  // 服务端自动附上的图（机位灰模、paintover、氛围参考等）：不在用户上传之列，悬停看标签。
  const uploaded = new Set(store.board.images.map((image) => image.path));
  const autos = store.board.inputs.filter((item) => !uploaded.has(item.path));
  const autoThumbs = autos.map((item) => numbered(`<img class="thumb static" src="${esc(item.url)}" alt="" title="${esc(item.label)}">`, numbers.get(item.path))).join("");
  $("briefThumbs").innerHTML = `${uploads}<button class="pick-tile" data-pick>+ 添加</button>${autoThumbs}`;
  $("inputCamsMeta").classList.toggle("hidden", !autos.length);
}

function renderProposal() {
  const proposal = store.board.proposal;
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

export function renderBoard() {
  saveGridScroll();
  $("boardTitle").textContent = store.board.meta.title;
  const current = store.board.exists ? STEP_INDEX[store.board.status] ?? -1 : -1;
  $("boardSteps").innerHTML = BOARD_STEPS.map((step, index) => `<span class="${index === current ? "on" : ""}">${step}</span>`).join("<span>›</span>");
  renderBoardTabs();
  $("dropMeta").textContent = dropHint();
  if (document.activeElement !== $("brief")) $("brief").value = store.board.brief.text;
  renderBriefThumbs();
  renderBaseCams();
  renderChat();
  renderRoundStrip();
  renderProposal();
  renderPick();
  schedulePoll();
}

// ---- 看板任务轮询：任务运行中每 1.5 秒刷新看板，结束后刷新一次整体状态 ----
const boardPoller = createPoller(pollBoard);

function schedulePoll() {
  if (store.board?.job?.running)
    boardPoller.start();
}

async function pollBoard() {
  const id = ui.boardId;
  if (!id) return;
  try {
    const next = await api("GET", `/api/boards/${encodeURIComponent(id)}`);
    if (ui.boardId !== id) return;
    store.board = next;
    renderBoard();
    if (store.board.job?.running) return;
    if (store.board.job?.restore && !$("chatInput").value) $("chatInput").value = store.board.job.restore;
    applyState(await api("GET", "/api/state"));
  } catch (error) {
    $("chatErr").textContent = error.message;
    schedulePoll();
  }
}

async function saveBrief() {
  const text = $("brief").value;
  if (!store.board || text === store.board.brief.text) return;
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
  if (!files.length || !store.board?.asset)
    return;
  const form = new FormData();
  for (const file of files)
    form.append("files", file);
  $("assetFileErr").textContent = "";
  try {
    applyState(await api("POST", `/api/assets/${encodeURIComponent(store.board.asset.id)}/files`, form));
  } catch (error) {
    ($("assetFileErr") ?? $("runErr")).textContent = error.message;
  }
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

export function renderOpenBoard() {
  if (store.state.board && ui.boardId === store.state.board.id) renderBoard();
}

export function onBoardChange(element) {
  if (element.dataset?.baseCam)
    saveBaseCameras();
}

$("brief").addEventListener("blur", saveBrief);
$("chatInput").addEventListener("keydown", (event) => {
  if (!event.ctrlKey || event.key !== "Enter") return;
  event.preventDefault();
  event.stopPropagation();
  if (!$("sendBtn").disabled) act($("sendBtn"), sendMessage);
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

export const CLICKS = [
  ["[data-board]", (element) => openBoard(element.dataset.board)],
  ["#backBtn", closeBoard],
  ["[data-pick]", () => $("fileInput").click()],
  ["[data-board-tab]", (element) => {
    ui.boardTab = element.dataset.boardTab;
    renderBoard();
  }],
  ["[data-asset-file-pick]", () => $("assetFileInput").click()],
  ["[data-asset-file-remove]", (element) => act(element, async () => applyState(await api("POST", `/api/assets/${encodeURIComponent(store.board.asset.id)}/files/remove`, { path: element.dataset.file })))],
  ["#sendBtn", (element) => act(element, sendMessage)],
  ["[data-generate]", (element) => act(element, generate)],
];
