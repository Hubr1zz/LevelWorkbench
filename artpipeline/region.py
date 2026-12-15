"""区域包（区域编辑规范 4.2）：把一次修改涉及的物件导出到 work/，供 agent 或手工在 Blender 中修改。"""
import os
import shutil

from . import mathutil
from .level import EDITABLE, MODE_CELL, MODE_PICK, allowed_box, classify, rounded, write_json
from .level_edit import KIND_GENERATE, kind_of, work_dir
from .model import load_json

REGION_FILE = "region.json"
BLEND_FILE = "region.blend"  # 由 tools/region_bpy.py 的 blend 子命令生成
RESULT_FILE = "result.json"
TASK_FILE = "TASK.md"
SCRIPT_FILE = "edit.py"
HELPER_FILE = "region_bpy.py"   # 源文件在 <仓库>/tools/region_bpy.py
RENDER_DIR = "renders"
REFS_DIR = "refs"
STYLE_FILE = "style.json"
MAX_IMAGES = 6   # 随生成指令附给 agent 的图片上限
RUN_FILE = "run.cmd" if os.name == "nt" else "run.sh"
RUN_COMMAND = f".\\{RUN_FILE}" if os.name == "nt" else f"sh {RUN_FILE}"  # 带 .\：cmd 与 PowerShell 都可能不搜索当前目录
HELPER_SOURCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", HELPER_FILE)

SCRIPT_TEMPLATE = '''"""修改脚本：blender -b --factory-startup --python edit.py（可重复运行）"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bpy  # noqa: E402,F401
import region_bpy as region  # noqa: E402

region.load()

# ---- 在这里修改 ----

# ---- 修改结束 ----
region.render("after")
region.export("一句中文说明做了什么")
'''

TASK_TEMPLATE = """# 区域修改任务 {editId}

你在一个游戏关卡的局部区域里建模。当前目录是这次修改的工作目录，只能写这个目录里的文件；只用命令行完成，不要使用 MCP、浏览器等其他工具。

## 要做的修改
{prompt}

## 目录里有什么
- `region.json`：区域说明。`box` 是修改范围；`objects` 是相关物件，`identity` 为 `editable`（可改）、`locked`（锁定，只读）、`context`（上下文，只读）。坐标 Z 向上，单位米；角色身高 {characterHeight} 米。
- `meshes/`：这些物件现在的网格，只读。
- `region_bpy.py`：Blender 里用的辅助模块。
- `edit.py`：修改脚本模板，把你的建模代码写在里面。
- `{runFile}`：用无界面 Blender 运行 `edit.py`。

## 规则
- 只能修改、删除可改物件，以及新增物件。锁定和上下文物件不能动；新物件可以与它们穿插、贴合。
- 新增和修改后的物件，包围盒必须完全落在 `region.json` 的 `allowed` 范围内（{allowed}）。
- 单个物件的包围盒每个轴不超过格子边长 {cellSize}，超过就拆成几件。
- 每个新物件要设 `nav`：`walkable`（可行走的地面、台阶、桥面）、`blocked`（墙、柱、障碍）、`decor`（不参与行走判定的装饰）。
- 物件之间允许互相穿插，不需要焊成一个网格；但每个物件自身应是封闭的实体，并且要接在已有物件上，不要悬空。
- 完成修改确实必须改动某个锁定物件时，不要硬改：在脚本里调用 `region.request_unlock("<物件 ID>", "<理由>")` 后直接 `region.export(...)`，由用户决定。

## 做法
1. 读 `region.json`，弄清 box 里现在有什么。
2. 在 `edit.py` 里写 Blender Python（bpy）。脚本必须能从头重复运行：每次都从 `region.load()` 开始。
   - `region.load()`：把区域装进场景，三个集合 `editable` / `locked` / `context`，物体名就是物件 ID。
   - `region.get("<ID>")`：取物体。可改物体可以直接改网格或变换。
   - `region.add(obj, nav)`：把你新建的物体加入可改集合。没有 add 的物体不会被导出。
   - `region.remove("<ID>")`：删除可改物件。
   - `region.render("after")`：出 5 张检查图到 `renders/`（两个斜视角、box 顶面俯视、沿 X 和沿 Y 的剖面）。可改未动为浅灰，新增或改动为橙色，锁定为蓝色，上下文为深灰。`region.render_from(name, position, target)` 可以出任意机位。
   - `region.export("一句中文说明做了什么")`：写出 `result.json` 和 `out/*.glb`。
3. 运行：`{run}`。`region.export` 会检查每个物件的范围与尺寸，不合规就报错且不写 `result.json`，按提示改脚本重跑。
4. 看 `renders/` 里的图，确认修改符合描述、比例合理、没有悬空或明显穿帮。不满意就改脚本重跑。

## 完成标准
`result.json` 存在（导出没有报错）、检查图符合描述。最后用一两句中文说明做了什么、还有什么不确定。
"""

