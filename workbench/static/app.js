// ArtPipeline 工作台前端：读 /api/state 渲染三栏，所有写操作走 API，返回新状态后整体重绘。
// 左栏是本阶段清单（含参考看板入口）；中栏是机位查看，或打开看板后的讨论 / 挑图；右栏是可活动区域，或看板上下文（画面描述、发给 agent 的图、生成简报）。两侧栏可折叠。
// 中栏有 3D（代理体或落地几何）/ 机位图 / 俯视分区三种视图，用页签切换。
import { $, ui, busy, api, store, applyState, onState, toggleSide } from "./core.js";
import { renderTopbar, runValidate, CLICKS as topbarClicks } from "./topbar.js";
import { renderViewer, CLICKS as viewerClicks } from "./viewer.js";
import { renderNav, updateNavDraft, CLICKS as navClicks } from "./nav.js";
import { renderTodo, updateNoteDraft, CLICKS as todoClicks } from "./todo.js";
import { scheduleAssetsPoll, updateAssetDraft, CLICKS as assetsClicks } from "./assets.js";
import { renderBoard, renderOpenBoard, onBoardChange, CLICKS as boardClicks } from "./board.js";
import { CLICKS as pickClicks } from "./pick.js";
import { initLevel, renderLevel } from "./level.js";
import { initProxy, renderProxy } from "./proxy.js";

onState("topbar", renderTopbar);
onState("todo", renderTodo);
onState("viewer", renderViewer);
onState("nav", renderNav);
onState("board", renderBoard, renderOpenBoard);
onState("assetsPoll", scheduleAssetsPoll);
// 3D 视图在 viewer 之后渲染（viewer 决定 ui.view 是否可用）；看板打开时视口停止渲染。
onState("proxy", () => renderProxy(ui.view === "proxy" && !ui.boardId));
onState("level", () => renderLevel(store.state, ui.view === "level" && !ui.boardId));
initProxy();
initLevel();

const CLICK_HANDLERS = [
  ["[data-toggle]", (element) => toggleSide(element.dataset.toggle)],
  ...viewerClicks,
  ...todoClicks,
  ...assetsClicks,
  ...navClicks,
  ...topbarClicks,
  ...boardClicks,
  ...pickClicks,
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
  if (updateNoteDraft(event.target) || updateAssetDraft(event.target))
    return;
  updateNavDraft(event.target);
});

document.addEventListener("keydown", (event) => {
  if (!event.ctrlKey || event.key !== "Enter") return;
  event.preventDefault();
  runValidate();
});

document.addEventListener("change", (event) => {
  if (updateNoteDraft(event.target) || updateAssetDraft(event.target))
    return;
  onBoardChange(event.target);
});

// 拖到放置区以外时不让浏览器直接打开图片。
window.addEventListener("dragover", (event) => event.preventDefault());
window.addEventListener("drop", (event) => event.preventDefault());

// 切回窗口时刷新（agent 可能在外部改了场景文件）；进行中的操作完成后会自己刷新。
window.addEventListener("focus", async () => {
  if (!store.state || busy.validate || busy.render || busy.nav) return;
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
