// 关卡视图：中栏的 3D 视口（level-view.js，进入时才动态加载 three.js）加右栏的“区域修改”面板。
// 选区模式：快速选取一批模型（拖选框选中接触的模型，再点选增减）→ 预览可改 / 上下文 → 写一句描述交给 agent。打开某个修改后：看进度、处理扩选申请、对比前后与告警，决定接受或丢弃。
import { $, esc, api, act, setHtml, store, applyState, createPoller, viewHooks } from "./core.js";

const PREVIEW_MS = 100;
const TICK_MS = 1000;
const MAX_LAYERS = 64;
const AXIS_INDEX = { x: 0, y: 1, z: 2 };
const NO_CHANGES = [];
const STATUS = { draft: ["已取出", "info"], running: ["修改中", "info"], "needs-unlock": ["申请扩选", "warn"], review: ["待确认", "warn"], accepted: ["已接受", "ok"], rejected: ["已丢弃", ""], failed: ["失败", "danger"], undone: ["已撤销", ""] };
const PHASES = { export: "导出区域包", agent: "agent 修改中", merge: "合并校验", geometry: "几何检查", render: "出对比图" };
const PENDING = ["draft", "running", "needs-unlock"];
const TOOL_MISSING = { agent: "未找到 Codex：用 --codex 或环境变量 ARTPIPELINE_CODEX 指定后重启工作台", blender: "未找到 Blender：设置 ARTPIPELINE_BLENDER 后重启工作台" };
const HINTS = { browse: "左键拖动旋转 · 右键拖动平移 · 滚轮缩放 · 双击表面设为中心", selectEmpty: "点物件选中它 · Shift+点表面放置选框", selectBox: "拖方块调大小 · 拖箭头移动 · 点物件加选或去掉 · Esc 清除", selectPicked: "点物件加选或去掉 · Shift+点表面放置选框 · Esc 清除", cell: "点地形选它所在的格子，再点一次取消", walk: "WASD 移动 · 拖动转向 · 点表面站过去 · Esc 退出" };
const LEGEND = { editable: ["--level-editable", "可改"], context: ["--level-context", "上下文"], rest: ["--level-rest", "不受影响"], changed: ["--level-changed", "本次改动"], warning: ["--danger", "告警位置"], unlock: ["--warn", "申请加入选取"], cellCoarse: ["--level-rest", "未生成"], cellGenerated: ["--ok", "已生成"], cellActive: ["--accent", "进行中"], cellSelected: ["--text-1", "已选"] };
const CELL_LEGEND = ["cellCoarse", "cellGenerated", "cellActive", "cellSelected"];
// 分块生成
const CELL_ASK = { title: "补充要求（可不填）", placeholder: "对这批生成的额外要求，例如：杯缘做得更薄、更不规则" };
const CELL_INTRO = "把粗层逐格替换成正式模型，每格运行一次 agent。在视口里点地形来选它所在的格子，可以选多格。结构物件不分格，按状态画出线框，在「选取」里选中单个结构生成。";
const CELL_STRUCTURE = "结构物件不属于格子：用「选取」选中它单独生成";
const STRUCTURE_STATUS = { coarse: ["未生成", ""], generated: ["已生成", "ok"], active: ["进行中", "info"] };
const HINT_NOTE_MS = 3000;
const CONFIRM_OVER = 4;
const PARALLEL_OPTIONS = [1, 2, 3];
const DONE_STATES = ["accepted", "rejected", "skipped"];
const ITEM_STATUS = { pending: ["排队中", ""], blocked: ["等相邻范围确认", "warn"], running: ["生成中", "info"], review: ["待确认", "warn"], accepted: ["已接受", "ok"], rejected: ["已丢弃", ""], failed: ["失败", "danger"], skipped: ["已跳过", ""] };
const BATCH_NOTES = { stopping: "正在停止：运行中的条目结束后不再开始新的。", waiting: "剩下的条目和待确认的修改范围相邻，确认后会继续。" };

let level = null;          // GET /api/level 的结果
let levelError = "";       // 读取 /api/level 失败
let loading = false;
let visible = false;
let view = null;
let viewPending = null;
let viewError = "";
let progress = { done: 0, total: 0, failed: 0 };
let tool = "browse";
let nav = "orbit";
let layerIndex = -1;
let selection = null;      // {box, selected}：box 为放置的选框（可为 null）；selected 为点选后的物件 ID 列表，null 表示按选框选取（以预览结果为准）
let preview = null;        // 最后一次采用的 /api/level/preview 结果
let previewError = "";
let previewSeq = 0;
let previewTimer = null;
let edit = null;           // 打开的修改（EditDetail）
let side = "after";
let tint = true;
let hoverText = "";
let unchecked = new Set(); // 扩选申请里取消勾选的物件
let elapsedTimer = null;
let logLength = 0;
let returnTool = "browse"; // 关闭修改后回到的工具：从「格子」打开的回到格子，便于逐格审阅
let autoAccept = false;
let parallel = 1;
let confirming = null;     // 等待二次确认的生成："selected" | "all"
let hiddenBatch = null;    // 已收起的批次（startedAt）
let hintNote = "";         // 操作提示处的临时文字
let hintTimer = null;
let askDefaults = null;    // 描述框原本的小节标题与 placeholder
const selectedCells = new Set(); // 选中格子的 key（"i_j_k"）
const clip = { axis: null, value: 0, flip: false };
const foldOpen = {};       // 折叠块的展开状态，重绘不丢
const poller = createPoller(poll);
let bridgeCursor = 0;
let connected = false;
let pendingSelection = null;
let historyPreview = null;

async function launchBlender() {
  const state = await api("POST", "/api/bridge/launch", {});
  $("bridgeStatus").textContent = state.connected ? "已连接" : "等待插件连接…";
}

function sendSelection(type, ids) {
  if (connected)
    api("POST", "/api/bridge/events", { type, payload: { ids } }).catch(error => { $("bridgeStatus").textContent = error.message; });
}

async function bridgePoll() {
  try {
    if (!visible || !level?.exists)
      return;
    const data = await api("GET", `/api/bridge/events?after=${bridgeCursor}`);
    const refresh = (data.reset && bridgeCursor) || data.events.some(event => event.origin === "server");
    bridgeCursor = data.cursor;
    connected = data.connected;
    $("bridgeStatus").textContent = connected ? "已连接" : "未连接";
    if (refresh)
      await refreshLevel();
    for (const event of data.events) {
      if (event.origin !== "blender")
        continue;
      const ids = event.payload.ids;
      if (event.type === "focus" && ids.length)
        view?.focusBox(unionBox(ids.map(aabbOf)));
      if (event.type !== "selection" || edit || tool === "cell")
        continue;
      dropSelection();
      if (ids.length) {
        selection = { box: null, selected: ids };
        pendingSelection = JSON.stringify(ids);
        requestPreview(true);
      }
      chooseTool("select");
    }
  } catch (error) {
    $("bridgeStatus").textContent = error.message;
  } finally {
    setTimeout(bridgePoll, connected ? 450 : 1500);
  }
}

// ---- 视口回调 ----
const CALLBACKS = {
  onProgress(done, total, failed) {
    progress = { done, total, failed };
    renderEmpty();
    renderHint();
  },
  // 拖选框：选中集合回到“与选框接触的模型”，之前的点选增减作废。
  onBoxChange(box, final) {
    if (edit)
      return;
    selection = { box, selected: null };
    renderPanel();
    renderHint();
    renderLegend();
    requestPreview(final);
  },
  onSelect(id) {
    if (!edit)
      toggleSelected(id);
  },
  onCell(id) {
    if (edit || !cellsOf().length)
      return;
    const cell = cellsOf().find((entry) => (entry.objects ?? []).includes(id));
    if (!cell) {
      showHintNote(CELL_STRUCTURE);
      return;
    }
    const key = cellKey(cell.cell);
    if (selectedCells.has(key))
      selectedCells.delete(key);
    else
      selectedCells.add(key);
    if (confirming === "selected")
      confirming = null;
    syncView();
    renderPanel();
  },
  onHover(object) {
    hoverText = object ? hoverLabel(object) : "";
    if (visible)
      $("camMeta").textContent = hoverText;
  },
  onNav(mode) {
    nav = mode;
    renderToolbar();
    renderHint();
  },
};

// ---- 小工具 ----
function formatNumber(value) { return String(Math.round(value * 10) / 10); }

