// 阶段一 3D 视图：中栏的 three.js 视口（level-view.js，进入时才动态加载）显示出图时导出的代理体，右栏显示选中形体的信息。
// 代理体数据来自 state.proxies；点机位缩略图时 viewer.js 通过 viewHooks.proxy 让视口飞到该机位。
import { $, esc, busy, store, setHtml, viewHooks } from "./core.js";

const AXIS_INDEX = { x: 0, y: 1, z: 2 };
const HINT_NOTE_MS = 3000;
const HEIGHT_TOLERANCE = 0.1;
const HINTS = { orbit: "左键拖动旋转 · 右键拖动平移 · 滚轮缩放 · 点形体查看 · 双击表面设为中心", walk: "WASD 移动 · 拖动转向 · 点表面站过去 · Esc 退出" };
// 键的顺序即统计牌里类别行的顺序。
const ZONES = { walkable: ["--zone-walk", "可行走"], unreachable: ["--zone-unreach", "可站但到不了"], blocked: ["--zone-block", "阻挡"], water: ["--zone-water", "水体"], vista: ["--zone-vista", "远景"], decor: ["--zone-decor", "装饰"] };
const STAND_ZONES = ["walkable", "unreachable", "water"];

let view = null;
let viewPending = null;
let viewError = "";
let visible = false;
let progress = { done: 0, total: 0, failed: 0 };
let nav = "orbit";
let shade = "zones";
let selected = null;       // 选中形体的 owner id
let hoverText = "";
let hintNote = "";         // 操作提示处的临时文字
let hintTimer = null;
let flown = null;          // 最后飞到的机位 id
const clip = { axis: null, value: 0, flip: false };

// ---- 视口回调 ----
const CALLBACKS = {
  onProgress(done, total, failed) {
    progress = { done, total, failed };
    renderEmpty();
    renderHint();
  },
  onPick(id) {
    selected = selected === id ? null : id;
    view.setPicked(selected);
    renderSide();
  },
  onHover(data) {
    hoverText = data ? `${data.no} ${data.name}` : "";
    if (visible)
      $("camMeta").textContent = hoverText;
  },
  onNav(mode) {
    nav = mode;
    renderNav();
    renderHint();
  },
};

// ---- 小工具 ----
function formatMeters(value) { return String(Math.round(value * 10) / 10); }

function segOn(id, key, value) { $(id).querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset[key] === value)); }

function selectedOwner() { return (store.state.proxies?.owners ?? []).find((owner) => owner.id === selected) ?? null; }

// 出错（视口加载失败或网格加载失败）时没有可看的内容。
function isUsable() { return Boolean(store.state.proxies) && !viewError && !progress.failed; }

function zonesByFaces(categories) { return Object.entries(categories ?? {}).sort((a, b) => b[1] - a[1]).map(([key]) => key); }

// 统计牌按“人能不能上去”归类：有可行走面就算可行走，其次是可站但到不了、水体，都没有才取面数最多的类别。
function statZone(categories) { return STAND_ZONES.find((key) => categories?.[key] > 0) ?? zonesByFaces(categories)[0]; }

function zoneSquare(key) { return `<i class="sq" style="background:var(${ZONES[key][0]})"></i>`; }

function showHintNote(text) {
  hintNote = text;
  clearTimeout(hintTimer);
  hintTimer = setTimeout(() => {
    hintNote = "";
    renderHint();
  }, HINT_NOTE_MS);
  renderHint();
}

// three.js 只在第一次需要视口时加载，加载失败不影响工作台其他部分。
function ensureView() {
  if (view || viewError || viewPending)
    return;
  viewPending = import("./level-view.js")
    .then(({ createLevelView }) => {
      view = createLevelView($("proxyCanvas"), CALLBACKS);
      view.setTool("inspect");
      view.setActive(visible);
      view.setNav(nav);
      syncView();
    })
    .catch((error) => { viewError = error.message; })
    .finally(() => {
      viewPending = null;
      renderAll();
    });
}

// ---- 把状态推给视口 ----
function syncView() {
  if (!view)
    return;
  const proxies = store.state.proxies;
  view.setProxies(proxies);
  view.setShading(proxies?.zones ? shade : "clay");
  view.setClip({ ...clip });
  view.setPicked(selected);
  syncMarkers();
}

function syncMarkers() { view.setMarkers({ cameras: store.state.cameras, spawn: store.state.proxies?.spawn ?? null, active: flown }); }