GENERATE_TEMPLATE = """# 分块生成任务 {editId}

你在把一个游戏关卡的粗层灰模逐块替换成正式模型。当前目录是这次生成的工作目录，只能写这个目录里的文件；只用命令行完成，不要使用 MCP、浏览器等其他工具。

## 要生成的范围
{target}。`region.json` 里 `identity` 为 `editable` 的物件是这一块现在的粗层：它们只表示位置、体量和走向，是要被你替换掉的。
{extra}
## 依据
- `region.json` 的 `intent` 是整个场景的意图；`sources` 说明每个粗层物件来自哪个形体或群落（名称、角色、模板、预期高度），`refs` 是它的参考图（在 `refs/` 里）。
- `cameras` 列出能看到这一块的关键机位和它们的目标画面（`paintover`，在 `refs/` 里）。没有 `cameras` 说明关键机位看不到这里，按风格和邻近物件来做。
- `style.json`（如果有）是项目的形体语言：轮廓夸张程度、倒角、细节密度。
- `identity` 为 `locked` / `context` 的物件是周围已有的东西，只读。其中有的已经是正式模型，你做的要和它们接得上、风格一致。

## 规则
- 这一块的每个粗层物件都要被替换：直接改造它，或者新建替代物之后 `region.remove("<ID>")`。导出时原样留着的粗层物件会报错。
- 大形不变：每个替代物保持它替换的粗层物件的位置、体量和走向，只做细化（轮廓起伏、倒角、结构细节）。不要挪位置，不要改变整体尺寸。
- 粗层里能站人的面（顶面、平台、台阶）替换后还要能站：高度不变，坡度不超过原来，头顶净空不减。角色身高 {characterHeight} 米。
- 每个新物件要写 `source`：它细化的是哪个来源，取被替换物件的 `source`。`nav` 沿用被替换物件的 `nav`。
{rangeRules}- 物件之间允许互相穿插，不需要焊成一个网格；每个物件自身应是封闭的实体，法线朝外，不要悬空。
- 只做形体，不做材质和贴图。

## 做法
1. 读 `region.json`，看 `refs/` 里的图，弄清这一块是什么、该长成什么样。
2. 在 `edit.py` 里写 Blender Python（bpy）。脚本必须能从头重复运行：每次都从 `region.load()` 开始。
   - `region.load()`：把区域装进场景，三个集合 `editable` / `locked` / `context`，物体名就是物件 ID。
   - `region.get("<ID>")`：取物体。粗层物体可以直接改网格（改过就算替换了）。
   - `region.add(obj, nav, name=None, source="<来源 ID>")`：把你新建的物体加入结果。没有 add 的物体不会被导出。
   - `region.remove("<ID>")`：删除粗层物件。
   - `region.render("after")`：出 5 张检查图到 `renders/`（两个斜视角、顶面俯视、沿 X 和沿 Y 的剖面）。新增或改动为橙色，锁定为蓝色，上下文为深灰。`region.render_from(name, position, target)` 可以出任意机位。
   - `region.export("一句中文说明做了什么")`：写出 `result.json` 和 `out/*.glb`。
3. 运行：`{run}`。`region.export` 会检查上面的规则，不合规就报错且不写 `result.json`，按提示改脚本重跑。
4. 看 `renders/` 里的图：大形没变、细节符合参考、和周围接得上、没有悬空或明显穿帮。不满意就改脚本重跑。

## 完成标准
`result.json` 存在（导出没有报错）、检查图符合上面的要求。最后用一两句中文说明做了什么、还有什么不确定。
"""