function dims(box, separator = " × ") { return `${[0, 1, 2].map((axis) => formatNumber(box.max[axis] - box.min[axis])).join(separator)} 米`; }

function hoverLabel(object) {
  const parts = [object.name ?? object.id, object.nav ?? "—"];
  if (object.aabb)
    parts.push(dims(object.aabb, "×"));
  return parts.join(" · ");
}

function formatTime(iso) {
  if (!iso)
    return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime()))
    return String(iso);
  const pad = (value) => String(value).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function isReady() { return Boolean(level?.exists && !level.error && view); }

function objectById(id) {
  const object = (level?.objects ?? []).find((item) => item.id === id);
  if (object)
    return object;
  const change = (edit?.changes ?? []).find((item) => item.id === id);
  return change?.after ?? change?.before ?? null;
}

function objectName(id) { return objectById(id)?.name ?? id ?? ""; }

function selectionSummary(box, selected) {
  const parts = [`选取 ${selected?.length ?? 0} 个模型`];
  if (box?.min && box?.max)
    parts.push(`选框 ${dims(box)}`);
  return parts.join(" · ");
}

// 多个盒子的外接盒；没有时为 null。
function unionBox(boxes) {
  const valid = boxes.filter((box) => box?.min && box?.max);
  if (!valid.length)
    return null;
  return { min: [0, 1, 2].map((axis) => Math.min(...valid.map((box) => box.min[axis]))), max: [0, 1, 2].map((axis) => Math.max(...valid.map((box) => box.max[axis]))) };
}

function statusChip(status) {
  const [text, kind] = STATUS[status] ?? [status ?? "", ""];
  return `<span class="chip ${kind}">${esc(text)}</span>`;
}

function segOn(id, key, value) { $(id).querySelectorAll("button").forEach((button) => button.classList.toggle("on", button.dataset[key] === value)); }

function warningPoints() { return (edit?.checks?.warnings ?? []).flatMap((entry) => entry.points ?? []); }

// 按格高分层：从网格原点起每 cellSize[2] 米一层，覆盖关卡范围。
function layers() {
  const height = level?.grid?.cellSize?.[2];
  const bounds = level?.bounds;
  if (!(height > 0) || !bounds?.min || !bounds?.max)
    return [];
  const origin = level.grid.origin?.[2] ?? 0;
  const first = Math.floor((bounds.min[2] - origin) / height);
  const last = Math.ceil((bounds.max[2] - origin) / height);
  const result = [];
  for (let index = first; index < last && result.length < MAX_LAYERS; index += 1)
    result.push({ min: origin + index * height, max: origin + (index + 1) * height });
  return result;
}

function currentLayer() { return layers()[layerIndex] ?? null; }

// ---- 格子 ----
function cellsOf() { return level?.cells ?? []; }

function cellKey(cell) { return (cell ?? []).join("_"); }

function cellLabel(cell) { return `格 ${(cell ?? []).join("·")}`; }

function chosenCells() { return cellsOf().filter((cell) => selectedCells.has(cellKey(cell.cell))); }

function generatableCells() { return chosenCells().filter((cell) => cell.status !== "active"); }

function cellCounts() { return statusCounts(cellsOf()); }

// 关卡刷新后丢掉已不存在的格子。
function pruneCells() {
  const keys = new Set(cellsOf().map((cell) => cellKey(cell.cell)));
  for (const key of selectedCells) {
    if (!keys.has(key))
      selectedCells.delete(key);
  }
}

function cellIdentities() {
  const ids = chosenCells().flatMap((cell) => cell.objects ?? []);
  if (!ids.length)
    return null;
  return Object.fromEntries(ids.map((id) => [id, "editable"]));
}

// ---- 结构（不分格的物件，只列来源为形体的）----
function structuresOf() { return level?.structures ?? []; }

function structureEntry(id) { return structuresOf().find((entry) => entry.id === id) ?? null; }

function statusCounts(entries) {
  const counts = { coarse: 0, generated: 0, active: 0 };
  for (const entry of entries) {
    if (entry.status in counts)
      counts[entry.status] += 1;
    else
      counts.coarse += 1;
  }
  return counts;
}

function structureChip(status) {
  const [text, kind] = STRUCTURE_STATUS[status] ?? STRUCTURE_STATUS.coarse;
  return `<span class="chip ${kind}">${esc(text)}</span>`;
}

// 结构线框与格子线框同一套状态色，格子工具下一起画出。
function structureFrames() { return structuresOf().map((entry) => ({ cell: null, box: aabbOf(entry.id), status: entry.status })).filter((entry) => entry.box); }

function isGenerate(record) { return (record?.kind ?? "edit") === "generate"; }

// 修改选中的物件：记录里有 selected 用它，否则按身份里的可改物件推出。
function editSelected(record) {
  if (Array.isArray(record?.selected))
    return record.selected;
  if (!record?.identities)
    return null;
  return Object.keys(record.identities).filter((id) => record.identities[id] === "editable");
}

// 结构生成的对象：记录里的 selected；没有时从批次条目里找。
function generateStructureOf(record) {
  const selected = editSelected(record);
  if (selected?.length)
    return selected[0];
  return (level?.batch?.items ?? []).find((item) => item.editId === record.id)?.structure ?? null;
}

function generateLabel(record) {
  if (Array.isArray(record.cell))
    return `生成 · ${cellLabel(record.cell)}`;
  const structure = generateStructureOf(record);
  if (!structure)
    return "生成";
  return `生成 · ${objectName(structure)}`;
}

function generateReady() { return Boolean(level?.tools?.agent && level?.tools?.blender && !level?.batch?.running); }

function showHintNote(text) {
  hintNote = text;
  clearTimeout(hintTimer);
  hintTimer = setTimeout(() => {
    hintNote = "";
    renderHint();
  }, HINT_NOTE_MS);
  renderHint();
}

// ---- 数据 ----
async function refreshLevel() {
  if (loading)
    return;
  loading = true;
  try {
    const next = await api("GET", "/api/level");
    const detail = edit ? await api("GET", `/api/level/edits/${encodeURIComponent(edit.id)}`) : null;
    levelError = "";
    applyLevel(next);
    // 请求期间用户可能已经关掉或换了修改，只更新仍然打开的那个。
    if (detail && detail.id === edit?.id)
      setEdit(detail);
  } catch (error) {
    if (level)
      $("runErr").textContent = error.message;
    else
      levelError = `无法读取关卡：${error.message}`;
  } finally {
    loading = false;
  }
  syncView();
  renderAll();
  schedulePoll();
}

function applyLevel(next) {
  level = next ?? { exists: false };
  if (level.exists && !level.error) {
    ensureView();
    view?.setLevel(level);
  }
  if (layerIndex >= layers().length)
    layerIndex = -1;
  pruneCells();
  // 落地几何有无变了（例如刚固化完）：刷新整体状态，视图切换按钮跟着变。
  if (store.state?.level && Boolean(store.state.level.exists) !== Boolean(level.exists))
    refreshState();
}

async function refreshState() {
  try {
    applyState(await api("GET", "/api/state"));
  } catch (error) {
    $("runErr").textContent = error.message;
  }
}

// three.js 只在第一次需要视口时加载，加载失败不影响工作台其他部分。
function ensureView() {
  if (view || viewError || viewPending)
    return;
  viewPending = import("./level-view.js")
    .then(({ createLevelView }) => {
      view = createLevelView($("levelCanvas"), CALLBACKS);
      view.setActive(visible);
      view.setTool(tool);
      view.setClip({ ...clip });
      view.setLayer(currentLayer());
      if (level?.exists && !level.error)
        view.setLevel(level);
      syncView();
    })
    .catch((error) => { viewError = error.message; })
    .finally(() => {
      viewPending = null;
      renderAll();
    });
}

function setEdit(detail, opening = false) {
  if (detail.id === edit?.id && detail.sessionRevision < edit.sessionRevision)
    return;
  if (opening || detail.id !== edit?.id || detail.sessionRevision !== edit?.sessionRevision)
    historyPreview = null;
  if (opening || detail.id !== edit?.id) {
    unchecked = new Set();
    side = "after";
    logLength = 0;
    returnTool = tool === "cell" ? "cell" : "browse";
    tool = "browse";
    view?.setTool(tool);
  }
  edit = detail;
}

function applyResult(result) {
  if (result.level)
    applyLevel(result.level);
  if (result.edit) {
    const opening = result.edit.id !== edit?.id;
    setEdit(result.edit, opening);
    if (opening)
      view?.focusBox(editFocusBox(edit));
  }
  syncView();
  renderAll();
  schedulePoll();
}

