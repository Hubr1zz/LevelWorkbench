import { $, esc, ui, busy, store, api, act, applyState, redraw } from "./core.js";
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

export function renderViewer() {
  const hasNav = Boolean(store.state.navigation);
  // 关卡视图：已有落地几何，或场景已到落地阶段（可以固化）时开放。
  const hasLevel = Boolean(store.state.level?.exists) || store.state.scene.stage === "build";
  const hasPaintover = store.state.cameras.some((camera) => camera.paintover);
  if (ui.view === "map" && !hasNav)
    ui.view = "cam";
  if (ui.view === "level" && !hasLevel)
    ui.view = "cam";
  if (!hasNav && ui.layer === "zones")
    ui.layer = "clay";
  if (!hasPaintover && ui.layer === "paintover")
    ui.layer = hasNav ? "zones" : "clay";
  const cameras = store.state.cameras;
  ui.cam = Math.min(ui.cam, Math.max(0, cameras.length - 1));
  const camera = cameras[ui.cam];
  const isMap = ui.view === "map";
  const isLevel = ui.view === "level";
  // 对比时灰模在左，右边是选中的分区或 paintover 图层。
  const compareLayer = ui.layer === "paintover" ? "paintover" : "zones";
  const canCompare = !isMap && (compareLayer === "paintover" || hasNav);
  if (!canCompare)
    ui.compare = false;
  const comparing = ui.compare;
  $("viewSeg").classList.toggle("hidden", !hasNav && !hasLevel);
  $("mapViewBtn").classList.toggle("hidden", !hasNav);
  $("levelViewBtn").classList.toggle("hidden", !hasLevel);
  $("layerSeg").classList.toggle("hidden", isLevel || isMap || (!hasNav && !hasPaintover));
  $("layerSeg").querySelector('[data-layer="zones"]').classList.toggle("hidden", !hasNav);
  $("paintoverLayer").classList.toggle("hidden", !hasPaintover);
  $("compareLabel").classList.toggle("hidden", isLevel || !canCompare);
  $("filmstrip").classList.toggle("hidden", isLevel || isMap);
  $("frameWrap").classList.toggle("hidden", isLevel);
  // 关卡视图的右栏换成区域修改面板（看板打开时右栏归看板，不动）。
  if (!ui.boardId) {
    $("navSection").classList.toggle("hidden", isLevel);
    $("rightTitle").textContent = isLevel ? "区域修改" : "可活动区域";
  }
  $("frame").classList.toggle("map", isMap);
  $("compare").checked = ui.compare;
  $("viewSeg").querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset.view === ui.view));
  $("layerSeg").querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset.layer === ui.layer));
  $("layerSeg").querySelector('[data-layer="clay"]').style.opacity = comparing ? ".4" : "1";
  let cameraText = "没有机位";
  if (camera) cameraText = `${camera.name} · 视场 ${camera.fovDeg}°`;
  // 关卡视图里 camMeta 显示悬停物件，由 level.js 维护。
  if (!isLevel)
    $("camMeta").textContent = isMap ? "正交俯视 · 上方为北 · 只显示最上层表面" : cameraText;
  const showZones = hasNav && (isMap || ui.layer === "zones" || (comparing && compareLayer === "zones"));
  $("legend").classList.toggle("hidden", !hasNav);
  $("legend").style.visibility = showZones ? "visible" : "hidden";

  let urlA = store.state.zoneMap;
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

  const stale = Boolean(store.state.renderInfo?.stale);
  $("staleLine").classList.toggle("hidden", isLevel || !stale);
  const staleButton = $("staleLine").querySelector("button");
  staleButton.classList.toggle("hidden", !store.state.blender.available);
  staleButton.disabled = busy.render;
  staleButton.textContent = busy.render ? "出图中…" : "重新出图";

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
  }
}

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
  ["[data-cam]", (element) => { ui.cam = Number(element.dataset.cam); renderViewer(); }],
  ["[data-view]", (element) => {
    ui.view = element.dataset.view;
    renderViewer();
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