// ---- 操作 ----
function flyToCamera(camera) {
  if (!view || !camera?.position || !camera?.target)
    return;
  view.flyTo(camera.position, camera.target, camera.fovDeg);
  flown = camera.id;
  syncMarkers();
  showHintNote(`已飞到机位「${camera.name}」的视角`);
}

function chooseShade(next) {
  shade = next;
  view?.setShading(store.state.proxies?.zones ? shade : "clay");
  renderDisplay();
}

function chooseNav(next) {
  nav = next;
  view?.setNav(next);
  renderNav();
  renderHint();
  if (next === "walk")
    $("proxyCanvas").querySelector("canvas")?.focus();
}

function chooseClipAxis(axis) {
  clip.axis = axis || null;
  if (clip.axis) {
    const index = AXIS_INDEX[clip.axis];
    const bounds = store.state.proxies?.bounds;
    clip.value = ((bounds?.min?.[index] ?? 0) + (bounds?.max?.[index] ?? 0)) / 2;
  }
  view?.setClip({ ...clip });
  renderDisplay();
}

function flipClip() {
  clip.flip = !clip.flip;
  view?.setClip({ ...clip });
  renderDisplay();
}

function focusSelected() {
  const aabb = selectedOwner()?.aabb;
  if (aabb)
    view?.focusBox(aabb);
}

// ---- 中栏：空态、统计牌、显示选项、导航与提示 ----
function emptyHtml() {
  const proxies = store.state.proxies;
  if (!proxies && !store.state.blender.available)
    return '<div>还没有 3D 数据</div><div class="meta">未找到 Blender：设置 ARTPIPELINE_BLENDER 后重启工作台</div>';
  if (!proxies)
    return `<div>还没有 3D 数据</div><div class="meta">出图时会一并导出代理体</div><button data-render${busy.render ? " disabled" : ""}>${busy.render ? "出图中…" : "出图"}</button>`;
  if (viewError)
    return `<div class="err">${esc(viewError)}</div>`;
  if (progress.failed)
    return '<div>代理体网格加载失败</div><div class="meta">重新出图后再试</div>';
  if (progress.done < progress.total)
    return '<div class="meta">正在加载代理体…</div>';
  return "";
}

function renderEmpty() {
  const html = emptyHtml();
  $("proxyEmpty").classList.toggle("hidden", !html);
  // 载入网格时视口已经能用，提示不挡操作。
  $("proxyEmpty").classList.toggle("level-passive", isUsable() && progress.done < progress.total);
  setHtml($("proxyEmptyBody"), html);
  for (const id of ["proxyStats", "proxyDisplay", "proxyNavBox"]) $(id).classList.toggle("hidden", !isUsable());
}

function statRow(label, count) { return `<div class="stat-row"><span>${label}</span><span>${esc(count)}</span></div>`; }

function renderStats() {
  const proxies = store.state.proxies;
  if (!proxies)
    return;
  const owners = proxies.owners ?? [];
  const forms = owners.filter((owner) => owner.kind === "form").length;
  const instances = owners.filter((owner) => owner.kind === "instance").length;
  const totals = `${statRow("形体", forms)}${instances ? statRow("群落实例", instances) : ""}`;
  // 每个形体 / 实例只计一次（归类见 statZone）；地形不计入。
  const counts = {};
  for (const owner of owners.filter((item) => item.kind !== "terrain")) {
    const key = statZone(owner.categories);
    if (key)
      counts[key] = (counts[key] ?? 0) + 1;
  }
  let zones = "";
  if (proxies.zones)
    zones = Object.keys(ZONES).filter((key) => counts[key]).map((key) => statRow(`${zoneSquare(key)}${ZONES[key][1]}`, counts[key])).join("");
  setHtml($("proxyStats"), `<div class="stat-total">${totals}</div>${zones}`);
}

function renderDisplay() {
  const proxies = store.state.proxies;
  $("proxyShadeSeg").classList.toggle("hidden", !proxies?.zones);
  segOn("proxyShadeSeg", "proxyShade", shade);
  $("proxyClipAxis").value = clip.axis ?? "";
  $("proxyClipValue").classList.toggle("hidden", !clip.axis);
  $("proxyClipFlip").classList.toggle("hidden", !clip.axis);
  $("proxyClipFlip").classList.toggle("on", clip.flip);
  if (!clip.axis)
    return;
  const index = AXIS_INDEX[clip.axis];
  const range = $("proxyClipValue");
  range.min = String(proxies?.bounds?.min?.[index] ?? -100);
  range.max = String(proxies?.bounds?.max?.[index] ?? 100);
  range.value = String(clip.value);
}

function renderNav() { segOn("proxyNavSeg", "proxyNav", nav); }