// ---- 选区与预览 ----
// 请求体：{box, selected?}；selected 为 null 时不发，由服务端按选框选取。
function selectionBody() {
  const body = { box: selection.box ?? null };
  if (selection.selected)
    body.selected = selection.selected;
  return body;
}

function selectedIds() { return selection?.selected ?? preview?.selected ?? []; }

// 当前选取恰好是一个结构物件时返回它（可单独生成）。
function selectedStructure() {
  const ids = selectedIds();
  if (ids.length !== 1)
    return null;
  const object = objectById(ids[0]);
  if (!object || (object.layer ?? "structure") !== "structure")
    return null;
  return object;
}

// 点选增减：先在本地改身份让视口立即响应，再按 {box, selected} 重新预览。选中为空且没有选框时等于清除选取。
function toggleSelected(id) {
  const current = selectedIds();
  const adding = !current.includes(id);
  const next = adding ? [...current, id] : current.filter((item) => item !== id);
  const box = selection?.box ?? null;
  if (!next.length && !box) {
    clearSelection();
    return;
  }
  selection = { box, selected: next };
  preview = { ...(preview ?? {}), identities: { ...(preview?.identities ?? {}), [id]: adding ? "editable" : "context" } };
  syncView();
  renderPanel();
  renderHint();
  renderLegend();
  requestPreview(true);
}

function editFocusBox(record) { return record.box ?? unionBox((editSelected(record) ?? []).map(aabbOf)); }

// 拖动中节流到约 100ms 一次，只采用最后一次请求的结果；松手必发一次。
function requestPreview(final) {
  if (final) {
    clearTimeout(previewTimer);
    previewTimer = null;
    sendPreview();
    return;
  }
  if (previewTimer)
    return;
  previewTimer = setTimeout(() => {
    previewTimer = null;
    sendPreview();
  }, PREVIEW_MS);
}

async function sendPreview() {
  if (!selection || edit)
    return;
  const seq = ++previewSeq;
  let result = null;
  let message = "";
  try {
    result = await api("POST", "/api/level/preview", selectionBody());
  } catch (error) {
    message = error.message;
  }
  if (seq !== previewSeq || !selection || edit)
    return;
  preview = result;
  if (result && JSON.stringify(result.selected) !== pendingSelection)
    sendSelection("selection", result.selected);
  pendingSelection = null;
  previewError = result?.error ?? message;
  if (view)
    syncSelectionView();
  renderPanel();
  renderLegend();
}

function dropSelection() {
  selection = null;
  preview = null;
  previewError = "";
  previewSeq += 1;
  clearTimeout(previewTimer);
  previewTimer = null;
}

// Esc 或「清除选取」：去掉选取，全部物件恢复不透明。
function clearSelection() {
  sendSelection("selection", []);
  dropSelection();
  syncView();
  renderAll();
}

function applyRangeInput() {
  if (!selection?.box)
    return;
  const next = { min: [...selection.box.min], max: [...selection.box.max] };
  for (const input of document.querySelectorAll("[data-level-range]")) {
    const [end, axis] = input.dataset.levelRange.split(".");
    const value = Number(input.value);
    if (input.value === "" || !Number.isFinite(value))
      return;
    next[end][Number(axis)] = value;
  }
  selection = { box: next, selected: null };
  view?.setBox(next, { editable: true });
  renderPanel();
  requestPreview(true);
}

// ---- 把状态推给视口 ----
function syncView() {
  if (!view)
    return;
  const cellMode = tool === "cell" && !edit;
  view.setCells(cellMode ? [...cellsOf(), ...structureFrames()] : null, [...selectedCells]);
  if (edit) {
    syncEditView();
    return;
  }
  view.setChanges(null);
  view.setMarks({ locks: activeLocks() });
  view.setBox(selection?.box ?? null, { editable: true });
  if (cellMode) {
    view.setAllowed(null);
    view.setIdentities(cellIdentities());
    return;
  }
  syncSelectionView();
}

// 快速选取：选中的正常显示，其余半透明；画出允许范围。还没有预览结果时不虚化。
function syncSelectionView() {
  view.setAllowed(selection ? preview?.allowed ?? null : null);
  view.setIdentities(selection ? preview?.identities ?? null : null, { fade: true });
}

function syncEditView() {
  view.setBox(edit.box ?? null, { editable: false });
  view.setAllowed(null);
  view.setIdentities(PENDING.includes(edit.status) ? edit.identities ?? null : null);
  if (edit.comparable || historyPreview)
    view.setChanges(historyPreview?.changes ?? edit.changes ?? NO_CHANGES, { applied: edit.status === "accepted", side, tint });
  else
    view.setChanges(null);
  view.setMarks(editMarks());
}

function activeLocks() {
  return (level?.edits ?? []).filter(item => PENDING.includes(item.status) || item.status === "review");
}

function editMarks() {
  const marks = { points: [], objects: [], boxes: [], locks: activeLocks() };
  if (edit.status === "needs-unlock") {
    for (const request of edit.unlockRequests ?? []) {
      marks.objects.push(request.id);
      if (request.writeBox)
        marks.boxes.push(request.writeBox);
    }
  }
  if (!edit.comparable)
    return marks;
  for (const entry of (historyPreview ?? edit).checks?.warnings ?? []) {
    marks.points.push(...(entry.points ?? []));
    if (entry.target && objectById(entry.target))
      marks.objects.push(entry.target);
  }
  return marks;
}

// ---- 操作 ----
async function bootstrap() {
  applyLevel(await api("POST", "/api/level/bootstrap"));
  syncView();
  renderAll();
  schedulePoll();
}

async function startEdit(agent) {
  const prompt = $("levelPrompt").value.trim();
  const session = agent ? { conversational: true, requestId: crypto.randomUUID(), expectedLevelRevision: level.version, view: view?.viewpoint() } : {};
  const result = await api("POST", "/api/level/edits", { ...selectionBody(), prompt, agent, ...session });
  dropSelection();
  $("levelPrompt").value = "";
  applyResult(result);
}

async function openEdit(id) {
  const detail = await api("GET", `/api/level/edits/${encodeURIComponent(id)}`);
  setEdit(detail, true);
  view?.focusBox(editFocusBox(edit));
  syncView();
  renderAll();
  schedulePoll();
}

function closeEdit() {
  edit = null;
  historyPreview = null;
  tool = returnTool;
  view?.setTool(tool);
  syncView();
  renderAll();
}

function opBody(op, turnId) {
  if (edit.conversational) {
    const body = { requestId: crypto.randomUUID(), expectedSessionRevision: edit.sessionRevision, parentTurnId: edit.head, turnId };
    if (op === "turns") {
      body.prompt = $("turnPrompt").value.trim();
      body.view = view?.viewpoint();
    }
    if (op === "unlock")
      body.ids = unlockIds();
    return body;
  }
  if (op === "run")
    return { agent: true };
  if (op === "unlock")
    return { ids: unlockIds() };
  return {};
}

async function runOp(op, turnId) {
  const id = edit.id;
  const result = await api("POST", `/api/level/edits/${encodeURIComponent(id)}/${op}`, opBody(op, turnId));
  if (edit?.id === id)
    applyResult(result);
}

async function showTurn(turnId) {
  const current = edit;
  const candidate = turnId ? await api("GET", `/api/level/edits/${current.id}/turns/${turnId}/candidate`) : null;
  if (current !== edit)
    return;
  historyPreview = candidate && { ...candidate, turnId };
  side = "after";
  syncView();
  renderAll();
}

function unlockIds() { return (edit?.unlockRequests ?? []).map((request) => request.id).filter((id) => !unchecked.has(id)); }

// 用同一选区重试：回到选取工具，选框、选中的物件、描述都取自这个修改。
function retryEdit() {
  const source = edit;
  const selected = editSelected(source);
  edit = null;
  dropSelection();
  tool = "select";
  if (source.box || selected?.length)
    selection = { box: source.box ?? null, selected };
  $("levelPrompt").value = source.prompt ?? "";
  view?.setTool(tool);
  syncView();
  renderAll();
  if (selection)
    requestPreview(true);
}

