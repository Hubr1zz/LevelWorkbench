import { esc, ui, store } from "./core.js";

export const MAX_ATTACHED = 6;
export const AGENT_MISSING = "未找到 Codex：讨论与生成不可用（用 --codex 或环境变量 ARTPIPELINE_CODEX 指定）";

// ---- 看板：公共片段 ----
export function picture(url, className = "") {
  return url ? `<img src="${esc(url)}" alt="">` : `<div class="img-missing ${className}"></div>`;
}

export function fileName(path) { return path.split("/").pop(); }

// 讨论时服务端按 store.board.inputs 的顺序附图（最多 MAX_ATTACHED 张），agent 回复里的“图 N”就是这里的序号。
export function inputNumbers() { return new Map(store.board.inputs.slice(0, MAX_ATTACHED).map((item, index) => [item.path, index + 1])); }

export function numbered(html, number) {
  if (!number) return html;
  return `<span class="numbered">${html}<b class="num-badge">${number}</b></span>`;
}

export function thumb(url, anchor, classes) {
  if (!url) return `<div class="${classes}" data-goto="${anchor}"></div>`;
  return `<img class="${classes}" data-goto="${anchor}" src="${esc(url)}" alt="">`;
}

export function paintoverBoard() { return store.board.meta.kind === "paintover"; }

export function assetBoard() { return store.board.meta.kind === "asset"; }

// paintover 看板直接选定机位的 paintover、资产看板直接设为设定图，都不走右栏的确认表单。
export function confirmButton() {
  if (paintoverBoard())
    return "<button data-paintover-set>设为 paintover</button>";
  if (assetBoard())
    return "<button data-design-set>设为设定图</button>";
  return "<button data-confirm-open>确认为参考</button>";
}

// paintover 只有一张当前图；资产的设定图可以有多张。
export function imagePicked(image) {
  if (paintoverBoard())
    return store.board.confirmed[0]?.source === image.path;
  if (assetBoard())
    return store.board.confirmed.some((entry) => entry.source === image.path);
  return false;
}

// 用户上传的图被选作当前 paintover 或设定图时显示“已选”，不再给设为按钮。
export function imageAction(image) {
  if (imagePicked(image))
    return '<span class="chip ok">已选</span>';
  return confirmButton();
}

export function isRevising() { return store.board.status === "reviewing" || store.board.status === "confirmed"; }

export function agentBusy() { return !store.board.agent.available || Boolean(store.board.job?.running); }

// 资产文件的上传入口在挑图页签里，资产看板没有图时也要能进去。
export function canPick() { return assetBoard() || store.board.rounds.length > 0 || store.board.images.length > 0; }

// 用户选的页签；没有任何图可挑时只能停在讨论。
export function boardTab() { return canPick() ? ui.boardTab : "chat"; }

export function jobText(job) {
  if (!job?.running) return "";
  if (job.kind === "discuss") return "agent 思考中…";
  if (job.phase === "自检中") return "自检中…";
  return `生成中 ${job.done}/${job.total}`;
}

export function chatHtml() {
  const agentName = store.board.agent.name ?? "agent";
  const messages = store.board.discussion.map((message) => `<div class="msg ${message.role === "user" ? "user" : "agent"}"><div class="who">${message.role === "user" ? "你" : esc(agentName)}</div><div class="text">${esc(message.text)}</div></div>`).join("");
  if (!store.board.agent.available) return `${messages}<div class="empty">${esc(AGENT_MISSING)}</div>`;
  return messages || '<div class="empty">先说说你想要什么。agent 会按这类看板的要求追问细节，信息够了再写出生成简报。</div>';
}

export function roundMeta(round) {
  const rejected = round.candidates.filter((candidate) => candidate.rejected).length;
  let meta = `${round.candidates.length} 张`;
  if (rejected) meta += ` · ${rejected} 张淘汰`;
  if (round.failed) meta += ` · ${round.failed} 张失败`;
  return meta;
}