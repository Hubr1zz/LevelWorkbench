"""最简回归测试（无 pytest）：python tests/run_tests.py

数据层直接调 API；工作台用 TestClient；设置了 ARTPIPELINE_BLENDER 时再跑几何层与出图用例。
"""
import contextlib
import copy
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from artpipeline import navigation  # noqa: E402
from artpipeline.glb import GlbError, load_mesh, load_points  # noqa: E402
from artpipeline.heightfield import Heightfield, decode_png  # noqa: E402
from artpipeline.level import (CONTEXT, EDITABLE, MODE_CELL, MODE_SELECT, STRUCTURE, TERRAIN, Level, allowed_box, box_inside, box_of, cells_adjacent, classify, expand_box, load_level,  # noqa: E402
                               new_level_data, object_aabb, select_by_box, selected_of, selection_box)
from artpipeline.level_edit import KIND_GENERATE, EditError, accept, approve_unlock, begin, edit_dir, kind_of, load_edit, merge, reject, undo, work_dir  # noqa: E402
from artpipeline.level_edit import preview as preview_selection  # noqa: E402
from artpipeline.region import (CHECKS_FILE, HELPER_FILE, HELPER_SOURCE, MAX_IMAGES, REGION_FILE, RENDER_DIR, RESULT_FILE, RUN_COMMAND, RUN_FILE, SCRIPT_FILE, TASK_FILE, check_data,  # noqa: E402
                                export_package, package_images, preview_data, task_text, warning_text)
from artpipeline.mathutil import aabb_center, aabb_of_points, aabb_union  # noqa: E402
from artpipeline.model import Scene, load_scene, parts_aabb  # noqa: E402
from artpipeline.report import Report  # noqa: E402
from artpipeline.rules import validate_scene  # noqa: E402
from check_all import run_geometry, run_render  # noqa: E402
import region_edit  # noqa: E402
from workbench.agents import AgentError, BoardAgent, CodexAgent  # noqa: E402
from workbench.board_flow import ASSETS_SCHEMA, DISCUSS_SCHEMA  # noqa: E402

EXAMPLE_DIR = os.path.join(ROOT, "examples", "cup_colony")
BASE = json.load(open(os.path.join(EXAMPLE_DIR, "scene.json"), encoding="utf-8"))
SPACE_BOARD = json.load(open(os.path.join(EXAMPLE_DIR, "boards", "space", "board.json"), encoding="utf-8"))
_failures = []


def _find(items, item_id): return next(item for item in items if item["id"] == item_id)


def _write_bytes(path, blob):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(blob)


def _write(temp_root, name, scene, with_refs=False, boards=None, files=None):
    """写出用例目录：复制风格文件与示例 boards/；boards 为 {目录名: 看板} 覆盖写入，files 为 {相对路径: 字节}。"""
    case_dir = os.path.join(temp_root, name)
    os.makedirs(os.path.join(case_dir, "refs"), exist_ok=True)
    shutil.copy(os.path.join(EXAMPLE_DIR, "style.json"), case_dir)
    example_boards = os.path.join(EXAMPLE_DIR, "boards")
    if os.path.isdir(example_boards):
        shutil.copytree(example_boards, os.path.join(case_dir, "boards"), dirs_exist_ok=True)
    for dir_name, board in (boards or {}).items():
        _write_bytes(os.path.join(case_dir, "boards", dir_name, "board.json"), json.dumps(board, ensure_ascii=False).encode("utf-8"))
    for relative, blob in (files or {}).items():
        _write_bytes(os.path.join(case_dir, relative), blob)
    if with_refs:
        for ref in scene["refs"]:
            _write_bytes(os.path.join(case_dir, ref["path"]), b"dummy")
    path = os.path.join(case_dir, "scene.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(scene, handle, ensure_ascii=False)
    return path


def _check(name, passed, detail=""):
    print(f"{'PASS' if passed else 'FAIL'} {name}{'' if passed else '  ' + detail}")
    if not passed:
        _failures.append(name)


def _mutate(mutation):
    scene = copy.deepcopy(BASE)
    mutation(scene)
    return scene


def _raise_lower(scene): _find(scene["forms"], "f_lower")["transform"]["position"][2] += 5


def _move_lip_outward(scene):
    lip = _find(scene["water"], "w_fall_main")["lip"]
    radial = (lip[0] ** 2 + lip[1] ** 2) ** 0.5
    lip[0] += lip[0] / radial * 10
    lip[1] += lip[1] / radial * 10


def _anchor_cycle(scene):
    _find(scene["forms"], "f_side_1")["anchor"]["to"] = "f_side_2"
    _find(scene["forms"], "f_side_2")["anchor"]["to"] = "f_side_1"


def _fall_uphill(scene):
    fall = _find(scene["water"], "w_fall_main")
    fall["from"], fall["to"] = "w_lower_pool", "w_hero_pool"


APPROVAL = {"by": "tester", "date": "2026-12-03"}


MUTATIONS = {
    "id.duplicate": lambda s: _find(s["cameras"], "cam_rim").update(id="cam_overview"),
    "id.unknown": lambda s: _find(s["forms"], "f_hero").update(template="tpl_missing"),
    "ref.ai-not-mood": lambda s: _find(s["refs"], "r_ai_mood").update(trust="canon"),
    "ref.approved-not-ai": lambda s: _find(s["refs"], "r_cup_design").update(trust="approved", approval=APPROVAL),
    "ref.approval-missing": lambda s: _find(s["refs"], "r_ai_mood").update(trust="approved"),
    "provenance.missing": lambda s: _find(s["forms"], "f_lower").pop("refs"),
    "anchor.floating": _raise_lower,
    "anchor.cycle": _anchor_cycle,
    "form.height-out-of-range": lambda s: _find(s["forms"], "f_hero")["transform"].update(scale=2.0),
    "colony.infeasible": lambda s: _find(s["colonies"], "c_mid").update(count=100),
    "water.fall-uphill": _fall_uphill,
    "camera.subject-out-of-frame": lambda s: _find(s["cameras"], "cam_overview").update(target=[0, -400, 90]),
    "nav.missing": lambda s: s.pop("navigation"),
    "nav.zone-range": lambda s: s["navigation"].setdefault("zones", []).append({"id": "z_bad", "kind": "blocked", "region": [[0, 0], [1, 0], [1, 1]], "zRange": [5, 5]}),
    "bounds.outside": lambda s: s["navigation"].update(spawn=[0, 0, 1000]),
}


# ---- 高度场 ----
def _png_chunk(kind, body): return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def _png(rows):
    """8 位灰度、过滤类型 0 的最小 PNG。"""
    header = struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, 0, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(row) for row in rows)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", header) + _png_chunk(b"IDAT", zlib.compress(raw)) + _png_chunk(b"IEND", b"")


HEIGHT_ROWS = [[0, 128, 255], [64, 128, 192], [255, 0, 64]]
HEIGHT_PNG = _png(HEIGHT_ROWS)
HEIGHT_BASE = {"kind": "heightfield", "image": "terrain/height.png", "origin": [-400, -250], "size": [800, 700], "heightRange": [-60, -52]}
HEIGHTFIELD = Heightfield(decode_png(HEIGHT_PNG), HEIGHT_BASE)
HEIGHT_FILES = {HEIGHT_BASE["image"]: HEIGHT_PNG}
ROCK_XY = (-200, -200)


def _pixel_height(i, j): return -60 + 8 * HEIGHT_ROWS[j][i] / 255


def _heightfield_scene(rock_offset=0.0):
    scene = copy.deepcopy(BASE)
    scene["terrain"]["base"] = copy.deepcopy(HEIGHT_BASE)
    position = [ROCK_XY[0], ROCK_XY[1], HEIGHTFIELD.height_at(*ROCK_XY) + rock_offset]
    proxy = {"kind": "primitive", "shape": "box", "dims": {"x": 4, "y": 4, "z": 2}}
    scene["forms"].append({"id": "f_rock", "name": "岩块", "role": "structure", "depthBand": "mid", "proxy": proxy, "transform": {"position": position}, "anchor": {"to": "terrain", "mode": "rest"}, "refs": ["r_cup_design"]})
    return scene


def _heightfield_cases(temp_root):
    corners = [((-400, 450), (0, 0)), ((400, 450), (2, 0)), ((-400, -250), (0, 2)), ((400, -250), (2, 2)), ((0, 100), (1, 1))]
    sampled = all(abs(HEIGHTFIELD.height_at(*xy) - _pixel_height(*pixel)) < 1e-9 for xy, pixel in corners)
    _check("高度场四角与中心采样等于对应像素高度，矩形外为 None", sampled and HEIGHTFIELD.height_at(400.1, 0) is None and HEIGHTFIELD.height_at(0, -250.1) is None)
    report = validate_scene(_write(temp_root, "heightfield", _heightfield_scene(), files=HEIGHT_FILES))
    _check("高度场场景数据层 0 错误", not report.errors, json.dumps(report.errors, ensure_ascii=False))
    report = validate_scene(_write(temp_root, "heightfield_floating", _heightfield_scene(5.0), files=HEIGHT_FILES))
    _check("f_rock 抬高 5 米 → anchor.floating", "anchor.floating" in report.codes(), f"实际：{sorted(report.codes())}")
    report = validate_scene(_write(temp_root, "heightfield_missing", _heightfield_scene()))
    _check("高度图缺失 → terrain.heightmap-missing 且 0 错误", "terrain.heightmap-missing" in report.codes() and not report.errors, json.dumps(report.errors, ensure_ascii=False))
    report = validate_scene(_write(temp_root, "heightfield_invalid", _heightfield_scene(), files={HEIGHT_BASE["image"]: b"not a png"}))
    _check("高度图不是 PNG → terrain.heightmap-invalid", "terrain.heightmap-invalid" in report.codes(), f"实际：{sorted(report.codes())}")


# ---- 看板 ----
def _ref_origin(scene): _find(scene["refs"], "r_ai_mood")["origin"] = {"board": "nope", "round": 1}


BOARD_CASES = [
    ("看板 id 与目录名不符 → board.invalid", "board.invalid", BASE, {"space": {**SPACE_BOARD, "id": "other"}}),
    ("看板 confirmed 未登记 → board.unregistered", "board.unregistered", BASE, {"space": {**SPACE_BOARD, "confirmed": [{"path": "refs/x.png", "refId": "r_missing"}]}}),
    ("form 看板 target 不存在 → id.unknown", "id.unknown", BASE, {"form_x": {**SPACE_BOARD, "id": "form_x", "kind": "form", "target": "tpl_missing"}}),
    ("参考 origin 指向不存在的看板 → id.unknown", "id.unknown", _mutate(_ref_origin), None),
]


def _board_cases(temp_root):
    for index, (name, code, scene, boards) in enumerate(BOARD_CASES):
        report = validate_scene(_write(temp_root, f"board_{index}", scene, boards=boards))
        _check(name, code in report.codes(), f"实际：{sorted(report.codes())}")


def _data_cases(temp_root):
    report = validate_scene(_write(temp_root, "example", BASE))
    _check("示例数据层 0 错误", not report.errors, json.dumps(report.errors, ensure_ascii=False))
    gate_report = validate_scene(_write(temp_root, "example_gate", BASE), "stage1")
    _check("示例 --gate stage1 未通过", any(entry["code"].startswith("gate.stage1.") for entry in gate_report.errors))
    refs_path = _write(temp_root, "with_refs", BASE, with_refs=True)
    passed = validate_scene(refs_path, "stage1")
    _check("补齐参考图后 --gate stage1 通过", not passed.errors, json.dumps(passed.errors, ensure_ascii=False))
    mood_space = _mutate(lambda s: _find(s["refs"], "r_descent_panel").update(trust="mood"))
    mood_report = validate_scene(_write(temp_root, "mood_space", mood_space, with_refs=True), "stage1")
    _check("空间参考仅有 mood → gate.stage1.space-ref", "gate.stage1.space-ref" in mood_report.codes(), f"实际：{sorted(mood_report.codes())}")
    approved_space = _mutate(lambda s: _find(s["refs"], "r_descent_panel").update(kind="ai_generated", trust="approved", approval=APPROVAL))
    approved_report = validate_scene(_write(temp_root, "approved_space", approved_space, with_refs=True), "stage1")
    _check("AI 空间图经确认为 approved → 数据层无错且 --gate stage1 通过", not approved_report.errors, json.dumps(approved_report.errors, ensure_ascii=False))
    stage2 = validate_scene(refs_path, "stage2")
    _check("gate.stage2 在仅过 stage1 的场景上未通过", any(entry["code"].startswith("gate.stage2.") for entry in stage2.errors))
    _check("gate.stage2 要求分区图与俯视分区图", {"gate.stage2.zone-map", "gate.stage2.stage1-zone-render"} <= stage2.codes(), f"实际：{sorted(stage2.codes())}")
    for code, mutation in MUTATIONS.items():
        report = validate_scene(_write(temp_root, code, _mutate(mutation)))
        _check(f"变异 → {code}", code in report.codes(), f"实际：{sorted(report.codes())}")


# ---- 可活动区域（假投射器，不需要 Blender）----
class _SlabCaster:
    """水平板：(x0, x1, y0, y1, z, owner)，法线朝 +Z。poly_key 取 owner。"""

    def __init__(self, slabs): self.slabs = slabs

    def _over(self, x, y): return [slab for slab in self.slabs if slab[0] <= x <= slab[1] and slab[2] <= y <= slab[3]]

    def hits_down(self, x, y): return [(slab[4], 1.0, slab[5], slab[5]) for slab in sorted(self._over(x, y), key=lambda slab: -slab[4])]

    def blocked_above(self, x, y, z, height): return any(z < slab[4] <= z + height for slab in self._over(x, y))


def _nav(slabs, character=None, spawn=None, zones=None, water=None, mode=None):
    navigation_data = {"character": character or {}, "zones": zones or []}
    if spawn is not None:
        navigation_data["spawn"] = spawn
    data = {"meta": {"bounds": {"min": [-2, -2, -10], "max": [25, 12, 10]}, "scale": {"characterHeight": 1.4}}, "navigation": navigation_data, "water": water or []}
    owner_info = {slab[5]: (slab[5], "auto") for slab in slabs}
    return navigation.analyze(Scene(os.path.join(ROOT, "nav_case.json"), data), _SlabCaster(slabs), owner_info, mode or ("reach" if spawn else "stand"))


def _owner_categories(result, owner):
    categories = [category for candidate_owner, category in zip(result.owners, result.categories) if candidate_owner == owner]
    return {category: categories.count(category) for category in set(categories)}


def _navigation_cases():
    platforms = [(0, 10, 0, 10, 0.0, "a"), (13, 23, 0, 10, -3.0, "b")]
    falls = {"safeFall": 6}
    result = _nav(platforms, {**falls, "jumpDistance": 4}, spawn=[5, 5, 0])
    _check("间隙 3 米、safeFall 6、jumpDistance 4 → 低台可达", result.spawn_ok and result.group_tally("b") == (100, 100), str(result.group_tally("b")))
    result = _nav(platforms, falls, spawn=[5, 5, 0])
    _check("同上但不能跳 → 低台可站但到不了", result.group_tally("b") == (100, 0) and result.counts()["unreachable"] == 100, str(result.counts()))
    step_up = _nav([(0, 10, 0, 10, 0.0, "a"), (10, 20, 0, 10, 0.4, "b")], spawn=[5, 5, 0])
    step_high = _nav([(0, 10, 0, 10, 0.0, "a"), (10, 20, 0, 10, 0.8, "b")], spawn=[5, 5, 0])
    _check("台阶 0.4 可走上、0.8 走不上（stepHeight 0.5）", step_up.group_tally("b")[1] > 0 and step_high.group_tally("b") == (100, 0), f"{step_up.group_tally('b')} {step_high.group_tally('b')}")
    ceiling = _nav([(0, 10, 0, 10, 0.0, "floor"), (3, 6, 0, 10, 1.0, "ceiling")])
    _check("头顶 1.0 米有遮挡（角色 1.4）→ 地面不可站立", _owner_categories(ceiling, "floor") == {"walkable": 70, "blocked": 30}, str(_owner_categories(ceiling, "floor")))
    zone = {"id": "z", "kind": "blocked", "region": [[0, 0], [3, 0], [3, 10], [0, 10]]}
    zoned = _nav([(0, 10, 0, 10, 0.0, "floor")], zones=[zone])
    _check("blocked 分区内的格不可站立", _owner_categories(zoned, "floor") == {"walkable": 70, "blocked": 30}, str(_owner_categories(zoned, "floor")))
    floors = [(0, 10, 0, 10, 0.0, "low"), (0, 10, 0, 10, 5.0, "high")]
    ranged = _nav(floors, zones=[{**zone, "zRange": [4, 6]}])
    _check("blocked 分区带 zRange → 只挡该高度范围内的表面", _owner_categories(ranged, "high") == {"walkable": 70, "blocked": 30} and _owner_categories(ranged, "low") == {"walkable": 100}, f"{_owner_categories(ranged, 'high')} {_owner_categories(ranged, 'low')}")
    tallies = (ranged.zone_tally(zone["region"]), ranged.zone_tally(zone["region"], [-1, 1]), ranged.zone_tally(zone["region"], [4, 6]))
    _check("zone_tally 带 zRange → 只数该高度范围内的候选", [tally[0] for tally in tallies] == [30, 30, 0], str(tallies))
    layers = _nav([(0, 10, 0, 10, 0.0, "low"), (12, 20, 0, 10, 5.0, "high")]).slices(-10, 4)
    _check("分层：只列含可站立候选的层，自下而上", layers == [(2, -2, 2), (3, 2, 6)], str(layers))
    pool = [{"id": "w", "kind": "pool", "host": "cup", "level": 5.0}]
    watered = _nav([(0, 10, 0, 10, 5.0, "cup"), (0, 3, 0, 10, 8.0, "roof")], water=pool)
    _check("水体按候选判定：被上方物体遮住的杯面仍是水体", _owner_categories(watered, "cup") == {"water": 100}, str(_owner_categories(watered, "cup")))
    stand = _nav(platforms, falls, spawn=[5, 5, 0], mode="stand")
    _check("可站立模式没有 unreachable", stand.counts()["unreachable"] == 0 and stand.counts()["walkable"] == 200, str(stand.counts()))


# ---- 落地几何与区域修改（不需要 Blender）----
BOX_TRIANGLES = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1), (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]


INDEX_TYPES = {"B": 5121, "H": 5123, "I": 5125}


