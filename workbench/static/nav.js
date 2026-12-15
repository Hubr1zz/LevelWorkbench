import { $, esc, ui, busy, store, api, act, applyState, redraw } from "./core.js";

const PARAMS = [["maxSlopeDeg", "可站坡度上限", "°", 1], ["stepHeight", "台阶高度", "米", 0.1], ["safeFall", "可下落高度", "米", 0.5], ["jumpDistance", "跳跃距离", "米", 0.5], ["jumpHeight", "跳跃抬升", "米", 0.1]];
const MODE_NAMES = { reach: "可达性模式", stand: "可站立模式" };

// ---- 右栏：可活动区域 ----
function defaultMode() { return store.state.navigation.hasSpawn ? "reach" : "stand"; }

export function currentMode() {
  const mode = ui.mode ?? store.state.renderInfo?.mode ?? defaultMode();
  return mode === "reach" && !store.state.navigation.hasSpawn ? "stand" : mode;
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
  if (!store.state.navigation) return false;
  const saved = draftFrom(store.state.navigation.character);
  const paramsChanged = ui.navDraft && PARAMS.some(([key]) => !sameValue(ui.navDraft[key], saved[key]));
  const baseline = store.state.renderInfo?.mode ?? defaultMode();
  return Boolean(paramsChanged || (ui.mode && ui.mode !== baseline));
}

function navStatus() {
  const canRender = store.state.blender.available;
  if (busy.nav || busy.render) return canRender ? "正在判定并出图…（旧图保留到新图完成）" : "正在保存…";
  if (navDirty()) return `<span style="color:var(--warn)">${canRender ? "参数已改，图还是旧的" : "参数已改，尚未保存"}</span>`;
  if (!canRender) return "未找到 Blender：只能保存参数，不能出图";
  if (store.state.renderInfo?.stale) return '<span style="color:var(--warn)">图早于场景的最新修改</span>';
  if (ui.justRendered) return "当前图与参数一致 · 刚刚更新";
  if (store.state.renderInfo) return "当前图与参数一致";
  return "";
}

function updateNavStatus() {
  $("renderBtn")?.classList.toggle("primary", navDirty());
  if ($("renderState")) $("renderState").innerHTML = navStatus();
}

export function renderNav() {
  const nav = store.state.navigation;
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
  const renderedMode = store.state.renderInfo?.mode;
  panel.innerHTML = `<div class="seg" id="modeSeg" style="margin-bottom:4px"><button data-mode="reach" class="${mode === "reach" ? "on" : ""}"${reachAttrs}>从出生点可达</button><button data-mode="stand" class="${mode === "stand" ? "on" : ""}">只看可站立</button></div>
    <div class="meta">出生点：${esc(nav.spawnLabel ?? "未设置")}</div>
    <div class="params">${params}</div>
    <button id="renderBtn" class="${navDirty() ? "primary" : ""}" style="width:100%"${working ? " disabled" : ""}>${store.state.blender.available ? "保存参数并重新出图" : "保存参数"}</button>
    <div class="meta" id="renderState" style="margin-top:6px">${navStatus()}</div>
    <div class="meta">${renderedMode ? `当前图：${MODE_NAMES[renderedMode]}` : ""}</div>`;
}

function readCharacter() {
  const draft = ui.navDraft ?? draftFrom(store.state.navigation.character);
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
    if (!store.state.blender.available) return;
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
    redraw("viewer");
  }
}
export function updateNavDraft(element) {
  const key = element.dataset?.param;
  if (!key) return;
  ui.navDraft = ui.navDraft ?? draftFrom(store.state.navigation.character);
  ui.navDraft[key] = element.value;
  updateNavStatus();
}

export const CLICKS = [
  ["[data-mode]", (element) => { ui.mode = element.dataset.mode; renderNav(); }],
  ["#renderBtn", (element) => act(element, saveNavigation)],
  ["#navCreate", (element) => act(element, async () => applyState(await api("POST", "/api/navigation", { create: true })))],
];
