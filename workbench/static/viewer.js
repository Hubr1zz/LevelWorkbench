import { $, esc, ui, busy, store, api, act, applyState, redraw, viewHooks } from "./core.js";
import { currentMode } from "./nav.js";

// ---- 中栏：机位与俯视 ----
function setImage(img, url) {
  if (url && img.getAttribute("src") !== url) img.src = url;
}

function frameEmptyHtml(camera) {
  if (ui.view === "cam" && ui.layer === "paintover" && camera?.clay)
    return '<div>这个机位还没有 paintover</div><div class="meta">在左栏“机位 Paintover”里选定</div>';
  if (!store.state.blender.available) return '<div>还没有出图</div><div class="meta">未找到 Blender：设置 ARTPIPELINE_BLENDER 后重启工作台</div>';
  return `<div>还没有出图</div><button data-render${busy.render ? " disabled" : ""}>${busy.render ? "出图中…" : "出图"}</button>`;
}

function mapText(isMap, slice) {
  if (!isMap)
    return null;
  if (slice)
    return `正交俯视 · 上方为北 · 只显示高度 ${slice.zMin} ~ ${slice.zMax} 米之间的表面`;
  return "正交俯视 · 上方为北 · 只显示最上层表面";
}

const RENDER_MODES = { reach: "可达性", stand: "可站立" };

// 页签行右端的出图铭牌：图按哪种模式出、是否早于场景修改；落地几何视图里不显示。
function renderPlate() {
  const info = store.state.renderInfo;
  const plate = $("staleLine");
  plate.classList.toggle("hidden", !info || ui.view === "level");
  if (!info || ui.view === "level")
    return;
  $("renderMode").textContent = store.state.navigation ? (RENDER_MODES[info.mode] ?? "") : "仅灰模";
  $("renderFresh").textContent = info.stale ? "早于场景修改" : "与场景一致";
  plate.classList.toggle("plate-bad", Boolean(info.stale));
  const button = plate.querySelector("button");
  button.classList.toggle("hidden", !(info.stale && store.state.blender.available));
  button.disabled = busy.render;
  button.textContent = busy.render ? "出图中…" : "重新出图";
}