CELL_RULES = '- 新物件的包围盒必须完全落在 `allowed` 范围内（{allowed}），包围盒中心必须在本块范围内；每个轴不超过格子边长 {cellSize}，超过就拆成几件。\n- 很多形体比一格大，被格面切成了几段，另外几段在邻格。切口处不要封成一个平整的端面：让你的物件伸出格面一点（`allowed` 比本块大就是为了这个），截面的形状和位置对齐邻格那一段——邻格已经是正式模型就对齐它，还是粗层就对齐粗层的截面。\n'
PICK_RULES = '- 新物件的包围盒必须完全落在 `allowed` 范围内（{allowed}），也就是被替换物件原来的包围盒。它是超大物件，不受格子边长限制，不需要按格子拆开；替代物仍会作为超大物件整体锁定。\n'

def _box(box): return {"min": list(box[0]), "max": list(box[1])}



def matrix_of(transform):
    """4×4 行主序世界矩阵。"""
    linear, translation = mathutil.make_transform(transform.get("position"), transform.get("rotationDeg"), transform.get("scale"))
    return [list(linear[row]) + [translation[row]] for row in range(3)] + [[0.0, 0.0, 0.0, 1.0]]


def _entry(level, edit, obj, identity, mesh, changed):
    entry = {"id": obj["id"]}
    entry.update({key: obj[key] for key in ("name", "source") if key in obj})
    entry.update(identity=identity, mesh=mesh, matrix=matrix_of(obj["transform"]), nav=obj["nav"], aabb=obj["aabb"])
    if obj.get("oversized"):
        entry["oversized"] = True
    if obj["id"] in changed:
        entry["changed"] = True
    if obj["id"] in edit.get("unlocked", []):
        entry["allowed"] = _box(allowed_box(level, edit, obj))
    return entry


def region_data(level, edit, objects, identities, mesh_of, changed=()):
    """区域 JSON：objects 中只输出 identities 里有的物件；mesh_of(obj) 给出写入的网格路径。"""
    meta = level.scene.data["meta"]
    data = {"editId": edit["id"], "kind": kind_of(edit), "mode": edit["mode"], "prompt": edit.get("prompt", ""), "box": edit["box"], "allowed": _box(allowed_box(level, edit)), "grid": level.data["grid"], "bounds": meta["bounds"]}
    if edit["mode"] == MODE_CELL:
        data.update(cell=edit["cell"], cellBox=_box(level.cell_box(edit["cell"])))
    if "scale" in meta:
        data["characterHeight"] = meta["scale"]["characterHeight"]
    data["objects"] = [_entry(level, edit, obj, identities[obj["id"]], mesh_of(obj), changed) for obj in objects if obj["id"] in identities]
    return data


def _run_script(blender):
    """运行脚本：agent 的命令行对带空格的路径转义不可靠，把 Blender 路径包在脚本里。"""
    if os.name == "nt":
        return f'@echo off\r\nchcp 65001 >nul\r\ncd /d "%~dp0"\r\n"{blender}" -b --factory-startup --python-exit-code 1 --python edit.py\r\n'
    return f'#!/bin/sh\ncd "$(dirname "$0")" && "{blender}" -b --factory-startup --python-exit-code 1 --python edit.py\n'


def _write_text(path, text):
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def _copy(source, target):
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copyfile(source, target)


def _pick(item, keys): return {key: item[key] for key in keys if key in item}


def _template_field(template): return {"template": template["name"]} if "name" in template else {}


def _ref_entries(scene, ref_ids, work):
    """参考图条目：在 scene.refs 里登记且文件存在的那些，文件复制到 work/refs/。"""
    refs, entries = scene.index("refs"), []
    for ref_id in dict.fromkeys(ref_ids):
        ref = refs.get(ref_id)
        if ref is None or not scene.exists(ref.get("path")):
            continue
        name = os.path.basename(ref["path"])
        _copy(scene.resolve(ref["path"]), os.path.join(work, REFS_DIR, name))
        entries.append({"id": ref_id, **_pick(ref, ("kind", "dims")), "file": f"{REFS_DIR}/{name}"})
    return entries