def _glb(vertices, triangles, translation=None, index_code=None, indexed=True):
    """测试用最小 GLB：Z 向上顶点转 glTF 的 Y 向上 (x, z, -y)；translation 为 glTF 空间的节点平移。

    index_code 为下标的 struct 格式 B / H / I，缺省按顶点数取 H 或 I；indexed 为假时不写 indices，顶点按三角形顺序展开。
    """
    if not indexed:
        vertices = [vertices[index] for triangle in triangles for index in triangle]
    points = [(x, z, -y) for x, y, z in vertices]
    positions = b"".join(struct.pack("<3f", *point) for point in points)
    flat = [index for triangle in triangles for index in triangle] if indexed else []
    code = index_code or ("I" if len(points) > 65535 else "H")
    indices = struct.pack(f"<{len(flat)}{code}", *flat)
    binary = positions + indices + b"\x00" * (-len(indices) % 4)
    node = {"mesh": 0}
    if translation:
        node["translation"] = list(translation)
    primitive = {"attributes": {"POSITION": 0}}
    accessors = [{"bufferView": 0, "componentType": 5126, "count": len(points), "type": "VEC3", "min": [min(p[i] for p in points) for i in range(3)], "max": [max(p[i] for p in points) for i in range(3)]}]
    views = [{"buffer": 0, "byteOffset": 0, "byteLength": len(positions)}]
    if indexed:
        primitive["indices"] = 1
        accessors.append({"bufferView": 1, "componentType": INDEX_TYPES[code], "count": len(flat), "type": "SCALAR"})
        views.append({"buffer": 0, "byteOffset": len(positions), "byteLength": len(indices)})
    document = {"asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [node], "meshes": [{"primitives": [primitive]}], "accessors": accessors, "bufferViews": views, "buffers": [{"byteLength": len(binary)}]}
    text = json.dumps(document).encode("utf-8")
    text += b" " * (-len(text) % 4)
    total = 12 + 8 + len(text) + 8 + len(binary)
    return b"glTF" + struct.pack("<II", 2, total) + struct.pack("<I", len(text)) + b"JSON" + text + struct.pack("<I", len(binary)) + b"BIN\x00" + binary


def _corners(low, high): return [[x, y, z] for x in (low[0], high[0]) for y in (low[1], high[1]) for z in (low[2], high[2])]


def _box_glb(low, high, translation=None): return _glb(_corners(low, high), BOX_TRIANGLES, translation)


CUBE = "meshes/cube4.glb"
CUBE_GLB = _box_glb([-2, -2, 0], [2, 2, 4])
ROCK_GLB = _box_glb([-1, -1, 0], [1, 1, 2])
EDIT_BOX = {"min": [100, 100, 0], "max": [120, 120, 16]}
# 都是结构：inside / inside2 在框内；straddle 跨 x=120；big 是来源为形体的结构、完全在框内；near 在框外 4 米；far 远离。
# 框选 EDIT_BOX 选中 inside / inside2 / straddle / big（接触即选中），选取范围 x 100..122，允许范围外扩 4 米到 x 96..126，near 是上下文。
EDIT_SELECTED = ["inside", "inside2", "straddle", "big"]
BOX_SPECS = [
    ("inside", [110, 110, 2], {}),
    ("inside2", [116, 116, 8], {}),
    ("straddle", [120, 110, 2], {}),
    ("big", [108, 108, 2], {"scale": 3, "source": "f_hero"}),
    ("near", [126, 110, 2], {}),
    ("far", [200, 200, 2], {}),
]


def _obj(level, obj_id, position, mesh=CUBE, scale=None, nav="blocked", **extra):
    transform = {"position": list(position)}
    if scale is not None:
        transform["scale"] = scale
    low, high = object_aabb(level.resolve(mesh), transform)
    return {"id": obj_id, **extra, "mesh": mesh, "transform": transform, "nav": nav, "aabb": {"min": low, "max": high}}


def _level(temp_root, name, specs=BOX_SPECS, scene=BASE, with_refs=False, files=None):
    """场景副本（缺省为示例）加 level/（网格 cube4.glb 与 specs 物件）。返回 (scene_path, Level)。"""
    scene_path = _write(temp_root, name, scene, with_refs=with_refs, files={f"level/{CUBE}": CUBE_GLB, **(files or {})})
    scene = load_scene(scene_path)
    level = Level(scene, new_level_data(scene))
    level.data["objects"] = [_obj(level, obj_id, position, **extra) for obj_id, position, extra in specs]
    level.save()
    return scene_path, level


def _edit_fixture(temp_root, name, work=None):
    """新关卡上框选 EDIT_BOX 快速选取并取出，work 为 {work/ 内相对路径: 字节}。返回 (scene_path, Level, edit)。"""
    scene_path, level = _level(temp_root, name)
    edit = begin(level, MODE_SELECT, box=EDIT_BOX)
    for relative, blob in (work or {}).items():
        _write_bytes(os.path.join(work_dir(level, edit["id"]), relative), blob)
    return scene_path, level, edit


def _add(mesh, position, **extra): return {"mesh": mesh, "transform": {"position": list(position), **extra}, "nav": "blocked"}


def _codes(merged): return sorted(merged.report.codes())


def _raises(action):
    try:
        action()
    except EditError:
        return True
    return False


def _glb_cases(temp_root):
    low, high = [1, 2, 3], [4, 6, 9]
    path = os.path.join(temp_root, "glb", "box.glb")
    _write_bytes(path, _box_glb(low, high))
    box = aabb_of_points(load_points(path))
    _check("GLB：盒子顶点往返后为原 Z 向上包围盒", box == (low, high), str(box))
    _write_bytes(path, _box_glb(low, high, translation=(10, 20, 30)))
    box = aabb_of_points(load_points(path))
    _check("GLB：节点平移 (10, 20, 30)（glTF）→ Z 向上偏移 (10, -30, 20)", box == ([11, -28, 23], [14, -24, 29]), str(box))
    failures = []
    for name, blob in (("截断", CUBE_GLB[:60]), ("乱码", b"not a glb file at all")):
        _write_bytes(path, blob)
        try:
            load_points(path)
            failures.append(name)
        except GlbError:
            pass
    _check("GLB：截断或乱码文件 → GlbError", not failures, str(failures))
    _write_bytes(path, _box_glb(low, high))
    points, triangles = load_mesh(path)
    in_range = all(0 <= index < len(points) for triangle in triangles for index in triangle)
    _check("GLB：load_mesh 读出立方体 8 个顶点、12 个三角形、下标都在范围内，load_points 与之一致", len(points) == 8 and len(triangles) == 12 and in_range and load_points(path) == points, f"{len(points)} {triangles}")
    corners = _corners(low, high)
    for label, blob in (("不带 indices", _glb(corners, BOX_TRIANGLES, indexed=False)), ("无符号字节下标", _glb(corners, BOX_TRIANGLES, index_code="B"))):
        _write_bytes(path, blob)
        points, triangles = load_mesh(path)
        faces = sorted(tuple(sorted(tuple(points[index]) for index in triangle)) for triangle in triangles)
        expected = sorted(tuple(sorted(tuple(corners[index]) for index in triangle)) for triangle in BOX_TRIANGLES)
        _check(f"GLB：{label}的立方体 → 12 个三角形，顶点与原三角形一致", len(triangles) == 12 and faces == expected, f"{len(points)} {triangles}")


def _cell_cases(level):
    first = _obj(level, "first", [-384, -234, -54])
    negative = _obj(level, "negative", [-420, -260, -70])
    farther = _obj(level, "farther", [110, 110, 2])
    cells = [level.cell_of(item) for item in (first, negative, farther)]
    _check("格子：首格 (0,0,0)、原点外 (-1,-1,-1)、远处 (15,11,4)", cells == [(0, 0, 0), (-1, -1, -1), (15, 11, 4)], str(cells))
    consistent = all(box_inside((aabb_center(box_of(item)),) * 2, level.cell_box(level.cell_of(item))) for item in (first, negative, farther))
    _check("格子：cell_box((0,0,0)) 从原点起一格，且各物件中心落在所属格内", level.cell_box((0, 0, 0)) == ([-400, -250, -60], [-368, -218, -44]) and consistent, str(level.cell_box((0, 0, 0))))


LEVEL_MUTATIONS = [
    ("level.schema-invalid", lambda level: level.data["objects"][0].pop("nav")),
    ("level.mesh-missing", lambda level: level.data["objects"][0].update(mesh="meshes/nope.glb")),
    ("level.aabb-stale", lambda level: level.data["objects"][0]["aabb"].update(min=[value + 1 for value in level.data["objects"][0]["aabb"]["min"]])),
    ("level.terrain-oversize", lambda level: level.data["objects"].append(_obj(level, "wall", [0, 0, 0], scale=[10, 1, 1], layer=TERRAIN))),
    ("level.outside-bounds", lambda level: level.data["objects"].append(_obj(level, "edge", [399, 0, 0]))),
    ("id.unknown", lambda level: level.data["objects"][0].update(source="f_nope")),
    ("id.duplicate", lambda level: level.data["objects"][1].update(id="inside")),
]


def _level_report(temp_root, name, mutation):
    scene_path, level = _level(temp_root, name)
    mutation(level)
    level.save()
    return validate_scene(scene_path)


def _level_rule_cases(temp_root):
    scene_path, level = _level(temp_root, "level_clean")
    report = validate_scene(scene_path)
    _check("落地几何：干净关卡数据层 0 错误", not report.errors, json.dumps(report.errors, ensure_ascii=False))
    _cell_cases(level)
    for index, (code, mutation) in enumerate(LEVEL_MUTATIONS):
        report = _level_report(temp_root, f"level_rule_{index}", mutation)
        _check(f"落地几何：变异 → {code}", code in report.codes(), f"实际：{sorted(report.codes())}")
    report = _level_report(temp_root, "level_rule_structure", lambda level: level.data["objects"].append(_obj(level, "wall", [0, 0, 0], scale=[10, 1, 1])))
    _check("落地几何：结构物件超过一格（不设上限）→ 无错误", not report.errors, json.dumps(report.errors, ensure_ascii=False))
    report = _level_report(temp_root, "level_rule_legacy", lambda level: level.data["objects"].append(_obj(level, "wall", [0, 0, 0], scale=[10, 1, 1], oversized=True, source="f_lower")))
    _check("落地几何：旧数据的 oversized 仍能读入、按结构处理 → 无错误", not report.errors, json.dumps(report.errors, ensure_ascii=False))


# 地形按格选中：t_a 在 GEN_CELL、t_b 在 GEN_NEXT；s_a 是与 t_a 同一位置上方的结构。TOUCH_CELL 只碰到 GEN_CELL 的格子盒，碰不到任何物件的 aabb。
TERRAIN_SPECS = [
    ("t_a", [14, 0, 6], {"layer": "terrain"}),
    ("s_a", [14, 0, 12], {}),
    ("t_b", [18, 0, 6], {"layer": "terrain"}),
]
TOUCH_CELL = {"min": [-10, -20, 5], "max": [-8, -18, 7]}


def _classify_cases(temp_root):
    _, level = _level(temp_root, "level_classify")
    selected = select_by_box(level, EDIT_BOX)
    _check("选取：与框接触即选中（含跨边界的 straddle、大型结构 big），按 level.json 顺序，框外 4 米的 near 不选", selected == EDIT_SELECTED, str(selected))
    edit = {"mode": MODE_SELECT, "box": EDIT_BOX, "selected": selected}
    identities = classify(level, edit)
    _check("身份：选中的 → 可改", all(identities.get(obj_id) == EDITABLE for obj_id in EDIT_SELECTED), str(identities))
    _check("身份：未选中、在读取范围内的 near → 上下文；只有可改 / 上下文两种身份", identities.get("near") == CONTEXT and set(identities.values()) == {EDITABLE, CONTEXT}, str(identities))
    _check("身份：远处物件不在区域包内", "far" not in identities, str(identities))
    identities = classify(level, {"mode": MODE_SELECT, "box": EDIT_BOX, "selected": ["inside"]})
    _check("身份：点选去掉其余，只留 inside → 只有 inside 可改、straddle 变为上下文", [key for key, value in identities.items() if value == EDITABLE] == ["inside"] and identities.get("straddle") == CONTEXT, str(identities))
    big = level.index()["big"]
    union = selection_box(level, {"mode": MODE_SELECT, "box": None, "selected": ["inside", "big"]})
    _check("选取范围：没有选框时为选中物件 aabb 的外接盒", union == ([102, 102, 2], [114, 114, 14]) and union[0] == big["aabb"]["min"], str(union))
    selected_range = selection_box(level, edit)
    allowed = allowed_box(level, edit)
    _check("选取范围 = 选中外接盒 ∪ 选框；允许范围 = 选取范围外扩 overflow（4）", selected_range == ([100, 100, 0], [122, 120, 16]) and allowed == expand_box(selected_range, 4), f"{selected_range} {allowed}")
    level.data["edit"] = {"overflow": 2, "generateOverflow": 6}
    generate = allowed_box(level, {"kind": "generate", "mode": MODE_SELECT, "box": None, "selected": ["big"]})
    _check("允许范围：普通修改外扩 overflow，生成外扩 generateOverflow", allowed_box(level, edit) == expand_box(selected_range, 2) and generate == expand_box(box_of(big), 6), f"{allowed_box(level, edit)} {generate}")
    level.data.pop("edit")
    empty = {"mode": MODE_SELECT, "box": {"min": [250, 150, 0], "max": [260, 160, 8]}, "selected": []}
    _check("选取范围：选中为空、只有选框 → 范围就是选框", selection_box(level, empty) == ([250, 150, 0], [260, 160, 8]) and classify(level, empty) == {}, str(selection_box(level, empty)))
    _check("选取范围：选中为空且没有选框 → EditError（没有选中任何模型）", "没有选中任何模型" in _edit_error(lambda: selection_box(level, {"mode": MODE_SELECT, "box": None, "selected": []})))
    _, level = _level(temp_root, "level_classify_terrain", TERRAIN_SPECS)
    selected = select_by_box(level, TOUCH_CELL)
    _check("选取：地形按格子选中（框碰到 t_a 所在格就选中 t_a），结构按 aabb、邻格地形不选", selected == ["t_a"], str(selected))
    _check("格子：Level.cells 只含地形物件", {cell: [obj["id"] for obj in objects] for cell, objects in level.cells().items()} == {tuple(GEN_CELL): ["t_a"], tuple(GEN_NEXT): ["t_b"]}, str(level.cells().keys()))
    _, level = _level(temp_root, "level_classify_cell", [STICKING_OUT])
    sticking = level.index()["sticking"]
    low, high = level.cell_box([0, 0, 0])
    identities = classify(level, {"mode": MODE_CELL, "box": {"min": low, "max": high}, "cell": [0, 0, 0]})
    _check("身份：整格按格子归属，伸出格子的地形物件仍可改", identities.get("sticking") == EDITABLE and not box_inside(box_of(sticking), (low, high)), str(identities))


def _begin_cases(temp_root):
    _, level = _level(temp_root, "level_begin")
    first = begin(level, MODE_SELECT, box=EDIT_BOX)
    saved = load_edit(level, first["id"])
    _check("取出：只给选框 → mode select、selected 为与框接触的物件、box 原样记录", saved["mode"] == MODE_SELECT and saved["selected"] == EDIT_SELECTED and saved["box"] == EDIT_BOX and selected_of(saved) == EDIT_SELECTED, json.dumps(saved, ensure_ascii=False)[:300])
    _check("取出：第二个修改与第一个范围重叠 → EditError（范围冲突）", "范围冲突" in _edit_error(lambda: begin(level, MODE_SELECT, box={"min": [110, 110, 0], "max": [130, 130, 16]})))
    _check("取出：选中第一个修改已选的物件 → EditError", _raises(lambda: begin(level, MODE_SELECT, selected=["inside"])))
    second = begin(level, MODE_SELECT, box={"min": [200, 200, 0], "max": [220, 220, 16]})
    _check("取出：远处第二个修改成功，ID 为 e0001、e0002", (first["id"], second["id"]) == ("e0001", "e0002") and second["status"] == "draft" and second["selected"] == ["far"], f"{first['id']} {second['id']} {second.get('selected')}")
    _, level = _level(temp_root, "level_begin_shapes")
    tiny = begin(level, MODE_SELECT, box={"min": [109, 109, 0], "max": [110, 110, 3]})
    _check("取出：选框比 minBox 小也能取出（不再检查边长）", tiny["selected"] and "inside" in tiny["selected"], str(tiny.get("selected")))
    reject(level, tiny)
    huge = begin(level, MODE_SELECT, box={"min": [-300, -200, -50], "max": [300, 300, 100]})
    _check("取出：选框不设上限（旧 maxBox 不再检查）", set(huge["selected"]) == {spec[0] for spec in BOX_SPECS}, str(huge.get("selected")))
    reject(level, huge)
    empty = begin(level, MODE_SELECT, box={"min": [250, 150, 0], "max": [260, 160, 8]})
    _check("取出：选框里没有模型也能取出（在空处新增）", empty["selected"] == [] and empty["identities"] == {}, json.dumps(empty, ensure_ascii=False)[:300])
    reject(level, empty)
    picked = begin(level, MODE_SELECT, selected=["inside"])
    _check("取出：不拖框直接点选 → box 为 null、只有 inside 可改", picked["box"] is None and picked["selected"] == ["inside"] and [key for key, value in picked["identities"].items() if value == EDITABLE] == ["inside"], json.dumps(picked, ensure_ascii=False)[:300])
    reject(level, picked)
    _check("取出：选中不存在的物件 → EditError", "不存在" in _edit_error(lambda: begin(level, MODE_SELECT, selected=["nope"])))
    _check("取出：没有选框也没有选中 → EditError（没有选中任何模型）", "没有选中任何模型" in _edit_error(lambda: begin(level, MODE_SELECT)))
    _check("取出：选框 min 不小于 max → EditError", _raises(lambda: begin(level, MODE_SELECT, box={"min": [100, 100, 0], "max": [100, 120, 16]})))
    _check("取出：旧的 box / pick 方式 → EditError（未知的修改方式）", "未知的修改方式" in _edit_error(lambda: begin(level, "box", box=EDIT_BOX)))


def _accept_cases(temp_root):
    scene_path, level, edit = _edit_fixture(temp_root, "level_add", {"rock.glb": ROCK_GLB})
    merged = merge(level, edit, {"add": [{"name": "岩块", **_add("rock.glb", [114, 104, 2])}], "summary": "加一块岩石"})
    _check("合并：框内新增物件 0 错误", not merged.report.errors, json.dumps(merged.report.errors, ensure_ascii=False))
    if merged.report.errors:
        return
    accept(level, edit, merged)
    saved = load_level(level.scene).index().get("o_e0001_0", {})
    copied = os.path.isfile(level.resolve("meshes/e0001_rock.glb"))
    status = load_edit(level, edit["id"])["status"]
    _check("接受：level.json 新增 o_e0001_0、网格复制为 meshes/e0001_rock.glb、状态 accepted", saved.get("mesh") == "meshes/e0001_rock.glb" and copied and status == "accepted", f"{saved} {copied} {status}")
    _check("接受：没写 layer 的新增物件写成 structure、不写 oversized", saved.get("layer") == STRUCTURE and "oversized" not in saved, json.dumps(saved, ensure_ascii=False))
    report = validate_scene(scene_path)
    _check("接受：之后数据层仍 0 错误", not report.errors, json.dumps(report.errors, ensure_ascii=False))


def _outside_mesh(level, edit): _write_bytes(level.resolve(CUBE), ROCK_GLB)


def _outside_entry(level, edit):
    level.index()["far"]["nav"] = "walkable"
    level.save()


def _editable_entry(level, edit):
    level.index()["inside"]["nav"] = "walkable"
    level.save()


MERGE_ERRORS = [
    ("修改上下文物件", "edit.locked-touched", None, {"modify": [{"id": "near", "nav": "walkable"}]}),
    ("新增物件伸出允许范围", "edit.out-of-box", None, {"add": [_add("rock.glb", [127.5, 104, 2])]}),
    ("网格路径 ../outside.glb", "edit.result-invalid", None, {"add": [_add("../outside.glb", [110, 104, 2])]}),
    ("网格文件不存在", "level.mesh-missing", None, {"add": [_add("nope.glb", [110, 104, 2])]}),
    ("新增地形物件大于一格", "level.terrain-oversize", None, {"add": [{**_add("rock.glb", [110, 104, 2], scale=[20, 1, 1]), "layer": "terrain"}]}),
    ("取出后改写 meshes/ 下已有文件", "edit.outside-changed", _outside_mesh, {}),
    ("取出后改动非可改物件条目", "edit.outside-changed", _outside_entry, {}),
    ("取出后改动可改物件条目", "edit.stale", _editable_entry, {}),
    ("结果格式错误（add 缺 nav）", "edit.result-invalid", None, {"add": [{"mesh": "rock.glb", "transform": {"position": [110, 104, 2]}}]}),
]


def _merge_error_cases(temp_root):
    for index, (label, code, tamper, result) in enumerate(MERGE_ERRORS):
        _, level, edit = _edit_fixture(temp_root, f"level_merge_{index}", {"rock.glb": ROCK_GLB})
        if tamper:
            tamper(level, edit)
        merged = merge(level, edit, result)
        _check(f"合并：{label} → {code}", code in merged.report.codes(), f"实际：{_codes(merged)}")
    _, level = _level(temp_root, "level_merge_wide")
    edit = begin(level, MODE_SELECT, box={"min": [60, 60, 0], "max": [100, 80, 10]})
    _write_bytes(os.path.join(work_dir(level, edit["id"]), "rock.glb"), ROCK_GLB)
    wide = _add("rock.glb", [80, 70, 2], scale=[20, 1, 1])
    merged = merge(level, edit, {"add": [wide, {**wide, "layer": "terrain"}]})
    oversize = [entry["target"] for entry in merged.report.errors if entry["code"] == "level.terrain-oversize"]
    _check("合并：40 米宽的新增物件 → 结构不报尺寸、地形报 level.terrain-oversize", oversize == ["add[1]"] and len(merged.report.errors) == 1, f"实际：{merged.report.errors}")
    merged = merge(level, edit, {"add": [wide]})
    added = merged.patch[0]["after"] if merged.patch else {}
    _check("合并：结构新增物件写 layer structure", not merged.report.errors and added.get("layer") == STRUCTURE, json.dumps(added, ensure_ascii=False)[:300])


def _unlock_cases(temp_root):
    _, level, edit = _edit_fixture(temp_root, "level_unlock", {"rock.glb": ROCK_GLB})
    merged = merge(level, edit, {"unlockRequests": [{"id": "near", "reason": "要把它挪近一点"}]})
    _check("扩选：申请把上下文物件加入选取 → 返回申请、无 patch、无错误", merged.unlock_requests and not merged.patch and merged.objects is None and not merged.report.errors, f"{merged.unlock_requests} {_codes(merged)}")
    for target in ("inside", "far"):
        merged = merge(level, edit, {"unlockRequests": [{"id": target, "reason": "x"}]})
        _check(f"扩选：申请 {target}（不是上下文）→ edit.result-invalid", "edit.result-invalid" in merged.report.codes(), f"实际：{_codes(merged)}")
    _check("扩选：同意可改物件 → EditError（只能扩选上下文）", "不是上下文物件" in _edit_error(lambda: approve_unlock(level, edit, ["inside"])))
    approve_unlock(level, edit, ["near"])
    saved = load_edit(level, edit["id"])
    _check("扩选：同意后 near 加入 selected 与 unlocked、变为可改、状态 draft", saved["selected"] == EDIT_SELECTED + ["near"] and saved["unlocked"] == ["near"] and saved["identities"].get("near") == EDITABLE and classify(level, saved).get("near") == EDITABLE and saved["status"] == "draft", json.dumps(saved, ensure_ascii=False)[:400])
    allowed = allowed_box(level, saved)
    _check("扩选：允许范围按加入后的选中重算（并入 near 的 aabb 再外扩 4）", allowed[1][0] == 132, str(allowed))
    merged = merge(level, saved, {"modify": [{"id": "near", "nav": "walkable"}], "add": [_add("rock.glb", [130, 104, 2])]})
    _check("扩选：修改扩选进来的物件、在扩大后的允许范围里新增 → 0 错误", not merged.report.errors, json.dumps(merged.report.errors, ensure_ascii=False))
    _, level = _level(temp_root, "level_unlock_cell", [STICKING_OUT])
    cell_edit = begin(level, MODE_CELL, cell=[0, 0, 0])
    _check("扩选：整格修改不能扩选 → EditError", "只有选取修改可以扩选" in _edit_error(lambda: approve_unlock(level, cell_edit, ["sticking"])))


def _dedup_cases(temp_root):
    _, level, edit = _edit_fixture(temp_root, "level_dedup", {"copy.glb": CUBE_GLB})
    merged = merge(level, edit, {"add": [_add("copy.glb", [114, 104, 2])]})
    entry = merged.patch[0]["after"] if merged.patch else {}
    _check("合并：新增网格与已有网格内容相同 → 复用已有路径、不复制文件", not merged.report.errors and not merged.files and entry.get("mesh") == CUBE, f"{_codes(merged)} {merged.files} {entry.get('mesh')}")


def _accepted(level, result):
    edit = begin(level, MODE_SELECT, box=EDIT_BOX)
    merged = merge(level, edit, result)
    if merged.report.errors:
        raise AssertionError(json.dumps(merged.report.errors, ensure_ascii=False))
    return accept(level, edit, merged)


def _undo_cases(temp_root):
    _, level = _level(temp_root, "level_undo")
    before = sorted(copy.deepcopy(level.data["objects"]), key=lambda obj: obj["id"])
    first = _accepted(level, {"remove": ["inside"], "modify": [{"id": "inside2", "transform": {"position": [116, 116, 4]}}]})
    undo(level, first)
    restored = sorted(load_level(level.scene).data["objects"], key=lambda obj: obj["id"])
    status = load_edit(level, first["id"])["status"]
    _check("撤销：删除 + 修改被接受后撤销 → 物件条目恢复原样、状态 undone", restored == before and status == "undone", f"{status} {json.dumps(restored, ensure_ascii=False)[:300]}")
    second = _accepted(level, {"modify": [{"id": "inside2", "transform": {"position": [116, 116, 4]}}]})
    _accepted(level, {"modify": [{"id": "inside2", "nav": "walkable"}]})
    _check("撤销：之后的修改动过同一物件时撤销较早的修改 → EditError", _raises(lambda: undo(level, second)))


FAR_BOX = {"min": [196, 196, 0], "max": [212, 212, 16]}
# 地形，归属格子 (0,0,0)（x −400..−368），但向 +X 伸出格子 7 米，超过 overflow / generateOverflow 的 4 米。
STICKING_OUT = ("sticking", [-369, -234, -60], {"scale": 4, "layer": "terrain"})


def _parallel_cases(temp_root):
    _, level = _level(temp_root, "level_parallel", BOX_SPECS + [("far2", [204, 204, 2], {})])
    near_edit, far_edit = begin(level, MODE_SELECT, box=EDIT_BOX), begin(level, MODE_SELECT, box=FAR_BOX)
    near_merged, far_merged = merge(level, near_edit, {"remove": ["inside"]}), merge(level, far_edit, {"remove": ["far2"]})
    accept(level, far_edit, far_merged)
    accept(level, near_edit, near_merged)
    ids = set(load_level(level.scene).index())
    _check("并行：两个不相交的修改先合并、再先后接受 → 两边的改动都保留", "inside" not in ids and "far2" not in ids and "far" in ids, str(sorted(ids)))
    _, level = _level(temp_root, "level_parallel_late", BOX_SPECS + [("far2", [204, 204, 2], {})])
    near_edit, far_edit = begin(level, MODE_SELECT, box=EDIT_BOX), begin(level, MODE_SELECT, box=FAR_BOX)
    accept(level, far_edit, merge(level, far_edit, {"remove": ["far2"]}))
    merged = merge(level, near_edit, {"remove": ["inside"]})
    _check("并行：另一个修改接受之后才合并 → 它改动的物件不算 edit.outside-changed", not merged.report.errors, f"实际：{_codes(merged)}")
    _, level, edit = _edit_fixture(temp_root, "level_accept_stale")
    merged = merge(level, edit, {"remove": ["inside"]})
    level.index()["inside"]["nav"] = "walkable"
    level.save()
    _check("接受：合并之后物件又被改动 → EditError，level.json 不变", _raises(lambda: accept(level, edit, merged)) and "inside" in load_level(level.scene).index())
    _, level = _level(temp_root, "level_nav_only", [STICKING_OUT])
    edit = begin(level, MODE_CELL, cell=[0, 0, 0])
    merged = merge(level, edit, {"modify": [{"id": "sticking", "nav": "walkable"}]})
    _check("合并：只改 nav 不重查范围（物件本来就伸出格子）→ 0 错误", not merged.report.errors, f"实际：{_codes(merged)}")
    merged = merge(level, edit, {"modify": [{"id": "sticking", "transform": {"position": [-369, -234, -60], "scale": 4}}]})
    _check("合并：同一物件给出 transform 则按范围检查 → edit.out-of-box", "edit.out-of-box" in merged.report.codes(), f"实际：{_codes(merged)}")
    _legacy_cases(temp_root)


def _legacy(level, edit, mode, **extra):
    """把 edit.json 改写成旧模型的记录：mode 为 box / pick、没有 selected。"""
    data = load_edit(level, edit["id"])
    data.pop("selected", None)
    data.update(mode=mode, **extra)
    with open(os.path.join(edit_dir(level, edit["id"]), "edit.json"), "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    return load_edit(level, edit["id"])


def _legacy_cases(temp_root):
    _, level = _level(temp_root, "level_legacy")
    old = _legacy(level, _accepted(level, {"remove": ["inside"], "modify": [{"id": "inside2", "nav": "walkable"}]}), "box")
    _check("旧记录：mode box、没有 selected → 按 select 读，selected 取 identities 里可改的", selected_of(old) == EDIT_SELECTED and set(classify(level, old)) >= {"inside2", "straddle"}, str(selected_of(old)))
    undo(level, old)
    restored = load_level(level.scene).index()
    _check("旧记录：已接受的旧框选记录可以撤销", "inside" in restored and restored["inside2"]["nav"] == "blocked" and load_edit(level, old["id"])["status"] == "undone", str(sorted(restored)))
    draft = begin(level, MODE_SELECT, selected=["big"])
    old = _legacy(level, draft, "pick", picked="big", identities={"big": "editable", "inside": "locked"})
    _check("旧记录：进行中的旧点选记录仍占用范围 → 选中重叠的物件冲突、远处可以取出", selected_of(old) == ["big"] and _raises(lambda: begin(level, MODE_SELECT, selected=["inside"])) and begin(level, MODE_SELECT, box=FAR_BOX)["selected"] == ["far"], str(selected_of(old)))


# ---- 分块生成（第 5 节）----
GEN_CELL = [12, 7, 4]    # x −16..16、y −26..6、z 4..20：示例出生点所在的格子
GEN_NEXT = [13, 7, 4]    # GEN_CELL 的 +X 邻格
GEN_FAR = [15, 11, 4]    # 与前两格都不相邻
# 都是地形：gen_a / gen_a2 在 GEN_CELL（来源 f_lower，在 x=12 相接）；gen_b 在 GEN_NEXT（f_side_1，与 gen_a 在 x=16 相接）；gen_c 在 GEN_FAR（群落实例 c_mid#0）。
GEN_SPECS = [
    ("gen_a", [14, 0, 6], {"source": "f_lower", "layer": "terrain"}),
    ("gen_a2", [10, 0, 6], {"source": "f_lower", "layer": "terrain"}),
    ("gen_b", [18, 0, 6], {"source": "f_side_1", "layer": "terrain"}),
    ("gen_c", [110, 110, 2], {"source": "c_mid#0", "layer": "terrain"}),
]
GEN_REMOVE = ["gen_a", "gen_a2"]


def _gen_add(position, **extra): return {**_add("rock.glb", position), **extra}


def _edit_error(action):
    """运行 action，返回 EditError 的消息；没有抛出时为空串。"""
    try:
        action()
    except EditError as error:
        return str(error)
    return ""


def _generate_begin_cases(temp_root):
    _, level = _level(temp_root, "generate_begin")
    message = _edit_error(lambda: begin(level, MODE_SELECT, box=EDIT_BOX, kind=KIND_GENERATE))
    _check("生成取出：选中多个物件 → EditError（结构生成一次只能选一个结构物件）", "结构生成一次只能选一个结构物件" in message, message)
    message = _edit_error(lambda: begin(level, MODE_CELL, cell=[0, 0, 0], kind=KIND_GENERATE))
    _check("生成取出：没有地形的格子 → EditError（没有可生成的地形物件）", "没有可生成的地形物件" in message, message)
    edit = begin(level, MODE_SELECT, selected=["big"], kind=KIND_GENERATE)
    saved = load_edit(level, edit["id"])
    _check("生成取出：选中一个结构 → 成功、edit.json 记 kind generate 与 selected；旧记录没有 kind 时按 edit 处理", saved["kind"] == KIND_GENERATE and saved["selected"] == ["big"] and kind_of(saved) == KIND_GENERATE and kind_of({}) == "edit" and begin(level, MODE_SELECT, box=FAR_BOX)["kind"] == "edit", str(saved.get("kind")))
    _, level = _level(temp_root, "generate_begin_terrain", GEN_SPECS)
    message = _edit_error(lambda: begin(level, MODE_SELECT, selected=["gen_a"], kind=KIND_GENERATE))
    _check("生成取出：选中一个地形物件 → EditError（地形按格生成）", "结构生成一次只能选一个结构物件" in message, message)


GENERATE_ERRORS = [
    ("修改可改物件", {"modify": [{"id": "gen_a", "nav": "walkable"}], "remove": GEN_REMOVE}, "gen_a", "不能修改"),
    ("有可改物件没删", {"remove": ["gen_a"], "add": [_gen_add([6, 0, 6], source="f_lower")]}, "gen_a2", "没有被删除"),
    ("新物件没写 source", {"remove": GEN_REMOVE, "add": [_gen_add([6, 0, 6])]}, "add[0]", "没有写 source"),
    ("新物件的 source 不是被替换的来源", {"remove": GEN_REMOVE, "add": [_gen_add([6, 0, 6], source="f_side_1")]}, "add[0]", "不是这次被替换的来源"),
    ("新物件包围盒中心在邻格", {"remove": GEN_REMOVE, "add": [_gen_add([17, 0, 6], source="f_lower")]}, "add[0]", "不在本格内"),
]


def _generate_merge_cases(temp_root):
    _, level = _level(temp_root, "generate_merge", GEN_SPECS)
    edit = begin(level, MODE_CELL, cell=GEN_CELL, kind=KIND_GENERATE)
    _write_bytes(os.path.join(work_dir(level, edit["id"]), "rock.glb"), ROCK_GLB)
    for label, result, target, fragment in GENERATE_ERRORS:
        found = [entry for entry in merge(level, edit, result).report.errors if entry["code"] == "edit.generate-invalid"]
        _check(f"生成合并：{label} → 一条 edit.generate-invalid（{target}）", len(found) == 1 and found[0]["target"] == target and fragment in found[0]["message"], json.dumps(found, ensure_ascii=False))
    merged = merge(level, edit, {"remove": GEN_REMOVE, "add": [_gen_add([6, 0, 6], source="f_lower", name="细化矮杯")], "summary": "细化"})
    _check("生成合并：删除全部可改物件 + 带 source 且中心在格内的新增 → 0 错误", not merged.report.errors, f"实际：{_codes(merged)}")
    if merged.report.errors:
        return
    merged = merge(level, edit, {"remove": GEN_REMOVE, "add": [_gen_add([6, 0, 6], source="f_lower", name="细化矮杯", layer="structure")], "summary": "细化"})
    accept(level, edit, merged)
    added = load_level(level.scene).index().get("o_e0001_0", {})
    ids = set(load_level(level.scene).index())
    _check("生成接受：新物件带 source、粗层物件被删除、格子里只剩新物件", added.get("source") == "f_lower" and not ids & set(GEN_REMOVE) and [obj["id"] for obj in load_level(level.scene).cells()[tuple(GEN_CELL)]] == ["o_e0001_0"], json.dumps(added, ensure_ascii=False))
    _check("生成接受：整格生成的新物件强制写 layer terrain（忽略 agent 写的 structure）", added.get("layer") == TERRAIN, json.dumps(added, ensure_ascii=False))


def _generate_cell_cases(temp_root):
    extra = [("gen_big", [100, 100, 2], {"scale": 3, "source": "f_hero"}), ("gen_old", [100, 120, 2], {"oversized": True, "source": "f_hero"})]
    _, level = _level(temp_root, "generate_cells", GEN_SPECS + extra)
    cells = {cell: [obj["id"] for obj in objects] for cell, objects in level.cells().items()}
    _check("格子：Level.cells 只含地形物件（结构与旧 oversized 不进格子）、按 cell_of 归属", cells == {tuple(GEN_CELL): ["gen_a", "gen_a2"], tuple(GEN_NEXT): ["gen_b"], tuple(GEN_FAR): ["gen_c"]}, str(cells))
    adjacent = [cells_adjacent(GEN_CELL, other) for other in (GEN_CELL, GEN_NEXT, [13, 8, 5], [14, 7, 4], GEN_FAR)]
    _check("格子：cells_adjacent 含自身与对角，相差 2 格不相邻", adjacent == [True, True, True, False, False], str(adjacent))


def _generate_structure_cases(temp_root):
    _, level = _level(temp_root, "generate_structure", [("huge", [100, 100, 2], {"scale": [10, 1, 1], "source": "f_hero"})])
    edit = begin(level, MODE_SELECT, selected=["huge"], kind=KIND_GENERATE)
    _write_bytes(os.path.join(work_dir(level, edit["id"]), "cube.glb"), CUBE_GLB)
    replacement = {**_add("cube.glb", [100, 100, 2], scale=[10, 1, 1]), "source": "f_hero"}
    merged = merge(level, edit, {"remove": ["huge"], "add": [{**replacement, "layer": "terrain"}]})
    added = [item["after"] for item in merged.patch if item["after"]]
    _check("生成合并：结构的替代物超过一格 → 0 错误、强制写 layer structure（忽略 agent 写的 terrain）、不写 oversized", not merged.report.errors and len(added) == 1 and added[0].get("layer") == STRUCTURE and "oversized" not in added[0], f"实际：{_codes(merged)} {json.dumps(added, ensure_ascii=False)[:200]}")
    merged = merge(level, edit, {"remove": ["huge"], "add": [{**replacement, "transform": {"position": [100, 100, 7], "scale": [10, 1, 1]}}]})
    _check("生成合并：替代物伸出原结构 generateOverflow（4 米）以外 → edit.out-of-box", "edit.out-of-box" in merged.report.codes(), f"实际：{_codes(merged)}")


def _generate_cases(temp_root):
    _generate_begin_cases(temp_root)
    _generate_structure_cases(temp_root)
    _generate_merge_cases(temp_root)
    _generate_cell_cases(temp_root)


# ---- 区域包与命令行流程（不需要 Blender）----
REGION_PROMPT = "在空地上加一块可以踩的石头"


class FakeEditAgent(BoardAgent):
    """在 workdir 写 out/rock.glb 与 result.json；result 为 None 时不写 result.json，error 非空时抛 AgentError。"""
    name = "FakeEdit"

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error

    def edit(self, prompt, workdir, images=()):
        if self.error:
            raise AgentError(self.error)
        _write_bytes(os.path.join(workdir, "out", "rock.glb"), ROCK_GLB)
        if self.result is not None:
            _write_bytes(os.path.join(workdir, RESULT_FILE), json.dumps(self.result, ensure_ascii=False).encode("utf-8"))


def _quiet(action):
    """运行 action 并截下它的打印，返回 (返回值, 输出)。"""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        value = action()
    return value, buffer.getvalue()


def _region_fixture(temp_root, name, work=None):
    scene_path, level, edit = _edit_fixture(temp_root, name, work)
    edit["prompt"] = REGION_PROMPT
    return scene_path, level, edit


def _codex_model_cases():
    previous = os.environ.get("ARTPIPELINE_CODEX_MODEL")
    os.environ["ARTPIPELINE_CODEX_MODEL"] = "env-model"
    try:
        from_env = CodexAgent("x").model
    finally:
        os.environ.pop("ARTPIPELINE_CODEX_MODEL")
        if previous is not None:
            os.environ["ARTPIPELINE_CODEX_MODEL"] = previous
    _check("agent：CodexAgent 显式模型优先，否则取 ARTPIPELINE_CODEX_MODEL", CodexAgent("x", "m").model == "m" and from_env == "env-model", str(from_env))


def _task_text_cases(temp_root):
    _, level, edit = _region_fixture(temp_root, "region_task")
    text = task_text(level, edit)
    _check("区域包：指令含描述、运行脚本名和 edit ID", REGION_PROMPT in text and RUN_COMMAND in text and edit["id"] in text, text[-800:])
    _check("区域包：指令没有「锁定」，上下文物件申请加入选取用 request_unlock", "锁定" not in text and "申请把它加入选取" in text and "request_unlock" in text, text[:1500])
    warnings = [{"code": "edit.object-detached", "message": "新增的物件与其他物件、地形都不接触", "target": "o_e0001_0", "position": [1, 2, 3]}]
    text = warning_text(edit, warnings)
    _check("告警回传：指令列出告警代码、物件与位置，说明 notes 的写法与 checks.json", "edit.object-detached" in text and "o_e0001_0" in text and "[1, 2, 3]" in text and "notes=" in text and CHECKS_FILE in text and RUN_COMMAND in text, text)


def _preview_cases(temp_root):
    _, level, edit = _region_fixture(temp_root, "region_preview", {"rock.glb": ROCK_GLB})
    merged = merge(level, edit, {"add": [_add("rock.glb", [114, 104, 2])], "remove": ["inside"]})
    before, after = preview_data(level, edit, merged)
    added = next((obj for obj in after["objects"] if obj["id"] == "o_e0001_0"), {})
    after_ids = {obj["id"] for obj in after["objects"]}
    source = os.path.normpath(os.path.join(work_dir(level, edit["id"]), "rock.glb"))
    _check("对比：after 的新增物件 changed 且网格为 work/ 内绝对路径，删除的物件不在 after", not merged.report.errors and added.get("changed") is True and added.get("mesh") == source and "inside" not in after_ids, f"{_codes(merged)} {added} {sorted(after_ids)}")
    befores = {obj["id"]: obj for obj in before["objects"]}
    _check("对比：before 与 classify 一致、无 changed、网格为绝对路径", {key: obj["identity"] for key, obj in befores.items()} == classify(level, edit) and not any("changed" in obj for obj in befores.values()) and all(os.path.isabs(obj["mesh"]) for obj in befores.values()), json.dumps(before["objects"], ensure_ascii=False)[:500])


def _check_data_cases(temp_root):
    _, level, edit = _region_fixture(temp_root, "region_check_data", {"rock.glb": ROCK_GLB})
    merged = merge(level, edit, {"add": [_add("rock.glb", [114, 104, 2])], "remove": ["inside"]})
    data = check_data(level, edit, merged)
    before_ids = [obj["id"] for obj in data["before"]]
    after = {obj["id"]: obj for obj in data["after"]}
    source = os.path.normpath(os.path.join(work_dir(level, edit["id"]), "rock.glb"))
    _check("几何检查输入：before 含全部物件且网格为绝对路径", before_ids == [obj["id"] for obj in level.data["objects"]] and all(os.path.isabs(obj["mesh"]) for obj in data["before"]), str(before_ids))
    _check("几何检查输入：after 不含被删物件、新增物件网格为 work/ 内绝对路径", "inside" not in after and after.get("o_e0001_0", {}).get("mesh") == source, json.dumps(data["after"], ensure_ascii=False)[:500])
    kinds = {item["id"]: item["kind"] for item in data["patch"]}
    allowed = allowed_box(level, edit)
    _check("几何检查输入：patch 的 kind 为 add / remove，检查范围用允许范围", kinds == {"inside": "remove", "o_e0001_0": "add"} and data["editId"] == edit["id"] and data["allowed"] == {"min": list(allowed[0]), "max": list(allowed[1])} and "box" not in data, str(kinds))


def _package_cases(temp_root):
    _, level, edit = _region_fixture(temp_root, "region_package")
    work = work_dir(level, edit["id"])
    _write_bytes(os.path.join(work, RESULT_FILE), b"{}")
    export_package(level, edit)
    data = _load(os.path.join(work, REGION_FILE))
    identities = {obj["id"]: obj["identity"] for obj in data["objects"]}
    _check("区域包：region.json 的物件身份与 classify 一致、不含远处的 far", identities == classify(level, edit) and "far" not in identities, str(identities))
    objects = level.index()
    translations = all([row[3] for row in obj["matrix"][:3]] == objects[obj["id"]]["transform"]["position"] for obj in data["objects"])
    allowed = allowed_box(level, edit)
    _check("区域包：matrix 平移列等于 position、allowed 等于 allowed_box", translations and data["allowed"] == {"min": list(allowed[0]), "max": list(allowed[1])}, f"{data['allowed']} {allowed}")
    selected_range = selection_box(level, edit)
    _check("区域包：box 为选取范围、selected 为选中物件、mode 为 select，每个物件带 layer、没有 oversized", data["box"] == {"min": list(selected_range[0]), "max": list(selected_range[1])} and data["selected"] == EDIT_SELECTED and data["mode"] == MODE_SELECT and all(obj["layer"] == STRUCTURE and "oversized" not in obj for obj in data["objects"]), json.dumps({key: data[key] for key in ("box", "selected", "mode")}, ensure_ascii=False))
    files = [os.path.join(work, name) for name in (CUBE, SCRIPT_FILE, HELPER_FILE, RUN_FILE, TASK_FILE)]
    _check("区域包：网格副本、edit.py、region_bpy.py、运行脚本、TASK.md 存在", all(map(os.path.isfile, files)), str([os.path.isfile(path) for path in files]))
    _check("区域包：重新导出清掉上一轮的 result.json", not os.path.exists(os.path.join(work, RESULT_FILE)))


PAINTOVER_FILES = {f"renders/stage2/{camera['id']}_paintover.png": b"paint" for camera in BASE["cameras"]}


def _generate_scene():
    """三个机位都有 paintover、f_lower 引用全部 4 张参考图：参考图加 paintover 超过 MAX_IMAGES。"""
    scene = copy.deepcopy(BASE)
    for camera in scene["cameras"]:
        camera["stage2Paintover"] = f"renders/stage2/{camera['id']}_paintover.png"
    _find(scene["forms"], "f_lower")["refs"] = [ref["id"] for ref in scene["refs"]]
    return scene


def _generate_package_cases(temp_root):
    _, level = _level(temp_root, "generate_package", GEN_SPECS, scene=_generate_scene(), with_refs=True, files=PAINTOVER_FILES)
    edit = begin(level, MODE_CELL, cell=GEN_CELL, kind=KIND_GENERATE)
    work = export_package(level, edit)
    data = _load(os.path.join(work, REGION_FILE))
    low, high = level.cell_box(GEN_CELL)
    sources = {"gen_a": "f_lower", "gen_a2": "f_lower", "gen_b": "f_side_1"}
    _check("生成区域包：region.json 有 kind / cell / cellBox，物件带 source", data["kind"] == KIND_GENERATE and data["cell"] == GEN_CELL and data["cellBox"] == {"min": low, "max": high} and all(obj.get("source") == sources.get(obj["id"]) for obj in data["objects"] if obj["id"] in sources), json.dumps({key: data.get(key) for key in ("kind", "cell", "cellBox")}, ensure_ascii=False))
    source = data["sources"][0] if len(data["sources"]) == 1 else {}
    ref_files = [ref["file"] for ref in source.get("refs", [])]
    expected = {"id": "f_lower", "kind": "form", "name": "下方矮杯", "role": "structure", "depthBand": "mid", "template": "矮杯株", "nav": "auto"}
    _check("生成区域包：sources 只有被替换的形体 f_lower，带名称、角色、模板名、nav 与 4 张参考图（已复制）", source and {key: source.get(key) for key in expected} == expected and "expectedHeight" not in source and len(ref_files) == 4 and all(os.path.isfile(os.path.join(work, file)) for file in ref_files), json.dumps(data["sources"], ensure_ascii=False)[:600])
    cameras = data.get("cameras", [])
    _check("生成区域包：看得到这一格的机位带 paintover（已复制）、intent 与 style.json 写入", cameras and all(os.path.isfile(os.path.join(work, camera["paintover"])) and camera["paintover"] == f"refs/paintover_{camera['id']}.png" and "fovDeg" in camera for camera in cameras) and data.get("intent") == BASE["meta"]["intent"] and data.get("style") == "style.json" and os.path.isfile(os.path.join(work, "style.json")), json.dumps(cameras, ensure_ascii=False)[:500])
    images = package_images(work)
    _check("生成区域包：package_images 先 paintover 后参考图、去重、不超过 MAX_IMAGES 张、都存在", len(images) == min(MAX_IMAGES, len(cameras) + 4) and images[0] == os.path.normpath(os.path.join(work, cameras[0]["paintover"])) and len(set(images)) == len(images) and all(map(os.path.isfile, images)), str(images))
    text = open(os.path.join(work, TASK_FILE), encoding="utf-8").read()
    _check("生成区域包：TASK.md 是生成指令、写明格子，prompt 为空时没有「补充要求」", "分块生成任务" in text and "地形格子 12·7·4" in text and "补充要求" not in text and RUN_COMMAND in text and "锁定" not in text, text[:600])
    colony_edit = begin(level, MODE_CELL, cell=GEN_FAR, kind=KIND_GENERATE, prompt="杯沿加一圈苔藓")
    work = export_package(level, colony_edit)
    data = _load(os.path.join(work, REGION_FILE))
    source = data["sources"][0] if len(data["sources"]) == 1 else {}
    _check("生成区域包：群落实例来源 → kind colony、群落名称与深度带、实例模板名、模板的参考图", source.get("id") == "c_mid#0" and source.get("kind") == "colony" and source.get("name") == "中景群落" and source.get("depthBand") == "mid" and source.get("template") == "矮杯株" and [ref["id"] for ref in source.get("refs", [])] == ["r_cup_design"] and "nav" not in source, json.dumps(data["sources"], ensure_ascii=False)[:500])
    text = open(os.path.join(work, TASK_FILE), encoding="utf-8").read()
    _check("生成区域包：prompt 非空 → TASK.md 有「补充要求」与原文", "## 补充要求\n杯沿加一圈苔藓\n" in text, text[:800])
    _, level, edit = _region_fixture(temp_root, "generate_package_plain")
    work = export_package(level, edit)
    data = _load(os.path.join(work, REGION_FILE))
    _check("区域包：区域修改的 region.json kind 为 edit、没有 sources / cellBox，package_images 为空", data["kind"] == "edit" and "sources" not in data and "cellBox" not in data and package_images(work) == [], json.dumps({key: data.get(key) for key in ("kind", "sources")}, ensure_ascii=False))
    _, level = _level(temp_root, "generate_package_structure", [("huge", [100, 100, 2], {"scale": [10, 1, 1], "source": "f_hero", "name": "主杯"})])
    edit = begin(level, MODE_SELECT, selected=["huge"], kind=KIND_GENERATE)
    work = export_package(level, edit)
    data = _load(os.path.join(work, REGION_FILE))
    text = open(os.path.join(work, TASK_FILE), encoding="utf-8").read()
    _check("生成区域包：结构生成 → region.json selected 为该结构、sources 为它的形体，TASK.md 写明结构与结构生成规则", data["selected"] == ["huge"] and [source["id"] for source in data["sources"]] == ["f_hero"] and "结构 主杯（huge）" in text and "这是结构生成" in text and "锁定" not in text, text[:800])


def _agent_flow(temp_root, name, agent):
    """跑 run_agent + review（blender=None），返回 (level, edit, run_agent 结果, review 退出码或 None, 输出)。"""
    _, level, edit = _region_fixture(temp_root, name)
    ran, output = _quiet(lambda: region_edit.run_agent(level, edit, agent, None))
    code = None
    if ran:
        code, more = _quiet(lambda: region_edit.review(level, edit, None))
        output += more
    return level, load_edit(level, edit["id"]), ran, code, output


ROCK_ADD = {"mesh": "out/rock.glb", "transform": {"position": [114, 104, 2]}, "nav": "walkable"}


def _flow_cases(temp_root):
    level, edit, ran, code, output = _agent_flow(temp_root, "region_flow_ok", FakeEditAgent({"add": [ROCK_ADD], "summary": "加一块石头"}))
    _check("流程：合法新增 → run_agent 为真、review 返回 0、状态 review、记下 summary 与 checks", ran and code == 0 and edit["status"] == "review" and edit.get("summary") == "加一块石头" and edit.get("checks") and edit.get("agent", {}).get("name") == "FakeEdit", f"{ran} {code} {edit['status']} {output[-800:]}")
    skipped = [entry for entry in (edit.get("checks") or {}).get("warnings", []) if entry["code"] == "edit.geometry-skipped"]
    _check("流程：没有 Blender → checks 里有 edit.geometry-skipped 告警（未找到 Blender）", len(skipped) == 1 and "未找到 Blender" in skipped[0]["message"], json.dumps(edit.get("checks"), ensure_ascii=False)[:500])
    code, output = _quiet(lambda: region_edit.accept(level, edit))
    _check("流程：accept → 新物件写入 level.json、状态 accepted", code == 0 and "o_e0001_0" in load_level(level.scene).index() and load_edit(level, edit["id"])["status"] == "accepted", output[-800:])
    _, edit, ran, _, output = _agent_flow(temp_root, "region_flow_error", FakeEditAgent(error="boom"))
    _check("流程：agent 抛 AgentError → 状态 failed、记下 error", not ran and edit["status"] == "failed" and edit.get("error") == "boom", f"{edit['status']} {output[-500:]}")
    _, edit, ran, code, output = _agent_flow(temp_root, "region_flow_empty", FakeEditAgent())
    _check("流程：agent 没写 result.json → review 返回 1、状态 failed", ran and code == 1 and edit["status"] == "failed" and edit.get("error"), f"{code} {edit['status']} {output[-500:]}")
    _, edit, ran, code, output = _agent_flow(temp_root, "region_flow_locked", FakeEditAgent({"remove": ["near"]}))
    codes = {entry["code"] for entry in (edit.get("checks") or {}).get("errors", [])}
    _check("流程：删除上下文物件 → review 返回 1、状态 failed、checks 含 edit.locked-touched", code == 1 and edit["status"] == "failed" and "edit.locked-touched" in codes, f"{code} {edit['status']} {codes}")
    _, edit, ran, code, output = _agent_flow(temp_root, "region_flow_unlock", FakeEditAgent({"unlockRequests": [{"id": "near", "reason": "要把它挪近一点"}]}))
    _check("流程：申请把上下文物件加入选取 → review 返回 0、状态 needs-unlock、记下申请", code == 0 and edit["status"] == "needs-unlock" and edit.get("unlockRequests", [{}])[0].get("id") == "near", f"{code} {edit['status']} {output[-500:]}")
    _warning_flow_cases(temp_root)


class CountingEditAgent(FakeEditAgent):
    """记下每次调用的 prompt；第二次起（告警回传）在 result 里加上 warningNotes。"""
    name = "CountingEdit"

    def __init__(self, result):
        super().__init__(result)
        self.prompts = []

    def edit(self, prompt, workdir, images=()):
        self.prompts.append(prompt)
        if len(self.prompts) > 1:
            self.result = {**self.result, "warningNotes": [{"code": "edit.object-detached", "note": "故意悬空的装饰"}]}
        super().edit(prompt, workdir, images)


def _detached_check(level, edit, merged, blender, say=print):
    """替身几何检查：给每个新增物件报一条悬空告警，带一个位置。"""
    for item in merged.patch:
        if item["before"] is None:
            merged.report.add("W", "edit.object-detached", "新增的物件与其他物件、地形都不接触", item["id"], points=[{"at": [1.0, 2.0, 3.0]}])


def _warning_flow_cases(temp_root):
    from workbench import level_flow
    check = level_flow.geometry_check
    level_flow.geometry_check = _detached_check
    try:
        agent = CountingEditAgent({"add": [ROCK_ADD], "summary": "加一块石头"})
        _, level, edit = _region_fixture(temp_root, "region_flow_warnings")
        _quiet(lambda: region_edit.run_agent(level, edit, agent, None))
        code, output = _quiet(lambda: region_edit.review(level, edit, None, agent))
    finally:
        level_flow.geometry_check = check
    saved = load_edit(level, edit["id"])
    checks_path = os.path.join(work_dir(level, edit["id"]), CHECKS_FILE)
    sent = _load(checks_path) if os.path.isfile(checks_path) else []
    _check("告警回传：有告警 → 写 work/checks.json（code / message / target / position）、agent 再跑一轮、只回传一轮", code == 0 and len(agent.prompts) == 2 and "校验告警" in agent.prompts[1] and sent == [{"code": "edit.object-detached", "message": "新增的物件与其他物件、地形都不接触", "target": "o_e0001_0", "position": [1.0, 2.0, 3.0]}] and saved.get("warningRound") == 1, f"{code} {len(agent.prompts)} {sent} {output[-600:]}")
    _check("告警回传：第二轮之后进入 review，记下 agent 的 warningNotes 与告警", saved["status"] == "review" and saved.get("warningNotes") == [{"code": "edit.object-detached", "note": "故意悬空的装饰"}] and any(entry["code"] == "edit.object-detached" for entry in saved["checks"]["warnings"]), json.dumps(saved.get("checks"), ensure_ascii=False)[:400])
    agent = CountingEditAgent({"add": [ROCK_ADD], "summary": "加一块石头"})
    _, level, edit = _region_fixture(temp_root, "region_flow_skipped")
    _quiet(lambda: region_edit.run_agent(level, edit, agent, None))
    code, _ = _quiet(lambda: region_edit.review(level, edit, None, agent))
    saved = load_edit(level, edit["id"])
    _check("告警回传：只有 edit.geometry-skipped（agent 改不了）→ 不回传、agent 只跑一次", code == 0 and len(agent.prompts) == 1 and saved["status"] == "review" and "warningRound" not in saved and saved.get("warningNotes") == [], f"{code} {len(agent.prompts)} {saved['status']}")


def _region_cases(temp_root):
    _codex_model_cases()
    _task_text_cases(temp_root)
    _preview_cases(temp_root)
    _check_data_cases(temp_root)
    if not os.path.isfile(HELPER_SOURCE):
        print("SKIP 区域包用例：tools/region_bpy.py 不存在")
        return
    _package_cases(temp_root)
    _generate_package_cases(temp_root)
    _flow_cases(temp_root)


def _level_cases(temp_root):
    _parallel_cases(temp_root)
    _glb_cases(temp_root)
    _level_rule_cases(temp_root)
    _classify_cases(temp_root)
    _begin_cases(temp_root)
    _accept_cases(temp_root)
    _merge_error_cases(temp_root)
    _unlock_cases(temp_root)
    _dedup_cases(temp_root)
    _undo_cases(temp_root)
    _generate_cases(temp_root)
    _region_cases(temp_root)


def _spawn_on_hero(scene): scene["navigation"]["spawn"] = [0, 0, 51.4]


def _no_jumps(scene): scene["navigation"]["character"] = {"maxSlopeDeg": 45, "stepHeight": 0.5, "safeFall": 0.5}


def _has_error(report, code, target): return any(entry["code"] == code and entry["target"] == target for entry in report["errors"])


def _render_cases(temp_root, blender):
    scene_path = _write(temp_root, "render", BASE)
    out_dir = os.path.join(os.path.dirname(scene_path), "renders", "stage1")
    summary_path = os.path.join(temp_root, "render_summary.json")
    before = open(scene_path, "rb").read()
    process = run_render(scene_path, blender, ["--width", "320", "--json", summary_path])
    if process is None or not os.path.isfile(summary_path):
        _check("阶段一渲染输出摘要", False, process.stdout.decode("utf-8", "replace")[-2000:] if process else "Blender 无法启动")
        return
    summary = json.load(open(summary_path, encoding="utf-8"))
    pngs = sorted(name for name in os.listdir(out_dir) if name.endswith(".png"))
    layered = [name for name in pngs if name.startswith("zone_map_")]
    _check("阶段一渲染输出 7 张 PNG（3 机位 × 2 + zone_map），另有不少于 2 张分层俯视分区图", len(pngs) - len(layered) == 7 and "zone_map.png" in pngs and len(layered) >= 2, str(pngs))
    _check("渲染摘要 walkable > 0", summary["counts"].get("walkable", 0) > 0, str(summary["counts"]))
    proxy_path = os.path.join(out_dir, "proxies.json")
    proxies = json.load(open(proxy_path, encoding="utf-8")) if os.path.isfile(proxy_path) else {"owners": []}
    owners = {owner["id"]: owner for owner in proxies["owners"]}
    hero = owners.get("f_hero", {})
    _check("阶段一渲染导出 3D 视图用的代理体网格与说明（每个形体一项，含各类别面数与预期高度）", os.path.getsize(os.path.join(out_dir, "proxies.glb")) > 0 and proxies.get("zones") is True and all(form["id"] in owners for form in BASE["forms"]) and sum(hero.get("categories", {}).values()) > 0 and hero.get("expectedHeight") == [90, 110] and hero.get("kind") == "form", json.dumps(hero, ensure_ascii=False))
    _check("不加 --update-scene 时 scene.json 不变", open(scene_path, "rb").read() == before)
    run_render(scene_path, blender, ["--width", "320", "--update-scene"])
    updated = json.load(open(scene_path, encoding="utf-8"))
    has_paths = all(camera.get("stage1Render") and camera.get("stage1ZoneRender") for camera in updated["cameras"]) and updated["navigation"].get("zoneMap")
    report = validate_scene(scene_path)
    _check("--update-scene 写回三类路径且数据层 0 错误", bool(has_paths) and not report.errors, json.dumps(report.errors, ensure_ascii=False))
    slices = updated["navigation"].get("zoneSlices", [])
    slices_ok = sorted(os.path.basename(item["path"]) for item in slices) == sorted(layered) and all(item["zMin"] < item["zMax"] and os.path.isfile(os.path.join(os.path.dirname(scene_path), item["path"])) for item in slices)
    _check("--update-scene 写回 zoneSlices：每层一项、文件存在", slices_ok, json.dumps(slices, ensure_ascii=False))


def _geometry_cases(temp_root):
    blender = os.environ.get("ARTPIPELINE_BLENDER")
    if not blender:
        print("SKIP 几何层用例：未设置 ARTPIPELINE_BLENDER")
        return
    cases = [
        ("示例几何层 0 错误", BASE, None, None),
        ("抬高 f_lower → geo.anchor-gap", _mutate(_raise_lower), "geo.anchor-gap", None),
        ("溢出点外移 10 米 → geo.fall-misses-target", _mutate(_move_lip_outward), "geo.fall-misses-target", None),
        ("高度场场景几何层 0 错误", _heightfield_scene(), None, HEIGHT_FILES),
        ("f_rock 抬高 5 米 → geo.anchor-gap", _heightfield_scene(5.0), "geo.anchor-gap", HEIGHT_FILES),
        ("出生点移到主杯顶（水面）→ geo.spawn-not-standable", _mutate(_spawn_on_hero), "geo.spawn-not-standable", None),
    ]
    for index, (name, scene, expected_code, files) in enumerate(cases):
        report = run_geometry(_write(temp_root, f"geometry_{index}", scene, files=files), blender)
        if report is None:
            _check(name, False, "Blender 未输出报告")
            continue
        codes = {entry["code"] for entry in report["errors"] + report["warnings"] + report["info"]}
        passed = not report["errors"] if expected_code is None else expected_code in codes
        _check(name, passed, json.dumps(report["errors"], ensure_ascii=False))
    report = run_geometry(_write(temp_root, "geometry_no_jumps", _mutate(_no_jumps)), blender)
    _check("不能跳、safeFall 0.5 → f_side_2 geo.walkable-unreached", report is not None and _has_error(report, "geo.walkable-unreached", "f_side_2"), json.dumps(report and report["errors"], ensure_ascii=False))
    _render_cases(temp_root, blender)
    _bootstrap_cases(temp_root, blender)
    _region_blender_cases(temp_root, blender)
    _level_geometry_cases(temp_root, blender)


# ---- 落地几何固化（需要 Blender）----
BOOTSTRAP_SCRIPT = os.path.join(ROOT, "tools", "level_bootstrap.py")
BOOTSTRAP_TIMEOUT = 900


def _bootstrap(scene_path, blender, *extra):
    """跑固化入口，返回 (退出码, 输出)。"""
    process = subprocess.run([sys.executable, BOOTSTRAP_SCRIPT, scene_path, "--blender", blender, *extra], stdin=subprocess.DEVNULL, capture_output=True, timeout=BOOTSTRAP_TIMEOUT)
    return process.returncode, (process.stdout + process.stderr).decode("utf-8", "replace")


def _boxes_close(a, b, tolerance): return all(abs(a[side][i] - b[side][i]) <= tolerance for side in range(2) for i in range(3))


def _bootstrap_piece_cases(scene, level_data):
    objects = level_data["objects"]
    cell_size = level_data["grid"]["cellSize"]
    forms = scene.index("forms")
    _check("固化：每个物件都写 layer、不写 oversized", all(obj.get("layer") in (TERRAIN, STRUCTURE) and "oversized" not in obj for obj in objects), json.dumps([obj for obj in objects if "layer" not in obj][:3], ensure_ascii=False))
    hero = [obj for obj in objects if obj.get("source") == "f_hero"]
    _check("固化：f_hero（101 米高）为单个结构物件", len(hero) == 1 and hero[0]["layer"] == STRUCTURE, json.dumps(hero, ensure_ascii=False)[:300])
    lower = [obj for obj in objects if obj.get("source") == "f_lower"]
    expected = parts_aabb(scene.form_parts(forms["f_lower"]))
    _check("固化：f_lower（44 米宽、47 米高）是结构，超过一格也不切、整件写入，包围盒等于代理体包围盒", len(lower) == 1 and lower[0]["layer"] == STRUCTURE and _boxes_close(box_of(lower[0]), expected, 0.2), f"{len(lower)} 块 {expected}")
    side = [obj for obj in objects if obj.get("source") == "f_side_1"]
    expected = parts_aabb(scene.form_parts(forms["f_side_1"]))
    _check("固化：f_side_1 为单个结构物件，GLB 包围盒等于代理体包围盒", len(side) == 1 and side[0]["layer"] == STRUCTURE and _boxes_close(box_of(side[0]), expected, 0.2), f"{side} {expected}")
    ground = [obj for obj in objects if obj.get("source") == "f_ground"]
    fits = all(box_of(obj)[1][i] - box_of(obj)[0][i] <= cell_size[i] + 1e-3 for obj in ground for i in range(3))
    union = aabb_union([box_of(obj) for obj in ground]) if ground else None
    expected = parts_aabb(scene.form_parts(forms["f_ground"]))
    _check("固化：f_ground（水平铺开、不高于一格）是地形，沿格面切成多块、每块不超过一格、并集等于代理体包围盒", len(ground) > 1 and all(obj["layer"] == TERRAIN for obj in ground) and fits and union is not None and _boxes_close(union, expected, 0.2), f"{len(ground)} 块 {fits} {union} {expected}")
    far = [obj for obj in objects if obj.get("source", "").startswith("c_far#")]
    colony = scene.index("colonies")["c_far"]
    complete = {obj["source"] for obj in far} == {instance["id"] for instance in scene.instances(colony)}
    shared = len({obj["mesh"] for obj in far}) <= len(colony["templates"])
    _check("固化：c_far 每个实例一个结构物件，共用模板网格", complete and all(obj["layer"] == STRUCTURE for obj in far) and shared, f"{len(far)} 个，网格 {sorted({obj['mesh'] for obj in far})}")


def _bootstrap_scene():
    """示例加一块 80×60×4 米的地台：X / Y 都超过一格、高不过一格，应判为地形。"""
    scene = copy.deepcopy(BASE)
    proxy = {"kind": "primitive", "shape": "box", "dims": {"x": 80, "y": 60, "z": 4}}
    scene["forms"].append({"id": "f_ground", "name": "地台", "role": "structure", "depthBand": "mid", "proxy": proxy, "transform": {"position": [200, 300, -58]}, "anchor": {"to": "bedrock", "mode": "rest"}, "refs": ["r_cup_design"]})
    return scene


def _bootstrap_cases(temp_root, blender):
    scene_path = _write(temp_root, "bootstrap", _bootstrap_scene())
    case_dir = os.path.dirname(scene_path)
    level_file = os.path.join(case_dir, "level", "level.json")
    code, output = _bootstrap(scene_path, blender)
    leftovers = [name for name in os.listdir(case_dir) if name.startswith("level.tmp-")]
    _check("固化：示例退出码 0、写出 level/level.json、不留临时目录", code == 0 and os.path.isfile(level_file) and not leftovers, f"{code} {leftovers} {output[-2000:]}")
    if not os.path.isfile(level_file):
        return
    _check("固化：示例切块全部封闭（未封闭切块 0）、摘要给出地形切块与结构数", "未封闭切块 0" in output and "地形切块" in output and "结构" in output, output[-1000:])
    errors = [entry for entry in validate_scene(scene_path).errors if entry["code"].startswith("level.") or entry["code"] in ("id.unknown", "id.duplicate")]
    _check("固化：数据层无 level.* / id.unknown / id.duplicate 错误", not errors, json.dumps(errors, ensure_ascii=False)[:1000])
    _bootstrap_piece_cases(load_scene(scene_path), _load(level_file))
    before = open(level_file, "rb").read()
    code, output = _bootstrap(scene_path, blender)
    _check("固化：level/ 已存在且不加 --force → 退出码 1、level.json 不变", code == 1 and open(level_file, "rb").read() == before, f"{code} {output[-500:]}")
    code, output = _bootstrap(scene_path, blender, "--force")
    _check("固化：加 --force 重新固化 → 退出码 0", code == 0, output[-2000:])


# ---- 区域修改（需要 Blender 与 tools/region_bpy.py）----
REGION_EDIT_TIMEOUT = 600
# inside 抬高 1 米、删除 inside2、在框内空地新增一个 2 米方块。
REGION_EDIT_CODE = """region.get("inside").location.z += 1
region.remove("inside2")
bpy.ops.mesh.primitive_cube_add(size=2, location=(104, 116, 1))
region.add(bpy.context.object, "walkable")"""


def _patch_kind(item):
    if item["before"] is None:
        return "add"
    if item["after"] is None:
        return "remove"
    return "modify"


def _run_region_script(level, edit, blender, code):
    """取出区域包，把 code 填进 edit.py 模板后用运行脚本执行。返回 (work 目录, 退出码, 输出)。"""
    work = export_package(level, edit, blender)
    script = os.path.join(work, SCRIPT_FILE)
    with open(script, encoding="utf-8") as handle:
        text = handle.read().replace("# ---- 在这里修改 ----", code)
    with open(script, "w", encoding="utf-8") as handle:
        handle.write(text)
    command = ["cmd", "/c", RUN_COMMAND] if os.name == "nt" else RUN_COMMAND.split()
    process = subprocess.run(command, cwd=work, stdin=subprocess.DEVNULL, capture_output=True, timeout=REGION_EDIT_TIMEOUT)
    return work, process.returncode, (process.stdout + process.stderr).decode("utf-8", "replace")


BLEND_EDIT_CODE = """import bpy
bpy.data.objects["inside"].location.z += 1
exec(compile(bpy.data.texts["export_region"].as_string(), "export_region", "exec"))
"""


def _region_blend_cases(level, blender):
    """手工出口：生成 region.blend，打开后移动一个物件并运行内嵌的导出脚本。"""
    edit = begin(level, MODE_SELECT, box=EDIT_BOX)
    work = export_package(level, edit, blender)
    blend, output = _quiet(lambda: region_edit.build_blend(work, blender))
    _check("区域 Blender：生成 region.blend", blend is not None and os.path.isfile(blend), output[-1500:])
    if blend is None:
        reject(level, edit)
        return
    process = subprocess.run([blender, "-b", blend, "--python-expr", BLEND_EDIT_CODE], stdin=subprocess.DEVNULL, capture_output=True, timeout=REGION_EDIT_TIMEOUT)
    result = region_edit.load_result(level, edit) or {}
    modified = [item["id"] for item in result.get("modify", [])]
    _check("区域 Blender：打开 region.blend 上移 inside 并运行 export_region → 只有 inside 被修改", modified == ["inside"] and not result.get("add") and not result.get("remove") and not merge(level, edit, result).report.errors, (process.stdout + process.stderr).decode("utf-8", "replace")[-1500:])
    reject(level, edit)


def _region_blender_cases(temp_root, blender):
    if not os.path.isfile(HELPER_SOURCE):
        print("SKIP 区域修改 Blender 用例：tools/region_bpy.py 不存在")
        return
    scene_path, level = _level(temp_root, "region_blender")
    edit = begin(level, MODE_SELECT, box=EDIT_BOX, prompt=REGION_PROMPT)
    work, returncode, output = _run_region_script(level, edit, blender, REGION_EDIT_CODE)
    result = region_edit.load_result(level, edit)
    _check("区域 Blender：运行脚本退出码 0、写出 result.json", returncode == 0 and result is not None, output[-2000:])
    if result is None:
        return
    merged = merge(level, edit, result)
    kinds = sorted(_patch_kind(item) for item in merged.patch)
    _check("区域 Blender：合并 0 错误，恰好新增、删除、修改各一条", not merged.report.errors and kinds == ["add", "modify", "remove"], f"{_codes(merged)} {kinds}")
    modified = next((item for item in merged.patch if _patch_kind(item) == "modify"), None)
    raised = modified is not None and all(abs(modified["after"]["aabb"][side][2] - modified["before"]["aabb"][side][2] - 1) <= 1e-3 for side in ("min", "max"))
    _check("区域 Blender：被改物件的 aabb 抬高 1 米", raised, json.dumps(modified, ensure_ascii=False)[:500])
    _check("区域 Blender：检查图 work/renders/after_iso_a.png 存在", os.path.isfile(os.path.join(work, RENDER_DIR, "after_iso_a.png")))
    code, output = _quiet(lambda: region_edit.review(level, edit, blender))
    renders = os.path.join(edit_dir(level, edit["id"]), RENDER_DIR)
    _check("区域 Blender：review 返回 0，对比图 before_top / after_top 存在", code == 0 and all(os.path.isfile(os.path.join(renders, f"{name}_top.png")) for name in ("before", "after")), output[-2000:])
    code, output = _quiet(lambda: region_edit.accept(level, edit))
    errors = [entry for entry in validate_scene(scene_path).errors if entry["code"].startswith("level.")]
    _check("区域 Blender：accept 成功、数据层无 level.* 错误", code == 0 and not errors, output[-1000:] + json.dumps(errors, ensure_ascii=False)[:1000])
    _region_blend_cases(level, blender)
    edit = begin(level, MODE_SELECT, box=EDIT_BOX, prompt=REGION_PROMPT)
    outside = [EDIT_BOX["max"][0] + 20, EDIT_BOX["max"][1], EDIT_BOX["max"][2]]
    _, returncode, output = _run_region_script(level, edit, blender, f'bpy.ops.mesh.primitive_cube_add(size=2, location={outside})\nregion.add(bpy.context.object, "blocked")')
    _check("区域 Blender：新物体超出允许范围 → 导出报错、退出码非 0、不写 result.json", returncode != 0 and "超出允许范围" in output and region_edit.load_result(level, edit) is None, f"{returncode} {output[-1500:]}")
    tall = 'bpy.ops.mesh.primitive_cube_add(size=2, location=(110, 104, 8))\nbpy.context.object.scale.z = 9\nregion.add(bpy.context.object, "blocked", layer="{layer}")'
    _, returncode, output = _run_region_script(level, edit, blender, tall.format(layer="terrain"))
    _check("区域 Blender：新增 18 米高的地形物体 → 导出报错（超过格子边长）、不写 result.json", returncode != 0 and "超过格子边长" in output and region_edit.load_result(level, edit) is None, f"{returncode} {output[-1500:]}")
    _, returncode, output = _run_region_script(level, edit, blender, tall.format(layer="structure"))
    result = region_edit.load_result(level, edit) or {}
    _check("区域 Blender：同样高的结构物体 → 导出成功、add 写 layer structure、合并 0 错误", returncode == 0 and [item.get("layer") for item in result.get("add", [])] == [STRUCTURE] and not merge(level, edit, result).report.errors, f"{returncode} {json.dumps(result, ensure_ascii=False)[:300]} {output[-1500:]}")
    _generate_blender_cases(temp_root, blender)


# 改造 gen_a（拉高），新建一个带 source 的替代物并删除 gen_a2。
GENERATE_EDIT_CODE = """region.get("gen_a").scale.z = 1.2
bpy.ops.mesh.primitive_cube_add(size=2, location=(10, 0, 7))
region.add(bpy.context.object, "blocked", source="f_lower")
region.remove("gen_a2")"""
# 删掉两件粗层，新建一件没写 source 的、一件中心落在 +X 邻格的。
GENERATE_BAD_CODE = """region.remove("gen_a")
region.remove("gen_a2")
bpy.ops.mesh.primitive_cube_add(size=2, location=(10, 0, 7))
region.add(bpy.context.object, "blocked", name="no_source")
bpy.ops.mesh.primitive_cube_add(size=2, location=(17, 0, 7))
region.add(bpy.context.object, "blocked", name="outside", source="f_lower")"""


def _generate_blender_cases(temp_root, blender):
    _, level = _level(temp_root, "generate_blender", GEN_SPECS)
    edit = begin(level, MODE_CELL, cell=GEN_CELL, kind=KIND_GENERATE)
    _, returncode, output = _run_region_script(level, edit, blender, "")
    _check("生成 Blender：粗层原样留着 → 导出报错（逐条列出）、不写 result.json", returncode != 0 and "粗层物件 gen_a 还原样留着" in output and "粗层物件 gen_a2 还原样留着" in output and region_edit.load_result(level, edit) is None, f"{returncode} {output[-1500:]}")
    _, returncode, output = _run_region_script(level, edit, blender, GENERATE_EDIT_CODE)
    result = region_edit.load_result(level, edit) or {}
    adds = result.get("add", [])
    _check("生成 Blender：改造原件 + 新建带 source 的替代物 → 导出成功，只有 add（2 件、都带 source、layer terrain）与 remove（全部原件）", returncode == 0 and len(adds) == 2 and all(item.get("source") == "f_lower" and item.get("layer") == TERRAIN for item in adds) and sorted(result.get("remove", [])) == GEN_REMOVE and not result.get("modify"), f"{returncode} {json.dumps(result, ensure_ascii=False)[:600]} {output[-1500:]}")
    if adds:
        merged = merge(level, edit, result)
        _check("生成 Blender：导出结果合并 0 错误", not merged.report.errors, f"实际：{_codes(merged)}")
    _, returncode, output = _run_region_script(level, edit, blender, GENERATE_BAD_CODE)
    _check("生成 Blender：新物体没写 source、中心出格 → 两条都报出、不写 result.json", returncode != 0 and "no_source 没有写 source" in output and "outside 的包围盒中心" in output and region_edit.load_result(level, edit) is None, f"{returncode} {output[-1500:]}")


# ---- 区域修改的几何层检查（需要 Blender）----
UNIT = "meshes/unit.glb"
UNIT_GLB = _box_glb([-0.5, -0.5, 0], [0.5, 0.5, 1])
GEO_BOUNDS = {"min": [0, 0, -10], "max": [96, 64, 30]}
# 出生点所在的地板 A — box 内的地板 B — 地板 C 连成通路；东墙在 box 内的封闭小房间；跨出 box、只靠 box 内柱子支撑的平台。
GEO_PIECES = [
    ("floor_a", [0, 0, -0.5], [10, 10, 0], "walkable"),
    ("floor_b", [10, 0, -0.5], [20, 10, 0], "walkable"),
    ("floor_c", [20, 0, -0.5], [30, 10, 0], "walkable"),
    ("room_floor", [40, 0, -0.5], [50, 10, 0], "walkable"),
    ("room_west", [40, 0, 0], [40.5, 10, 3], "blocked"),
    ("room_east", [49.5, 0, 0], [50, 10, 3], "blocked"),
    ("room_south", [40, 0, 0], [50, 0.5, 3], "blocked"),
    ("room_north", [40, 9.5, 0], [50, 10, 3], "blocked"),
    ("room_ceiling", [40, 0, 3], [50, 10, 3.5], "blocked"),
    ("platform", [60, 0, 4], [72, 6, 4.5], "walkable"),
    ("pillar", [62, 2, 0], [63, 3, 4], "blocked"),
]
PATH_BOX = {"min": [11, -1, -2], "max": [19, 11, 6]}   # 只碰到地板 B，地板 A / C 在允许范围之外
ROOM_BOX = {"min": [48, -1, -1], "max": [52, 11, 4]}
PILLAR_BOX = {"min": [61, 1, -1], "max": [65, 5, 5]}


def _unit_transform(low, high): return {"position": [(low[0] + high[0]) / 2, (low[1] + high[1]) / 2, low[2]], "scale": [high[i] - low[i] for i in range(3)]}


def _unit_add(low, high, nav): return {"mesh": "unit.glb", "transform": _unit_transform(low, high), "nav": nav}


# 悬空方块、放在地板 B 上的方块、60° 的 walkable 斜板、紧挨通路的 walkable 板、高出地板 B 3 米走不上去的 walkable 板。
PATH_ADDS = [
    _unit_add([16, 7, 3], [17, 8, 4], "blocked"),
    _unit_add([16, 2, 0], [17, 3, 1], "blocked"),
    {"mesh": "unit.glb", "transform": {"position": [15, 5, 1], "scale": [3, 3, 0.2], "rotationDeg": [0, 60, 0]}, "nav": "walkable"},
    _unit_add([12, 10, -0.5], [18, 11, 0], "walkable"),
    _unit_add([11, 1, 2.5], [13, 3, 3], "walkable"),
]


def _geometry_level(temp_root):
    """示例场景副本：范围缩小到 GEO_BOUNDS、出生点在地板 A 上、角色不能跳；level/ 为 GEO_PIECES。"""
    scene = copy.deepcopy(BASE)
    scene["meta"]["bounds"] = GEO_BOUNDS
    scene["navigation"] = {"character": {"maxSlopeDeg": 45, "stepHeight": 0.5, "safeFall": 0.5}, "spawn": [5, 5, 1]}
    scene = load_scene(_write(temp_root, "level_geometry", scene, files={f"level/{UNIT}": UNIT_GLB}))
    level = Level(scene, new_level_data(scene))
    for obj_id, low, high, nav in GEO_PIECES:
        transform = _unit_transform(low, high)
        level.data["objects"].append(_obj(level, obj_id, transform["position"], mesh=UNIT, scale=transform["scale"], nav=nav))
    level.save()
    return level


def _begin_geometry(level, box, result):
    """框选 box 取出、在 work/ 写入 unit.glb 与 result.json。"""
    edit = begin(level, MODE_SELECT, box=box)
    _write_bytes(os.path.join(work_dir(level, edit["id"]), "unit.glb"), UNIT_GLB)
    _write_bytes(os.path.join(work_dir(level, edit["id"]), RESULT_FILE), json.dumps(result).encode("utf-8"))
    return edit


def _geometry_report(level, box, result, blender):
    """合并后跑几何检查再丢弃修改，返回 (editId, 报告字典)。"""
    edit = _begin_geometry(level, box, result)
    merged = merge(level, edit, result)
    if not merged.report.errors:
        region_edit.geometry_check(level, edit, merged, blender)
    reject(level, edit)
    return edit["id"], merged.report.to_dict()


def _targets(report, code): return [entry["target"] for key in ("errors", "warnings", "info") for entry in report[key] if entry["code"] == code]


def _entries(report): return json.dumps(report["errors"] + report["warnings"] + report["info"], ensure_ascii=False)[:1500]


def _points(report, code): return [point for key in ("errors", "warnings", "info") for entry in report[key] if entry["code"] == code for point in entry.get("points", [])]


def _level_geometry_cases(temp_root, blender):
    level = _geometry_level(temp_root)
    edit_id, report = _geometry_report(level, PATH_BOX, {"add": PATH_ADDS}, blender)
    added = [f"o_{edit_id}_{index}" for index in range(len(PATH_ADDS))]
    detached = _targets(report, "edit.object-detached")
    _check("几何检查：新增悬空方块 → edit.object-detached；放在地板上的方块没有", not report["errors"] and added[0] in detached and added[1] not in detached, _entries(report))
    _check("几何检查：新增 60° 的 walkable 斜板 → geo.walkable-not-standable", added[2] in _targets(report, "geo.walkable-not-standable"), _entries(report))
    walkable = _targets(report, "geo.walkable-not-standable") + _targets(report, "geo.walkable-unreached")
    _check("几何检查：紧挨通路的 walkable 板 → 没有 geo.walkable-*", added[3] not in walkable, _entries(report))
    _check("几何检查：走不上去的 walkable 板 → geo.walkable-unreached", added[4] in _targets(report, "geo.walkable-unreached"), _entries(report))
    _, report = _geometry_report(level, PATH_BOX, {"remove": ["floor_b"]}, blender)
    _check("几何检查：删除通路中间的地板 B → edit.nav-regressed；露天处不报 edit.leak-new", _targets(report, "edit.nav-regressed") and not _targets(report, "edit.leak-new"), _entries(report))
    points = _points(report, "edit.nav-regressed")
    _check("几何检查：edit.nav-regressed 带位置，每个元素有 3 个坐标的 at、不超过 20 个", points and len(points) <= 20 and all(len(point["at"]) == 3 for point in points), _entries(report))
    _, report = _geometry_report(level, PATH_BOX, {"modify": [{"id": "floor_b", "nav": "auto"}]}, blender)
    codes = set(_targets(report, "edit.object-detached") + _targets(report, "edit.leak-new") + _targets(report, "edit.nav-regressed"))
    _check("几何检查：只改 nav → 没有 edit.object-detached / edit.leak-new / edit.nav-regressed", not report["errors"] and not codes and not _targets(report, "edit.geometry-skipped"), _entries(report))
    _, report = _geometry_report(level, ROOM_BOX, {"remove": ["room_east"]}, blender)
    _check("几何检查：删除封闭房间的东墙 → edit.leak-new", _targets(report, "edit.leak-new"), _entries(report))
    points = _points(report, "edit.leak-new")
    _check("几何检查：edit.leak-new 带位置，每个元素有 at（眼点）与 to（射出方向）、不超过 20 个", points and len(points) <= 20 and all(len(point["at"]) == 3 and len(point["to"]) == 3 for point in points), _entries(report))
    _, report = _geometry_report(level, ROOM_BOX, {"add": [_unit_add([48.5, 4, 0], [49.4, 5, 1], "blocked")]}, blender)
    _check("几何检查：只在房间里新增物件 → 没有 edit.leak-new", not report["errors"] and not _targets(report, "edit.leak-new"), _entries(report))
    edit = _begin_geometry(level, PILLAR_BOX, {"remove": ["pillar"], "summary": "拆掉柱子"})
    code, output = _quiet(lambda: region_edit.review(level, edit, blender))
    saved = load_edit(level, edit["id"])
    detached = [entry["target"] for entry in (saved.get("checks") or {}).get("warnings", []) if entry["code"] == "edit.object-detached"]
    _check("几何检查：删除支撑平台的柱子 → review 返回 0、状态 review、checks 里 edit.object-detached 指向平台", code == 0 and saved["status"] == "review" and "platform" in detached and "edit.object-detached" in output, f"{code} {saved['status']} {detached} {output[-1500:]}")


# ---- 工作台（TestClient，示例目录的临时副本）----
def _workbench_client(temp_root, name, blender=None, agent=None):
    from fastapi.testclient import TestClient
    from workbench.server import create_app
    case_dir = os.path.join(temp_root, name)
    shutil.copytree(EXAMPLE_DIR, case_dir)
    _reset_boards(case_dir)
    scene_path = os.path.join(case_dir, "scene.json")
    return TestClient(create_app(scene_path, blender, agent)), scene_path


def _reset_boards(case_dir):
    """示例看板里可能留有手动试用的讨论与候选；用例从干净的讨论状态开始。"""
    boards_dir = os.path.join(case_dir, "boards")
    if not os.path.isdir(boards_dir):
        return
    for name in os.listdir(boards_dir):
        board_path = os.path.join(boards_dir, name, "board.json")
        if not os.path.isfile(board_path):
            continue
        board = _load(board_path)
        for key in ("discussion", "proposal"):
            board.pop(key, None)
        board.update(status="discussing", rounds=[])
        with open(board_path, "w", encoding="utf-8") as handle:
            json.dump(board, handle, ensure_ascii=False, indent=2)
        shutil.rmtree(os.path.join(boards_dir, name, "gen"), ignore_errors=True)


def _load(path): return json.load(open(path, encoding="utf-8"))


def _workbench_state_cases(client):
    state = client.get("/api/state").json()
    todo = state["todo"]
    _check("工作台：stage1 为当前阶段", state["scene"]["stage"] == "stage1" and state["stages"][0]["status"] == "current", str(state["stages"]))
    space = [item for item in todo["user"] if item["item"] == "space-ref"]
    _check("工作台：空间参考缺项指向 space 看板", len(space) == 1 and space[0]["action"] == {"type": "board", "board": "space"}, str(space))
    forms = {item["action"]["board"]: item["count"] for item in todo["user"] if item["item"] == "form-basis"}
    expected = {"form_tpl_cup_tall": 1, "form_tpl_cup_squat": 1, "form_tpl_side_cup": 3}
    _check("工作台：形体依据按模板归组（3 组，侧杯 3 个）", forms == expected, str(forms))
    assumptions = {item["id"] for item in todo["assumptions"]}
    _check("工作台：待确认假设含 a_mid_layout、a_far_density", assumptions == {"a_mid_layout", "a_far_density"}, str(assumptions))
    boards = {entry["id"]: entry for entry in state["boards"]}
    wanted = {"space", "form_tpl_cup_tall", "form_tpl_cup_squat", "form_tpl_side_cup", "mood"}
    _check("工作台：参考看板列表完整且 mood 锁定", wanted <= set(boards) and boards["mood"]["locked"], str(list(boards)))
    _check("工作台：未知看板 → 404", client.get("/api/boards/nope").status_code == 404)


def _workbench_write_cases(client, scene_path):
    response = client.post("/api/assumptions/a_mid_layout", json={"status": "confirmed"})
    status = _find(_load(scene_path)["assumptions"], "a_mid_layout")["status"]
    remaining = {item["id"] for item in response.json()["todo"]["assumptions"]}
    _check("工作台：确认假设写回 scene.json 并移出待确认", response.status_code == 200 and status == "confirmed" and remaining == {"a_far_density"}, f"{response.status_code} {status} {remaining}")
    _check("工作台：门槛未过时签字 → 409", client.post("/api/approve", json={"stage": "stage1"}).status_code == 409)
    response = client.post("/api/navigation", json={"character": {"maxSlopeDeg": 30}})
    saved = _load(scene_path)["navigation"]["character"].get("maxSlopeDeg")
    _check("工作台：保存坡度 30 写回场景", response.status_code == 200 and saved == 30 and response.json()["navigation"]["character"]["maxSlopeDeg"] == 30, f"{response.status_code} {saved}")
    response = client.post("/api/navigation", json={"character": {"maxSlopeDeg": 120}})
    _check("工作台：坡度 120 → 400", response.status_code == 400 and "error" in response.json(), response.text)
    _check("工作台：无 Blender 时出图 → 409", client.post("/api/render", json={}).status_code == 409)


def _workbench_board_cases(client, scene_path):
    files = [("files", ("tiny side.png", _png([[0, 255], [255, 0]]), "image/png"))]
    response = client.post("/api/boards/form_tpl_side_cup/images", files=files)
    board = response.json().get("board", {})
    images = [image["path"] for image in board.get("images", [])]
    _check("工作台：上传图片自动创建看板并列入简报", response.status_code == 200 and board.get("exists") and len(images) == 1 and images[0].startswith("boards/form_tpl_side_cup/in/"), response.text[:500])
    rejected = client.post("/api/boards/form_tpl_side_cup/images", files=[("files", ("note.txt", b"hello", "text/plain"))])
    _check("工作台：非图片上传 → 400", rejected.status_code == 400, rejected.text)
    if not images:
        return
    body = {"path": images[0], "kind": "concept_design", "trust": "canon", "dims": ["form"], "note": "杯形轮廓"}
    response = client.post("/api/boards/form_tpl_side_cup/confirm", json=body)
    scene = _load(scene_path)
    ref = next((item for item in scene["refs"] if item["id"].startswith("r_form_tpl_side_cup_")), None)
    board_file = _load(os.path.join(os.path.dirname(scene_path), "boards", "form_tpl_side_cup", "board.json"))
    copied = ref is not None and os.path.isfile(os.path.join(os.path.dirname(scene_path), ref["path"])) and ref["path"].startswith("refs/")
    attached = ref is not None and ref["id"] in _find(scene["templates"], "tpl_side_cup")["refs"]
    _check("工作台：确认为参考 → 登记 ref、挂到模板、复制到 refs/、看板 confirmed", response.status_code == 200 and copied and attached and board_file["status"] == "confirmed", response.text[:500])
    side_groups = [item for item in response.json()["todo"]["user"] if item["action"] and item["action"].get("board") == "form_tpl_side_cup"]
    _check("工作台：确认后侧杯形体依据缺项消失", not side_groups, str(side_groups))
    report = validate_scene(scene_path)
    _check("工作台：确认参考后数据层 0 错误", not report.errors, json.dumps(report.errors, ensure_ascii=False))
    mood = client.post("/api/boards/mood/confirm", json=body)
    _check("工作台：阶段一确认 mood 看板 → 409", mood.status_code == 409, mood.text)


def _workbench_file_cases(client):
    _check("工作台：/files 越界 → 404", client.get("/files/..%2F..%2Fsecret").status_code == 404 and client.get("/files/..%2Fscene.json").status_code == 404)
    response = client.get("/files/scene.json")
    _check("工作台：/files/scene.json → 200 且 no-cache", response.status_code == 200 and response.headers.get("cache-control") == "no-cache", str(response.status_code))
    _check("工作台：/ 返回前端页面", "工作台" in client.get("/").text)


def _workbench_render_cases(temp_root, blender):
    client, _ = _workbench_client(temp_root, "workbench_render", blender)
    response = client.post("/api/render", json={})
    if response.status_code != 200:
        _check("工作台：出图", False, response.text[-2000:])
        return
    state = response.json()
    cameras_ok = len(state["cameras"]) == 3 and all(camera["clay"] and camera["zones"] for camera in state["cameras"])
    info = state["renderInfo"] or {}
    _check("工作台：出图后 3 机位灰模与分区、俯视分区、图与场景一致", cameras_ok and bool(state["zoneMap"]) and info.get("stale") is False, json.dumps(info, ensure_ascii=False))
    state = client.post("/api/navigation", json={"character": {"stepHeight": 0.6}}).json()
    _check("工作台：改角色参数后图标记为过期", (state["renderInfo"] or {}).get("stale") is True, json.dumps(state["renderInfo"], ensure_ascii=False))


# ---- 看板 agent（假 agent，不调用 Codex）----
# 资产分析的假回答：苔藓带一个不存在的机位与对象、一项同名重复、一项结构类（应丢弃）、雾效的 repeat 不合法。
ASSET_ANSWER = {"assets": [
    {"name": "杯缘苔藓", "category": "scatter", "description": "青绿苔藓团", "repeat": "many", "appearsIn": [{"camera": BASE["cameras"][0]["id"], "note": "杯缘"}, {"camera": "nope", "note": ""}], "attachTo": [BASE["forms"][0]["id"], "bogus"]},
    {"name": " 杯缘苔藓 ", "category": "scatter", "description": "重复", "repeat": "many", "appearsIn": [], "attachTo": []},
    {"name": "杯身", "category": "structure", "description": "结构不该由分析提出", "repeat": "single", "appearsIn": [], "attachTo": []},
    {"name": "雾效", "category": "vfx", "description": "", "repeat": "weird", "appearsIn": [], "attachTo": []},
]}


class FakeAgent(BoardAgent):
    """讨论一次即给出可生成的简报；生图写一张 2×2 灰色 PNG；自检淘汰图 2；资产分析返回 ASSET_ANSWER。"""
    name = "Fake"

    def __init__(self, camera=None):
        self.camera = camera
        self.discussed = None
        self.assets_images = None

    def ask(self, prompt, images, schema, workdir):
        if schema is ASSETS_SCHEMA:
            self.assets_images = list(images)
            return copy.deepcopy(ASSET_ANSWER)
        if schema is DISCUSS_SCHEMA:
            self.discussed = (prompt, list(images))
            return {"reply": "好的", "ready": True, "summary": "测试简报", "prompt": "test", "camera": self.camera, "inputs": []}
        return {"results": [{"index": index, "pass": index != 2, "reason": "轮廓不可读" if index == 2 else ""} for index in range(1, len(images) + 1)]}

    def generate(self, prompt, images, workdir):
        path = os.path.join(workdir, "candidate.png")
        _write_bytes(path, _png([[128, 128], [128, 128]]))
        return path


class FailingAgent(FakeAgent):
    def ask(self, prompt, images, schema, workdir): raise AgentError("boom")


def _wait_job(client, board_id, timeout=15):
    """轮询看板直到没有运行中的任务。"""
    deadline = time.time() + timeout
    board = client.get(f"/api/boards/{board_id}").json()
    while board.get("job") and board["job"]["running"] and time.time() < deadline:
        time.sleep(0.05)
        board = client.get(f"/api/boards/{board_id}").json()
    return board


def _agent_missing_cases(client):
    state = client.get("/api/state").json()
    _check("工作台：没有 agent 时 state.agent.available 为 false", state.get("agent") == {"available": False, "name": None}, str(state.get("agent")))
    response = client.post("/api/boards/space/discuss", json={"message": "hi"})
    _check("工作台：没有 agent 时讨论 → 409", response.status_code == 409, response.text)


def _agent_discuss_generate_cases(client, case_dir):
    response = client.post("/api/boards/form_tpl_cup_tall/generate", json={})
    _check("看板 agent：简报未准备好时生成 → 409", response.status_code == 409, response.text)
    response = client.post("/api/boards/space/discuss", json={"message": ""})
    board = _wait_job(client, "space")
    proposal = board.get("proposal") or {}
    _check("看板 agent：首轮讨论 → 2 条消息、简报 ready", response.status_code == 200 and len(board["discussion"]) == 2 and proposal.get("ready") is True and proposal.get("camera") == BASE["cameras"][0]["id"], response.text[:300] + json.dumps(board.get("discussion"), ensure_ascii=False))
    response = client.post("/api/boards/space/generate", json={})
    board = _wait_job(client, "space")
    round_data = (board.get("rounds") or [{}])[0]
    candidates = round_data.get("candidates", [])
    files_ok = len(candidates) == 4 and all(os.path.isfile(os.path.join(case_dir, candidate["path"])) for candidate in candidates)
    rejected = [candidate for candidate in candidates if candidate.get("rejected")]
    expected_rejection = [{"by": "agent", "reason": "轮廓不可读"}]
    _check("看板 agent：生成 4 张候选、文件存在、自检淘汰图 2、状态待确认", response.status_code == 200 and board["status"] == "reviewing" and files_ok and [candidate["rejected"] for candidate in rejected] == expected_rejection and candidates[1].get("rejected") is not None, json.dumps(board.get("rounds"), ensure_ascii=False)[:600])
    _check("看板 agent：临时目录已清理", not os.listdir(os.path.join(case_dir, "boards", "space", ".agent")))
    return candidates


def _agent_confirm_cases(client, scene_path, candidates):
    path = candidates[0]["path"]
    response = client.post("/api/boards/space/confirm", json={"path": path, "dims": ["space", "composition"], "kind": "photo", "trust": "canon"})
    scene = _load(scene_path)
    ref = next((item for item in scene["refs"] if item["id"].startswith("r_space_")), {})
    board = response.json().get("board", {})
    picks = board.get("rounds", [{}])[0].get("picks", [])
    registered = ref.get("kind") == "ai_generated" and ref.get("trust") == "approved" and ref.get("approval", {}).get("by") == "user" and ref.get("origin") == {"board": "space", "round": 1}
    _check("看板 agent：确认候选 → 登记 ai_generated / approved / origin，并记入 picks", response.status_code == 200 and registered and path in picks, response.text[:300] + json.dumps(ref, ensure_ascii=False))
    validated = client.post("/api/validate")
    report = validate_scene(scene_path)
    errors = [entry for entry in report.errors if entry["code"].startswith(("ref.", "board.", "id.")) and entry.get("target") in (ref.get("id"), "space")]
    _check("看板 agent：确认后校验无该参考与看板的错误", validated.status_code == 200 and not errors, json.dumps(errors, ensure_ascii=False))


def _agent_reject_cases(client, candidates):
    def reject(index, reason): return client.post("/api/boards/space/reject", json={"path": candidates[index]["path"], "reason": reason})
    def restore(index): return client.post("/api/boards/space/restore", json={"path": candidates[index]["path"]})
    def rejected(response, index): return response.json().get("board", {}).get("rounds", [{}])[0]["candidates"][index].get("rejected")
    response = reject(2, "  ")
    _check("看板 agent：淘汰候选未写理由 → 400", response.status_code == 400, response.text)
    response = reject(0, "不要")
    _check("看板 agent：淘汰已确认的候选 → 409", response.status_code == 409, response.text)
    response = reject(2, " 太空旷 ")
    _check("看板 agent：用户淘汰候选 → rejected.by = user、理由去空白", response.status_code == 200 and rejected(response, 2) == {"by": "user", "reason": "太空旷"}, response.text[:300])
    response = restore(1)
    _check("看板 agent：恢复 agent 淘汰的候选 → 清除 rejected", response.status_code == 200 and rejected(response, 1) is None, response.text[:300])
    response = client.post("/api/boards/space/confirm", json={"path": candidates[3]["path"], "dims": ["palette"], "kind": "photo", "trust": "canon"})
    _check("看板 agent：AI 候选取氛围维度 → 400", response.status_code == 400, response.text)


def _agent_revise_cases(client, agent, rejected_path):
    response = client.post("/api/boards/space/revise", json={"comment": "再暗一点"})
    board = _wait_job(client, "space")
    prompt, images = agent.discussed or ("", [])
    sent = "用户淘汰：太空旷" in prompt and rejected_path in prompt and any(image.replace("\\", "/").endswith(rejected_path) for image in images)
    _check("看板 agent：再来一轮 → 用户淘汰的候选连同理由附给 agent", sent, prompt[-600:] + json.dumps(images, ensure_ascii=False))
    last = board.get("discussion", [])[-2:]
    expected = [{"role": "user", "text": "再暗一点"}, {"role": "agent", "text": "好的"}]
    _check("看板 agent：再来一轮 → 批注记入该轮、讨论加入批注与回复、回到讨论", response.status_code == 200 and board["rounds"][0].get("comment") == "再暗一点" and last == expected and board["status"] == "discussing", json.dumps(board.get("discussion"), ensure_ascii=False))


def _agent_recovery_cases(client, case_dir):
    stuck = {"schemaVersion": 1, "id": "form_tpl_cup_squat", "kind": "form", "target": "tpl_cup_squat", "status": "generating", "brief": {"text": "", "images": []}, "rounds": [{"index": 1, "prompt": "x", "inputs": [], "candidates": [], "picks": []}], "confirmed": []}
    _write_bytes(os.path.join(case_dir, "boards", "form_tpl_cup_squat", "board.json"), json.dumps(stuck).encode("utf-8"))
    board = client.get("/api/boards/form_tpl_cup_squat").json()
    saved = _load(os.path.join(case_dir, "boards", "form_tpl_cup_squat", "board.json"))
    _check("看板 agent：中断的生成（空轮）→ 删除该轮并回到讨论", board.get("status") == "discussing" and board.get("rounds") == [] and saved["status"] == "discussing", json.dumps(board.get("rounds"), ensure_ascii=False))


def _agent_failure_cases(temp_root):
    client, _ = _workbench_client(temp_root, "workbench_failing", agent=FailingAgent())
    client.post("/api/boards/space/discuss", json={"message": "hi"})
    board = _wait_job(client, "space")
    job = board.get("job") or {}
    _check("看板 agent：讨论失败 → 报错、撤回用户消息、返回原文", job.get("error") == "boom" and job.get("restore") == "hi" and board.get("discussion") == [], json.dumps(job, ensure_ascii=False))


def _agent_mood_cases(temp_root):
    client, scene_path = _workbench_client(temp_root, "workbench_mood", agent=FakeAgent())
    scene = _load(scene_path)
    scene["meta"]["stage"] = "stage2"
    _write_bytes(scene_path, json.dumps(scene, ensure_ascii=False).encode("utf-8"))
    files = [("files", ("mood.png", _png([[10, 200], [200, 10]]), "image/png"))]
    images = client.post("/api/boards/mood/images", files=files).json().get("board", {}).get("images", [])
    if not images:
        _check("看板 agent：mood 看板上传图片", False)
        return
    body = {"path": images[0]["path"], "kind": "photo", "trust": "canon", "dims": ["palette"]}
    response = client.post("/api/boards/mood/confirm", json=body)
    _check("看板 agent：确认 mood 图未写要取什么 → 400", response.status_code == 400, response.text)
    response = client.post("/api/boards/mood/confirm", json={**body, "note": "冷色调"})
    scene = _load(scene_path)
    ref = next((item for item in scene["refs"] if item["id"].startswith("r_mood_")), {})
    palette = scene.get("atmosphere", {}).get("palette", {})
    _check("看板 agent：确认 mood 图 → 新建 palette 维度并挂上参考", response.status_code == 200 and palette.get("decision") == "冷色调" and ref.get("id") in palette.get("refs", []), response.text[:300])


def _agent_cases(temp_root):
    agent = FakeAgent(BASE["cameras"][0]["id"])
    client, scene_path = _workbench_client(temp_root, "workbench_agent", agent=agent)
    case_dir = os.path.dirname(scene_path)
    candidates = _agent_discuss_generate_cases(client, case_dir)
    if len(candidates) == 4:
        _agent_confirm_cases(client, scene_path, candidates)
        _agent_reject_cases(client, candidates)
        _agent_revise_cases(client, agent, candidates[2]["path"])
    _agent_recovery_cases(client, case_dir)
    _agent_failure_cases(temp_root)
    _agent_mood_cases(temp_root)


# ---- 批注与 paintover ----
def _set_stage(scene_path, stage):
    scene = _load(scene_path)
    scene["meta"]["stage"] = stage
    _write_bytes(scene_path, json.dumps(scene, ensure_ascii=False).encode("utf-8"))


def _note_cases(temp_root):
    client, scene_path = _workbench_client(temp_root, "workbench_notes")
    form = BASE["forms"][0]
    invalid = [("内容为空", {"text": "  ", "stage": "stage1"}), ("指向 build", {"text": "x", "stage": "build"}), ("阶段一时指向阶段二", {"text": "x", "stage": "stage2"}), ("关联对象不存在", {"text": "x", "stage": "stage1", "targetId": "nope"})]
    for label, body in invalid:
        response = client.post("/api/notes", json=body)
        _check(f"批注：{label} → 400", response.status_code == 400, response.text)
    response = client.post("/api/notes", json={"text": "远景太空", "stage": "stage1", "targetId": form["id"]})
    note = next((item for item in _load(scene_path)["reviewNotes"] if item["id"] == "rn_1"), {})
    listed = (response.json().get("todo", {}).get("notes") or [{}])[0]
    _check("批注：新建 → rn_1 未关闭且带 targetId，todo.notes 显示关联对象名", response.status_code == 200 and note.get("status") == "open" and note.get("targetId") == form["id"] and listed.get("status") == "open" and listed.get("target") == (form.get("name") or form["id"]), response.text[:300])
    errors = [entry for entry in validate_scene(scene_path).errors if entry["code"].startswith(("id.", "schema."))]
    _check("批注：新建后无 id / schema 错误", not errors, json.dumps(errors, ensure_ascii=False))
    response = client.post("/api/notes/rn_1", json={"status": "resolved"})
    status = _find(_load(scene_path)["reviewNotes"], "rn_1")["status"]
    _check("批注：关闭 → resolved 写回场景", response.status_code == 200 and status == "resolved", response.text[:300])
    _check("批注：status 不合法 → 400", client.post("/api/notes/rn_1", json={"status": "done"}).status_code == 400)
    _check("批注：未知批注 → 404", client.post("/api/notes/rn_x", json={"status": "open"}).status_code == 404)
    _set_stage(scene_path, "stage2")
    client.post("/api/notes", json={"text": "水面太亮", "stage": "stage1"})
    todo = client.get("/api/state").json()["todo"]
    note = next((item for item in todo["notes"] if item["text"] == "水面太亮"), {})
    listed = [group for group in todo["user"] + todo["ai"] if group["item"] == "review-notes"]
    _check("批注：阶段二里未关闭的阶段一批注标为 blocking，且不进 user / ai 分组", note.get("blocking") is True and not listed, json.dumps(todo["notes"], ensure_ascii=False))


def _upload(client, board_id, name, blob):
    response = client.post(f"/api/boards/{board_id}/images", files=[("files", (name, blob, "image/png"))])
    return ((response.json().get("board") or {}).get("images") or [{}])[-1].get("path")


def _paintover_cases(temp_root):
    camera_id = BASE["cameras"][0]["id"]
    board_id = f"paintover_{camera_id}"
    client, scene_path = _workbench_client(temp_root, "workbench_paintover")
    case_dir = os.path.dirname(scene_path)
    boards = [entry["id"] for entry in client.get("/api/state").json()["boards"]]
    _check("Paintover：阶段一不列出 paintover 看板", board_id not in boards, str(boards))
    _set_stage(scene_path, "build")
    entry = next((item for item in client.get("/api/state").json()["boards"] if item["id"] == board_id), {})
    _check("Paintover：落地阶段列出机位 paintover 看板且未锁定", entry.get("locked") is False, json.dumps(entry, ensure_ascii=False))
    first, second = _png([[0, 255], [255, 0]]), _png([[9, 9], [9, 9]])
    uploads = [_upload(client, board_id, "a.png", first), _upload(client, board_id, "b.png", second)]
    response = client.post(f"/api/boards/{board_id}/confirm", json={"path": uploads[0]})
    final = f"renders/stage2/{camera_id}_paintover.png"
    camera = _find(_load(scene_path)["cameras"], camera_id)
    board_file = _load(os.path.join(case_dir, "boards", board_id, "board.json"))
    _check("Paintover：确认 → 复制到 renders/stage2、写入 stage2Paintover、看板 confirmed 记来源", response.status_code == 200 and camera.get("stage2Paintover") == final and os.path.isfile(os.path.join(case_dir, final)) and board_file["confirmed"] == [{"path": final, "source": uploads[0]}], response.text[:300])
    state = response.json()
    shown = (state.get("board") or {}).get("paintover") or {}
    listed = _find(state.get("cameras", []), camera_id).get("paintover")
    _check("Paintover：看板详情与机位列表给出目标画面地址", shown.get("path") == final and bool(shown.get("url")) and bool(listed), json.dumps(shown, ensure_ascii=False))
    errors = [entry for entry in validate_scene(scene_path).errors if entry["code"].startswith("board.")]
    _check("Paintover：确认后无看板错误", not errors, json.dumps(errors, ensure_ascii=False))
    response = client.post(f"/api/boards/{board_id}/confirm", json={"path": uploads[1]})
    board_file = _load(os.path.join(case_dir, "boards", board_id, "board.json"))
    with open(os.path.join(case_dir, final), "rb") as handle:
        content = handle.read()
    _check("Paintover：再确认另一张 → 仍只有一条 confirmed，文件换成新图", response.status_code == 200 and len(board_file["confirmed"]) == 1 and content == second, json.dumps(board_file["confirmed"], ensure_ascii=False))
    response = client.post(f"/api/boards/{board_id}/confirm", json={"path": "refs/nope.png"})
    _check("Paintover：确认不在看板里的图 → 400", response.status_code == 400, response.text)


def _paintover_lock_cases(temp_root):
    board_id = f"paintover_{BASE['cameras'][0]['id']}"
    client, scene_path = _workbench_client(temp_root, "workbench_paintover_lock")
    _set_stage(scene_path, "stage2")
    state = client.get("/api/state").json()
    entry = next((item for item in state["boards"] if item["id"] == board_id), {})
    _check("Paintover：阶段二门槛未满足时看板锁定", entry.get("locked") is True, json.dumps(entry, ensure_ascii=False))
    response = client.post(f"/api/boards/{board_id}/create")
    _check("Paintover：锁定时创建看板 → 409", response.status_code == 409, response.text)
    todo = state["todo"]
    groups = [group for group in todo["user"] + todo["ai"] if group["item"] == "stage2-paintover" and group["action"] == {"type": "board", "board": board_id}]
    _check("Paintover：阶段二待办含该机位 paintover 缺项并指向其看板，且不能签字", len(groups) == 1 and todo["canApprove"] is False, json.dumps(todo["ai"], ensure_ascii=False)[:600])


def _paintover_agent_cases(temp_root):
    camera = BASE["cameras"][0]
    board_id = f"paintover_{camera['id']}"
    client, scene_path = _workbench_client(temp_root, "workbench_paintover_agent", agent=FakeAgent())
    _set_stage(scene_path, "build")
    client.post(f"/api/boards/{board_id}/discuss", json={"message": ""})
    proposal = _wait_job(client, board_id).get("proposal") or {}
    _check("Paintover：讨论 → 简报机位固定为看板机位", proposal.get("camera") == camera["id"], json.dumps(proposal, ensure_ascii=False))
    clay = camera.get("stage1Render")
    if not clay or not os.path.isfile(os.path.join(EXAMPLE_DIR, clay)):
        return
    _check("Paintover：简报输入首张为该机位灰模图", (proposal.get("inputs") or [None])[0] == clay, json.dumps(proposal.get("inputs"), ensure_ascii=False))


def _note_paintover_cases(temp_root):
    _note_cases(temp_root)
    _paintover_cases(temp_root)
    _paintover_lock_cases(temp_root)
    _paintover_agent_cases(temp_root)


# ---- 资产清单 ----
def _wait_assets(client, timeout=15):
    """轮询状态直到资产分析任务结束。"""
    deadline = time.time() + timeout
    assets = client.get("/api/state").json()["assets"]
    while assets["job"] and assets["job"]["running"] and time.time() < deadline:
        time.sleep(0.05)
        assets = client.get("/api/state").json()["assets"]
    return assets


def _scene_asset(scene_path, asset_id): return next((item for item in _load(scene_path).get("assets", []) if item["id"] == asset_id), None)


def _asset_list_cases(client, scene_path):
    state = client.get("/api/state").json()
    _check("资产：阶段一 state.assets 为 None", "assets" in state and state["assets"] is None, str(state.get("assets")))
    _set_stage(scene_path, "stage2")
    items = (client.get("/api/state").json()["assets"] or {}).get("items", [])
    sources = [item["id"] for item in BASE["templates"]] + [form["id"] for form in BASE["forms"] if "template" not in form] + [water["id"] for water in BASE["water"]]
    structure = items[:len(sources)]
    listed = [item.get("structureOf") for item in structure] == sources and all(item["virtual"] and item["progress"] == "missing" and item["boardId"] == f"asset_{item['id']}" for item in structure)
    _check("资产：阶段二清单以结构资产开头（模板 / 无模板形体 / 水体），均为虚拟、未开始、有看板", listed, json.dumps(items, ensure_ascii=False)[:600])
    return structure


def _asset_analyze_cases(client, scene_path, agent):
    response = client.post("/api/assets/analyze")
    _check("资产：没有 paintover 时分析 → 409", response.status_code == 409, response.text)
    _set_stage(scene_path, "build")
    camera = BASE["cameras"][0]
    board_id = f"paintover_{camera['id']}"
    client.post(f"/api/boards/{board_id}/confirm", json={"path": _upload(client, board_id, "p.png", _png([[0, 255], [255, 0]]))})
    response = client.post("/api/assets/analyze")
    assets = _wait_assets(client)
    analysis = [item for item in assets["items"] if item["origin"] == "analysis"]
    moss = next((item for item in analysis if item["name"] == "杯缘苔藓"), {})
    fog = next((item for item in analysis if item["name"] == "雾效"), {})
    form = BASE["forms"][0]
    stored = _scene_asset(scene_path, moss.get("id")) or {}
    filtered = stored.get("appearsIn") == [{"camera": camera["id"], "note": "杯缘"}] and stored.get("attachTo") == [form["id"]] and moss.get("attachTo") == [form.get("name") or form["id"]]
    proposed = len(analysis) == 2 and all(item["status"] == "proposed" for item in analysis) and "repeat" not in fog and "description" not in fog
    _check("资产：分析 → 新增 2 项 proposed，机位与对象已过滤、雾效无 repeat", response.status_code == 200 and proposed and filtered and assets["job"].get("added") == 2, json.dumps(analysis, ensure_ascii=False)[:800])
    sent = [path.replace("\\", "/") for path in agent.assets_images or []]
    clay = camera.get("stage1Render")
    expected = [clay] if clay and os.path.isfile(os.path.join(EXAMPLE_DIR, clay)) else []
    expected.append(f"renders/stage2/{camera['id']}_paintover.png")
    _check("资产：分析附图为该机位灰模与 paintover", len(sent) == len(expected) and all(path.endswith(want) for path, want in zip(sent, expected)), json.dumps(sent, ensure_ascii=False))
    client.post("/api/assets/analyze")
    again = [item for item in _wait_assets(client)["items"] if item["origin"] == "analysis"]
    _check("资产：再次分析不重复添加", len(again) == 2, json.dumps(again, ensure_ascii=False)[:600])
    return moss.get("id"), fog.get("id")


def _asset_update_cases(client, scene_path, moss_id, fog_id, structure):
    response = client.post(f"/api/assets/{moss_id}", json={"status": "confirmed"})
    _check("资产：确认分析资产 → 200", response.status_code == 200 and (_scene_asset(scene_path, moss_id) or {}).get("status") == "confirmed", response.text[:300])
    response = client.post(f"/api/assets/{moss_id}", json={"name": " 苔藓团 "})
    _check("资产：改名 → 去空白后写回", response.status_code == 200 and (_scene_asset(scene_path, moss_id) or {}).get("name") == "苔藓团", response.text[:300])
    _check("资产：分析资产改为 structure 类型 → 400", client.post(f"/api/assets/{moss_id}", json={"category": "structure"}).status_code == 400)
    client.post(f"/api/assets/{fog_id}", json={"status": "rejected"})
    rejected = (_scene_asset(scene_path, fog_id) or {}).get("status")
    client.post(f"/api/assets/{fog_id}", json={"status": "proposed"})
    _check("资产：否决后改回待确认", rejected == "rejected" and (_scene_asset(scene_path, fog_id) or {}).get("status") == "proposed", str(rejected))
    target = structure[0]
    response = client.post(f"/api/assets/{target['id']}", json={"status": "rejected"})
    _check("资产：结构资产改状态 → 400 且不写入场景", response.status_code == 400 and _scene_asset(scene_path, target["id"]) is None, response.text)
    response = client.post(f"/api/assets/{target['id']}", json={"name": "高杯株"})
    stored = _scene_asset(scene_path, target["id"]) or {}
    _check("资产：结构资产改名 → 写入场景 assets 并带 structureOf", response.status_code == 200 and stored.get("name") == "高杯株" and stored.get("structureOf") == target["structureOf"] and stored.get("origin") == "structure", json.dumps(stored, ensure_ascii=False))
    _check("资产：未知资产 → 404", client.post("/api/assets/as_nope", json={"name": "x"}).status_code == 404)


def _asset_file_cases(client, scene_path, moss_id, fog_id):
    case_dir = os.path.dirname(scene_path)
    model = [("files", ("moss.glb", b"glTF-test", "application/octet-stream"))]
    response = client.post(f"/api/assets/{fog_id}/files", files=model)
    _check("资产：给未确认的资产上传文件 → 409", response.status_code == 409, response.text)
    response = client.post(f"/api/assets/{moss_id}/files", files=model)
    path = f"assets/{moss_id}/moss.glb"
    item = next((item for item in (response.json().get("assets") or {}).get("items", []) if item["id"] == moss_id), {})
    stored = (_scene_asset(scene_path, moss_id) or {}).get("files")
    _check("资产：上传资产文件 → 写入 assets/<id>/、登记 files、进度为 file", response.status_code == 200 and os.path.isfile(os.path.join(case_dir, path)) and stored == [path] and item.get("progress") == "file" and (response.json().get("board") or {}).get("asset", {}).get("id") == moss_id, response.text[:300])
    response = client.post(f"/api/assets/{moss_id}/files/remove", json={"path": path})
    _check("资产：移除文件 → 清单与磁盘都没有", response.status_code == 200 and (_scene_asset(scene_path, moss_id) or {}).get("files") == [] and not os.path.exists(os.path.join(case_dir, path)), response.text[:300])
    _check("资产：移除不存在的文件 → 404", client.post(f"/api/assets/{moss_id}/files/remove", json={"path": "assets/x.glb"}).status_code == 404)


def _asset_design_cases(client, scene_path, moss_id, structure):
    case_dir = os.path.dirname(scene_path)
    board_id = f"asset_{moss_id}"
    upload = _upload(client, board_id, "d.png", _png([[5, 250], [250, 5]]))
    response = client.post(f"/api/boards/{board_id}/confirm", json={"path": upload})
    final = f"assets/{moss_id}/design_d.png"
    board_file = _load(os.path.join(case_dir, "boards", board_id, "board.json"))
    designs = (_scene_asset(scene_path, moss_id) or {}).get("designs")
    _check("资产：确认设定图 → 复制到 assets/<id>/design_*、加入 designs、看板 confirmed 记来源", response.status_code == 200 and designs == [final] and os.path.isfile(os.path.join(case_dir, final)) and board_file["confirmed"] == [{"path": final, "source": upload}], response.text[:300])
    target = structure[1]
    response = client.post(f"/api/boards/asset_{target['id']}/create")
    stored = _scene_asset(scene_path, target["id"]) or {}
    _check("资产：创建虚拟结构资产的看板 → 资产写入场景", response.status_code == 200 and stored.get("structureOf") == target["structureOf"] and (response.json().get("board") or {}).get("asset", {}).get("virtual") is False, response.text[:300])
    errors = [entry for entry in validate_scene(scene_path).errors if entry["code"].startswith(("asset.", "board.", "id.", "schema."))]
    _check("资产：以上操作后无资产 / 看板 / ID / 结构错误", not errors, json.dumps(errors, ensure_ascii=False))


def _asset_cases(temp_root):
    agent = FakeAgent()
    client, scene_path = _workbench_client(temp_root, "workbench_assets", agent=agent)
    structure = _asset_list_cases(client, scene_path)
    moss_id, fog_id = _asset_analyze_cases(client, scene_path, agent)
    if not moss_id or not fog_id or len(structure) < 2:
        return
    _asset_update_cases(client, scene_path, moss_id, fog_id, structure)
    _asset_file_cases(client, scene_path, moss_id, fog_id)
    _asset_design_cases(client, scene_path, moss_id, structure)


# ---- 工作台：关卡视口 ----
FAKE_BLENDER = "blender-not-installed"  # 不存在的 Blender：agent 任务照常跑，几何检查与对比图记为没有运行
LEVEL_JOB_TIMEOUT = 60


class BlockingEditAgent(FakeEditAgent):
    """edit 一直等到 release 被设置，用来观察任务运行中的接口行为。"""
    name = "BlockingEdit"

    def __init__(self, result):
        super().__init__(result)
        self.release = threading.Event()

    def edit(self, prompt, workdir, images=()):
        self.release.wait(LEVEL_JOB_TIMEOUT)
        super().edit(prompt, workdir, images)


class ExplodingEditAgent(BoardAgent):
    """edit 抛出 AgentError 以外的异常，模拟任务线程里的意外。"""
    name = "ExplodingEdit"

    def edit(self, prompt, workdir, images=()): raise RuntimeError("kaboom")


def _level_client(temp_root, name, blender=None, agent=None, specs=BOX_SPECS):
    """有 level/ 的场景副本上的 TestClient，返回 (client, bench)。blender 为 FAKE_BLENDER 时只改 bench.blender，让工作台认为有 Blender。"""
    from fastapi.testclient import TestClient
    from workbench.server import create_app
    scene_path, _ = _level(temp_root, name, specs)
    app = create_app(scene_path, None if blender == FAKE_BLENDER else blender, agent)
    if blender == FAKE_BLENDER:
        app.state.bench.blender = blender
    return TestClient(app), app.state.bench


def _edit_detail(client, edit_id): return client.get(f"/api/level/edits/{edit_id}").json()


def _wait_edit(client, edit_id, timeout=LEVEL_JOB_TIMEOUT):
    """轮询修改详情直到没有运行中的任务。"""
    deadline = time.time() + timeout
    detail = _edit_detail(client, edit_id)
    while detail["job"] and detail["job"]["running"] and time.time() < deadline:
        time.sleep(0.05)
        detail = _edit_detail(client, edit_id)
    return detail


def _create_edit(client, **body): return client.post("/api/level/edits", json={"box": EDIT_BOX, "prompt": REGION_PROMPT, "agent": False, **body})


def _level_view_cases(temp_root):
    client, _ = _workbench_client(temp_root, "workbench_no_level")
    state, payload = client.get("/api/state").json(), client.get("/api/level").json()
    _check("关卡视口：没有 level 的场景 → state.level.exists 与 /api/level.exists 都为 false、没有 Blender 与 agent", state.get("level") == {"exists": False} and payload["exists"] is False and payload["tools"] == {"blender": False, "agent": False, "agentName": None} and payload["bootstrap"] == {"running": False, "error": None}, json.dumps(payload, ensure_ascii=False)[:300])
    response = client.post("/api/level/bootstrap")
    _check("关卡视口：没有 Blender 时固化 → 409", response.status_code == 409 and "Blender" in response.json()["error"], response.text)
    client, _ = _level_client(temp_root, "workbench_level_view")
    state, payload = client.get("/api/state").json(), client.get("/api/level").json()
    _check("关卡视口：有 level 的场景 → state.level.exists 为 true、payload 无错误、物件数与 level.json 一致、没有修改", state.get("level") == {"exists": True} and payload["exists"] and payload["error"] is None and len(payload["objects"]) == len(BOX_SPECS) and payload["edits"] == [], json.dumps(payload, ensure_ascii=False)[:300])
    _check("关卡视口：场景信息 bounds / grid / settings / 出生点 / 角色身高", payload["bounds"] == BASE["meta"]["bounds"] and len(payload["grid"]["cellSize"]) == 3 and set(payload["settings"]) == {"snap", "minBox", "contextMargin", "overflow"} and payload["settings"]["overflow"] == 4.0 and payload["spawn"] == BASE["navigation"]["spawn"] and payload["characterHeight"] == BASE["meta"]["scale"]["characterHeight"] and payload["version"].isdigit(), json.dumps({key: payload[key] for key in ("bounds", "grid", "settings", "spawn", "characterHeight", "version")}, ensure_ascii=False)[:400])
    obj = payload["objects"][0]
    matrix_ok = len(obj["matrix"]) == 4 and all(len(row) == 4 for row in obj["matrix"]) and obj["matrix"][3] == [0, 0, 0, 1]
    response = client.get(obj["mesh"]) if obj["mesh"] else None
    _check("关卡视口：物件带 4×4 matrix、aabb、可 GET 的 mesh 地址", matrix_ok and obj["name"] == obj["id"] and set(obj["aabb"]) == {"min", "max"} and response is not None and response.status_code == 200, json.dumps(obj, ensure_ascii=False)[:300])
    _check("关卡视口：物件带 layer、不再有 oversized", all(item["layer"] == STRUCTURE and "oversized" not in item for item in payload["objects"]), json.dumps(payload["objects"][:2], ensure_ascii=False)[:300])
    _check("关卡视口：structures 只列来源为形体的结构物件（big），状态 coarse", payload["structures"] == [{"id": "big", "status": "coarse", "editId": None}] and payload["cells"] == [], json.dumps(payload["structures"], ensure_ascii=False))
    response = client.post("/api/level/bootstrap")
    _check("关卡视口：level 已存在时固化 → 409", response.status_code == 409 and "已经存在" in response.json()["error"], response.text)
    with open(os.path.join(client.app.state.bench.dir, "level", "level.json"), "w", encoding="utf-8") as handle:
        handle.write("{")
    payload = client.get("/api/level").json()
    _check("关卡视口：level.json 读不出 → exists 为 true、error 非空、objects 与 edits 为空", payload["exists"] and payload["error"] and payload["objects"] == [] and payload["edits"] == [], json.dumps(payload, ensure_ascii=False)[:300])
    response = client.post("/api/level/edits", json={"box": EDIT_BOX, "prompt": "x", "agent": False})
    _check("关卡视口：level.json 无效时取出 → 409", response.status_code == 409, response.text)


def _level_preview_cases(temp_root):
    client, _ = _level_client(temp_root, "workbench_level_preview")
    body = client.post("/api/level/preview", json={"box": EDIT_BOX}).json()
    counts = body["counts"]
    _check("快速选取：拖框 → selected 为接触的物件、identities 与 counts 一致、near 为上下文、far 不在区域包内", body["selected"] == EDIT_SELECTED and body["identities"].get("straddle") == "editable" and body["identities"].get("near") == "context" and "far" not in body["identities"] and body["error"] is None and counts == {kind: list(body["identities"].values()).count(kind) for kind in ("editable", "context")} and body["box"] == EDIT_BOX, json.dumps(body, ensure_ascii=False)[:400])
    _check("快速选取：range 为选中外接盒 ∪ 选框、allowed 为 range 外扩 4 米", body["range"] == {"min": [100, 100, 0], "max": [122, 120, 16]} and body["allowed"] == {"min": [96, 96, -4], "max": [126, 124, 20]}, json.dumps({key: body[key] for key in ("range", "allowed")}))
    body = client.post("/api/level/preview", json={"box": EDIT_BOX, "selected": ["inside", "near"]}).json()
    _check("快速选取：点选增减后带 selected 重新预演 → 以 selected 为准，range 仍并入选框", body["selected"] == ["inside", "near"] and body["identities"].get("near") == "editable" and body["identities"].get("straddle") == "context" and body["range"]["max"][0] == 128, json.dumps(body, ensure_ascii=False)[:400])
    body = client.post("/api/level/preview", json={"selected": ["inside"]}).json()
    _check("快速选取：不拖框直接点选 → box 为 null、range 为该物件 aabb", body["box"] is None and body["selected"] == ["inside"] and body["range"] == {"min": [108, 108, 2], "max": [112, 112, 6]} and body["counts"]["editable"] == 1, json.dumps(body, ensure_ascii=False)[:300])
    small = {"min": [109, 109, 0], "max": [111, 111, 3]}
    body = client.post("/api/level/preview", json={"box": small}).json()
    _check("快速选取：小于 minBox 的选框不再报边长 → error 为 null", body["error"] is None and "inside" in body["selected"], json.dumps(body, ensure_ascii=False)[:300])
    empty = {"min": [250, 150, 0], "max": [260, 160, 8]}
    body = client.post("/api/level/preview", json={"box": empty}).json()
    _check("快速选取：框里没有模型 → selected 为空、range 为选框、可以取出", body["selected"] == [] and body["range"] == empty and body["error"] is None, json.dumps(body, ensure_ascii=False)[:300])
    bad = [{"box": {"min": [0, 0, 0]}}, {"box": {"min": [0, 0, 0], "max": [0, 8, 8]}}, {"box": {"min": [0, 0, 0], "max": [True, 8, 8]}}, {"selected": "inside"}, {"selected": [1]}, {"selected": ["missing"]}, {}]
    statuses = [client.post("/api/level/preview", json=item).status_code for item in bad]
    _check("快速选取：box 缺字段 / min 不小于 max / 布尔坐标、selected 不是字符串列表 / 物件不存在、什么都没选 → 400", statuses == [400] * len(bad), str(statuses))
    _, level = _level(temp_root, "level_preview_direct")
    result = preview_selection(level, EDIT_BOX)
    draft = {"id": "", "mode": MODE_SELECT, "box": EDIT_BOX, "selected": EDIT_SELECTED, "unlocked": []}
    _check("快速选取：不落盘（没有 edits/ 目录）、返回 box / selected / identities / range / allowed / error", not os.path.isdir(os.path.join(level.dir, "edits")) and set(result) == {"box", "selected", "identities", "range", "allowed", "error"} and result["identities"] == classify(level, draft), str(result)[:300])
    begin(level, MODE_SELECT, box=EDIT_BOX)
    result = preview_selection(level, {"min": [118, 100, 0], "max": [130, 112, 8]})
    _check("快速选取：与进行中的修改冲突 → error 说明冲突、identities 照常给出", result["error"] and "冲突" in result["error"] and result["identities"], str(result)[:300])


def _level_manual_cases(temp_root):
    client, bench = _level_client(temp_root, "workbench_level_manual")
    response = _create_edit(client)
    body = response.json()
    edit_id = body["edit"]["id"]
    detail = _wait_edit(client, edit_id)
    _check("手工路径：取出 → 返回 {level, edit}、任务 package 结束、状态 draft、workDir 下有 region.json", response.status_code == 200 and edit_id == "e0001" and body["level"]["edits"][0]["id"] == edit_id and detail["job"]["kind"] == "package" and detail["job"]["error"] is None and detail["status"] == "draft" and os.path.isfile(os.path.join(detail["workDir"], REGION_FILE)) and detail["blend"] is None, json.dumps(detail, ensure_ascii=False)[:500])
    _check("手工路径：草稿的详情 → identities、selected、没有 changes / checks / warningNotes、不可比较、不可撤销、没有 result", detail["identities"].get("inside") == "editable" and detail["mode"] == MODE_SELECT and detail["selected"] == EDIT_SELECTED and detail["warningNotes"] == [] and body["level"]["edits"][0]["selected"] == EDIT_SELECTED and detail["changes"] is None and detail["counts"] is None and detail["checks"] is None and detail["comparable"] is False and detail["canUndo"] is False and detail["hasResult"] is False and detail["interrupted"] is False and detail["prompt"] == REGION_PROMPT, json.dumps(detail, ensure_ascii=False)[:500])
    response = client.post(f"/api/level/edits/{edit_id}/review")
    _check("手工路径：还没有 result.json 就审阅 → 409", response.status_code == 409 and "result.json" in response.json()["error"], response.text)
    response = client.post(f"/api/level/edits/{edit_id}/accept")
    _check("手工路径：草稿不能接受 → 409", response.status_code == 409, response.text)
    _write_bytes(os.path.join(detail["workDir"], "out", "rock.glb"), ROCK_GLB)
    _write_bytes(os.path.join(detail["workDir"], RESULT_FILE), json.dumps({"add": [ROCK_ADD], "remove": ["inside"], "summary": "换成石头"}, ensure_ascii=False).encode("utf-8"))
    response = client.post(f"/api/level/edits/{edit_id}/review")
    detail = _wait_edit(client, edit_id)
    changes = {item["id"]: item for item in detail["changes"] or []}
    added = changes.get("o_e0001_0", {})
    _check("手工路径：审阅 → 状态 review、changes 为新增 + 删除、counts 正确、可比较、summary 记下", response.status_code == 200 and detail["status"] == "review" and set(changes) == {"o_e0001_0", "inside"} and detail["counts"] == {"added": 1, "modified": 0, "removed": 1} and detail["comparable"] and detail["summary"] == "换成石头" and detail["hasResult"], json.dumps(detail, ensure_ascii=False)[:600])
    _check("手工路径：新增物件的 mesh 还在 work/ 里 → 地址可 GET；删除物件 after 为 null、before 带 mesh", added.get("kind") == "added" and added["before"] is None and client.get(added["after"]["mesh"]).status_code == 200 and changes["inside"]["kind"] == "removed" and changes["inside"]["after"] is None and changes["inside"]["before"]["mesh"], json.dumps(changes, ensure_ascii=False)[:600])
    warnings = {entry["code"]: entry for entry in (detail["checks"] or {}).get("warnings", [])}
    _check("手工路径：checks 条目带中文标题、points 缺省为 []（没有 Blender → edit.geometry-skipped）", warnings.get("edit.geometry-skipped", {}).get("title") == "几何检查没有运行" and warnings["edit.geometry-skipped"]["points"] == [] and detail["renders"] is None, json.dumps(detail["checks"], ensure_ascii=False)[:400])
    before = len(client.get("/api/level").json()["objects"])
    response = client.post(f"/api/level/edits/{edit_id}/accept")
    body = response.json()
    detail = body["edit"]
    objects = {obj["id"]: obj for obj in body["level"]["objects"]}
    _check("手工路径：接受 → 状态 accepted、物件数不变（加一减一）、新物件进了 level、inside 没了、canUndo 为 true", response.status_code == 200 and detail["status"] == "accepted" and len(objects) == before and "o_e0001_0" in objects and "inside" not in objects and detail["canUndo"] and detail["undoBlocked"] is None and detail["comparable"], json.dumps(detail, ensure_ascii=False)[:400])
    changes = {item["id"]: item for item in detail["changes"]}
    _check("手工路径：已接受的 changes 取 patch，新物件的 mesh 指向 level/meshes 且可 GET", set(changes) == {"o_e0001_0", "inside"} and "/level/meshes/" in changes["o_e0001_0"]["after"]["mesh"] and client.get(changes["o_e0001_0"]["after"]["mesh"]).status_code == 200, json.dumps(changes, ensure_ascii=False)[:400])
    other = _create_edit(client, box={"min": [100, 100, 0], "max": [120, 120, 16]})
    _check("手工路径：与已接受的修改不冲突，但同一区域再取出可以（已接受的不算进行中）", other.status_code == 200, other.text)
    _check("手工路径：同一区域仍被占用时禁止撤销", client.post(f"/api/level/edits/{edit_id}/undo").status_code == 409)
    second = other.json()["edit"]["id"]
    _wait_edit(client, second)
    response = client.post(f"/api/level/edits/{second}/reject")
    _check("手工路径：丢弃草稿 → 状态 rejected", response.status_code == 200 and response.json()["edit"]["status"] == "rejected", response.text)
    response = client.post(f"/api/level/edits/{edit_id}/undo")
    body = response.json()
    objects = {obj["id"] for obj in body["level"]["objects"]}
    _check("手工路径：撤销 → 状态 undone、inside 恢复、新物件移除", response.status_code == 200 and body["edit"]["status"] == "undone" and "inside" in objects and "o_e0001_0" not in objects and body["edit"]["canUndo"] is False, json.dumps(body["edit"], ensure_ascii=False)[:300])
    response = client.post(f"/api/level/edits/{edit_id}/undo")
    _check("手工路径：再次撤销 → 409", response.status_code == 409, response.text)
    _check("手工路径：不存在的修改 → 404", client.get("/api/level/edits/e9999").status_code == 404 and client.post("/api/level/edits/e9999/accept").status_code == 404)
    edit = load_edit(load_level(load_scene(bench.scene_path)), second)
    edit["status"] = "running"
    with open(os.path.join(edit_dir(load_level(load_scene(bench.scene_path)), second), "edit.json"), "w", encoding="utf-8") as handle:
        json.dump(edit, handle, ensure_ascii=False)
    detail = _edit_detail(client, second)
    _check("手工路径：edit.json 的状态是 running 而本进程没有任务 → interrupted 为 true", detail["status"] == "running" and detail["interrupted"] is True and detail["job"] is not None, json.dumps(detail, ensure_ascii=False)[:300])
    response = client.post(f"/api/level/edits/{second}/run")
    _check("手工路径：中断的修改没有 agent 时重新运行 → 409", response.status_code == 409, response.text)


def _level_request_cases(temp_root):
    client, _ = _level_client(temp_root, "workbench_level_requests")
    response = _create_edit(client, agent=True)
    _check("请求检查：没有 Blender 与 agent 时 agent 修改 → 409（说明缺 Blender）、没有取出", response.status_code == 409 and "Blender" in response.json()["error"] and client.get("/api/level").json()["edits"] == [], response.text)
    response = _create_edit(client, agent=True, prompt="   ")
    _check("请求检查：prompt 为空时 agent 修改 → 400", response.status_code == 400 and "怎么改" in response.json()["error"], response.text)
    client, bench = _level_client(temp_root, "workbench_level_requests_blender")
    bench.blender = FAKE_BLENDER
    response = _create_edit(client, agent=True)
    _check("请求检查：有 Blender 没有 agent → 409（说明缺 Codex）", response.status_code == 409 and "Codex" in response.json()["error"], response.text)
    response = _create_edit(client, box={"min": [0, 0, 0]})
    _check("请求检查：取出时 box 缺字段 → 409（EditError）、没有留下修改", response.status_code == 409 and client.get("/api/level").json()["edits"] == [], response.text)
    response = _create_edit(client, selected="inside")
    _check("请求检查：selected 不是物件 ID 列表 → 400", response.status_code == 400, response.text)
    response = _create_edit(client, box=None, selected=["inside"])
    _check("请求检查：只给 selected 也能取出，box 记为 null", response.status_code == 200 and response.json()["edit"]["box"] is None and response.json()["edit"]["selected"] == ["inside"], response.text[:300])
    _wait_edit(client, "e0001")
    rejected = client.post("/api/level/edits/e0001/reject")
    response = client.post("/api/level/edits/e0001/unlock", json={"ids": []})
    _check("请求检查：解锁 ids 为空 → 400", response.status_code == 400 and "至少同意一个" in response.json()["error"], response.text)
    response = client.post("/api/level/edits/e0009/unlock", json={"ids": ["near"]})
    _check("请求检查：不存在的修改扩选 → 404", response.status_code == 404, response.text)
    created = _create_edit(client)
    response = client.post("/api/level/edits/e0002/unlock", json={"ids": ["near"]})
    _check("请求检查：丢弃之前的草稿后同一区域可以再取出", rejected.status_code == 200 and created.status_code == 200 and created.json()["edit"]["id"] == "e0002", created.text[:300])
    _check("请求检查：状态不是 needs-unlock 时扩选 → 409", response.status_code == 409, response.text)


def _level_agent_cases(temp_root, blender):
    """用 FakeEditAgent 走完整的后台流程；没有 Blender 时用不存在的路径，几何检查与对比图记为没有运行。"""
    ok = {"add": [ROCK_ADD], "summary": "加一块石头"}
    client, _ = _level_client(temp_root, "workbench_level_agent_ok", blender, FakeEditAgent(ok))
    body = _create_edit(client, agent=True).json()
    edit_id = body["edit"]["id"]
    detail = _wait_edit(client, edit_id)
    _check("agent 任务：成功 → 任务 agent 结束无错误、状态 review、summary 与 agent 记下、有 changes", detail["status"] == "review" and detail["job"]["kind"] == "agent" and detail["job"]["error"] is None and detail["job"]["phase"] and detail["summary"] == "加一块石头" and detail["counts"] == {"added": 1, "modified": 0, "removed": 0} and detail["log"] is None, json.dumps(detail, ensure_ascii=False)[:600])
    if blender and blender != FAKE_BLENDER:
        _check("agent 任务：有 Blender → 渲染出对比图地址、两组视图都有", detail["renders"] and set(detail["renders"]) == {"before", "after"} and detail["renders"]["after"].get("top"), json.dumps(detail["renders"], ensure_ascii=False)[:300])
    response = client.post(f"/api/level/edits/{edit_id}/accept")
    _check("agent 任务：接受 → accepted", response.status_code == 200 and response.json()["edit"]["status"] == "accepted", response.text)
    client, _ = _level_client(temp_root, "workbench_level_agent_fail", blender, FakeEditAgent(error="boom"))
    detail = _wait_edit(client, _create_edit(client, agent=True).json()["edit"]["id"])
    _check("agent 任务：agent 失败 → 状态 failed、error 为 boom、任务无异常", detail["status"] == "failed" and detail["error"] == "boom" and detail["job"]["error"] is None, json.dumps(detail, ensure_ascii=False)[:400])
    client, _ = _level_client(temp_root, "workbench_level_agent_explode", blender, ExplodingEditAgent())
    detail = _wait_edit(client, _create_edit(client, agent=True).json()["edit"]["id"])
    _check("agent 任务：线程里出现意外异常 → 任务 error 非空、状态 failed、edit.error 记下", detail["status"] == "failed" and detail["error"] == "kaboom" and detail["job"]["error"] == "kaboom" and detail["job"]["running"] is False, json.dumps(detail, ensure_ascii=False)[:400])
    client, _ = _level_client(temp_root, "workbench_level_agent_empty", blender, FakeEditAgent())
    detail = _wait_edit(client, _create_edit(client, agent=True).json()["edit"]["id"])
    _check("agent 任务：没有产出 result.json → 状态 failed、error 非空", detail["status"] == "failed" and detail["error"] and detail["hasResult"] is False, json.dumps(detail, ensure_ascii=False)[:300])
    request = {"unlockRequests": [{"id": "near", "reason": "要把它挪近一点"}]}
    client, _ = _level_client(temp_root, "workbench_level_agent_unlock", blender, FakeEditAgent(request))
    edit_id = _create_edit(client, agent=True).json()["edit"]["id"]
    detail = _wait_edit(client, edit_id)
    requests = detail["unlockRequests"]
    write_box = requests[0]["writeBox"] if requests else {}
    _check("agent 任务：申请加入选取 → 状态 needs-unlock、unlockRequests 带 name / reason / aabb / writeBox（按加入后的选中重算的允许范围）", detail["status"] == "needs-unlock" and len(requests) == 1 and requests[0]["id"] == "near" and requests[0]["reason"] and set(requests[0]["aabb"]) == {"min", "max"} and write_box.get("max", [0])[0] == 132, json.dumps(detail, ensure_ascii=False)[:500])
    client.app.state.bench.agent.result = ok
    response = client.post(f"/api/level/edits/{edit_id}/unlock", json={"ids": ["near"]})
    detail = _wait_edit(client, edit_id)
    _check("agent 任务：同意扩选 → 再次运行 agent、near 加入 selected 变为可改、没有扩选申请、状态 review", response.status_code == 200 and detail["job"]["kind"] == "agent" and detail["identities"].get("near") == "editable" and "near" in detail["selected"] and detail["unlockRequests"] == [] and detail["status"] == "review", json.dumps(detail, ensure_ascii=False)[:500])
    client, _ = _level_client(temp_root, "workbench_level_agent_busy", blender, BlockingEditAgent(ok))
    agent = client.app.state.bench.agent
    edit_id = _create_edit(client, agent=True).json()["edit"]["id"]
    deadline = time.time() + LEVEL_JOB_TIMEOUT
    detail = _edit_detail(client, edit_id)
    while detail["status"] != "running" and time.time() < deadline:
        time.sleep(0.05)
        detail = _edit_detail(client, edit_id)
    busy = [client.post(f"/api/level/edits/{edit_id}/{action}").status_code for action in ("run", "review", "accept", "reject", "undo")]
    busy.append(client.post(f"/api/level/edits/{edit_id}/unlock", json={"ids": ["near"]}).status_code)
    listed = client.get("/api/level").json()["edits"][0]
    _check("后台任务：运行中的修改 → 详情 running 且不是 interrupted、简况 running 为 true、run / review / accept / reject / undo / unlock 全部 409", detail["status"] == "running" and detail["job"]["running"] and detail["interrupted"] is False and listed["running"] is True and busy == [409] * 6, f"{busy} {json.dumps(detail, ensure_ascii=False)[:300]}")
    agent.release.set()
    detail = _wait_edit(client, edit_id)
    _check("后台任务：放行后 → 状态 review、任务结束", detail["status"] == "review" and detail["job"]["running"] is False, json.dumps(detail, ensure_ascii=False)[:300])


# ---- 分块生成：格子状态与批量生成 ----
class GenerateEditAgent(BoardAgent):
    """按 region.json 写出合法的生成结果：每个可改物件的网格复制到 out/、按原变换新增（带 source 与 nav），并删除全部可改物件。blocking 时等 release 被设置再动手。"""
    name = "GenerateEdit"

    def __init__(self, blocking=False):
        self.release = threading.Event()
        if not blocking:
            self.release.set()

    def edit(self, prompt, workdir, images=()):
        self.release.wait(LEVEL_JOB_TIMEOUT)
        editable = [obj for obj in _load(os.path.join(workdir, REGION_FILE))["objects"] if obj["identity"] == EDITABLE]
        adds = []
        for obj in editable:
            mesh, matrix = f"out/{obj['id']}.glb", obj["matrix"]
            _write_bytes(os.path.join(workdir, mesh), open(os.path.join(workdir, obj["mesh"]), "rb").read())
            transform = {"position": [row[3] for row in matrix[:3]], "scale": [matrix[axis][axis] for axis in range(3)]}  # 用例物件没有旋转
            adds.append({"name": obj["id"], "source": obj["source"], "mesh": mesh, "transform": transform, "nav": obj["nav"]})
        result = {"add": adds, "remove": [obj["id"] for obj in editable], "summary": "按粗层原位细化"}
        _write_bytes(os.path.join(workdir, RESULT_FILE), json.dumps(result, ensure_ascii=False).encode("utf-8"))


@contextlib.contextmanager
def _batch_env():
    """批量用例：调度间隔缩短；几何检查换成不出条目的空检查（FAKE_BLENDER 下它只会给出 edit.geometry-skipped 告警，自动接受就不会发生）。"""
    from workbench import level_flow, level_service
    tick, check = level_service.BATCH_TICK, level_flow.geometry_check
    level_service.BATCH_TICK = 0.05
    level_flow.geometry_check = lambda *args, **kwargs: None
    try:
        yield
    finally:
        level_service.BATCH_TICK, level_flow.geometry_check = tick, check


def _cell_views(client): return {tuple(view["cell"]): view for view in client.get("/api/level").json()["cells"]}


def _batch(client): return client.get("/api/level/batch").json()["batch"]


def _wait_batch(client, predicate, timeout=LEVEL_JOB_TIMEOUT):
    """轮询批次直到 predicate(batch) 为真或超时，返回最后一次的批次。"""
    deadline = time.time() + timeout
    batch = _batch(client)
    while not predicate(batch) and time.time() < deadline:
        time.sleep(0.05)
        batch = _batch(client)
    return batch


def _batch_done(batch): return batch is not None and not batch["running"]


def _states(batch): return [item["state"] for item in (batch or {}).get("items", [])]


def _level_cells_cases(temp_root):
    client, bench = _level_client(temp_root, "workbench_level_cells", specs=GEN_SPECS)
    cells = _cell_views(client)
    level = load_level(load_scene(bench.scene_path))
    low, high = level.cell_box(GEN_CELL)
    first = cells.get(tuple(GEN_CELL), {})
    _check("格子状态：每个非空格子一项、物件按归属、box 为格子范围、全部 coarse、edited 为 0、没有批次", set(cells) == {tuple(GEN_CELL), tuple(GEN_NEXT), tuple(GEN_FAR)} and first.get("objects") == GEN_REMOVE and first.get("box") == {"min": low, "max": high} and all(view["status"] == "coarse" and view["editId"] is None and view["edited"] == 0 for view in cells.values()) and client.get("/api/level").json()["batch"] is None and _batch(client) is None, json.dumps(list(cells.values()), ensure_ascii=False)[:500])
    edit = begin(level, MODE_CELL, cell=GEN_CELL, kind=KIND_GENERATE)
    cells = _cell_views(client)
    brief = client.get("/api/level").json()["edits"][0]
    detail = _edit_detail(client, edit["id"])
    _check("格子状态：取出生成 → 该格 active、editId 为它，其余仍 coarse；简况与详情带 kind / cell", cells[tuple(GEN_CELL)]["status"] == "active" and cells[tuple(GEN_CELL)]["editId"] == edit["id"] and cells[tuple(GEN_NEXT)]["status"] == "coarse" and brief["kind"] == KIND_GENERATE and brief["cell"] == GEN_CELL and detail["kind"] == KIND_GENERATE and detail["cell"] == GEN_CELL, json.dumps([cells[tuple(GEN_CELL)], brief], ensure_ascii=False)[:500])
    _write_bytes(os.path.join(work_dir(level, edit["id"]), "rock.glb"), ROCK_GLB)
    accept(level, edit, merge(level, edit, {"remove": GEN_REMOVE, "add": [_gen_add([6, 0, 6], source="f_lower")]}))
    view = _cell_views(client)[tuple(GEN_CELL)]
    _check("格子状态：生成被接受 → generated、editId 为它、物件换成新物件", view["status"] == "generated" and view["editId"] == edit["id"] and view["objects"] == [f"o_{edit['id']}_0"], json.dumps(view, ensure_ascii=False))
    box_edit = begin(level, MODE_SELECT, selected=["gen_b"])
    accept(level, box_edit, merge(level, box_edit, {"modify": [{"id": "gen_b", "nav": "walkable"}]}))
    view = _cell_views(client)[tuple(GEN_NEXT)]
    brief = client.get("/api/level").json()["edits"][0]
    _check("格子状态：已接受的区域修改改过格内物件 → edited 1、仍 coarse；区域修改的 kind 为 edit、cell 为 null", view["edited"] == 1 and view["status"] == "coarse" and brief["kind"] == "edit" and brief["cell"] is None, json.dumps([view, brief], ensure_ascii=False)[:400])
    response = client.post(f"/api/level/edits/{edit['id']}/undo")
    view = _cell_views(client)[tuple(GEN_CELL)]
    _check("格子状态：撤销生成 → 回到 coarse、editId 为 null、粗层物件恢复", response.status_code == 200 and view["status"] == "coarse" and view["editId"] is None and view["objects"] == GEN_REMOVE, json.dumps(view, ensure_ascii=False))


def _batch_request_cases(temp_root):
    client, _ = _level_client(temp_root, "workbench_batch_requests", specs=GEN_SPECS)
    response = client.post("/api/level/generate", json={"cells": None, "autoAccept": True, "parallel": 1})
    _check("批量生成：没有 Blender 与 agent → 409（说明缺 Blender）、没有批次", response.status_code == 409 and "Blender" in response.json()["error"] and _batch(client) is None, response.text)
    client, _ = _level_client(temp_root, "workbench_batch_requests_tools", FAKE_BLENDER, GenerateEditAgent(), specs=GEN_SPECS)
    statuses = [client.post("/api/level/generate", json=body).status_code for body in ({"cells": None, "parallel": 4}, {"cells": None, "parallel": 0}, {"cells": [[1, 2]]}, {"cells": None, "autoAccept": "yes"}, {"cells": None, "structures": ["nope"]}, {"structures": "gen_a"})]
    _check("批量生成：parallel 不在 1–3、格子不是三个整数、autoAccept 不是布尔、结构物件不存在、structures 不是列表 → 400", statuses == [400] * 6 and _batch(client) is None, str(statuses))
    response = client.post("/api/level/generate", json={"cells": []})
    _check("批量生成：没有任何单元 → 400（没有要生成的格子或结构）", response.status_code == 400 and "没有要生成的格子" in response.json()["error"], response.text)
    response = client.post("/api/level/generate/stop")
    _check("批量生成：没有批次在跑时停止 → 409", response.status_code == 409, response.text)
    with _batch_env():
        response = client.post("/api/level/generate", json={"cells": [[0, 0, 0]], "parallel": 1})
        batch = _wait_batch(client, _batch_done)
    item = (batch or {}).get("items", [{}])[0]
    _check("批量生成：空格子 → 条目 skipped 并记下原因、批次结束", response.status_code == 200 and response.json()["batch"]["items"][0]["cell"] == [0, 0, 0] and response.json()["batch"]["items"][0]["structure"] is None and item.get("state") == "skipped" and "没有可生成的地形物件" in (item.get("error") or "") and batch["running"] is False, json.dumps(batch, ensure_ascii=False)[:400])


def _batch_auto_cases(temp_root):
    client, _ = _level_client(temp_root, "workbench_batch_auto", FAKE_BLENDER, GenerateEditAgent(), specs=GEN_SPECS)
    with _batch_env():
        response = client.post("/api/level/generate", json={"cells": None, "autoAccept": True, "parallel": 2})
        started = response.json().get("batch") or {}
        batch = _wait_batch(client, _batch_done)
    items = (batch or {}).get("items", [])
    order = [item["cell"] for item in started.get("items", [])]
    _check("批量生成：cells 为 null → 取全部 coarse 格子，按到出生点的距离排序，初始全部 pending", response.status_code == 200 and order == [GEN_CELL, GEN_NEXT, GEN_FAR] and started.get("running") is True and set(_states(started)) <= {"pending", "running"} and started.get("autoAccept") is True and started.get("parallel") == 2, json.dumps(started, ensure_ascii=False)[:500])
    edit_ids = [item["editId"] for item in items]
    _check("批量生成：自动接受 → 三格都 accepted；相邻的 GEN_NEXT 等 GEN_CELL 结束后才开始，不相邻的 GEN_FAR 与 GEN_CELL 并行", _states(batch) == ["accepted"] * 3 and edit_ids == ["e0001", "e0003", "e0002"] and batch["running"] is False and batch["error"] is None, json.dumps(batch, ensure_ascii=False)[:600])
    cells = _cell_views(client)
    _check("批量生成：格子状态全部 generated、editId 对应", [cells[tuple(cell)]["status"] for cell in order] == ["generated"] * 3 and [cells[tuple(cell)]["editId"] for cell in order] == edit_ids, json.dumps(list(cells.values()), ensure_ascii=False)[:500])


# gen_s：来源为形体的结构，离出生点最远；gen_i：没有来源的结构（不列入 structures）。
STRUCTURE_SPECS = GEN_SPECS + [("gen_s", [-200, -150, 6], {"source": "f_side_2"}), ("gen_i", [-250, -150, 6], {})]


def _batch_structure_cases(temp_root):
    client, _ = _level_client(temp_root, "workbench_batch_structure", FAKE_BLENDER, GenerateEditAgent(), specs=STRUCTURE_SPECS)
    payload = client.get("/api/level").json()
    _check("结构状态：payload.structures 只列来源为形体的结构 gen_s、coarse", payload["structures"] == [{"id": "gen_s", "status": "coarse", "editId": None}], json.dumps(payload["structures"], ensure_ascii=False))
    with _batch_env():
        response = client.post("/api/level/generate", json={"autoAccept": True, "parallel": 3})
        started = response.json().get("batch") or {}
        batch = _wait_batch(client, _batch_done)
    items = (batch or {}).get("items", [])
    order = [(item["cell"], item["structure"]) for item in started.get("items", [])]
    _check("批量生成：cells 与 structures 都没给 → 全部 coarse 地形格 + 全部 coarse 结构，结构条目带 structure、cell 为 null", response.status_code == 200 and order == [(GEN_CELL, None), (GEN_NEXT, None), (GEN_FAR, None), (None, "gen_s")], json.dumps(started, ensure_ascii=False)[:600])
    _check("批量生成：结构单元按结构生成、自动接受", _states(batch) == ["accepted"] * 4, json.dumps(batch, ensure_ascii=False)[:600])
    payload = client.get("/api/level").json()
    edit_id = items[3]["editId"] if len(items) == 4 else None
    structures = payload["structures"]
    objects = {obj["id"]: obj for obj in payload["objects"]}
    _check("结构状态：生成被接受 → 新结构 generated、editId 为它、layer structure；地形格全部 generated", len(structures) == 1 and structures[0]["status"] == "generated" and structures[0]["editId"] == edit_id and objects.get(structures[0]["id"], {}).get("layer") == STRUCTURE and all(view["status"] == "generated" for view in payload["cells"]), json.dumps([structures, payload["cells"]], ensure_ascii=False)[:600])
    detail = _edit_detail(client, edit_id)
    _check("结构状态：结构生成的详情 mode select、selected 为原结构", detail["mode"] == MODE_SELECT and detail["selected"] == ["gen_s"] and detail["kind"] == KIND_GENERATE, json.dumps(detail, ensure_ascii=False)[:300])
    response = client.post("/api/level/generate", json={"structures": [structures[0]["id"]], "cells": []})
    batch = _wait_batch(client, _batch_done)
    _check("批量生成：只给 structures → 只生成这些结构", response.status_code == 200 and [(item["cell"], item["structure"]) for item in response.json()["batch"]["items"]] == [(None, structures[0]["id"])], response.text[:400])


def _batch_review_cases(temp_root):
    client, _ = _level_client(temp_root, "workbench_batch_review", FAKE_BLENDER, GenerateEditAgent(), specs=GEN_SPECS)
    with _batch_env():
        client.post("/api/level/generate", json={"cells": [GEN_NEXT, GEN_CELL], "autoAccept": False, "parallel": 2})
        batch = _wait_batch(client, lambda batch: _states(batch)[:1] == ["review"])
        time.sleep(0.3)   # 多跑几轮调度，确认相邻格一直在等
        batch = _batch(client)
        items = batch["items"]
        _check("批量生成：不自动接受 → 第一格停在 review，相邻格 pending 且 blocked、批次仍在进行", [item["cell"] for item in items] == [GEN_CELL, GEN_NEXT] and _states(batch) == ["review", "pending"] and items[1]["blocked"] is True and items[1]["editId"] is None and batch["running"] is True, json.dumps(batch, ensure_ascii=False)[:500])
        response = client.post(f"/api/level/edits/{items[0]['editId']}/accept")
        batch = _wait_batch(client, _batch_done)
    _check("批量生成：接受第一格 → 条目 accepted，相邻格继续并停在 review，批次结束", response.status_code == 200 and _states(batch) == ["accepted", "review"] and batch["items"][1]["blocked"] is False and batch["items"][1]["editId"] == "e0002" and batch["running"] is False, json.dumps(batch, ensure_ascii=False)[:500])


def _batch_stop_cases(temp_root):
    client, _ = _level_client(temp_root, "workbench_batch_stop", FAKE_BLENDER, GenerateEditAgent(blocking=True), specs=GEN_SPECS)
    agent = client.app.state.bench.agent
    with _batch_env():
        client.post("/api/level/generate", json={"cells": [GEN_CELL, GEN_FAR], "autoAccept": True, "parallel": 1})
        batch = _wait_batch(client, lambda batch: _states(batch)[:1] == ["running"])
        again = client.post("/api/level/generate", json={"cells": [GEN_NEXT], "parallel": 1})
        _check("批量生成：已有批次在跑时再发起 → 409", again.status_code == 409 and "已有一批生成在进行" in again.json()["error"], again.text)
        response = client.post("/api/level/generate/stop")
        stopping = response.json().get("batch") or {}
        agent.release.set()
        batch = _wait_batch(client, _batch_done)
    _check("批量生成：停止 → stopping、正在跑的那格照常收尾（accepted），剩下的 skipped（已停止）、批次结束", response.status_code == 200 and stopping.get("stopping") is True and _states(batch) == ["accepted", "skipped"] and batch["items"][1]["error"] == "已停止" and batch["running"] is False, json.dumps(batch, ensure_ascii=False)[:500])
    response = client.post("/api/level/generate/stop")
    _check("批量生成：批次结束后再停止 → 409", response.status_code == 409, response.text)


def _batch_failure_cases(temp_root):
    client, _ = _level_client(temp_root, "workbench_batch_fail", FAKE_BLENDER, FakeEditAgent(error="boom"), specs=GEN_SPECS)
    with _batch_env():
        client.post("/api/level/generate", json={"cells": [GEN_CELL], "autoAccept": True, "parallel": 1})
        batch = _wait_batch(client, _batch_done)
    item = (batch or {}).get("items", [{}])[0]
    _check("批量生成：agent 失败 → 条目 failed、error 取修改的 error", item.get("state") == "failed" and item.get("error") == "boom", json.dumps(batch, ensure_ascii=False)[:400])
    specs = GEN_SPECS + [("gen_d", [-100, -100, 6], {"source": "f_lower"})]
    client, _ = _level_client(temp_root, "workbench_batch_streak", FAKE_BLENDER, FakeEditAgent(error="boom"), specs=specs)
    with _batch_env():
        client.post("/api/level/generate", json={"cells": None, "autoAccept": True, "parallel": 1})
        batch = _wait_batch(client, _batch_done)
    _check("批量生成：连续 3 格失败 → 自动停止、剩下的 skipped、批次带 error", sorted(_states(batch)) == ["failed", "failed", "failed", "skipped"] and "连续" in ((batch or {}).get("error") or ""), json.dumps(batch, ensure_ascii=False)[:500])
    from workbench import level_service
    client, _ = _level_client(temp_root, "workbench_batch_warned", FAKE_BLENDER, GenerateEditAgent(), specs=GEN_SPECS)
    tick, level_service.BATCH_TICK = level_service.BATCH_TICK, 0.05
    try:
        client.post("/api/level/generate", json={"cells": [GEN_CELL], "autoAccept": True, "parallel": 1})
        batch = _wait_batch(client, _batch_done)
    finally:
        level_service.BATCH_TICK = tick
    _check("批量生成：勾了自动接受但有告警（几何检查没有运行）→ 停在 review", _states(batch) == ["review"], json.dumps(batch, ensure_ascii=False)[:400])
    response = client.post(f"/api/level/edits/{batch['items'][0]['editId']}/accept")
    _check("批量生成：批次结束后接受停在待确认的那格 → 条目变为 accepted", response.status_code == 200 and _states(response.json().get("level", {}).get("batch")) == ["accepted"], response.text[:600])


def _level_generate_cases(temp_root):
    _level_cells_cases(temp_root)
    _batch_request_cases(temp_root)
    _batch_auto_cases(temp_root)
    _batch_structure_cases(temp_root)
    _batch_review_cases(temp_root)
    _batch_stop_cases(temp_root)
    _batch_failure_cases(temp_root)


def _report_points_cases():
    report = Report("scene", "edit")
    points = [{"at": [1.0, 2.0, 3.0], "to": [0.0, 0.0, 1.0]}]
    report.add("W", "edit.leak-new", "漏洞", "e0001", points=points)
    report.add("W", "edit.object-detached", "悬空", "a")
    report.add("W", "edit.nav-regressed", "退化", "e0001", points=[])
    warnings = report.to_dict()["warnings"]
    _check("报告：add(points=…) 写进条目；没有 points 或为空列表时不写这个键", warnings[0]["points"] == points and "points" not in warnings[1] and "points" not in warnings[2], str(warnings))


def _session_cases(temp_root):
    agent = FakeEditAgent({"add": [ROCK_ADD], "summary": "加石头"})
    client, bench = _level_client(temp_root, "level_session", FAKE_BLENDER, agent)
    bridge = client.app.state.bridge
    headers = {"X-Bridge-Token": bridge.token}
    snapshot = client.get("/api/bridge/snapshot", headers=headers).json()
    denied = client.get("/api/bridge/snapshot", headers={"X-Bridge-Token": "invalid"})
    invalid = client.post("/api/bridge/events", headers=headers, json={"type": "level.patch", "payload": {"ids": []}})
    _check("桥接：拒绝错误凭证和伪造正式事件", denied.status_code == 403 and invalid.status_code == 400)
    client.post("/api/bridge/events", headers=headers, json={"type": "selection", "payload": {"ids": ["inside"]}})
    events = client.get("/api/bridge/events", headers=headers, params={"after": snapshot["cursor"]}).json()
    _check("桥接：从快照游标增量读取选择", [event["payload"] for event in events["events"]] == [{"ids": ["inside"]}])
    _check("桥接：失效的事件游标要求恢复快照", bridge.poll(events["cursor"] + 1)["reset"])
    from artpipeline.level import file_revision, write_json
    probe = os.path.join(temp_root, "revision.json")
    write_json(probe, {"n": 1})
    os.utime(probe, (1700000000, 1700000000))
    revision = file_revision(probe)
    write_json(probe, {"n": 2})
    os.utime(probe, (1700000000, 1700000000))
    _check("桥接：相同时间和大小的原子替换能够区分版本", file_revision(probe) != revision)
    begin_body = dict(agent=True, conversational=True, expectedLevelRevision=snapshot["version"], requestId="create-1")
    created = _create_edit(client, **begin_body)
    assert created.status_code == 200, created.text
    edit_id = created.json()["edit"]["id"]
    url = f"/api/level/edits/{edit_id}"
    first = _wait_edit(client, edit_id)
    assert first["status"] == "review", first
    published = bridge.poll(events["cursor"])["events"]
    _check("桥接：候选发布时通知锁和当前版本", {item["type"] for item in published} == {"session", "candidate", "locks"} and published[-1]["payload"]["turnId"] == first["head"])
    duplicate = _create_edit(client, **begin_body)
    conflict = _create_edit(client, **{**begin_body, "requestId": "create-2"})
    _check("会话：重复创建幂等，验收仍独占选区", duplicate.json()["edit"]["id"] == edit_id and conflict.status_code == 409)
    added = first["changes"][0]["id"]

    def post(detail, op, request_id, **params):
        return client.post(f"{url}/{op}", json={"requestId": request_id, "expectedSessionRevision": detail["sessionRevision"], "parentTurnId": detail["head"], **params})

    def follow(detail, name, result):
        agent.result = result
        response = post(detail, "turns", name, prompt=name)
        assert response.status_code == 200, response.text
        return _wait_edit(client, edit_id)

    second = follow(first, "设为装饰", {"modify": [{"id": added, "nav": "decor"}], "summary": "改装饰"})
    assert second["head"] != first["head"], second
    _check("会话：第二轮可改第一轮新增物件，正式关卡不变", second["changes"][0]["after"]["nav"] == "decor" and client.get("/api/level").json()["version"] == snapshot["version"])
    _check("会话：旧窗口不能接受新候选", post(first, "accept", "stale").status_code == 409)
    third = follow(second, "删掉", {"remove": [added], "summary": "删掉石头"})
    _check("会话：删除抵消新增", third["status"] == "review" and third["changes"] == [], str(third)[:500])
    response = post(third, "checkout", "back", turnId=second["head"])
    assert response.status_code == 200, response.text
    back = response.json()["edit"]
    blocked = follow(back, "越界", {"modify": [{"id": "near", "nav": "decor"}]})
    _check("会话：修改只读物件失败，保留父候选", blocked["head"] == second["head"] and blocked["status"] == "review" and bool(blocked["error"]))
    branch = follow(blocked, "分支", {"add": [ROCK_ADD], "summary": "再加一块"})
    _check("会话：从历史分支追加不复用 ID", len({item["id"] for item in branch["changes"]}) == 2)
    agent.result = {"modify": [{"id": "far", "nav": "decor"}]}
    distant = _create_edit(client, agent=True, box=None, selected=["far"]).json()["edit"]["id"]
    _wait_edit(client, distant)
    assert client.post(f"/api/level/edits/{distant}/accept").status_code == 200
    accepted = post(branch, "accept", "accept-1")
    assert accepted.status_code == 200, accepted.text
    current = {item["id"]: item for item in accepted.json()["level"]["objects"]}
    _check("会话：提交保留远处修改", current["far"]["nav"] == current[added]["nav"] == "decor")
    undone = post(accepted.json()["edit"], "undo", "undo-1").json()
    _check("会话：一次撤销整个分支", undone["edit"]["status"] == "undone" and added not in {item["id"] for item in undone["level"]["objects"]})
    blocking = BlockingEditAgent({"add": [ROCK_ADD]})
    bench.agent = blocking
    begin_body.update(expectedLevelRevision=undone["level"]["version"], requestId="cancel")
    running = _create_edit(client, **begin_body).json()["edit"]
    edit_id = running["id"]
    url = f"/api/level/edits/{edit_id}"
    try:
        cancelled = post(running, "cancel-turn", "cancel-1")
        _check("会话：取消本轮仍持锁", cancelled.status_code == 200 and _create_edit(client).status_code == 409, cancelled.text[:500])
    finally:
        blocking.release.set()
    cancelled = _wait_edit(client, edit_id)
    _check("会话：取消无候选回到草稿", cancelled["status"] == "draft" and not cancelled["head"], str(cancelled)[:500])
    discarded = post(cancelled, "reject", "discard")
    _check("会话：丢弃不改正式关卡", discarded.status_code == 200 and discarded.json()["level"]["version"] == begin_body["expectedLevelRevision"])

    # 用真实磁盘记录模拟上一次应用在执行中退出，新实例没有任务线程。
    from fastapi.testclient import TestClient
    from workbench.server import create_app
    level = load_level(load_scene(bench.scene_path))
    record = load_edit(level, edit_id)
    record.update(status="running", pendingTurnId=record["turns"][-1]["turnId"])
    record["turns"][-1]["status"] = "running"
    with open(os.path.join(edit_dir(level, edit_id), "edit.json"), "w", encoding="utf-8") as stream:
        json.dump(record, stream)
    client = TestClient(create_app(bench.scene_path, None, agent))
    client.app.state.bench.blender = FAKE_BLENDER
    restored = _edit_detail(client, edit_id)
    _check("会话：重启后标记中断、仍持锁", restored["status"] == "draft" and restored["turns"][-1]["status"] == "interrupted" and _create_edit(client).status_code == 409)
    requested = follow(restored, "申请扩选", {"unlockRequests": [{"id": "near", "reason": "接缝"}]})
    _check("会话：只允许批准已申请的扩选", requested["status"] == "needs-unlock" and post(requested, "unlock", "other", ids=["far"]).status_code == 400)
    agent.result = {"modify": [{"id": "near", "nav": "decor"}]}
    assert post(requested, "unlock", "approved", ids=["near"]).status_code == 200
    expanded = _wait_edit(client, edit_id)
    _check("会话：批准后重算范围并重新生成", expanded["status"] == "review" and expanded["allowed"]["max"][0] == 132 and expanded["changes"][0]["id"] == "near")
    post(expanded, "reject", "end")


def _workbench_level_cases(temp_root):
    _report_points_cases()
    _level_view_cases(temp_root)
    _level_preview_cases(temp_root)
    _level_manual_cases(temp_root)
    _level_request_cases(temp_root)
    _level_agent_cases(temp_root, os.environ.get("ARTPIPELINE_BLENDER") or FAKE_BLENDER)
    _level_generate_cases(temp_root)
    _session_cases(temp_root)


def _workbench_cases(temp_root):
    client, scene_path = _workbench_client(temp_root, "workbench")
    _workbench_state_cases(client)
    _workbench_write_cases(client, scene_path)
    _workbench_board_cases(client, scene_path)
    _workbench_file_cases(client)
    _agent_missing_cases(client)
    _agent_cases(temp_root)
    _note_paintover_cases(temp_root)
    _asset_cases(temp_root)
    _workbench_level_cases(temp_root)
    blender = os.environ.get("ARTPIPELINE_BLENDER")
    if blender:
        _workbench_render_cases(temp_root, blender)


def main():
    with tempfile.TemporaryDirectory() as temp_root:
        _data_cases(temp_root)
        _heightfield_cases(temp_root)
        _board_cases(temp_root)
        _navigation_cases()
        _level_cases(temp_root)
        _workbench_cases(temp_root)
        _geometry_cases(temp_root)
    print(f"\n失败 {len(_failures)} 项" if _failures else "\n全部通过")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
