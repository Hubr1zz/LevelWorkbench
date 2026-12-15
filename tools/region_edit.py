"""区域修改（区域编辑规范第 4 节）：取出区域包、交给 agent 在 Blender 中修改、合并校验、确认与撤销。

python tools/region_edit.py start <scene.json> (--box X0 Y0 Z0 X1 Y1 Z1 | --pick ID | --cell I J K) --prompt "…" [--no-agent]
python tools/region_edit.py start <scene.json> --generate (--cell I J K | --pick ID) [--prompt "…"] [--no-agent]   分块生成（第 5 节）
python tools/region_edit.py unlock <scene.json> <editId> <物件 ID>… [--no-agent]
python tools/region_edit.py check <scene.json> <editId>
python tools/region_edit.py review <scene.json> <editId>
python tools/region_edit.py accept|reject|undo <scene.json> <editId>
python tools/region_edit.py list <scene.json>
通用选项：[--blender PATH] [--codex PATH] [--model NAME]

check 只读，不改状态；--no-agent 只导出区域包，手工修改后运行 review。
review 与 check 在合并没有错误时还会在 Blender 中对比修改前后的几何（tools/level_geometry.py），给出告警。
"""
import argparse
import os
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tools")]

from artpipeline import level_edit  # noqa: E402
from artpipeline.level import CONTEXT, EDITABLE, LOCKED, MODE_BOX, MODE_CELL, MODE_PICK, level_path, load_level, rounded  # noqa: E402
from artpipeline.level_edit import KIND_EDIT, KIND_GENERATE, EditError  # noqa: E402
from artpipeline.model import load_scene  # noqa: E402
from artpipeline.region import export_package  # noqa: E402
from check_all import blender_candidates  # noqa: E402
from workbench import level_flow  # noqa: E402
from workbench.agents import CodexAgent, find_codex  # noqa: E402
from workbench.level_flow import build_blend, geometry_check, load_result, print_requests, render_previews, run_agent  # noqa: E402,F401

TOOL = os.path.abspath(__file__)
PROMPT_PREVIEW = 30


def _command(action, level, edit_id, *extra): return " ".join([f'"{sys.executable}"', f'"{TOOL}"', action, f'"{level.scene.path}"', edit_id, *extra])


def review(level, edit, blender):
    """合并校验 agent 的结果，按结果把状态置为 needs-unlock / failed / review，并打印下一步命令。返回退出码。"""
    outcome = level_flow.review(level, edit, blender)
    if edit["status"] == "needs-unlock":
        ids = list(dict.fromkeys(request["id"] for request in edit["unlockRequests"]))
        print(f"同意解锁：{_command('unlock', level, edit['id'], *ids)}")
        print(f"丢弃修改：{_command('reject', level, edit['id'])}")
    if edit["status"] == "review":
        print(f"接受：{_command('accept', level, edit['id'])}")
        print(f"丢弃：{_command('reject', level, edit['id'])}")
    return outcome.code


def check(level, edit, blender):
    """只读自检：不写任何文件、不改状态。"""
    result = load_result(level, edit)
    if result is None:
        print("没有 result.json")
        return 1
    merged = level_edit.merge(level, edit, result)
    if not merged.unlock_requests and not merged.report.errors:
        geometry_check(level, edit, merged, blender)
    merged.report.print_text()
    print_requests(merged.unlock_requests)
    if merged.report.errors:
        return 1
    print("可以合并")
    return 0


def accept(level, edit):
    if edit["status"] != "review":
        print(f"{edit['id']} 状态为 {edit['status']}，只能接受待确认（review）的修改")
        return 1
    result = load_result(level, edit)
    if result is None:
        print("没有 result.json")
        return 1
    level_edit.accept(level, edit, level_edit.merge(level, edit, result))
    print(f"已接受 {edit['id']}")
    return 0


def _blender(args):
    candidates = [args.blender] if args.blender else blender_candidates()
    return candidates[0] if candidates else None


def _load_edit(level, edit_id):
    try:
        return level_edit.load_edit(level, edit_id)
    except OSError:
        raise EditError(f"没有这个修改：{edit_id}") from None


def _tools(args):
    """agent 模式需要的 (blender, codex)；缺一个时打印提示并返回 None。在取出或解锁之前检查，免得占住范围。"""
    blender, codex = _blender(args), find_codex(args.codex)
    if not blender:
        print("未找到 Blender：用 --blender 指定，或设置环境变量 ARTPIPELINE_BLENDER")
        return None
    if not codex:
        print("未找到 Codex：用 --codex 指定，或设置环境变量 ARTPIPELINE_CODEX")
        return None
    return blender, codex


def _proceed(args, level, edit, tools):
    """取出或解锁之后：--no-agent 只导出区域包，否则交给 agent 并审阅。"""
    if args.no_agent:
        blender = _blender(args)
        work = export_package(level, edit, blender or "blender")
        print(f"区域包：{work}")
        blend = build_blend(work, blender) if blender else None
        if blend:
            print(f"在 Blender 中打开 {blend} 修改，改完在文本编辑器里运行 export_region（Alt+P）")
        print(f"修改完成后运行：{_command('review', level, edit['id'])}")
        return 0
    blender, codex = tools
    if not run_agent(level, edit, CodexAgent(codex, args.model), blender):
        return 1
    return review(level, edit, blender)


