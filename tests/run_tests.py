"""最简回归测试（无 pytest）：python tests/run_tests.py

数据层直接调 API；工作台用 TestClient；设置了 ARTPIPELINE_BLENDER 时再跑几何层与出图用例。
"""
import copy
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from artpipeline import navigation  # noqa: E402
from artpipeline.heightfield import Heightfield, decode_png  # noqa: E402
from artpipeline.model import Scene  # noqa: E402
from artpipeline.rules import validate_scene  # noqa: E402
from check_all import run_geometry, run_render  # noqa: E402
from workbench.agents import AgentError, BoardAgent  # noqa: E402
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
    pool = [{"id": "w", "kind": "pool", "host": "cup", "level": 5.0}]
    watered = _nav([(0, 10, 0, 10, 5.0, "cup"), (0, 3, 0, 10, 8.0, "roof")], water=pool)
    _check("水体按候选判定：被上方物体遮住的杯面仍是水体", _owner_categories(watered, "cup") == {"water": 100}, str(_owner_categories(watered, "cup")))
    stand = _nav(platforms, falls, spawn=[5, 5, 0], mode="stand")
    _check("可站立模式没有 unreachable", stand.counts()["unreachable"] == 0 and stand.counts()["walkable"] == 200, str(stand.counts()))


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
    _check("阶段一渲染输出 7 张 PNG（3 机位 × 2 + zone_map）", len(pngs) == 7 and "zone_map.png" in pngs, str(pngs))
    _check("渲染摘要 walkable > 0", summary["counts"].get("walkable", 0) > 0, str(summary["counts"]))
    _check("不加 --update-scene 时 scene.json 不变", open(scene_path, "rb").read() == before)
    run_render(scene_path, blender, ["--width", "320", "--update-scene"])
    updated = json.load(open(scene_path, encoding="utf-8"))
    has_paths = all(camera.get("stage1Render") and camera.get("stage1ZoneRender") for camera in updated["cameras"]) and updated["navigation"].get("zoneMap")
    report = validate_scene(scene_path)
    _check("--update-scene 写回三类路径且数据层 0 错误", bool(has_paths) and not report.errors, json.dumps(report.errors, ensure_ascii=False))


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
    blender = os.environ.get("ARTPIPELINE_BLENDER")
    if blender:
        _workbench_render_cases(temp_root, blender)


def main():
    with tempfile.TemporaryDirectory() as temp_root:
        _data_cases(temp_root)
        _heightfield_cases(temp_root)
        _board_cases(temp_root)
        _navigation_cases()
        _workbench_cases(temp_root)
        _geometry_cases(temp_root)
    print(f"\n失败 {len(_failures)} 项" if _failures else "\n全部通过")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
