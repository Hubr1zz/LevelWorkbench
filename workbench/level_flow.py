"""区域修改的编排：导出区域包、让 agent 修改、合并校验、几何检查、告警回传与前后对比图。命令行（tools/region_edit.py）与工作台共用。

输出统一走 say；持锁的短段落读写 edit.json / level.json，跑 agent 与 Blender 的长段落不持锁。
"""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tools")]

from artpipeline import level_edit  # noqa: E402
from artpipeline.level import write_json  # noqa: E402
from artpipeline.level_edit import Merge, edit_dir, save_edit, set_status, work_dir  # noqa: E402
from artpipeline.model import load_json  # noqa: E402
from artpipeline.region import BLEND_FILE, CHECKS_FILE, HELPER_FILE, REGION_FILE, RENDER_DIR, RESULT_FILE, check_data, export_package, package_images, preview_data, task_text, warning_text  # noqa: E402
from artpipeline.report import SEVERITY_KEYS, format_report  # noqa: E402
from check_all import BLENDER_TIMEOUT  # noqa: E402

from .agents import AGENT_LOG, AgentError  # noqa: E402

REGION_SCRIPT = os.path.join(ROOT, "tools", HELPER_FILE)  # 渲染对比图只用仓库里的这份，work/ 里的副本可能被 agent 改过
GEOMETRY_SCRIPT = os.path.join(ROOT, "tools", "level_geometry.py")
PREVIEW_NAMES = ("before", "after")
VIEWS = ("iso_a", "iso_b", "top", "cut_x", "cut_y")
OUTPUT_TAIL = 2000
SKIP_TAIL = 300
NO_LOCK = contextlib.nullcontext()
UNSENT_WARNINGS = ("edit.geometry-skipped",)   # 检查没跑成，agent 改不了，不回传


@dataclass
class Outcome:
    """review 的结果：code 是命令行退出码；edit["status"] 已经写好。"""
    code: int
    merged: Merge | None = None
    pngs: list = field(default_factory=list)


def _enter(on_phase, name):
    if on_phase:
        on_phase(name)


def run_agent(level, edit, agent, blender, say=print, lock=NO_LOCK, on_phase=None):
    """导出区域包，让 agent 在 work/ 内修改；agent 失败时记为 failed 并返回 False。"""
    _enter(on_phase, "export")
    with lock:
        work = export_package(level, edit, blender)
        edit["agent"] = {"name": agent.name, "model": getattr(agent, "model", None)}
        edit.pop("warningRound", None)  # 区域包已重建，告警回传重新计数
        set_status(level, edit, "running")
        task = task_text(level, edit)
    say(f"{agent.name} 正在修改 {edit['id']}，过程输出写入 {os.path.join(work, AGENT_LOG)}")
    _enter(on_phase, "agent")
    try:
        agent.edit(task, work, images=package_images(work))
    except AgentError as error:
        with lock:
            edit["error"] = str(error)
            set_status(level, edit, "failed")
        say(f"agent 失败：{error}")
        return False
    return True


def load_result(level, edit):
    """work/result.json；不存在或不是合法 JSON 对象时返回 None。"""
    try:
        with open(os.path.join(work_dir(level, edit["id"]), RESULT_FILE), encoding="utf-8") as handle:
            result = json.load(handle)
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def _blender_output(command):
    try:
        process = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=BLENDER_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    return (process.stdout + process.stderr).decode("utf-8", "replace")


def render_previews(level, edit, merged, blender, say=print):
    """前后对比图写到 edits/<id>/renders/，返回写出的 png 路径。"""
    out_dir = os.path.join(edit_dir(level, edit["id"]), RENDER_DIR)
    shutil.rmtree(out_dir, ignore_errors=True)
    output = ""
    for name, data in zip(PREVIEW_NAMES, preview_data(level, edit, merged)):
        path = os.path.join(out_dir, f"{name}.json")
        write_json(path, data)
        output += _blender_output([blender, "-b", "--factory-startup", "--python", REGION_SCRIPT, "--", "render", path, name, out_dir]) + "\n"
    pngs = [os.path.join(out_dir, f"{name}_{view}.png") for name in PREVIEW_NAMES for view in VIEWS]
    pngs = [path for path in pngs if os.path.isfile(path)]
    if not pngs:
        say(f"对比图渲染失败，Blender 输出末尾：\n{output[-OUTPUT_TAIL:]}")
    return pngs


def geometry_check(level, edit, merged, blender, say=print):
    """在 Blender 中对比修改前后的几何，条目追加到 merged.report；没有运行时追加 edit.geometry-skipped。不写 level/ 下的文件。"""
    if not blender:
        merged.report.add("W", "edit.geometry-skipped", "几何层检查没有运行（未找到 Blender）")
        return
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path, report_path = os.path.join(temp_dir, "input.json"), os.path.join(temp_dir, "report.json")
        write_json(input_path, check_data(level, edit, merged))
        output = _blender_output([blender, "-b", "--factory-startup", "--python", GEOMETRY_SCRIPT, "--", input_path, "--json", report_path])
        if not os.path.isfile(report_path):
            merged.report.add("W", "edit.geometry-skipped", f"几何层检查没有运行（{output[-SKIP_TAIL:].strip()}）")
            return
        report = load_json(report_path)
    for severity, key in SEVERITY_KEYS.items():
        for entry in report[key]:
            merged.report.add(severity, entry["code"], entry["message"], entry["target"], points=entry.get("points"))


