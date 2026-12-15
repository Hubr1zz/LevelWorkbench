import { $, esc, ui, store, api, act, applyState, redraw, focusTodoField, updateDraft, createPoller } from "./core.js";

const ASSET_PROGRESS = { missing: ["待提供", "warn"], design: ["有设定图", "info"], file: ["有文件", "ok"] };
const ASSET_DOTS = { missing: "danger", design: "warn", file: "ok" };
const REPEAT_NAMES = { single: "单个", few: "少量", many: "大量" };
const ASSET_EMPTY = "确认 paintover 后点「分析资产」，agent 会列出灰模里没有、但要还原画面需要另做的资产。";

// ---- 左栏：资产清单（编辑名称 / 分类的值存在 ui.assetDraft，整体重绘后照原样恢复） ----
const ASSET_FIELDS = { assetName: "name", assetCategory: "category" };

function appearsText(item) {
  return item.appearsIn.map((entry) => entry.note ? `${entry.cameraName}（${entry.note}）` : entry.cameraName).join("、");
}

function assetEditForm(item) {
  const draft = ui.assetDraft;
  const options = store.state.assets.categories.filter(([value]) => value !== "structure").map(([value, label]) => `<option value="${esc(value)}"${value === draft.category ? " selected" : ""}>${esc(label)}</option>`).join("");
  return `<div class="asset-edit"><input type="text" data-asset-name value="${esc(draft.name)}"><div class="actions"><select data-asset-category>${options}</select><button class="primary" data-asset-save="${esc(item.id)}">保存</button><button class="ghost" data-asset-edit-cancel>取消</button></div></div>`;
}

function assetPendingItem(item) {
  const lines = [];
  if (item.description)
    lines.push(item.description);
  if (item.appearsIn.length)
    lines.push(`出现在：${appearsText(item)}`);
  if (item.attachTo.length)
    lines.push(`附着：${item.attachTo.join("、")}`);
  const id = esc(item.id);
  let actions = `<div class="actions"><button data-asset="${id}" data-v="confirmed">确认</button><button class="ghost" data-asset="${id}" data-v="rejected">否决</button><button class="ghost" data-asset-edit="${id}">编辑</button></div>`;
  if (ui.assetEditing === item.id)
    actions = assetEditForm(item);
  const details = lines.map((line) => `<div class="detail">${esc(line)}</div>`).join("");
  return `<div class="todo static"><div class="t"><span class="dot warn"></span><div class="body"><div class="title">${esc(item.name)} <span class="chip">${esc(item.categoryName)}</span></div>${details}${actions}<span class="err"></span></div></div></div>`;
}

function assetRow(item) {
  const [text, cls] = ASSET_PROGRESS[item.progress];
  let description = item.description;
  if (!description && item.origin === "structure")
    description = "结构件的最终模型";
  const where = [];
  if (item.appearsIn.length)
    where.push(`出现在：${appearsText(item)}`);
  if (item.repeat)
    where.push(REPEAT_NAMES[item.repeat]);
  let metas = where.length ? `<div class="meta">${esc(where.join(" · "))}</div>` : "";
  if (description)
    metas = `<div class="meta ellipsis" title="${esc(description)}">${esc(description)}</div>${metas}`;
  const body = `<span class="dot ${ASSET_DOTS[item.progress]}"></span><div class="body"><div class="line"><span class="title" title="${esc(item.name)}">${esc(item.name)}</span><span class="chip ${cls}">${esc(text)}</span></div>${metas}</div>`;
  if (!item.boardId)
    return `<div class="board-row">${body}</div>`;
  const on = ui.boardId === item.boardId ? " on" : "";
  return `<button class="board-row${on}" data-board="${esc(item.boardId)}">${body}</button>`;
}

function assetCategory(label, items) {
  if (!items.length)
    return "";
  return `<div class="asset-cat">${esc(label)}</div>${items.map(assetRow).join("")}`;
}