def _form_source(scene, form, work):
    template = scene.index("templates").get(form.get("template"), {})
    entry = {"id": form["id"], "kind": "form", **_pick(form, ("name", "role", "depthBand", "expectedHeight")), **_template_field(template), "nav": form.get("nav", "auto")}
    entry["refs"] = _ref_entries(scene, form.get("refs", []) + template.get("refs", []), work)
    return entry


def _colony_source(scene, source_id, work):
    """群落实例 <colonyId>#<n>：群落的名称与深度带、该实例模板的名称。找不到群落时只给 ID。"""
    colony = scene.index("colonies").get(source_id.split("#")[0])
    if colony is None:
        return {"id": source_id, "refs": []}
    instance = next((item for item in scene.instances(colony) if item["id"] == source_id), {})
    template = scene.index("templates").get(instance.get("templateId"), {})
    entry = {"id": source_id, "kind": "colony", **_pick(colony, ("name", "depthBand")), **_template_field(template)}
    entry["refs"] = _ref_entries(scene, colony.get("refs", []) + template.get("refs", []), work)
    return entry


def _source_entry(scene, source_id, work):
    form = scene.index("forms").get(source_id)
    if form is not None:
        return _form_source(scene, form, work)
    return _colony_source(scene, source_id, work)


def _camera_entries(scene, box, work):
    """能看到 box（8 个角点或中心任一在视锥内）且 paintover 文件存在的机位；paintover 复制到 work/refs/。"""
    points = mathutil.aabb_corners(box) + [mathutil.aabb_center(box)]
    entries = []
    for camera in scene.data.get("cameras", []):
        paintover = camera.get("stage2Paintover")
        if not scene.exists(paintover) or not any(mathutil.in_frustum(point, camera["position"], camera["target"], camera["fovDeg"], scene.aspect) for point in points):
            continue
        relative = f"{REFS_DIR}/paintover_{camera['id']}{os.path.splitext(paintover)[1]}"
        _copy(scene.resolve(paintover), os.path.join(work, relative))
        entries.append({**_pick(camera, ("id", "name", "position", "target", "fovDeg")), "paintover": relative})
    return entries


def _references(level, edit, identities, work):
    """生成的参考资料（并入 region.json）：场景意图、被替换物件的来源、看得到这一块的机位、风格文件。文件复制进 work/。"""
    scene, objects = level.scene, level.index()
    meta = scene.data["meta"]
    data = _pick(meta, ("intent",))
    source_ids = dict.fromkeys(objects[obj_id]["source"] for obj_id, identity in identities.items() if identity == EDITABLE and "source" in objects[obj_id])
    data["sources"] = [_source_entry(scene, source_id, work) for source_id in source_ids]
    cameras = _camera_entries(scene, (edit["box"]["min"], edit["box"]["max"]), work)
    if cameras:
        data["cameras"] = cameras
    if scene.exists(meta.get("style")):
        shutil.copyfile(scene.resolve(meta["style"]), os.path.join(work, STYLE_FILE))
        data["style"] = STYLE_FILE
    return data


def export_package(level, edit, blender="blender"):
    """重建 work/：网格副本、region.json、region_bpy.py、edit.py 模板、运行脚本、TASK.md；生成时另有 refs/ 与 style.json。返回 work 目录。"""
    work = work_dir(level, edit["id"])
    if os.path.isdir(work):
        shutil.rmtree(work)  # 连同上一轮的 result.json 一起清掉
    os.makedirs(work)
    identities = classify(level, edit)
    for mesh in dict.fromkeys(obj["mesh"] for obj in level.data["objects"] if obj["id"] in identities):
        _copy(level.resolve(mesh), os.path.join(work, mesh))
    data = region_data(level, edit, level.data["objects"], identities, lambda obj: obj["mesh"])
    if kind_of(edit) == KIND_GENERATE:
        data.update(_references(level, edit, identities, work))
    write_json(os.path.join(work, REGION_FILE), data)
    shutil.copyfile(HELPER_SOURCE, os.path.join(work, HELPER_FILE))
    _write_text(os.path.join(work, SCRIPT_FILE), SCRIPT_TEMPLATE)
    _write_text(os.path.join(work, RUN_FILE), _run_script(blender))
    _write_text(os.path.join(work, TASK_FILE), task_text(level, edit))
    return work