def build_blend(work, blender, say=print):
    """生成 work/region.blend 供手工修改，返回路径；失败时输出 Blender 输出末尾并返回 None。"""
    output = _blender_output([blender, "-b", "--factory-startup", "--python", REGION_SCRIPT, "--", "blend", os.path.join(work, REGION_FILE)])
    path = os.path.join(work, BLEND_FILE)
    if os.path.isfile(path):
        return path
    say(f"region.blend 生成失败，Blender 输出末尾：\n{output[-OUTPUT_TAIL:]}")
    return None


def print_requests(requests, say=print):
    for request in requests:
        say(f"申请加入选取 {request['id']}：{request['reason']}")


def warning_items(report):
    """回传 agent 的告警（4.2）：[{code, message, target, position?}]，position 取条目的第一个位置标记；几何检查没有运行的不回传。"""
    items = []
    for entry in report.entries["warnings"]:
        if entry["code"] in UNSENT_WARNINGS:
            continue
        item = {"code": entry["code"], "message": entry["message"], "target": entry.get("target")}
        if entry.get("points"):
            item["position"] = entry["points"][0]["at"]
        items.append(item)
    return items


def _warning_round(level, edit, agent, warnings, blender, say, lock, on_phase):
    """告警写进 work/checks.json 后让 agent 在同一个 work/ 里再跑一轮（不重建区域包），之后重新合并与校验。"""
    say(f"有 {len(warnings)} 条告警，交回 {agent.name} 判断（{CHECKS_FILE}）")
    _enter(on_phase, "warnings")
    try:
        agent.edit(warning_text(edit, warnings), work_dir(level, edit["id"]))
    except AgentError as error:
        with lock:
            edit["error"] = f"告警回传时 agent 失败：{error}"
            save_edit(level, edit)
        say(edit["error"])
    return review(level, edit, blender, say, lock, on_phase, agent)


def review(level, edit, blender, say=print, lock=NO_LOCK, on_phase=None, agent=None):
    """合并校验 agent 的结果，按结果把状态置为 needs-unlock / failed / review。
    给了 agent 时：没有错误但有告警、且这个修改还没回传过（warningRound 为 0），先把告警交回 agent 再跑一轮，只回传一轮。"""
    _enter(on_phase, "merge")
    with lock:
        level.reload()  # agent 可能跑了几分钟，期间 level.json 可能被别的修改改过
        result = load_result(level, edit)
        if result is None:
            edit["error"] = "没有产出 result.json"
            set_status(level, edit, "failed")
            say(f"修改失败：{edit['error']}")
            return Outcome(1)
        merged = level_edit.merge(level, edit, result)
    if not merged.unlock_requests and not merged.report.errors:
        _enter(on_phase, "geometry")
        geometry_check(level, edit, merged, blender, say)
    with lock:
        edit["checks"] = merged.report.to_dict()
        edit["summary"] = result.get("summary", "")
        say(format_report(edit["checks"]))
        if merged.unlock_requests and not merged.report.errors:
            edit["unlockRequests"] = merged.unlock_requests
            set_status(level, edit, "needs-unlock")
            print_requests(merged.unlock_requests, say)
            return Outcome(0, merged)
        if merged.report.errors:
            set_status(level, edit, "failed")
            say("修改失败：校验未通过")
            return Outcome(1, merged)
        edit["warningNotes"] = result.get("warningNotes", [])  # 合并没有错误时 result 已通过结构校验
        warnings = []
        if agent is not None and edit.get("warningRound", 0) == 0:
            warnings = warning_items(merged.report)
        if warnings:
            write_json(os.path.join(work_dir(level, edit["id"]), CHECKS_FILE), warnings)
            edit["warningRound"] = 1
            set_status(level, edit, "running")
    if warnings:
        return _warning_round(level, edit, agent, warnings, blender, say, lock, on_phase)
    pngs = []
    if blender:
        _enter(on_phase, "render")
        pngs = render_previews(level, edit, merged, blender, say)
    else:
        say("未找到 Blender，跳过对比图")
    with lock:
        set_status(level, edit, "review")
    added = sum(item["before"] is None for item in merged.patch)
    removed = sum(item["after"] is None for item in merged.patch)
    say(f"{edit['id']} 待确认：{edit['summary']}")
    say(f"新增 {added} · 修改 {len(merged.patch) - added - removed} · 删除 {removed}")
    if pngs:
        say(f"对比图：{os.path.dirname(pngs[0])}")
    return Outcome(0, merged, pngs)