// 重新生成：回到选区模式；格子生成切到格子工具并只选中该格，结构生成切到选取工具并只选中该结构。
function regenerateEdit() {
  const source = edit;
  const structure = generateStructureOf(source);
  edit = null;
  dropSelection();
  confirming = null;
  $("levelPrompt").value = source.prompt ?? "";
  if (Array.isArray(source.cell)) {
    tool = "cell";
    selectedCells.clear();
    selectedCells.add(cellKey(source.cell));
  } else {
    tool = "select";
    if (structure)
      selection = { box: null, selected: [structure] };
  }
  view?.setTool(tool);
  syncView();
  renderAll();
  if (selection)
    requestPreview(true);
}

// ---- 分块生成 ----
function generateBody(units) { return { ...units, prompt: $("levelPrompt").value.trim(), autoAccept, parallel }; }

function applyGenerated(result) {
  confirming = null;
  $("levelPrompt").value = "";
  applyLevel(result);
  syncView();
  renderAll();
  schedulePoll();
}

// 「生成全部」（未生成的格子与结构）与超过 CONFIRM_OVER 格的「生成所选」先在原位要求二次确认。
function askGenerate(which) {
  if (which === "all" || generatableCells().length > CONFIRM_OVER) {
    confirming = which;
    renderAsk();
    return;
  }
  return generateCells(which);
}

// 全部：cells 与 structures 都不指定，服务端取全部未生成的格子与结构；所选：只生成选中的格子。
async function generateCells(which) {
  const units = which === "all" ? { cells: null } : { cells: generatableCells().map((cell) => cell.cell), structures: [] };
  const result = await api("POST", "/api/level/generate", generateBody(units));
  selectedCells.clear();
  applyGenerated(result);
}

function cancelGenerate() {
  confirming = null;
  renderAsk();
}

// 单独生成选中的结构；成功后切到格子工具看批次进度。
async function generateStructure() {
  const structure = selectedStructure();
  if (!structure)
    return;
  const result = await api("POST", "/api/level/generate", { cells: [], structures: [structure.id], prompt: $("levelPrompt").value.trim(), autoAccept: false, parallel: 1 });
  dropSelection();
  tool = "cell";
  view?.setTool(tool);
  applyGenerated(result);
}

async function stopBatch() {
  applyLevel(await api("POST", "/api/level/generate/stop"));
  syncView();
  renderAll();
  schedulePoll();
}

function hideBatch() {
  hiddenBatch = level?.batch?.startedAt ?? null;
  renderPanel();
}

// 结构列表里点一项：切到选取工具，只选中这个结构并对准它。
function chooseStructure(id) {
  dropSelection();
  confirming = null;
  tool = "select";
  selection = { box: null, selected: [id] };
  view?.setTool(tool);
  view?.focusBox(aabbOf(id));
  syncView();
  renderAll();
  requestPreview(true);
}

function clearCells() {
  selectedCells.clear();
  if (confirming === "selected")
    confirming = null;
  syncView();
  renderPanel();
}

// 切到格子工具时清掉选取；切到浏览不清选取。打开修改时选别的工具等于返回选区。
function chooseTool(next) {
  if (edit && next !== "browse")
    edit = null;
  if (selection && next === "cell")
    dropSelection();
  if (next !== tool)
    confirming = null;
  tool = next;
  view?.setTool(next);
  syncView();
  renderAll();
}

function chooseNav(next) {
  nav = next;
  view?.setNav(next);
  renderToolbar();
  renderHint();
  if (next === "walk")
    $("levelCanvas").querySelector("canvas")?.focus();
}

function chooseSide(next) {
  side = next;
  syncView();
  renderCompare();
}

function chooseClipAxis(axis) {
  clip.axis = axis || null;
  if (clip.axis) {
    const index = AXIS_INDEX[clip.axis];
    clip.value = ((level?.bounds?.min?.[index] ?? 0) + (level?.bounds?.max?.[index] ?? 0)) / 2;
  }
  view?.setClip({ ...clip });
  renderToolbar();
}

function flipClip() {
  clip.flip = !clip.flip;
  view?.setClip({ ...clip });
  renderToolbar();
}

function chooseLayer(value) {
  layerIndex = Number(value);
  view?.setLayer(currentLayer());
}

async function copyWorkDir(element) {
  await navigator.clipboard.writeText(edit.workDir ?? "");
  element.textContent = "已复制";
  setTimeout(() => {
    if (element.isConnected)
      element.textContent = "复制路径";
  }, 1500);
}

function aabbOf(id) { return objectById(id)?.aabb ?? null; }

function focusWarning(index) {
  const entry = edit?.checks?.warnings?.[index];
  if (!entry || !view)
    return;
  const point = entry.points?.[0]?.at;
  if (point) {
    view.focusPoint(point);
    return;
  }
  const aabb = aabbOf(entry.target);
  if (aabb)
    view.focusBox(aabb);
}

function focusUnlock(index) {
  const request = edit?.unlockRequests?.[index];
  const aabb = request?.aabb ?? aabbOf(request?.id);
  if (aabb)
    view?.focusBox(aabb);
}

// ---- 轮询：有修改在跑时每 1.5 秒查一次；状态或任务起止变了就重新读关卡 ----
function pollIds() {
  const ids = new Set((level?.edits ?? []).filter((brief) => brief.running).map((brief) => brief.id));
  if (edit?.job?.running)
    ids.add(edit.id);
  return [...ids];
}

function schedulePoll() {
  if (!visible)
    return;
  if (level?.bootstrap?.running || level?.batch?.running || pollIds().length)
    poller.start();
}

// 批次里只比较会影响界面的字段：各条目的状态、修改 ID、是否被阻塞，以及批次的运行 / 停止中。
function batchSignature(batch) {
  if (!batch)
    return "";
  return JSON.stringify([Boolean(batch.running), Boolean(batch.stopping), (batch.items ?? []).map((item) => [item.state, item.editId ?? null, Boolean(item.blocked)])]);
}

async function batchChanged() {
  if (!level?.batch?.running)
    return false;
  const { batch } = await api("GET", "/api/level/batch");
  return batchSignature(batch) !== batchSignature(level.batch);
}

async function editsChanged() {
  let changed = false;
  for (const id of pollIds()) {
    const detail = await api("GET", `/api/level/edits/${encodeURIComponent(id)}`);
    if (editChanged(id, detail))
      changed = true;
    if (id === edit?.id)
      setEdit(detail);
  }
  return changed;
}

function editChanged(id, detail) {
  const running = Boolean(detail.job?.running);
  if (id === edit?.id && (edit.status !== detail.status || edit.sessionRevision !== detail.sessionRevision || Boolean(edit.job?.running) !== running))
    return true;
  const brief = (level?.edits ?? []).find((item) => item.id === id);
  return !brief || brief.status !== detail.status || Boolean(brief.running) !== running;
}

async function poll() {
  if (!visible)
    return;
  if (level?.bootstrap?.running) {
    await refreshLevel();
    return;
  }
  try {
    // 批次已经决定要刷新关卡时不再逐个查修改：refreshLevel 会一并读回打开的修改。
    const changed = await batchChanged() || await editsChanged();
    if (changed) {
      await refreshLevel();
      return;
    }
    renderPanel();
  } catch (error) {
    $("runErr").textContent = error.message;
  }
  schedulePoll();
}

// ---- 已用时间：每秒只改这一处文字，不整体重绘 ----
function syncElapsed() {
  if (!$("levelElapsed")) {
    stopElapsed();
    return;
  }
  tickElapsed();
  if (!elapsedTimer)
    elapsedTimer = setInterval(tickElapsed, TICK_MS);
}