export function renderViewer() {
  const hasNav = Boolean(store.state.navigation);
  const stage = store.state.scene.stage;
  // 落地几何：已有，或场景已到落地阶段（可以固化）时开放；代理体：落地阶段之前，或导出过时开放。
  const hasLevel = Boolean(store.state.level?.exists) || stage === "build";
  const hasProxy = stage !== "build" || Boolean(store.state.proxies);
  const hasPaintover = store.state.cameras.some((camera) => camera.paintover);
  // "space" 只表示 3D：落地阶段优先看落地几何，其余优先看代理体。
  function spaceView() {
    if (stage === "build" && hasLevel)
      return "level";
    return hasProxy ? "proxy" : "level";
  }
  if (ui.view === "space")
    ui.view = spaceView();
  if ((ui.view === "level" && !hasLevel) || (ui.view === "proxy" && !hasProxy))
    ui.view = spaceView();
  if (ui.view === "map" && !hasNav)
    ui.view = "cam";
  if (!hasNav && ui.layer === "zones")
    ui.layer = "clay";
  if (!hasPaintover && ui.layer === "paintover")
    ui.layer = hasNav ? "zones" : "clay";
  const cameras = store.state.cameras;
  ui.cam = Math.min(ui.cam, Math.max(0, cameras.length - 1));
  const camera = cameras[ui.cam];
  const isMap = ui.view === "map";
  const is3d = ui.view === "proxy" || ui.view === "level";
  // 对比时灰模在左，右边是选中的分区或 paintover 图层。
  const compareLayer = ui.layer === "paintover" ? "paintover" : "zones";
  const canCompare = !isMap && (compareLayer === "paintover" || hasNav);
  if (!canCompare)
    ui.compare = false;
  const comparing = ui.compare;
  $("mapViewBtn").classList.toggle("hidden", !hasNav);
  $("viewSeg").querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset.view === ui.view));
  $("spaceViewBtn").classList.toggle("on", is3d);
  // 两种 3D 内容都有时才显示来源切换。
  document.querySelectorAll(".source-seg").forEach((seg) => {
    seg.classList.toggle("hidden", !(hasLevel && hasProxy));
    seg.querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset.view === ui.view));
  });
  $("layerSeg").classList.toggle("hidden", is3d || isMap || (!hasNav && !hasPaintover));
  $("layerSeg").querySelector('[data-layer="zones"]').classList.toggle("hidden", !hasNav);
  $("paintoverLayer").classList.toggle("hidden", !hasPaintover);
  $("compareLabel").classList.toggle("hidden", is3d || !canCompare);
  $("filmstrip").classList.toggle("hidden", isMap);
  $("frameWrap").classList.toggle("hidden", is3d);
  // 落地几何视图的右栏换成区域修改面板（看板打开时右栏归看板，不动）。
  if (!ui.boardId) {
    $("navSection").classList.toggle("hidden", ui.view === "level");
    $("rightTitle").textContent = ui.view === "level" ? "区域修改" : "可活动区域";
  }
  // 俯视分区可以按高度分层看：多层结构里下层会被上层挡住。
  const slices = store.state.zoneSlices ?? [];
  if (ui.slice >= slices.length)
    ui.slice = -1;
  const slice = isMap ? slices[ui.slice] : undefined;
  $("sliceLabel").classList.toggle("hidden", !isMap || !slices.length);
  $("sliceSelect").innerHTML = `<option value="-1">全高</option>${slices.map((item, index) => `<option value="${index}">${item.zMin} ~ ${item.zMax} 米</option>`).join("")}`;
  $("sliceSelect").value = String(ui.slice);
  $("frame").classList.toggle("map", isMap);
  $("compare").checked = ui.compare;
  $("layerSeg").querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset.layer === ui.layer));
  $("layerSeg").querySelector('[data-layer="clay"]').style.opacity = comparing ? ".4" : "1";
  let cameraText = "没有机位";
  if (camera) cameraText = `${camera.name} · 视场 ${camera.fovDeg}°`;
  // 3D 视图里 camMeta 显示悬停物件，由 level.js / proxy.js 维护。
  if (!is3d)
    $("camMeta").textContent = mapText(isMap, slice) ?? cameraText;
  const showZones = hasNav && (isMap || ui.layer === "zones" || (comparing && compareLayer === "zones"));
  $("legend").classList.toggle("hidden", !hasNav);
  $("legend").style.visibility = showZones ? "visible" : "hidden";

  let urlA = slice ? slice.url : store.state.zoneMap;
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

  renderPlate();

  $("filmstrip").innerHTML = cameras.map((item, index) => {
    const url = item[ui.layer] ?? item.clay;
    const picture = url ? `<img src="${esc(url)}" alt="">` : '<div class="shot-empty"></div>';
    return `<button class="shot ${index === ui.cam ? "on" : ""}" data-cam="${index}">${picture}<span>${esc(item.name)}</span></button>`;
  }).join("");
}

export async function render() {
  if (busy.render) return;
  busy.render = true;
  ui.justRendered = false;
  renderViewer();
  redraw("nav");
  redraw("proxy");
  try {
    const body = store.state.navigation ? { mode: currentMode() } : {};
    const next = await api("POST", "/api/render", body);
    ui.mode = null;
    ui.justRendered = true;
    applyState(next);
  } finally {
    busy.render = false;
    renderViewer();
    redraw("nav");
    redraw("proxy");
  }
}

$("sliceSelect").addEventListener("change", (event) => {
  ui.slice = Number(event.target.value);
  renderViewer();
});
$("compare").addEventListener("change", (event) => {
  ui.compare = event.target.checked;
  renderViewer();
});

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

export const CLICKS = [
  ["[data-cam]", (element) => {
    ui.cam = Number(element.dataset.cam);
    renderViewer();
    const camera = store.state.cameras[ui.cam];
    if (ui.view === "proxy")
      viewHooks.proxy?.(camera);
    else if (ui.view === "level")
      viewHooks.level?.(camera);
  }],
  ["[data-view]", (element) => {
    ui.view = element.dataset.view;
    renderViewer();
    redraw("proxy");
    redraw("level");
  }],
  ["[data-layer]", (element) => {
    // 对比时左边固定是灰模，只能切换右边对比的图层。
    if (ui.compare && element.dataset.layer === "clay")
      return;
    ui.layer = element.dataset.layer;
    renderViewer();
  }],
  ["[data-render]", (element) => act(element, render)],
];
