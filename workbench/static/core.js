export const $ = (id) => document.getElementById(id);
export const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
export const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ESCAPES[char]);

export const POLL_MS = 1500;
export const MAX_TARGETS = 6;

export const ui = { cam: 0, view: "space", slice: -1, layer: "zones", compare: false, wipe: 50, boardId: null, boardTab: "chat", focus: null, rejecting: null, focusWipe: 50, chatOpen: false, gridScroll: 0, mode: null, navDraft: null, confirming: null, foldOpen: false, notesFoldOpen: false, noting: false, noteDraft: null, assetEditing: null, assetDraft: null, assetsFoldOpen: false, justRendered: false, leftCollapsed: false, rightCollapsed: false, decided: new Map() };
export const busy = { validate: false, render: false, nav: false };
export const htmlCache = new WeakMap();
// 各 3D 视图登记“飞到机位”的函数，viewer.js 通过这里调用，避免模块循环依赖。
export const viewHooks = {};

export async function api(method, url, body) {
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

// 在触发控件附近找错误槽并显示；成功时清空。
export function slotFor(element) {
  return element.closest(".todo, .card, .focus-top, .confirm-panel, .approve, .stale-line, .frame-empty, .nav-panel, .drop, .chat, .proposal, .asset-list, .asset-files, [data-err-scope]")?.querySelector(".err");
}

export async function act(element, work) {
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
export function setHtml(element, html) {
  if (htmlCache.get(element) === html)
    return;
  htmlCache.set(element, html);
  element.innerHTML = html;
}

export function joinTargets(targets) {
  const shown = targets.slice(0, MAX_TARGETS).join("、");
  return targets.length > MAX_TARGETS ? `${shown} 等 ${targets.length} 个` : shown;
}

// ---- 侧栏折叠：只切换 .main 上的类，不重绘 ----
export function applyCollapse() {
  $("main").classList.toggle("left-collapsed", ui.leftCollapsed);
  $("main").classList.toggle("right-collapsed", ui.rightCollapsed);
}

export function toggleSide(side) {
  const key = `${side}Collapsed`;
  ui[key] = !ui[key];
  applyCollapse();
}

export function flash(element) {
  if (!element) return;
  element.classList.add("flash");
  setTimeout(() => element.classList.remove("flash"), 900);
}

// 左栏整体重绘后把焦点还给正在填的输入框（批注内容、资产名称）。
export function focusTodoField(selector) {
  const input = $("todoPanel").querySelector(selector);
  if (!input)
    return;
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
}

export function updateDraft(element, fields, draft) {
  const key = Object.keys(fields).find((name) => name in (element.dataset ?? {}));
  if (!key || !draft)
    return false;
  draft[fields[key]] = element.value;
  return true;
}

export const store = { state: null, board: null };

const renderers = new Map();

export function onState(name, render, onApply = render) {
  renderers.set(name, { render, onApply });
}

export function redraw(name) {
  renderers.get(name).render();
}

export function applyState(next) {
  store.state = next;
  if (next.board) store.board = next.board;
  for (const { onApply } of renderers.values()) onApply();
}

const VIEWS = { cam: { center: "viewer", right: "navSection", title: "可活动区域" }, board: { center: "boardView", right: "boardContext", title: "看板上下文" } };

export function showView(name) {
  for (const [key, view] of Object.entries(VIEWS)) {
    $(view.center).classList.toggle("hidden", key !== name);
    $(view.right).classList.toggle("hidden", key !== name);
  }
  $("confirmSlot").classList.add("hidden");
  htmlCache.delete($("confirmSlot"));
  $("rightTitle").textContent = VIEWS[name].title;
  // 代理体视图也占用右栏（铭牌、形体信息），打开 / 关闭看板时要跟着显隐。
  redraw("proxy");
}

export function createPoller(tick) {
  let timer = null;
  const stop = () => { clearTimeout(timer); timer = null; };
  const start = () => {
    if (timer) return;
    timer = setTimeout(() => { timer = null; tick(); }, POLL_MS);
  };
  return { start, stop };
}
