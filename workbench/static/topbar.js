import { $, esc, busy, store, api, applyState } from "./core.js";

const GEO_TEXT = { ok: "几何层已跑", skipped: "几何层未跑", unavailable: "未找到 Blender，只跑了数据层", failed: "几何层失败" };

// ---- 顶栏 ----
function stageChip(stage) {
  if (stage.status === "approved") return ["已确认", "ok"];
  if (stage.status === "future") return ["未开始", ""];
  if (stage.missing) return [`缺 ${stage.missing} 项`, "danger"];
  if (store.state.todo.canApprove) return ["可确认", "ok"];
  return ["进行中", "info"];
}

function stageTip(stage) {
  if (stage.status === "future") return "上一阶段确认后开放";
  if (stage.approved) return `${stage.approved.by} · ${stage.approved.date}`;
  return "";
}

export function renderTopbar() {
  $("sceneName").textContent = store.state.scene.title;
  $("sceneName").title = store.state.scene.path;
  $("stepper").innerHTML = store.state.stages.map((stage, index) => {
    const [text, cls] = stageChip(stage);
    return `${index ? '<span class="step-sep">›</span>' : ""}<div class="step ${stage.status}" title="${esc(stageTip(stage))}"><span class="num">${index + 1}</span>${esc(stage.name)}<span class="chip ${cls}">${esc(text)}</span></div>`;
  }).join("");
  const run = store.state.lastRun;
  $("runState").textContent = run ? `上次校验 ${run.at} · ${GEO_TEXT[run.geometry] ?? run.geometry}` : "尚未校验";
  $("runBtn").textContent = busy.validate ? "校验中…" : "校验";
  $("runBtn").disabled = busy.validate;
}

export async function runValidate() {
  if (busy.validate) return;
  busy.validate = true;
  $("runErr").textContent = "";
  renderTopbar();
  try {
    applyState(await api("POST", "/api/validate"));
  } catch (error) {
    $("runErr").textContent = error.message;
  } finally {
    busy.validate = false;
    renderTopbar();
  }
}

export const CLICKS = [["#runBtn", runValidate]];