// 状态块里的 .err 是整个资产清单的错误槽（分析、撤销否决的报错都显示在这里）。
function assetStatus(assets) {
  const job = assets.job;
  const running = Boolean(job?.running);
  const lines = [];
  if (running)
    lines.push("agent 正在对比各机位的灰模与 paintover…");
  if (!running && assets.hint)
    lines.push(assets.hint);
  if (job && !running && !job.error && job.added != null)
    lines.push(`上次分析新增 ${job.added} 项`);
  if (!running && !assets.items.some((item) => item.origin === "analysis"))
    lines.push(ASSET_EMPTY);
  return `<div class="todo static assets-status">${lines.map((line) => `<div class="meta">${esc(line)}</div>`).join("")}<span class="err">${esc(job?.error ?? "")}</span></div>`;
}

export function assetsHtml() {
  const assets = store.state.assets;
  let button = `<button class="link" data-assets-analyze${assets.canAnalyze ? "" : " disabled"}>分析资产</button>`;
  if (assets.job?.running)
    button = '<button class="link" data-assets-analyze disabled>分析中…</button>';
  let html = `<div class="group-label assets-label">资产清单${button}</div>${assetStatus(assets)}`;
  const proposed = assets.items.filter((item) => item.status === "proposed");
  if (proposed.length)
    html += `<div class="asset-cat">待确认 ${proposed.length}</div>${proposed.map(assetPendingItem).join("")}`;
  const confirmed = assets.items.filter((item) => item.status === "confirmed");
  html += assets.categories.map(([value, label]) => assetCategory(label, confirmed.filter((item) => item.category === value))).join("");
  const rejected = assets.items.filter((item) => item.status === "rejected");
  if (rejected.length) {
    const items = rejected.map((item) => `<li>${esc(item.name)}<button class="link" data-asset="${esc(item.id)}" data-v="proposed">撤销</button></li>`).join("");
    html += `<details class="fold assets-fold"${ui.assetsFoldOpen ? " open" : ""}><summary>已否决 ${rejected.length}</summary><ul>${items}</ul></details>`;
  }
  return `<div class="asset-list">${html}</div>`;
}

function openAssetEdit(element) {
  const item = store.state.assets.items.find((entry) => entry.id === element.dataset.assetEdit);
  if (!item)
    return;
  ui.assetEditing = item.id;
  ui.assetDraft = { name: item.name, category: item.category };
  redraw("todo");
  focusTodoField("[data-asset-name]");
}

function closeAssetEdit() {
  ui.assetEditing = null;
  ui.assetDraft = null;
  redraw("todo");
}

// 从表单读值（显示的就是提交的）；保存成功后退出编辑。
async function saveAsset(element) {
  const form = element.closest(".asset-edit");
  const name = form.querySelector("[data-asset-name]").value.trim();
  if (!name)
    throw new Error("名称不能为空");
  const body = { name, category: form.querySelector("[data-asset-category]").value };
  const next = await api("POST", `/api/assets/${encodeURIComponent(element.dataset.assetSave)}`, body);
  ui.assetEditing = null;
  ui.assetDraft = null;
  applyState(next);
}

// ---- 资产分析轮询：分析运行中每 1.5 秒刷新整体状态，与看板轮询各自计时 ----
const assetsPoller = createPoller(pollAssets);

export function scheduleAssetsPoll() {
  if (!store.state.assets?.job?.running) {
    assetsPoller.stop();
    return;
  }
  assetsPoller.start();
}

async function pollAssets() {
  try {
    applyState(await api("GET", "/api/state"));
  } catch (error) {
    $("runErr").textContent = error.message;
    scheduleAssetsPoll();
  }
}

export const updateAssetDraft = (element) => updateDraft(element, ASSET_FIELDS, ui.assetDraft);

export const CLICKS = [
  ["[data-assets-analyze]", (element) => act(element, async () => applyState(await api("POST", "/api/assets/analyze")))],
  ["[data-asset]", (element) => act(element, async () => applyState(await api("POST", `/api/assets/${encodeURIComponent(element.dataset.asset)}`, { status: element.dataset.v })))],
  ["[data-asset-edit]", openAssetEdit],
  ["[data-asset-edit-cancel]", closeAssetEdit],
  ["[data-asset-save]", (element) => act(element, () => saveAsset(element))],
];