def _merged_mesh(level, merged):
    """合并结果中物件网格的绝对路径：本次新增的网格指向 work/ 内的源文件，其余指向 level/ 内。"""
    sources = {destination: source for source, destination in merged.files}
    return lambda obj: sources.get(obj["mesh"], level.resolve(obj["mesh"]))


def preview_data(level, edit, merged):
    """前后对比用的两份区域 JSON（网格为绝对路径）：(当前 level.json, 合并结果)。"""
    identities = classify(level, edit)
    before = region_data(level, edit, level.data["objects"], identities, lambda obj: level.resolve(obj["mesh"]))
    changed = {item["id"] for item in merged.patch if item["after"] is not None}
    after = region_data(level, edit, merged.objects, {**identities, **dict.fromkeys(changed, EDITABLE)}, _merged_mesh(level, merged), changed)
    return before, after


def _geometry_entry(obj, mesh):
    entry = {"id": obj["id"], "mesh": mesh, "transform": obj["transform"], "nav": obj["nav"]}
    if "source" in obj:
        entry["source"] = obj["source"]
    return entry


def _patch_kind(item):
    if item["before"] is None:
        return "add"
    if item["after"] is None:
        return "remove"
    return "modify"


def check_data(level, edit, merged):
    """几何检查（tools/level_geometry.py）的输入：修改前后的全部物件（网格为绝对路径）与 patch 中各物件的改动种类。"""
    merged_mesh = _merged_mesh(level, merged)
    return {"scene": level.scene.path, "level": level.path, "editId": edit["id"], "box": edit["box"], "margin": level.setting("contextMargin"), "leakRays": level.setting("leakRays"),
            "before": [_geometry_entry(obj, level.resolve(obj["mesh"])) for obj in level.data["objects"]],
            "after": [_geometry_entry(obj, merged_mesh(obj)) for obj in merged.objects],
            "patch": [{"id": item["id"], "kind": _patch_kind(item)} for item in merged.patch]}


def package_images(work):
    """随生成指令附给 agent 看的图片（绝对路径）：先各机位 paintover，再各来源的参考图，去重后最多 MAX_IMAGES 张。不是生成时为空。"""
    data = load_json(os.path.join(work, REGION_FILE))
    if data.get("kind") != KIND_GENERATE:
        return []
    files = [camera["paintover"] for camera in data.get("cameras", [])] + [ref["file"] for source in data.get("sources", []) for ref in source["refs"]]
    return [os.path.abspath(os.path.join(work, file)) for file in dict.fromkeys(files)][:MAX_IMAGES]


def _span(box): return f"{rounded(box[0])} ~ {rounded(box[1])}"


def _generate_target(level, edit):
    if edit["mode"] == MODE_CELL:
        return f"格子 {'·'.join(map(str, edit['cell']))}（范围 {_span(level.cell_box(edit['cell']))}）"
    obj = level.index().get(edit["picked"], {})
    return f"超大物件 {obj.get('name') or edit['picked']}（{edit['picked']}）"


def task_text(level, edit):
    """给 agent 的指令全文：区域修改用 TASK_TEMPLATE，分块生成用 GENERATE_TEMPLATE。"""
    allowed = allowed_box(level, edit)
    height = level.scene.data["meta"].get("scale", {}).get("characterHeight", "?")
    if kind_of(edit) != KIND_GENERATE:
        return TASK_TEMPLATE.format(editId=edit["id"], prompt=edit.get("prompt", ""), characterHeight=height, allowed=_span(allowed), cellSize=rounded(level.cell_size), runFile=RUN_FILE, run=RUN_COMMAND)
    prompt = edit.get("prompt", "").strip()
    extra = f"\n## 补充要求\n{prompt}\n" if prompt else ""
    rules = PICK_RULES if edit["mode"] == MODE_PICK else CELL_RULES
    return GENERATE_TEMPLATE.format(editId=edit["id"], target=_generate_target(level, edit), extra=extra, characterHeight=height, rangeRules=rules.format(allowed=_span(allowed), cellSize=rounded(level.cell_size)), run=RUN_COMMAND)