function tickElapsed() {
  const element = $("levelElapsed");
  if (!element) {
    stopElapsed();
    return;
  }
  const started = Date.parse(element.dataset.started);
  const seconds = Number.isNaN(started) ? 0 : Math.max(0, Math.floor((Date.now() - started) / 1000));
  element.textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function stopElapsed() {
  clearInterval(elapsedTimer);
  elapsedTimer = null;
}

// ---- 中栏：空态、工具条、提示、对比浮层、图例 ----
function bootstrapHtml() {
  const running = Boolean(level.bootstrap?.running);
  let action = `<div class="meta">${esc(TOOL_MISSING.blender)}</div>`;
  if (level.tools?.blender)
    action = `<button class="primary" data-level-bootstrap${running ? " disabled" : ""}>${running ? "固化中…" : "固化为落地几何"}</button>`;
  const error = level.bootstrap?.error ? `<div class="err">${esc(level.bootstrap.error)}</div>` : "";
  return `<div class="section-title">还没有落地几何</div><div class="meta">把场景的代理体固化成可以逐块修改的关卡。</div>${action}${error}`;
}

function emptyHtml() {
  if (!level)
    return levelError ? `<div class="err">${esc(levelError)}</div>` : "<div>正在读取关卡…</div>";
  if (!level.exists)
    return bootstrapHtml();
  if (level.error)
    return `<div>关卡读不出</div><div class="err">${esc(level.error)}</div>`;
  if (viewError)
    return `<div class="err">${esc(viewError)}</div>`;
  if (!view)
    return "<div>正在准备视口…</div>";
  if (progress.done < progress.total)
    return `<div>正在载入关卡 ${progress.done} / ${progress.total}</div>`;
  return "";
}

function renderEmpty() {
  const html = emptyHtml();
  $("levelEmpty").classList.toggle("hidden", !html);
  // 载入网格时视口已经能用，提示不挡操作。
  $("levelEmpty").classList.toggle("level-passive", isReady() && progress.done < progress.total);
  setHtml($("levelEmptyBody"), html);
}

function renderToolbar() {
  $("levelBridge").classList.toggle("hidden", !visible || !level?.exists || Boolean(level?.error));
  for (const id of ["levelTools", "levelToolsLeft", "levelNavBox"]) $(id).classList.toggle("hidden", !visible || !isReady());
  segOn("levelToolSeg", "levelTool", tool);
  segOn("levelNavSeg", "levelNav", nav);
  $("levelClipAxis").value = clip.axis ?? "";
  $("levelClipValue").classList.toggle("hidden", !clip.axis);
  $("levelClipFlip").classList.toggle("hidden", !clip.axis);
  $("levelClipFlip").classList.toggle("on", clip.flip);
  if (clip.axis) {
    const index = AXIS_INDEX[clip.axis];
    const range = $("levelClipValue");
    range.min = String(level?.bounds?.min?.[index] ?? -100);
    range.max = String(level?.bounds?.max?.[index] ?? 100);
    range.value = String(clip.value);
  }
  const options = layers().map((layer, index) => `<option value="${index}">层 ${index + 1} · 高 ${formatNumber(layer.min)}–${formatNumber(layer.max)} 米</option>`).join("");
  setHtml($("levelLayer"), `<option value="-1">全部</option>${options}`);
  $("levelLayer").value = String(layerIndex);
}

function hintText() {
  if (hintNote)
    return hintNote;
  if (nav === "walk")
    return HINTS.walk;
  if (tool === "cell")
    return HINTS.cell;
  if (tool !== "select")
    return HINTS.browse;
  if (!selection)
    return HINTS.selectEmpty;
  return selection.box ? HINTS.selectBox : HINTS.selectPicked;
}

// 画布上方：快速选取时提示选中了多少个模型。
function renderBanner() {
  const shown = visible && isReady() && !edit && Boolean(selection);
  $("levelBanner").classList.toggle("hidden", !shown);
  if (shown)
    $("levelBanner").textContent = `你现在快速选取了这些模型（${selectedIds().length} 个）`;
}

function renderHint() {
  const loaded = progress.done >= progress.total;
  const failed = progress.failed && loaded ? ` <span style="color:var(--danger)">· ${progress.failed} 个网格载入失败</span>` : "";
  setHtml($("levelHint"), `${esc(hintText())}${failed}`);
  $("levelHint").classList.toggle("hidden", !isReady());
}

function renderCompare() {
  $("levelCompare").classList.toggle("hidden", !(edit?.comparable || historyPreview) || !isReady());
  segOn("levelSideSeg", "levelSide", side);
  $("levelTint").checked = tint;
}

function legendKeys() {
  if (!isReady())
    return [];
  if (tool === "cell" && !edit)
    return CELL_LEGEND;
  const keys = [];
  const pending = edit ? PENDING.includes(edit.status) : Boolean(selection);
  if (pending)
    keys.push("editable", "context", "rest");
  if (edit?.comparable && tint)
    keys.push("changed");
  if (edit?.comparable && warningPoints().length)
    keys.push("warning");
  if (edit?.status === "needs-unlock")
    keys.push("unlock");
  return keys;
}

function renderLegend() {
  const keys = legendKeys();
  $("levelLegend").classList.toggle("hidden", !visible || !keys.length);
  setHtml($("levelLegend"), keys.map((key) => `<span><i style="background:var(${LEGEND[key][0]})"></i>${LEGEND[key][1]}</span>`).join(""));
}

// ---- 右栏：选区模式 ----
function rangeHtml() {
  const box = selection.box;
  const step = level.settings?.snap ?? 1;
  const cell = (end, axis, label) => `<input type="number" step="${esc(step)}" data-level-range="${end}.${axis}" value="${esc(box[end][axis])}" aria-label="${label} ${"XYZ"[axis]}">`;
  const row = (end, label) => `<span class="meta">${label}</span>${[0, 1, 2].map((axis) => cell(end, axis, label)).join("")}`;
  return `<details class="fold" data-level-fold="range"${foldOpen.range ? " open" : ""}><summary>精确范围</summary><div class="level-range"><span></span><span class="meta">X</span><span class="meta">Y</span><span class="meta">Z</span>${row("min", "最小")}${row("max", "最大")}</div></details>`;
}

function selectionHtml() {
  if (!selection)
    return '<div class="meta">用上方的「选取」在视口里点物件选中它，或 Shift+点一处表面放置选框：与选框接触的模型都会被选中，之后可以点选增减。</div>';
  const selected = selectedIds().length;
  const counts = preview?.counts;
  let summary = `已选 ${selected} 个`;
  if (counts)
    summary += ` · 上下文 ${counts.context ?? 0} 个`;
  const notes = [];
  if (selection.box)
    notes.push(`选框 ${dims(selection.box)}`);
  if (!selected)
    notes.push("没有选中模型：agent 只能在选框附近新增物件。");
  if (preview?.allowed)
    notes.push("虚线框是允许范围：新增和修改后的物件不能超出它。");
  const range = selection.box ? rangeHtml() : "";
  return `<div class="level-row"><span class="ellipsis" title="${esc(summary)}">${esc(summary)}</span><button class="link" data-level-clear>清除选取</button></div>${notes.map((note) => `<div class="meta">${esc(note)}</div>`).join("")}${structureGenerateHtml()}<div class="err">${esc(previewError)}</div>${range}`;
}

// 当前选取恰好是一个结构物件时可以单独生成它。
function structureGenerateHtml() {
  const structure = selectedStructure();
  if (!structure)
    return "";
  const status = structureEntry(structure.id)?.status;
  let note = "";
  if (status === "generated")
    note = '<div class="meta">这个结构已经生成过，重新生成会替换掉现在的结果。</div>';
  if (status === "active")
    note = '<div class="meta">这个结构正在生成中。</div>';
  const ready = generateReady() && status !== "active";
  return `<div class="level-actions"><button data-level-gen-structure${ready ? "" : " disabled"}>生成此结构</button></div>${note}`;
}

function missingToolsHtml() {
  const tools = level.tools ?? {};
  return ["agent", "blender"].filter((key) => !tools[key]).map((key) => `<div class="meta">${esc(TOOL_MISSING[key])}</div>`).join("");
}

function askActionsHtml() {
  const tools = level.tools ?? {};
  const usable = Boolean(selection) && !previewError;
  const canStart = usable && Boolean($("levelPrompt").value.trim()) && tools.agent && tools.blender;
  return `<div class="level-actions"><button class="primary" id="levelStart" data-level-start title="Ctrl+Enter"${canStart ? "" : " disabled"}>开始修改</button></div>${missingToolsHtml()}<button class="link level-manual" data-level-manual${usable ? "" : " disabled"}>不用 agent，导出到 Blender 手工修改</button>`;
}

// ---- 右栏：分块生成（格子工具） ----
function batchItemChip(item) {
  const key = item.state === "pending" && item.blocked ? "blocked" : item.state;
  const [text, kind] = ITEM_STATUS[key] ?? [item.state ?? "", ""];
  return `<span class="chip ${kind}">${esc(text)}</span>`;
}

function batchItemHtml(item) {
  const label = item.structure ? objectName(item.structure) : cellLabel(item.cell);
  const line = `<span class="ellipsis" title="${esc(label)}">${esc(label)}</span>${batchItemChip(item)}`;
  let note = "";
  if ((item.state === "failed" || item.state === "skipped") && item.error)
    note = `<div class="meta level-item-note">${esc(item.error)}</div>`;
  if (item.editId)
    return `<button class="level-item" data-level-edit="${esc(item.editId)}">${line}</button>${note}`;
  return `<div class="level-item">${line}</div>${note}`;
}

function batchActionHtml(batch) {
  if (!batch.running)
    return '<button class="link level-link" data-level-batch-hide>收起</button>';
  if (batch.stopping)
    return "";
  return '<button class="link level-link" data-level-batch-stop>停止</button>';
}

function batchHtml() {
  const batch = level.batch;
  if (!batch || (!batch.running && batch.startedAt === hiddenBatch))
    return "";
  const items = batch.items ?? [];
  const tally = (states) => items.filter((item) => states.includes(item.state)).length;
  const running = tally(["running"]);
  const failed = tally(["failed"]);
  const parts = [`完成 ${tally(DONE_STATES)} / ${items.length}`, `运行中 ${running}`, `待确认 ${tally(["review"])}`];
  if (failed)
    parts.push(`失败 ${failed}`);
  if (!batch.running)
    parts.unshift("已结束");
  let note = "";
  if (batch.running && batch.stopping)
    note = BATCH_NOTES.stopping;
  else if (batch.running && !running && tally(["pending"]))
    note = BATCH_NOTES.waiting;
  const head = parts.join(" · ");
  const fold = `<details class="fold" data-level-fold="batch"${foldOpen.batch ? " open" : ""}><summary>各项进度</summary>${items.map(batchItemHtml).join("")}</details>`;
  return `<div class="level-batch"><div data-err-scope><div class="level-row"><span class="level-text">${esc(head)}</span>${batchActionHtml(batch)}</div><span class="err"></span></div>${note ? `<div class="meta">${esc(note)}</div>` : ""}<div class="err">${esc(batch.error ?? "")}</div>${fold}</div>`;
}

function cellSelectionHtml() {
  const chosen = chosenCells();
  if (!chosen.length)
    return "";
  const objects = chosen.reduce((sum, cell) => sum + (cell.objects?.length ?? 0), 0);
  const generated = chosen.filter((cell) => cell.status === "generated").length;
  const edited = chosen.reduce((sum, cell) => sum + (Number(cell.edited) || 0), 0);
  const active = chosen.filter((cell) => cell.status === "active").length;
  const notes = [];
  if (generated)
    notes.push(`其中 ${generated} 格已经生成过，重新生成会替换掉现在的结果。`);
  if (edited)
    notes.push(`其中 ${edited} 个物件来自之前的区域修改，重新生成会删掉它们。`);
  if (active)
    notes.push(`其中 ${active} 格正在进行中，会被跳过。`);
  return `<div class="level-row"><span class="ellipsis">已选 ${chosen.length} 格 · 共 ${objects} 个物件</span><button class="link level-link" data-level-cells-clear>清除</button></div>${notes.map((note) => `<div class="level-warn">${esc(note)}</div>`).join("")}`;
}

function countChips(label, counts) {
  const active = counts.active ? `<span class="chip info">进行中 ${counts.active}</span>` : "";
  return `<div class="level-chips"><span class="meta">${label}</span><span class="chip">未生成 ${counts.coarse}</span><span class="chip ok">已生成 ${counts.generated}</span>${active}</div>`;
}

function structureListHtml() {
  const entries = structuresOf();
  if (!entries.length)
    return "";
  const rows = entries.map((entry) => `<button class="level-item" data-level-structure="${esc(entry.id)}" title="在选取工具里选中它"><span class="ellipsis">${esc(objectName(entry.id))}</span>${structureChip(entry.status)}</button>`).join("");
  return `<details class="fold" data-level-fold="structures"${foldOpen.structures ? " open" : ""}><summary>结构 ${entries.length}</summary>${rows}</details>`;
}

function cellPanelHtml() {
  const structures = structuresOf().length ? countChips("结构", statusCounts(structuresOf())) : "";
  return `<div class="section-title">分块生成</div>${batchHtml()}<div class="meta">${esc(CELL_INTRO)}</div>${countChips("格子", cellCounts())}${structures}${cellSelectionHtml()}${structureListHtml()}`;
}

function generateButtonHtml(which, label, count, confirmText, extraClass) {
  if (confirming === which)
    return `<button class="primary" data-level-gen-confirm${generateReady() && count ? "" : " disabled"}>确认生成 ${confirmText}</button><button data-level-gen-cancel>取消</button>`;
  const cls = extraClass ? ` class="${extraClass}"` : "";
  return `<button${cls} data-level-gen="${which}"${generateReady() && count ? "" : " disabled"}>${label}</button>`;
}

function cellActionsHtml() {
  const selected = generatableCells().length;
  const coarseCells = cellCounts().coarse;
  const coarseStructures = statusCounts(structuresOf()).coarse;
  const all = coarseCells + coarseStructures;
  let allText = `${coarseCells} 格`;
  if (coarseStructures)
    allText += `、${coarseStructures} 个结构`;
  const options = PARALLEL_OPTIONS.map((value) => `<option value="${value}"${value === parallel ? " selected" : ""}>${value}</option>`).join("");
  const buttons = `${generateButtonHtml("selected", `生成所选 ${selected} 格`, selected, `${selected} 格`, "primary")}${generateButtonHtml("all", `生成全部未生成的 ${allText}`, all, allText, "")}`;
  let note = "";
  if (confirming)
    note = `<div class="meta">会依次运行 ${confirming === "all" ? all : selected} 次 agent。参考：之前两次区域修改各用了 5–8 分钟、8–9 万 token。</div>`;
  return `<label class="meta level-check"><input type="checkbox" id="levelAutoAccept"${autoAccept ? " checked" : ""}> 没有告警时自动接受</label><div class="meta">不勾选时每项停在待确认，范围相邻的条目要等它确认后才开始。</div><label class="level-field meta">同时运行 <select id="levelParallel">${options}</select></label><div class="level-actions">${buttons}</div>${note}${missingToolsHtml()}`;
}

function historyRow(brief) {
  const prompt = brief.prompt ?? "";
  let text = prompt || "（手工修改）";
  if (isGenerate(brief))
    text = prompt ? `${generateLabel(brief)}：${prompt}` : generateLabel(brief);
  const title = prompt ? ` title="${esc(text)}"` : "";
  return `<button class="board-row" data-level-edit="${esc(brief.id)}"><div class="body"><div class="line"><span class="title">${esc(brief.id)}</span>${statusChip(brief.status)}</div><div class="meta clamp"${title}>${esc(text)}</div></div></button>`;
}

function historyHtml() {
  const edits = level.edits ?? [];
  const rows = edits.map(historyRow).join("") || '<div class="meta">还没有修改</div>';
  return `<div data-err-scope><div class="section-title gap-top">修改记录 <span class="muted">${edits.length}</span></div>${rows}<span class="err"></span></div>`;
}

// ---- 右栏：打开的修改 ----
function actionBlock(buttons, extra = "") { return `<div data-err-scope><div class="level-actions">${buttons}</div>${extra}<span class="err"></span></div>`; }

function logHtml() {
  if (!edit.log)
    return "";
  return `<details class="fold" data-level-fold="log"${foldOpen.log ? " open" : ""}><summary>过程输出</summary><pre class="level-log">${esc(edit.log)}</pre></details>`;
}

function runningHtml() {
  const job = edit.job;
  const note = job.kind === "agent" ? '<div class="meta">通常需要 5–10 分钟。可以切到别处，回来时进度还在。</div>' : "";
  return `<div class="level-gap">${esc(PHASES[job.phase] ?? "处理中")} · 已用 <span id="levelElapsed" data-started="${esc(job.startedAt ?? "")}"></span></div>${note}${logHtml()}`;
}

function agentBlockReason() {
  if (!level.tools?.agent)
    return TOOL_MISSING.agent;
  if (!level.tools?.blender)
    return TOOL_MISSING.blender;
  if (!edit.prompt?.trim())
    return "这个修改没有描述，不能交给 agent";
  return "";
}

function draftActionsHtml() {
  const reason = agentBlockReason();
  const review = `<button class="primary" data-level-op="review"${edit.hasResult ? "" : " disabled"}>审阅结果</button>`;
  const agent = `<button data-level-op="run"${reason ? ` disabled title="${esc(reason)}"` : ""}>交给 agent</button>`;
  const missing = edit.hasResult ? "" : '<div class="meta">还没有 result.json</div>';
  return actionBlock(`${review}${agent}<button data-level-op="reject">丢弃</button>`, missing);
}

function workDirHtml() {
  let hint = "修改 work 目录里的 edit.py 并运行 run.cmd，再回到这里点「审阅结果」。";
  if (edit.blend)
    hint = "在 Blender 里打开 region.blend，改完在文本编辑器里运行 export_region，再回到这里点「审阅结果」。";
  return `<div class="level-row"><span class="ellipsis meta" title="${esc(edit.workDir)}">${esc(edit.workDir)}</span><button class="link" data-level-copy>复制路径</button></div><div class="meta">${hint}</div>`;
}

function unlockHtml() {
  const requests = edit.unlockRequests ?? [];
  const items = requests.map((request, index) => `<div class="level-unlock"><label><input type="checkbox" data-unlock-id="${esc(request.id)}"${unchecked.has(request.id) ? "" : " checked"}><button class="link" data-level-unlock-focus="${index}" title="在视口里对准">${esc(request.name ?? request.id)}</button></label><div class="meta">${esc(request.reason ?? "")}</div></div>`).join("");
  const buttons = `<button class="primary" data-level-op="unlock"${unlockIds().length ? "" : " disabled"}>同意所选并继续</button><button data-level-op="reject">丢弃修改</button>`;
  return `<div class="level-gap">agent 申请把 ${requests.length} 个物件加入选取</div>${items}<div class="meta level-gap">同意后这些物件加入选取、可以被修改，允许范围扩大到虚线框。</div>${actionBlock(buttons)}`;
}

function summaryHtml() { return edit.summary ? `<div class="level-gap level-text">${esc(edit.summary)}</div>` : ""; }

function countsHtml() {
  const counts = edit.counts;
  if (!counts)
    return "";
  return `<div class="level-chips"><span class="chip">新增 ${esc(counts.added ?? 0)}</span><span class="chip">修改 ${esc(counts.modified ?? 0)}</span><span class="chip">删除 ${esc(counts.removed ?? 0)}</span></div>`;
}

function noteHtml(note) { return `<div class="meta level-note">agent 说明：${esc(note.note ?? "")}</div>`; }

function warningRow(entry, index, notes) {
  const title = entry.title ? `<div class="title"><b>${esc(entry.title)}</b></div>` : "";
  const target = entry.targetName ? `<div class="meta">${esc(entry.targetName)}</div>` : "";
  return `<button class="todo" data-level-warning="${index}"><div class="t"><span class="dot warn"></span><div class="body">${title}<div class="detail clamp level-clamp3" title="${esc(entry.message)}">${esc(entry.message)}</div>${target}${notes.map(noteHtml).join("")}</div></div></button>`;
}

// 告警回传后 agent 对保留告警的说明（warningNotes）按 code 挂在该 code 的第一条告警下；对不上任何告警的放在最后。
function warningsHtml() {
  const warnings = edit.checks?.warnings ?? [];
  const notes = edit.warningNotes ?? [];
  const shown = new Set();
  const rows = warnings.map((entry, index) => {
    const own = shown.has(entry.code) ? [] : notes.filter((note) => note.code === entry.code);
    shown.add(entry.code);
    return warningRow(entry, index, own);
  });
  const rest = notes.filter((note) => !shown.has(note.code));
  if (!rows.length && !rest.length)
    return "";
  const extra = rest.map((note) => `<div class="meta level-note">${esc(note.code ?? "")} · agent 说明：${esc(note.note ?? "")}</div>`).join("");
  return `<div class="section-title gap-top">告警 ${warnings.length}</div>${rows.join("")}${extra}`;
}

function renderShot(url, label, name) {
  if (!url)
    return '<div class="level-render"></div>';
  return `<a href="${esc(url)}" target="_blank" rel="noopener" title="${label} · ${esc(name)}"><img class="level-render" src="${esc(url)}" alt="${label}"></a>`;
}

function rendersHtml() {
  const renders = edit.renders;
  if (!renders)
    return "";
  const names = [...new Set([...Object.keys(renders.before ?? {}), ...Object.keys(renders.after ?? {})])];
  if (!names.length)
    return "";
  const rows = names.map((name) => `<div class="meta">${esc(name)}</div><div class="level-render-pair">${renderShot(renders.before?.[name], "修改前", name)}${renderShot(renders.after?.[name], "修改后", name)}</div>`).join("");
  return `<details class="fold" data-level-fold="renders"${foldOpen.renders ? " open" : ""}><summary>Blender 对比图</summary>${rows}</details>`;
}

function failedHtml() {
  const message = edit.error ?? edit.job?.error;
  const head = message ? `<div class="err level-gap">${esc(message)}</div>` : "";
  const lines = (edit.checks?.errors ?? []).map((entry) => `<div class="err">${esc(entry.message)} <span class="muted">${esc(entry.code)}</span></div>`).join("");
  return `${head}${lines}`;
}

function retryHtml() {
  if (isGenerate(edit))
    return actionBlock("<button data-level-regen>重新生成</button>");
  return actionBlock("<button data-level-retry>用同一选区重试</button>");
}

function undoHtml() {
  const blocked = edit.canUndo ? "" : `<div class="meta">${esc(edit.undoBlocked ?? "")}</div>`;
  return actionBlock(`<button data-level-op="undo"${edit.canUndo ? "" : " disabled"}>撤销</button>`, blocked);
}

function conversationHtml() {
  const active = ["review", "draft"].includes(edit.status);
  const turns = edit.turns.map(turn => {
    let control = "";
    if (turn.turnId === edit.head)
      control = "<b>当前版本</b>";
    else if (active && turn.status === "review")
      control = `<button class="link" data-show-turn="${esc(turn.turnId)}">查看</button>`;
    return `<div class="level-gap"><div class="level-row"><b>${esc(turn.turnId)}</b>${control}</div><div class="level-text">${esc(turn.prompt)}</div><div class="meta level-text">${esc(turn.error || turn.summary || turn.status)}</div></div>`;
  }).join("");
  if (historyPreview)
    return turns + actionBlock(`<button data-show-turn="">返回当前版本</button><button data-level-op="checkout" data-turn="${esc(historyPreview.turnId)}">切换到 ${esc(historyPreview.turnId)}</button>`);
  if (edit.running || edit.status === "needs-unlock")
    return turns + stateHtml() + actionBlock('<button data-level-op="cancel-turn">取消本轮并保留会话</button>');
  if (!active)
    return turns + stateHtml();
  const review = edit.status === "review" ? stateHtml() : actionBlock('<button data-level-op="reject">丢弃会话</button>');
  return turns + failedHtml() + review + '<textarea id="turnPrompt" rows="3" placeholder="继续描述希望调整的地方"></textarea><button class="primary" data-level-op="turns">发送下一轮</button>';
}

function stateHtml() {
  if (edit.job?.running)
    return runningHtml();
  if (edit.interrupted)
    return `<div class="level-warn level-gap">没有在运行：可能是工作台重启过，或由命令行启动。</div>${draftActionsHtml()}`;
  if (edit.status === "draft")
    return `<div class="level-gap">已导出区域包，等待手工修改</div>${workDirHtml()}${draftActionsHtml()}`;
  if (edit.status === "needs-unlock")
    return unlockHtml();
  if (edit.status === "review")
    return `${summaryHtml()}${countsHtml()}${warningsHtml()}${rendersHtml()}${actionBlock('<button class="primary" data-level-op="accept">接受</button><button data-level-op="reject">丢弃</button>')}`;
  if (edit.status === "accepted")
    return `${summaryHtml()}${countsHtml()}${warningsHtml()}${undoHtml()}`;
  if (edit.status === "failed")
    return `${failedHtml()}${logHtml()}${retryHtml()}`;
  if (edit.status === "rejected" || edit.status === "undone")
    return `${summaryHtml()}${retryHtml()}`;
  return '<div class="meta level-gap">修改中…</div>';
}

function editHtml() {
  const prompt = edit.prompt ?? "";
  const promptTitle = prompt ? ` title="${esc(prompt)}"` : "";
  const generate = isGenerate(edit);
  const way = generate ? generateLabel(edit) : selectionSummary(edit.box, editSelected(edit));
  const meta = [way, formatTime(edit.createdAt)].filter(Boolean).join(" · ");
  const fallback = generate ? "（无补充要求）" : "（手工修改）";
  return `<button class="ghost level-back" data-level-back>← 返回选区</button><div class="level-row"><b class="ellipsis">${esc(edit.id)}</b>${statusChip(edit.status)}</div><div class="meta">${esc(meta)}</div>${edit.conversational ? conversationHtml() : `<div class="clamp level-clamp3 level-text"${promptTitle}>${esc(prompt || fallback)}</div>${stateHtml()}`}`;
}

function panelBodyHtml() {
  if (!level)
    return "";
  if (!level.exists)
    return '<div class="meta">固化之后可以在这里做区域修改。</div>';
  if (level.error)
    return `<div class="err">${esc(level.error)}</div>`;
  if (edit)
    return editHtml();
  if (tool === "cell")
    return cellPanelHtml();
  return `<div data-err-scope><div class="section-title">选区</div>${selectionHtml()}</div>`;
}

function renderAsk() {
  if (!level?.exists || level.error || edit)
    return;
  if (tool === "cell")
    setHtml($("levelAskActions"), cellActionsHtml());
  else
    setHtml($("levelAskActions"), askActionsHtml());
}

// 描述框在格子工具下改作「补充要求」，切回其他工具时恢复原来的标题与 placeholder。
function renderAskHead() {
  askDefaults ??= { title: $("levelAskTitle").textContent, placeholder: $("levelPrompt").placeholder };
  const texts = tool === "cell" ? CELL_ASK : askDefaults;
  $("levelAskTitle").textContent = texts.title;
  $("levelPrompt").placeholder = texts.placeholder;
}

function renderPanel() {
  const selecting = Boolean(level?.exists && !level.error && !edit);
  $("levelAsk").classList.toggle("hidden", !selecting);
  renderAskHead();
  setHtml($("levelBody"), panelBodyHtml());
  setHtml($("levelHistory"), selecting ? historyHtml() : "");
  renderAsk();
  renderBanner();
  syncElapsed();
  // 过程输出变长时滚到末尾。
  const log = $("levelBody").querySelector(".level-log");
  if (log && edit?.log && edit.log.length !== logLength)
    log.scrollTop = log.scrollHeight;
  logLength = edit?.log?.length ?? 0;
}

function renderAll() {
  if (!visible)
    return;
  renderEmpty();
  renderToolbar();
  renderHint();
  renderCompare();
  renderLegend();
  renderPanel();
  $("camMeta").textContent = hoverText;
}

// ---- 对外 ----
export function renderLevel(state, isVisible) {
  const entering = isVisible && !visible;
  visible = isVisible;
  $("levelWrap").classList.toggle("hidden", !visible);
  $("levelPanel").classList.toggle("hidden", !visible);
  if (!visible) {
    for (const id of ["levelTools", "levelToolsLeft", "levelNavBox", "levelLegend", "levelBanner"]) $(id).classList.add("hidden");
    view?.setActive(false);
    poller.stop();
    stopElapsed();
    return;
  }
  view?.setActive(true);
  // 只在进入时读关卡；之后靠轮询、操作返回值与窗口重新获得焦点刷新（state 只用来决定视图按钮）。
  if (entering)
    refreshLevel();
  renderAll();
  schedulePoll();
}

const LEVEL_CLICKS = [
  ["[data-blender-launch]", element => act(element, launchBlender)],
  ["[data-blender-focus]", () => sendSelection("focus", edit ? editSelected(edit) : selectedIds())],
  ["[data-show-turn]", element => act(element, () => showTurn(element.dataset.showTurn))],
  ["[data-level-tool]", (element) => chooseTool(element.dataset.levelTool)],
  ["[data-level-nav]", (element) => chooseNav(element.dataset.levelNav)],
  ["[data-level-home]", () => view?.frameAll()],
  ["[data-level-side]", (element) => chooseSide(element.dataset.levelSide)],
  ["#levelClipFlip", flipClip],
  ["[data-level-bootstrap]", (element) => act(element, bootstrap)],
  ["[data-level-clear]", clearSelection],
  ["[data-level-start]", (element) => act(element, () => startEdit(true))],
  ["[data-level-manual]", (element) => act(element, () => startEdit(false))],
  ["[data-level-edit]", (element) => act(element, () => openEdit(element.dataset.levelEdit))],
  ["[data-level-back]", closeEdit],
  ["[data-level-op]", (element) => act(element, () => runOp(element.dataset.levelOp, element.dataset.turn))],
  ["[data-level-retry]", retryEdit],
  ["[data-level-regen]", regenerateEdit],
  ["[data-level-gen]", (element) => act(element, () => askGenerate(element.dataset.levelGen))],
  ["[data-level-gen-confirm]", (element) => act(element, () => generateCells(confirming))],
  ["[data-level-gen-cancel]", cancelGenerate],
  ["[data-level-gen-structure]", (element) => act(element, generateStructure)],
  ["[data-level-structure]", (element) => chooseStructure(element.dataset.levelStructure)],
  ["[data-level-batch-stop]", (element) => act(element, stopBatch)],
  ["[data-level-batch-hide]", hideBatch],
  ["[data-level-cells-clear]", clearCells],
  ["[data-level-copy]", (element) => act(element, () => copyWorkDir(element))],
  ["[data-level-warning]", (element) => focusWarning(Number(element.dataset.levelWarning))],
  ["[data-level-unlock-focus]", (element) => focusUnlock(Number(element.dataset.levelUnlockFocus))],
];

function onClick(event) {
  for (const [selector, handle] of LEVEL_CLICKS) {
    const element = event.target.closest(selector);
    if (!element)
      continue;
    if (!element.disabled)
      handle(element, event);
    return;
  }
}

function onInput(event) {
  if (event.target.id === "levelPrompt") {
    renderAsk();
    return;
  }
  if (event.target.id !== "levelClipValue")
    return;
  clip.value = Number(event.target.value);
  view?.setClip({ ...clip });
}

function onChange(event) {
  const target = event.target;
  if (target.id === "levelClipAxis")
    chooseClipAxis(target.value);
  else if (target.id === "levelLayer")
    chooseLayer(target.value);
  else if (target.id === "levelTint")
    toggleTint(target.checked);
  else if (target.dataset?.levelRange)
    applyRangeInput();
  else if (target.dataset?.unlockId)
    toggleUnlock(target.dataset.unlockId, target.checked);
  else if (target.id === "levelAutoAccept")
    autoAccept = target.checked;
  else if (target.id === "levelParallel")
    parallel = Number(target.value);
}

function toggleTint(checked) {
  tint = checked;
  syncView();
  renderLegend();
}

function toggleUnlock(id, checked) {
  if (checked)
    unchecked.delete(id);
  else
    unchecked.add(id);
  renderPanel();
}

// details 的 toggle 不冒泡，在捕获阶段记下展开状态。
function onToggle(event) {
  const name = event.target.dataset?.levelFold;
  if (name)
    foldOpen[name] = event.target.open;
}

// 描述框里 Ctrl+Enter 等于点“开始修改”；阻止冒泡，否则会触发全局的校验快捷键。
function onPromptKey(event) {
  if (!event.ctrlKey || event.key !== "Enter" || event.isComposing)
    return;
  event.preventDefault();
  event.stopPropagation();
  if (event.target.id === "turnPrompt") {
    const send = $("levelBody").querySelector('[data-level-op="turns"]');
    if (send && event.target.value.trim())
      send.click();
    return;
  }
  const button = $("levelStart");
  if (button && !button.disabled)
    act(button, () => startEdit(true));
}

// Esc 清除选取；输入框里、第一人称退出（视口已处理）时不响应。
function onKey(event) {
  if (event.key !== "Escape" || event.defaultPrevented || !visible || edit || !selection)
    return;
  if (event.target.closest?.("input, textarea, select"))
    return;
  clearSelection();
}

export function initLevel() {
  bridgePoll();
  document.addEventListener("click", onClick);
  document.addEventListener("keydown", onKey);
  document.addEventListener("input", onInput);
  document.addEventListener("change", onChange);
  document.addEventListener("toggle", onToggle, true);
  $("levelPrompt").addEventListener("keydown", onPromptKey);
  $("levelBody").addEventListener("keydown", event => {
    if (event.target.id === "turnPrompt")
      onPromptKey(event);
  });
  viewHooks.level = (camera) => {
    if (view && camera?.position && camera?.target)
      view.flyTo(camera.position, camera.target, camera.fovDeg);
  };
  window.addEventListener("focus", () => {
    if (visible)
      refreshLevel();
  });
}