function renderHint() { $("proxyHint").textContent = hintNote || HINTS[nav]; }

// ---- 右栏：铭牌与形体信息 ----
function plateHtml(owner) {
  if (!owner)
    return '<span class="muted">没有选中形体</span>';
  return `<span class="mono">${esc(owner.no)}</span><span class="mono muted">${esc(owner.kindName)}</span><span class="ellipsis" title="${esc(owner.name)}">${esc(owner.name)}</span>`;
}

function infoRow(label, valueHtml, bad = false) { return `<div class="info-row${bad ? " bad" : ""}"><span>${label}</span>${valueHtml}</div>`; }

function heightNote(owner) {
  const range = owner.expectedHeight;
  if (!range)
    return "";
  if (owner.height < range[0] - HEIGHT_TOLERANCE)
    return `低于预期下限 ${formatMeters(range[0])} 米`;
  if (owner.height > range[1] + HEIGHT_TOLERANCE)
    return `高于预期上限 ${formatMeters(range[1])} 米`;
  return "";
}

function infoHtml(owner) {
  if (!owner)
    return '<div class="meta">在画布里点一个形体，这里显示它的名称、模板和高度。</div>';
  const rows = [infoRow("ID", `<span class="mono ellipsis" title="${esc(owner.id)}">${esc(owner.id)}</span>`)];
  if (owner.role)
    rows.push(infoRow("角色", `<span class="mono">${esc(owner.role)}</span>`));
  if (owner.template)
    rows.push(infoRow("模板", `<span class="ellipsis" title="${esc(owner.template)}">${esc(owner.template)}</span>`));
  if (owner.expectedHeight)
    rows.push(infoRow("预期高度", `<span class="mono">${esc(formatMeters(owner.expectedHeight[0]))} – ${esc(formatMeters(owner.expectedHeight[1]))} 米</span>`));
  const note = heightNote(owner);
  rows.push(infoRow("实际高度", `<span class="mono">${esc(formatMeters(owner.height))} 米</span>`, Boolean(note)));
  if (note)
    rows.push(`<div class="info-note">${esc(note)}</div>`);
  const zones = zonesByFaces(owner.categories).filter((key) => ZONES[key]);
  if (zones.length)
    rows.push(infoRow("分区", `<span>${zones.map((key) => `<span class="zone-tag">${zoneSquare(key)}${ZONES[key][1]}</span>`).join("")}</span>`));
  return `${rows.join("")}<button data-proxy-focus>对准</button>`;
}

function renderSide() {
  const owner = selectedOwner();
  setHtml($("rightPlate"), plateHtml(owner));
  setHtml($("proxyInfo"), infoHtml(owner));
}

function renderAll() {
  if (!visible)
    return;
  renderEmpty();
  renderStats();
  renderDisplay();
  renderNav();
  renderHint();
  renderSide();
  $("camMeta").textContent = hoverText;
}

// ---- 对外 ----
export function renderProxy(isVisible) {
  visible = isVisible;
  $("proxyWrap").classList.toggle("hidden", !visible);
  $("proxyInspector").classList.toggle("hidden", !visible);
  $("rightPlate").classList.toggle("hidden", !visible);
  $("rightTitle").classList.toggle("hidden", visible);
  if (!visible) {
    view?.setActive(false);
    return;
  }
  const proxies = store.state.proxies;
  if (!proxies?.owners?.some((owner) => owner.id === selected))
    selected = null;
  if (proxies)
    ensureView();
  view?.setActive(true);
  syncView();
  renderAll();
}

const PROXY_CLICKS = [
  ["[data-proxy-shade]", (element) => chooseShade(element.dataset.proxyShade)],
  ["[data-proxy-nav]", (element) => chooseNav(element.dataset.proxyNav)],
  ["[data-proxy-home]", () => view?.frameAll()],
  ["#proxyClipFlip", flipClip],
  ["[data-proxy-focus]", focusSelected],
];

function onClick(event) {
  for (const [selector, handle] of PROXY_CLICKS) {
    const element = event.target.closest(selector);
    if (!element)
      continue;
    if (!element.disabled)
      handle(element, event);
    return;
  }
}

function onInput(event) {
  if (event.target.id !== "proxyClipValue")
    return;
  clip.value = Number(event.target.value);
  view?.setClip({ ...clip });
}

function onChange(event) {
  if (event.target.id === "proxyClipAxis")
    chooseClipAxis(event.target.value);
}

export function initProxy() {
  document.addEventListener("click", onClick);
  document.addEventListener("input", onInput);
  document.addEventListener("change", onChange);
  viewHooks.proxy = flyToCamera;
}