def _start(args, level):
    tools = None
    if not args.no_agent:
        tools = _tools(args)
        if tools is None:
            return 1
    mode = MODE_BOX
    if args.pick:
        mode = MODE_PICK
    if args.cell:
        mode = MODE_CELL
    box = {"min": args.box[:3], "max": args.box[3:]} if args.box else None
    kind = KIND_GENERATE if args.generate else KIND_EDIT
    edit = level_edit.begin(level, mode, box=box, picked=args.pick, cell=args.cell, prompt=args.prompt, kind=kind)
    counts = Counter(edit["identities"].values())
    print(f"已取出 {edit['id']}：可改 {counts[EDITABLE]} · 锁定 {counts[LOCKED]} · 上下文 {counts[CONTEXT]}")
    return _proceed(args, level, edit, tools)


def _unlock(args, level):
    tools = None
    if not args.no_agent:
        tools = _tools(args)
        if tools is None:
            return 1
    edit = _load_edit(level, args.edit_id)
    edit.pop("unlockRequests", None)
    level_edit.approve_unlock(level, edit, args.ids)
    print(f"已解锁 {'、'.join(args.ids)}，{edit['id']} 重新取出")
    return _proceed(args, level, edit, tools)


def _review(args, level):
    edit = _load_edit(level, args.edit_id)
    if edit["status"] not in level_edit.ACTIVE:
        print(f"{edit['id']} 状态为 {edit['status']}，不能再审阅")
        return 1
    return review(level, edit, _blender(args))


def _reject(args, level):
    level_edit.reject(level, _load_edit(level, args.edit_id))
    print(f"已丢弃 {args.edit_id}")
    return 0


def _undo(args, level):
    level_edit.undo(level, _load_edit(level, args.edit_id))
    print(f"已撤销 {args.edit_id}")
    return 0


def _list(args, level):
    edits = level_edit.list_edits(level)
    if not edits:
        print("还没有修改")
    for edit in edits:
        box = edit["box"]
        mode = edit["mode"]
        if level_edit.kind_of(edit) == KIND_GENERATE:
            mode += " gen"
        print(f"{edit['id']}  {edit['status']:<12}  {mode:<8}  {rounded(box['min'])} ~ {rounded(box['max'])}  {edit.get('prompt', '')[:PROMPT_PREVIEW]}")
    return 0


COMMANDS = {
    "start": _start,
    "unlock": _unlock,
    "check": lambda args, level: check(level, _load_edit(level, args.edit_id), _blender(args)),
    "review": _review,
    "accept": lambda args, level: accept(level, _load_edit(level, args.edit_id)),
    "reject": _reject,
    "undo": _undo,
    "list": _list,
}


def _arguments():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("scene")
    common.add_argument("--blender", help="Blender 可执行文件，默认取 ARTPIPELINE_BLENDER 或 PATH 上的 blender")
    common.add_argument("--codex", help="codex 可执行文件，默认取 ARTPIPELINE_CODEX、PATH 上的 codex 或 Codex 桌面版自带的")
    common.add_argument("--model", help="agent 用的模型，默认取 ARTPIPELINE_CODEX_MODEL，都没有时用 Codex 自己的默认配置")
    parser = argparse.ArgumentParser(description="区域修改：取出、agent 修改、审阅、接受与撤销")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", parents=[common], help="框选 / 点选 / 整格取出一个修改")
    target = start.add_mutually_exclusive_group(required=True)
    target.add_argument("--box", type=float, nargs=6, metavar=("X0", "Y0", "Z0", "X1", "Y1", "Z1"))
    target.add_argument("--pick", metavar="ID")
    target.add_argument("--cell", type=int, nargs=3, metavar=("I", "J", "K"))
    start.add_argument("--prompt", default="", help="一句话描述要做的修改；--generate 时为可选的补充要求")
    start.add_argument("--generate", action="store_true", help="分块生成：把整格或一个超大物件的粗层替换成正式模型")
    start.add_argument("--no-agent", action="store_true", help="只导出区域包，手工修改")
    unlock = commands.add_parser("unlock", parents=[common], help="同意解锁锁定物件并重新修改")
    unlock.add_argument("edit_id")
    unlock.add_argument("ids", nargs="+", metavar="ID")
    unlock.add_argument("--no-agent", action="store_true", help="只重新导出区域包")
    for name, description in (("check", "只读自检 work/result.json"), ("review", "合并校验并出前后对比图"), ("accept", "接受待确认的修改"), ("reject", "丢弃修改"), ("undo", "撤销已接受的修改")):
        commands.add_parser(name, parents=[common], help=description).add_argument("edit_id")
    commands.add_parser("list", parents=[common], help="列出全部修改")
    args = parser.parse_args()
    if args.command != "start":
        return args
    if args.generate and args.box:
        parser.error("--generate 只能配 --cell 或 --pick")
    if not args.generate and not args.no_agent and not args.prompt.strip():
        parser.error("交给 agent 修改时必须给出 --prompt")
    return args


def main():
    args = _arguments()
    scene = load_scene(args.scene)
    if not os.path.isfile(level_path(scene)):
        print("没有落地几何，先运行 tools/level_bootstrap.py")
        return 1
    level = load_level(scene)
    try:
        return COMMANDS[args.command](args, level)
    except EditError as error:
        print(error)
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
