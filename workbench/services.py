"""工作台业务逻辑：读写场景、汇总待办、出图与参考看板。不依赖 FastAPI，便于直接测试。"""
import datetime
import getpass
import itertools
import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tools")]

from artpipeline import navigation  # noqa: E402
from artpipeline.level import LEVEL_DIR, LEVEL_FILE  # noqa: E402
from artpipeline.model import Scene  # noqa: E402
from artpipeline.rules import ID_COLLECTIONS, validate_scene  # noqa: E402
from check_all import run_geometry, run_render  # noqa: E402

from .agents import AgentError  # noqa: E402
from .board_flow import ASSETS_SCHEMA, DISCUSS_SCHEMA, MAX_INPUTS, REVIEW_SCHEMA, assets_prompt, discuss_prompt, generate_prompt, load_skill, review_prompt  # noqa: E402

STAGES = (("stage1", "形体与空间"), ("stage2", "氛围与渲染"), ("build", "落地"))
STAGE_NAMES = dict(STAGES)
STAGE_ORDER = {stage_id: index for index, (stage_id, _) in enumerate(STAGES)}
NEXT_STAGE = {"stage1": "stage2", "stage2": "build"}
ASSUMPTION_STATUSES = ("open", "confirmed", "rejected")
NOTE_STAGES = ("stage1", "stage2")
NOTE_STATUSES = ("open", "resolved")
NOTE_TARGET_KINDS = (("templates", "模板"), ("forms", "形体"), ("colonies", "群落"), ("water", "水体"), ("cameras", "机位"))

RENDER_DIR = "renders/stage1"
PAINTOVER_DIR = "renders/stage2"
SUMMARY_PATH = f"{RENDER_DIR}/summary.json"
SNAPSHOT_PATH = f"{RENDER_DIR}/scene_snapshot.json"
PROXY_MESH_PATH = f"{RENDER_DIR}/proxies.glb"
PROXY_INFO_PATH = f"{RENDER_DIR}/proxies.json"
PROXY_KIND_NAMES = {"form": "形体", "instance": "群落实例", "terrain": "地形"}
SNAPSHOT_KEYS = ("navigation", "terrain", "forms", "colonies", "water", "cameras")
# 机位上的出图路径是出图（或确认 paintover）的结果，不影响画面，比较时忽略。
CAMERA_OUTPUT_KEYS = ("stage1Render", "stage1ZoneRender", "stage2Paintover")
RENDER_MODES = ("reach", "stand")
OUTPUT_TAIL_LINES = 20

CHARACTER_LABELS = {"maxSlopeDeg": "可站坡度上限", "stepHeight": "台阶高度", "safeFall": "可下落高度", "jumpDistance": "跳跃距离", "jumpHeight": "跳跃抬升"}

REF_KINDS = ("background_art", "film_frame", "concept_design", "panel", "photo", "paintover", "text")
REF_TRUSTS = ("canon", "secondary")
DIMS = ("form", "space", "scale", "composition", "value", "palette", "depth", "light", "farVocabulary")
DEFAULT_DIMS = {"space": ["space", "composition", "scale"], "form": ["form"], "mood": [], "paintover": [], "asset": []}
BOARD_HINTS = {"space": "每场景 1 个 · 中性光、按关键机位构图", "form": "中性光、侧视或三视", "asset": "画设定图，上传资产文件"}
MOOD_HINT_LOCKED = "阶段一确认后开放，以灰模图为底生成"
MOOD_HINT_OPEN = "以灰模图为底生成，只改光与色"
PAINTOVER_HINT_LOCKED = "阶段二门槛满足后开放（先补齐氛围等缺项）"
PAINTOVER_HINT_OPEN = "以该机位灰模图为底，按已定氛围画目标画面"
IMAGE_SIGNATURES = {".png": (b"\x89PNG\r\n\x1a\n",), ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",), ".webp": (b"RIFF",)}
MAX_UPLOAD_BYTES = 30 * 1024 * 1024
ATMOSPHERE_DIMS = ("value", "palette", "depth", "light", "farVocabulary")
ATMOSPHERE_NAMES = {"value": "明度", "palette": "色彩", "depth": "深度介质", "light": "光源", "farVocabulary": "远景构成"}
# space / form 看板的 AI 候选按规范是中性光、不做氛围决定（颜色只作功能或部件区分），只能回答阶段一的问题；氛围维度在阶段二由 mood 看板负责。
STAGE1_DIMS = ("form", "space", "scale", "composition")
CAMERA_SUMMARY_KEYS = ("id", "name", "description", "role", "subjects")
MAX_ATTACHED = 6
MAX_REJECTED_ATTACHED = 4
DEFAULT_CANDIDATES = 4
GENERATE_WORKERS = 2
EMPTY_FIRST_MESSAGE = "（没有补充，请根据简报和参考图开始）"
AGENT_MISSING = "未找到 Codex：讨论与生成不可用（用 --codex 或环境变量 ARTPIPELINE_CODEX 指定）"

ASSET_CATEGORIES = (("structure", "结构"), ("prop", "独特物件"), ("kit", "套件"), ("scatter", "散布物或植被"), ("decal", "贴花"), ("material", "材质"), ("vfx", "特效"), ("lighting", "灯光与天空"))
ASSET_CATEGORY_NAMES = dict(ASSET_CATEGORIES)
ANALYSIS_CATEGORIES = tuple(value for value, _ in ASSET_CATEGORIES if value != "structure")
ASSET_STATUSES = ("proposed", "confirmed", "rejected")
ASSET_REPEATS = ("single", "few", "many")
ASSET_DIR = "assets"
MAX_ASSET_FILE_BYTES = 512 * 1024 * 1024
# 结构资产可对应的结构件（另有地形 terrain）；分析资产 attachTo 可指向的对象。
ASSET_STRUCTURE_KEYS = ("templates", "forms", "water")
ASSET_ATTACH_KEYS = ("templates", "forms", "colonies", "water")
ASSET_SUMMARY_KEYS = ("id", "name", "category", "status", "description")
# 按场景结构件列出、尚未写入 scene.json 的结构资产带此标记；写入场景与返回前端时去掉。
VIRTUAL = "_virtual"
ASSETS_JOB = "assets"
NO_PAINTOVER = "先在「机位 Paintover」里确认至少一张"

GATE_TITLES = {
    "space-ref": "空间参考图", "form-basis": "形体参考图", "intent": "场景意图", "character-height": "角色身高",
    "form-language": "形体语言", "cameras": "关键机位", "navigation": "可活动区域设定", "approval-stage1": "阶段一签字",
    "approval-stage2": "阶段二签字", "assumptions": "未确认的假设", "review-notes": "未关闭的批注", "stage1-render": "阶段一灰模图",
    "stage1-zone-render": "阶段一分区图", "zone-map": "俯视分区图", "shading-language": "着色语言", "atmosphere": "氛围决定",
    "stage2-paintover": "阶段二 paintover",
}
GATE_DETAILS = {
    "space-ref": "还没有能说明空间布局的图 · 点击在看板里上传",
    "form-basis": "还没有说明它长什么样的图 · 点击在看板里上传",
    "stage2-paintover": "还没有这个机位的目标画面 · 点击在看板里生成或上传",
}
BOARD_PROGRESS = {
    "discussing": "看板讨论中 · 点击继续",
    "generating": "候选生成中 · 点击查看",
    "reviewing": "候选已生成，等你挑选 · 点击去确认",
}
RENDER_ITEMS = ("stage1-render", "stage1-zone-render", "zone-map")
CODE_TITLES = {
    "bounds.outside": "超出场景范围", "schema.invalid": "场景文件格式错误", "style.missing": "风格文件缺失或无效",
    "geo.subject-occluded": "机位主体被遮挡", "geo.anchor-gap": "形体悬空或锚定不符", "geo.fall-misses-target": "溢流没有落到目标水体",
    "geo.mesh-load-failed": "网格代理导入失败", "geo.intersect-unintended": "实例相交", "camera.too-few": "机位偏少",
    "camera.subject-out-of-frame": "机位主体不在画面内", "camera.inside-part": "机位落在形体内部", "review.open": "未关闭的批注",
    "ref.file-missing": "参考图文件不存在", "ref.mood-as-form-basis": "只用 mood 图作形体依据", "provenance.missing": "缺形体依据",
    "nav.missing": "缺可活动区域设定", "form.height-out-of-range": "形体高度超出预期", "form.mesh-deferred": "网格代理交给几何层检查",
    "template.part-detached": "模板部件互不相连", "assumption.rejected-in-use": "引用了已否决的假设", "asset.file-missing": "资产文件不存在",
}
PREFIX_TITLES = (
    ("anchor.", "形体悬空或锚定不符"), ("geo.walkable-", "可活动区域不符合设定"), ("geo.spawn-", "可活动区域不符合设定"),
    ("id.", "ID 重复或引用不存在"), ("board.", "看板文件有误"), ("colony.", "群落无法按设定展开"), ("water.", "水体设定不符"),
    ("terrain.", "高度图有误"), ("ref.", "参考登记不符合规则"), ("asset.", "资产清单有误"),
)
MISSING_PREFIX = re.compile(r"^缺[^：]*：")


class WorkbenchError(Exception):
    """带 HTTP 状态码与中文说明的业务错误。"""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---- 文件 ----
def _read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _read_json_or_none(path):
    try:
        return _read_json(path)
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    """原子写入：同目录临时文件 + os.replace。"""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    handle, temp_path = tempfile.mkstemp(dir=directory, prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temp_path, path)
    except BaseException:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise


def _safe_filename(filename):
    stem, extension = os.path.splitext(os.path.basename(filename or ""))
    stem = re.sub(r"[^\w.-]+", "_", stem).strip("._")[:60]
    return f"{stem or 'image'}{extension.lower()}"


def _unique_name(directory, filename):
    stem, extension = os.path.splitext(filename)
    candidate = filename
    for index in itertools.count(2):
        if not os.path.exists(os.path.join(directory, candidate)):
            return candidate
        candidate = f"{stem}_{index}{extension}"


def _tail(process):
    if process is None:
        return "Blender 无法启动"
    output = (process.stdout or b"") + (process.stderr or b"")
    return "\n".join(output.decode("utf-8", "replace").strip().splitlines()[-OUTPUT_TAIL_LINES:])


# ---- 场景数据 ----
def _stage_of(data):
    try:
        stage = data["meta"]["stage"]
    except (TypeError, KeyError):
        return "stage1"
    return stage if stage in STAGE_NAMES else "stage1"


def _display_names(data):
    if not data:
        return {}
    return {item["id"]: item.get("name") or item["id"] for key in ("templates", "forms", "colonies", "water", "cameras") for item in data.get(key, [])}


def _display(target, names):
    if target in names:
        return names[target]
    colony, separator, index = target.partition("#")
    if separator and colony in names:
        return f"{names[colony]} #{index}"
    return target


def _add_target(targets, target, names):
    if not target:
        return
    name = _display(target, names)
    if name not in targets:
        targets.append(name)


def _snapshot(data):
    snapshot = {key: data.get(key) for key in SNAPSHOT_KEYS}
    cameras = snapshot["cameras"]
    if isinstance(cameras, list):
        snapshot["cameras"] = [{key: value for key, value in camera.items() if key not in CAMERA_OUTPUT_KEYS} if isinstance(camera, dict) else camera for camera in cameras]
    return snapshot


def _camera(data, camera_id): return next((camera for camera in data["cameras"] if camera["id"] == camera_id), None)


def _camera_summary(camera): return {key: camera[key] for key in CAMERA_SUMMARY_KEYS if key in camera}


def _all_ids(data):
    ids = {item["id"] for key in ID_COLLECTIONS for item in data.get(key, [])}
    return ids | {zone["id"] for zone in (data.get("navigation") or {}).get("zones", [])}


def _spawn_label(scene, spawn):
    """出生点所在形体：xy 落在部件包围盒内、且部件顶面在出生点下方（容差内）最近的形体。"""
    candidates = []
    for form in scene.data["forms"]:
        for part in scene.form_parts(form):
            box = part.aabb
            if box is None or not (box[0][0] <= spawn[0] <= box[1][0] and box[0][1] <= spawn[1] <= box[1][1]):
                continue
            gap = spawn[2] - box[1][2]
            if gap >= -scene.tolerance:
                candidates.append((gap, form))
    if not candidates:
        return f"坐标 ({spawn[0]:g}, {spawn[1]:g}, {spawn[2]:g})"
    form = min(candidates, key=lambda candidate: candidate[0])[1]
    return form.get("name") or form["id"]


def _validated_character(character):
    for key, value in character.items():
        label = CHARACTER_LABELS.get(key)
        if label is None:
            raise WorkbenchError(400, f"未知的角色参数：{key}")
        if value is None and key == "jumpDistance":
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise WorkbenchError(400, f"{label}必须是数字")
        if key == "maxSlopeDeg" and not 0 < value <= 90:
            raise WorkbenchError(400, "可站坡度上限必须大于 0° 且不超过 90°")
        if value < 0:
            raise WorkbenchError(400, f"{label}不能为负数")
    return character


def _navigation_change(body):
    """POST /api/navigation 的写入函数：create 时补一个空的 navigation，否则写入角色参数（jumpDistance 为 null 即删除）。"""
    if body.get("create"):
        return lambda data: data.setdefault("navigation", {"character": {}})
    character = body.get("character")
    if not isinstance(character, dict):
        raise WorkbenchError(400, "缺少角色参数 character")
    values = _validated_character(character)

    def change(data):
        current = data.setdefault("navigation", {}).setdefault("character", {})
        for key, value in values.items():
            if value is None:
                current.pop(key, None)
                continue
            current[key] = value

    return change


def _attach_ref(data, target, ref_id):
    """把参考挂到看板目标上；目标是模板时，也挂到使用该模板的形体上（门槛按形体自身的 refs 判定形体依据）。"""
    holders = [item for key in ("templates", "forms", "colonies") for item in data[key] if item["id"] == target]
    if not holders:
        raise WorkbenchError(409, f"看板目标 {target} 不在场景中")
    holders += [form for form in data["forms"] if form.get("template") == target]
    for holder in holders:
        refs = holder.setdefault("refs", [])
        if ref_id not in refs:
            refs.append(ref_id)


# ---- 待办 ----
def _code_title(code):
    if code in CODE_TITLES:
        return CODE_TITLES[code]
    return next((title for prefix, title in PREFIX_TITLES if code.startswith(prefix)), code)


def _group_by_code(entries, names):
    groups = {}
    for entry in entries:
        group = groups.get(entry["code"])
        if group is None:
            group = groups[entry["code"]] = {"key": entry["code"], "title": _code_title(entry["code"]), "detail": entry["message"], "count": 0, "targets": []}
        group["count"] += 1
        _add_target(group["targets"], entry.get("target"), names)
    return list(groups.values())


def _group_notes(entries):
    groups = {}
    for entry in entries:
        group = groups.get(entry["code"])
        if group is None:
            group = groups[entry["code"]] = {"key": entry["code"], "title": _code_title(entry["code"]), "count": 0, "messages": []}
        group["count"] += 1
        if entry["message"] not in group["messages"]:
            group["messages"].append(entry["message"])
    return list(groups.values())


def _form_board(data, target):
    """形体依据缺项对应的看板：形体按模板归组（无模板用自身 ID），群落用自身 ID。"""
    form = next((form for form in data["forms"] if form["id"] == target), None)
    if form is None:
        return f"form_{target}"
    return f"form_{form.get('template', target)}"


def _gate_action(item, board):
    if board:
        return {"type": "board", "board": board}
    if item == "space-ref":
        return {"type": "board", "board": "space"}
    if item in RENDER_ITEMS:
        return {"type": "render"}
    if item == "navigation":
        return {"type": "navigation"}
    return None


def _gate_board(item, data, target):
    """按对象拆到看板的缺项：形体依据 → 形体看板，机位 paintover → 该机位的 paintover 看板。"""
    if item == "form-basis":
        return _form_board(data, target)
    if item == "stage2-paintover":
        return f"paintover_{target}"
    return None


def _group_gate(entries, data, names):
    groups = {}
    for entry in entries:
        item = entry["code"].rsplit(".", 1)[-1]
        board = _gate_board(item, data, entry["target"])
        key = f"{item}:{board}" if board else f"{entry['code']}:{entry['message']}"
        group = groups.get(key)
        if group is None:
            detail = GATE_DETAILS.get(item) or MISSING_PREFIX.sub("", entry["message"], count=1)
            group = groups[key] = {"key": key, "item": item, "title": GATE_TITLES.get(item, entry["code"]), "detail": detail, "count": 0, "targets": [], "action": _gate_action(item, board)}
        group["count"] += 1
        _add_target(group["targets"], entry.get("target"), names)
    for group in groups.values():
        if group["item"] == "form-basis" and group["count"] > 1:
            group["title"] = f"形体参考图 · 影响 {group['count']} 个形体"
    return list(groups.values())


def _board_progress(todo, boards):
    """指向看板的待办：看板已有进展时，说明改为看板的下一步，而不是“去上传”。"""
    statuses = {entry["id"]: entry["status"] for entry in boards}
    for group in todo["user"] + todo["ai"]:
        action = group["action"]
        if not action or action["type"] != "board":
            continue
        detail = BOARD_PROGRESS.get(statuses.get(action["board"]))
        if detail:
            group["detail"] = detail


def _open_assumptions(data, stage, names):
    if not data:
        return []
    limit = STAGE_ORDER[stage]
    result = []
    for assumption in data["assumptions"]:
        if assumption["status"] != "open" or STAGE_ORDER[assumption["stage"]] > limit:
            continue
        targets = []
        for target in assumption.get("targets", []):
            _add_target(targets, target, names)
        result.append({"id": assumption["id"], "text": assumption["text"], "targets": targets, "status": assumption["status"]})
    return result


def _gate_item(entry): return entry["code"].rsplit(".", 1)[-1]


def _gate_key(entry): return _gate_item(entry), entry["message"], entry["target"]


def _merge_gate(gate_errors, extra):
    """附加的门槛条目按 (item, message, target) 去重后并入。"""
    seen = {_gate_key(entry) for entry in gate_errors}
    return gate_errors + [entry for entry in extra if _gate_key(entry) not in seen]


def _review_notes(data, gate_errors, names):
    """场景里的全部批注：未关闭的在前（保持文件顺序）；blocking 表示它挡住了当前阶段的门槛。"""
    if not data:
        return []
    blocking_ids = {entry["target"] for entry in gate_errors if _gate_item(entry) == "review-notes"}
    notes = sorted(data["reviewNotes"], key=lambda note: note["status"] != "open")
    result = []
    for note in notes:
        target = _display(note["targetId"], names) if "targetId" in note else None
        result.append({"id": note["id"], "text": note["text"], "stage": note["stage"], "stageName": STAGE_NAMES[note["stage"]], "status": note["status"], "target": target, "blocking": note["status"] == "open" and note["id"] in blocking_ids})
    return result


def _note_targets(data):
    if not data:
        return []
    return [{"id": item["id"], "name": item.get("name") or item["id"], "kind": label} for key, label in NOTE_TARGET_KINDS for item in data.get(key, [])]


def _todo(data, stage, report, geometry, names, extra_gate=()):
    """extra_gate：并入的附加门槛条目（阶段二签字前须满足的落地门槛）。批注缺项单独列在 notes，不进 user / ai。"""
    geometry = geometry or {"errors": [], "warnings": [], "info": []}
    errors = report.errors + geometry["errors"]
    gate_errors = _merge_gate([entry for entry in errors if entry["code"].startswith("gate.")], extra_gate)
    listed = [entry for entry in gate_errors if _gate_item(entry) != "review-notes"]
    blocking = _group_by_code([entry for entry in errors if not entry["code"].startswith("gate.")], names)
    other = [entry for entry in report.entries["warnings"] + report.entries["info"] + geometry["warnings"] + geometry["info"] if not entry["code"].endswith(".design-fill") and entry["code"] != "review.open"]
    user = _group_gate([entry for entry in listed if entry.get("provider") == "user"], data, names)
    ai = _group_gate([entry for entry in listed if entry.get("provider") == "ai"], data, names)
    notes = _review_notes(data, gate_errors, names)
    return {
        "blocking": blocking,
        "user": user,
        "ai": ai,
        "assumptions": _open_assumptions(data, stage, names),
        "other": _group_notes(other),
        "notes": notes,
        "missing": len(blocking) + len(user) + len(ai) + sum(note["blocking"] for note in notes),
        "canApprove": not gate_errors and not blocking and stage != "build",
    }


def _stages(data, stage, missing):
    approvals = data["meta"].get("approvals", {}) if data else {}
    result = []
    for stage_id, name in STAGES:
        approval = approvals.get(stage_id)
        status = "current" if stage_id == stage else "future"
        if approval:
            status = "approved"
        result.append({"id": stage_id, "name": name, "status": status, "missing": missing if status == "current" else None, "approved": approval or None})
    return result


# ---- 资产清单 ----
def _item_name(item): return item.get("name") or item["id"]


def _structure_sources(data):
    """结构资产对应的结构件 [(ID, 名称)]：地形（有地表时）、每个模板、没有挂模板的形体、每个水体。"""
    sources = []
    if data["terrain"]["base"]["kind"] != "none":
        sources.append(("terrain", "地形"))
    items = data["templates"] + [form for form in data["forms"] if "template" not in form] + data["water"]
    return sources + [(item["id"], _item_name(item)) for item in items]


def _structure_item(data, source):
    if source == "terrain":
        return data["terrain"]
    return next((item for key in ASSET_STRUCTURE_KEYS for item in data[key] if item["id"] == source), None)


def _virtual_asset(source, name, ids):
    candidates = itertools.chain([f"as_{source}"], (f"as_{source}_{index}" for index in itertools.count(2)))
    asset_id = next(candidate for candidate in candidates if candidate not in ids)
    return {"id": asset_id, "name": name, "category": "structure", "origin": "structure", "structureOf": source, "status": "confirmed", "designs": [], "files": [], VIRTUAL: True}


def _asset_items(data):
    """结构资产在前（已写入或按结构件虚拟出的，按结构件顺序；结构件已不存在的排在其后），分析资产按文件顺序在后。"""
    stored = data.get("assets", [])
    by_source = {}
    for asset in stored:
        if asset["origin"] == "structure" and "structureOf" in asset:
            by_source.setdefault(asset["structureOf"], asset)
    ids = _all_ids(data)
    items = []
    for source, name in _structure_sources(data):
        asset = by_source.get(source)
        if asset is None:
            asset = _virtual_asset(source, name, ids)
            ids.add(asset["id"])
        items.append(asset)
    items += [asset for asset in stored if asset["origin"] == "structure" and all(asset is not item for item in items)]
    return items + [asset for asset in stored if asset["origin"] == "analysis"]


def _find_asset(data, asset_id): return next((item for item in _asset_items(data) if item["id"] == asset_id), None)


def _materialize(data, asset_id):
    """在 _edit_scene 的修改函数里调用：返回场景中的资产；虚拟结构资产先追加到 assets。"""
    asset = _find_asset(data, asset_id)
    if asset is None:
        raise WorkbenchError(404, f"没有这项资产：{asset_id}")
    if asset.pop(VIRTUAL, False):
        data.setdefault("assets", []).append(asset)
    return asset


def _asset_fields(asset): return {key: value for key, value in asset.items() if key != VIRTUAL}


def _name_key(name): return name.strip().lower()


def _new_asset(raw, cameras, targets):
    """agent 提议的一项资产按规则过滤；名称或类型不合规时返回 None。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"].strip():
        return None
    if raw.get("category") not in ANALYSIS_CATEGORIES:
        return None
    asset = {"name": raw["name"].strip(), "category": raw["category"], "origin": "analysis", "status": "proposed"}
    description = raw.get("description")
    if isinstance(description, str) and description.strip():
        asset["description"] = description.strip()
    if raw.get("repeat") in ASSET_REPEATS:
        asset["repeat"] = raw["repeat"]
    appears = [{"camera": entry["camera"], "note": str(entry.get("note") or "").strip()} for entry in raw.get("appearsIn") or [] if isinstance(entry, dict) and isinstance(entry.get("camera"), str) and entry["camera"] in cameras]
    if appears:
        asset["appearsIn"] = appears
    attach = list(dict.fromkeys(target for target in raw.get("attachTo") or [] if isinstance(target, str) and target in targets))
    if attach:
        asset["attachTo"] = attach
    asset.update(designs=[], files=[])
    return asset


def _new_assets(answer, data):
    """agent 的分析结果 → 新的 proposed 资产；与现有资产（含虚拟、已否决）或本批已加的同名（去空白、不分大小写）的跳过。"""
    cameras = {camera["id"] for camera in data["cameras"]}
    targets = {item["id"] for key in ASSET_ATTACH_KEYS for item in data[key]}
    items = _asset_items(data)
    names = {_name_key(item["name"]) for item in items}
    ids = _all_ids(data) | {item["id"] for item in items}
    result = []
    for raw in answer.get("assets") or []:
        asset = _new_asset(raw, cameras, targets)
        if asset is None or _name_key(asset["name"]) in names:
            continue
        names.add(_name_key(asset["name"]))
        asset_id = next(f"as_{index}" for index in itertools.count(1) if f"as_{index}" not in ids)
        ids.add(asset_id)
        result.append({"id": asset_id, **asset})
    return result


def _add_assets(data, answer):
    added = _new_assets(answer, data)
    data.setdefault("assets", []).extend(added)
    return len(added)


def _asset_changes(body):
    """POST /api/assets/<id> 的修改项：status / name / category 任选。"""
    changes = {}
    if "status" in body:
        if body["status"] not in ASSET_STATUSES:
            raise WorkbenchError(400, "status 只能是 proposed / confirmed / rejected")
        changes["status"] = body["status"]
    if "name" in body:
        if not isinstance(body["name"], str) or not body["name"].strip():
            raise WorkbenchError(400, "资产名称不能为空")
        changes["name"] = body["name"].strip()
    if "category" in body:
        if body["category"] not in ANALYSIS_CATEGORIES:
            raise WorkbenchError(400, "类型只能是独特物件、套件、散布物或植被、贴花、材质、特效、灯光与天空之一")
        changes["category"] = body["category"]
    if not changes:
        raise WorkbenchError(400, "没有要修改的内容（status / name / category）")
    return changes


def _check_asset_file(filename, blob):
    if not os.path.basename(filename or "").strip(" ."):
        raise WorkbenchError(400, "文件名无效")
    if len(blob) > MAX_ASSET_FILE_BYTES:
        raise WorkbenchError(400, f"{filename}：超过 512 MB")


def _structure_brief(item):
    brief = {"id": item["id"], "name": _item_name(item)}
    if "template" in item:
        brief["template"] = item["template"]
    return brief


def _unique_inputs(inputs):
    """按路径去重，保留第一次出现的标签。"""
    unique = {}
    for item in inputs:
        unique.setdefault(item["path"], item)
    return list(unique.values())


def _pick(round_data, path):
    """确认了本轮的候选：记入 picks，并清掉用户自己的淘汰标记。"""
    if path not in round_data["picks"]:
        round_data["picks"].append(path)
    _clear_user_rejection(round_data, path)


# ---- 看板 ----
def _board_kind(board_id, board):
    if board and board.get("kind") in DEFAULT_DIMS:
        return board["kind"], board.get("target")
    if board_id in ("space", "mood"):
        return board_id, None
    if board_id.startswith("paintover_"):
        return "paintover", board_id.removeprefix("paintover_")
    if board_id.startswith("asset_"):
        return "asset", board_id.removeprefix("asset_")
    return "form", board_id.removeprefix("form_")


def _board_title(kind, target, names):
    if kind == "space":
        return "空间参考"
    if kind == "mood":
        return "氛围 Mood board"
    if kind == "paintover":
        return f"Paintover · {names.get(target, target)}"
    if kind == "asset":
        return f"资产 · {names.get(target, target)}"
    return f"形体 · {names.get(target, target)}"


def _board_hint(kind, locked):
    if kind == "mood":
        return MOOD_HINT_LOCKED if locked else MOOD_HINT_OPEN
    if kind == "paintover":
        return PAINTOVER_HINT_LOCKED if locked else PAINTOVER_HINT_OPEN
    return BOARD_HINTS[kind]


def _locked_message(kind):
    if kind == "paintover":
        return "Paintover 看板在阶段二门槛满足后开放"
    return "氛围看板在阶段二开放"


def _new_board(entry):
    board = {"schemaVersion": 1, "id": entry["id"], "kind": entry["kind"]}
    if entry["kind"] in ("form", "paintover", "asset"):
        board["target"] = entry["target"]
    board.update(status="discussing", brief={"text": "", "images": []}, rounds=[], confirmed=[])
    return board


def _find_board(state, board_id):
    entry = next((entry for entry in state["boards"] if entry["id"] == board_id), None)
    if entry is None:
        raise WorkbenchError(404, f"没有这个看板：{board_id}")
    return entry


def _check_image(filename, blob):
    extension = os.path.splitext(filename or "")[1].lower()
    if extension not in IMAGE_SIGNATURES:
        raise WorkbenchError(400, f"{filename}：只接受 png / jpg / jpeg / webp")
    if len(blob) > MAX_UPLOAD_BYTES:
        raise WorkbenchError(400, f"{filename}：超过 30 MB")
    if not blob.startswith(IMAGE_SIGNATURES[extension]):
        raise WorkbenchError(400, f"{filename}：文件内容不是 {extension[1:]} 图片")


def _proposal(answer, inputs, camera_ids, kind, target):
    """agent 的生成简报：inputs 只留可选输入（mood / paintover 强制带上机位灰模图），camera 只留场景机位（paintover 固定为看板机位，asset 恒为 None）。"""
    allowed = [item["path"] for item in inputs]
    chosen = [path for path in answer.get("inputs") or [] if path in allowed]
    if kind in ("mood", "paintover"):
        chosen = [item["path"] for item in inputs if item.get("camera")] + chosen
    camera = answer.get("camera")
    if camera not in camera_ids:
        camera = None
    if kind == "paintover":
        camera = target
    if kind == "asset":
        camera = None
    prompt = str(answer.get("prompt") or "")
    return {"ready": answer.get("ready") is True and bool(prompt), "summary": str(answer.get("summary") or ""), "prompt": prompt, "camera": camera, "inputs": list(dict.fromkeys(chosen))[:MAX_INPUTS]}


def _drop_message(board, text):
    discussion = board.get("discussion", [])
    if discussion and discussion[-1] == {"role": "user", "text": text}:
        discussion.pop()


def _round(board, index): return next(round_data for round_data in board["rounds"] if round_data["index"] == index)


def _candidate_round(board, path): return next((round_data for round_data in board["rounds"] if any(candidate["path"] == path for candidate in round_data["candidates"])), None)


def _candidate(round_data, path): return next(candidate for candidate in round_data["candidates"] if candidate["path"] == path)


def _allowed_dims(mood, generated):
    if mood:
        return ATMOSPHERE_DIMS
    if generated:
        return STAGE1_DIMS
    return DIMS


def _clear_user_rejection(round_data, path):
    """用户确认了自己淘汰过的候选：清掉用户的淘汰标记（agent 的淘汰保留，供对照）。"""
    candidate = _candidate(round_data, path)
    if candidate.get("rejected", {}).get("by") == "user":
        del candidate["rejected"]


def _user_rejections(board):
    """最近一轮里用户淘汰的候选：[{path, reason}]。"""
    if not board["rounds"]:
        return []
    return [{"path": candidate["path"], "reason": candidate["rejected"]["reason"]} for candidate in board["rounds"][-1]["candidates"] if candidate.get("rejected", {}).get("by") == "user"]


def _attach_atmosphere(data, dims, note, ref_id):
    """氛围参考加入 atmosphere 对应维度的 refs；维度不存在时新建，以 note 作为初始 decision。"""
    atmosphere = data.setdefault("atmosphere", {})
    for dim in dims:
        refs = atmosphere.setdefault(dim, {"decision": note}).setdefault("refs", [])
        if ref_id not in refs:
            refs.append(ref_id)


def _count_failure(board, index):
    round_data = _round(board, index)
    round_data["failed"] = round_data.get("failed", 0) + 1


def _finish_round(board, index, rejections):
    """标出自检淘汰的候选；有候选转为待确认，没有则删掉这一轮回到讨论。"""
    round_data = _round(board, index)
    for number, candidate in enumerate(round_data["candidates"], 1):
        if number in rejections:
            candidate["rejected"] = {"by": "agent", "reason": rejections[number]}
    if round_data["candidates"]:
        board["status"] = "reviewing"
        return
    board["rounds"].remove(round_data)
    board["status"] = "discussing"


def _review_rejections(answer):
    rejections = {}
    for item in answer.get("results") or []:
        if isinstance(item, dict) and item.get("pass") is False:
            rejections[item.get("index")] = str(item.get("reason") or "未通过自检")
    return rejections


class Workbench:
    def __init__(self, scene_path, blender=None, agent=None):
        self.scene_path = os.path.abspath(scene_path)
        self.dir = os.path.dirname(self.scene_path)
        self.blender_path = blender or None
        self.blender = blender if blender and os.path.isfile(blender) else None
        self.agent = agent
        self._jobs = {}
        self._lock = threading.Lock()
        self._geometry = None
        self._geometry_mtime = None
        self._last_run = None
        from .level_service import LevelService  # noqa: PLC0415 level_service 要用本模块的 WorkbenchError，放在函数内避免循环导入
        self.level = LevelService(self)

    # ---- 路径 ----
    def _resolve(self, relative): return os.path.normpath(os.path.join(self.dir, relative))

    def _exists(self, relative): return bool(relative) and os.path.isfile(self._resolve(relative))

    def _file_url(self, relative):
        relative = relative.replace("\\", "/")
        return f"/files/{quote(relative)}?v={os.stat(self._resolve(relative)).st_mtime_ns}"

    def _url_if_exists(self, relative):
        if not self._exists(relative):
            return None
        return self._file_url(relative)

    def _render_url(self, path, default_name):
        for relative in (path, f"{RENDER_DIR}/{default_name}"):
            if self._exists(relative):
                return self._file_url(relative)
        return None

    def file_path(self, relative):
        """场景目录内的文件绝对路径；越界或不存在返回 None。"""
        root = os.path.normcase(os.path.realpath(self.dir))
        path = os.path.realpath(os.path.join(self.dir, relative))
        if not os.path.normcase(path).startswith(root + os.sep) or not os.path.isfile(path):
            return None
        return path

    def _mtime(self):
        try:
            return os.stat(self.scene_path).st_mtime_ns
        except OSError:
            return None

    # ---- 状态 ----
    def state(self):
        with self._lock:
            return self._context()[0]

    def _load(self):
        data = _read_json_or_none(self.scene_path)
        stage = _stage_of(data)
        report = validate_scene(self.scene_path, stage)
        if "schema.invalid" in report.codes():
            data = None
        return data, stage, report

    def _current_geometry(self):
        """上次几何层报告；场景文件在那之后被改过则丢弃。"""
        if self._geometry is None or self._mtime() == self._geometry_mtime:
            return self._geometry
        self._geometry = None
        if self._last_run and self._last_run["geometry"] == "ok":
            self._last_run["geometry"] = "skipped"
        return None

    def _context(self):
        """返回 (state, data)。data 在场景无法读取或结构无效时为 None。"""
        data, stage, report = self._load()
        names = _display_names(data)
        todo = _todo(data, stage, report, self._current_geometry(), names, self._stage2_extra_gate(data, stage))
        paintover_open = stage == "build" or (stage == "stage2" and not any(entry["code"].startswith("gate.") for entry in report.errors) and not todo["blocking"])
        meta = data["meta"] if data else {}
        state = {
            "scene": {"title": meta.get("title") or os.path.basename(self.scene_path), "path": self.scene_path, "stage": stage, "purpose": meta.get("purpose")},
            "blender": {"available": self.blender is not None, "path": self.blender_path},
            "agent": self._agent_info(),
            "stages": _stages(data, stage, todo["missing"]),
            "todo": todo,
            "noteTargets": _note_targets(data),
            "lastRun": self._last_run,
            "cameras": self._cameras(data),
            "zoneMap": self._render_url((data.get("navigation") or {}).get("zoneMap"), "zone_map.png") if data else None,
            "zoneSlices": self._zone_slices(data),
            "renderInfo": self._render_info(data),
            "proxies": self._proxies(data),
            "navigation": self._navigation(data),
            "boards": self._boards(data, stage, todo, names, paintover_open),
            "assets": self._assets(data, stage, names),
            "level": {"exists": os.path.isfile(os.path.join(self.dir, LEVEL_DIR, LEVEL_FILE))},
        }
        _board_progress(todo, state["boards"])
        return state, data

    def _stage2_extra_gate(self, data, stage):
        """阶段二签字前须满足落地门槛除签字外的各项：取 build 门槛的缺项，改写为 gate.stage2.<item>。"""
        if data is None or stage != "stage2":
            return []
        entries = validate_scene(self.scene_path, "build").errors
        return [{**entry, "code": f"gate.stage2.{_gate_item(entry)}"} for entry in entries if entry["code"].startswith("gate.build.") and entry["code"] != "gate.build.approval-stage2"]

    def _agent_info(self): return {"available": self.agent is not None, "name": getattr(self.agent, "name", None)}

    def _assets(self, data, stage, names):
        """资产清单（阶段二起）：条目、分析任务、能否分析及原因、可选类型。"""
        if data is None or stage == "stage1":
            return None
        job = self._jobs.get(ASSETS_JOB)
        running = bool(job and job["running"])
        has_paintover = any(self._exists(camera.get("stage2Paintover")) for camera in data["cameras"])
        hint = None
        if self.agent is None:
            hint = AGENT_MISSING
        elif not has_paintover:
            hint = NO_PAINTOVER
        items = [self._asset_view(item, names) for item in _asset_items(data)]
        return {"items": items, "job": dict(job) if job else None, "canAnalyze": self.agent is not None and not running and has_paintover, "hint": hint, "categories": [list(category) for category in ASSET_CATEGORIES]}

    def _asset_view(self, item, names):
        """前端用的资产条目：存储字段 + 类型名、是否虚拟、机位与对象显示名、文件地址、进度与看板 ID。"""
        designs, files = item.get("designs", []), item.get("files", [])
        view = _asset_fields(item)
        view.update(
            categoryName=ASSET_CATEGORY_NAMES.get(item["category"], item["category"]),
            virtual=VIRTUAL in item,
            appearsIn=[{"camera": entry["camera"], "cameraName": names.get(entry["camera"], entry["camera"]), "note": entry.get("note", "")} for entry in item.get("appearsIn", [])],
            attachTo=[_display(target, names) for target in item.get("attachTo", [])],
            designs=[{"path": path, "url": self._url_if_exists(path)} for path in designs],
            files=[{"path": path, "url": self._url_if_exists(path), "name": os.path.basename(path)} for path in files],
            progress=self._asset_progress(designs, files),
            boardId=f"asset_{item['id']}" if item["status"] == "confirmed" else None,
        )
        return view

    def _asset_progress(self, designs, files):
        if any(self._exists(path) for path in files):
            return "file"
        if any(self._exists(path) for path in designs):
            return "design"
        return "missing"

    def _cameras(self, data):
        if not data:
            return []
        cameras = []
        for camera in data["cameras"]:
            clay = self._render_url(camera.get("stage1Render"), f"{camera['id']}_clay.png")
            zones = self._render_url(camera.get("stage1ZoneRender"), f"{camera['id']}_zones.png")
            paintover = self._url_if_exists(camera.get("stage2Paintover"))
            cameras.append({"id": camera["id"], "name": camera.get("name") or camera["id"], "fovDeg": camera["fovDeg"], "position": camera["position"], "target": camera["target"], "clay": clay, "zones": zones, "paintover": paintover})
        return cameras

    def _zone_slices(self, data):
        """分层俯视分区图：文件存在的那些层 [{"zMin", "zMax", "url"}]。"""
        if not data:
            return []
        slices = (data.get("navigation") or {}).get("zoneSlices") or []
        return [{"zMin": item["zMin"], "zMax": item["zMax"], "url": self._file_url(item["path"])} for item in slices if isinstance(item, dict) and self._exists(item.get("path"))]

    def _render_info(self, data):
        summary = _read_json_or_none(self._resolve(SUMMARY_PATH))
        if not isinstance(summary, dict):
            return None
        snapshot = _read_json_or_none(self._resolve(SNAPSHOT_PATH))
        stale = data is None or not isinstance(snapshot, dict) or _snapshot(snapshot) != _snapshot(data)
        return {"mode": summary.get("mode"), "stale": stale, "counts": summary.get("counts") or {}}

    def _proxies(self, data):
        """阶段一 3D 视图的数据：出图时导出的代理体网格地址，加每个形体、群落实例的编号、名称、角色、模板与高度。没有导出过时为 None。"""
        info = _read_json_or_none(self._resolve(PROXY_INFO_PATH))
        if not data or not isinstance(info, dict) or not self._exists(PROXY_MESH_PATH):
            return None
        forms = {form["id"]: (index, form) for index, form in enumerate(data["forms"], 1)}
        colonies = {colony["id"]: (index, colony) for index, colony in enumerate(data["colonies"], 1)}
        templates = {template["id"]: template.get("name") or template["id"] for template in data.get("templates", [])}
        owners = [self._proxy_owner(owner, forms, colonies, templates) for owner in info.get("owners", []) if isinstance(owner, dict) and owner.get("kind") in PROXY_KIND_NAMES]
        meta = data["meta"]
        return {"url": self._file_url(PROXY_MESH_PATH), "zones": bool(info.get("zones")), "bounds": meta["bounds"], "characterHeight": meta.get("scale", {}).get("characterHeight"), "spawn": (data.get("navigation") or {}).get("spawn"), "owners": owners}

    def _proxy_owner(self, owner, forms, colonies, templates):
        kind, box = owner["kind"], owner["aabb"]
        view = {"id": owner["id"], "kind": kind, "kindName": PROXY_KIND_NAMES[kind], "no": "", "name": owner["id"], "role": None, "template": templates.get(owner.get("template"), owner.get("template")), "expectedHeight": [round(value, 1) for value in owner["expectedHeight"]] if owner.get("expectedHeight") else None, "height": round(box["max"][2] - box["min"][2], 1), "aabb": box, "categories": owner.get("categories") or {}}
        if kind == "form" and owner["id"] in forms:
            index, form = forms[owner["id"]]
            view.update(no=f"F{index}", name=form.get("name") or owner["id"], role=form.get("role"))
        elif kind == "instance" and owner.get("group") in colonies:
            index, colony = colonies[owner["group"]]
            serial = owner["id"].split("#")[-1]
            view.update(no=f"C{index}·{serial}", name=f"{colony.get('name') or colony['id']} {serial}")
        elif kind == "terrain":
            view.update(no="T", name="地形")
        return view

    def _navigation(self, data):
        if not data or "navigation" not in data:
            return None
        scene = Scene(self.scene_path, data)
        character = navigation.Character(scene)
        spawn = data["navigation"].get("spawn")
        values = {"maxSlopeDeg": character.max_slope, "stepHeight": character.step_height, "safeFall": character.safe_fall, "jumpDistance": character.jump_distance, "jumpHeight": character.jump_height}
        label = _spawn_label(scene, spawn) if spawn else None
        return {"character": values, "spawn": spawn, "spawnLabel": label, "hasSpawn": spawn is not None}

    # ---- 场景写入 ----
    def _edit_scene(self, change):
        """重新读盘 → 修改 → 原子写回；返回 change 的返回值。"""
        data = _read_json_or_none(self.scene_path)
        if not isinstance(data, dict) or not isinstance(data.get("meta"), dict):
            raise WorkbenchError(409, "场景文件无法读取或格式错误，先修正 scene.json")
        result = change(data)
        _write_json(self.scene_path, data)
        return result

    def validate(self):
        with self._lock:
            mtime = self._mtime()
            geometry = None
            status = "unavailable"
            if "schema.invalid" in validate_scene(self.scene_path).codes():
                status = "skipped"
            elif self.blender:
                geometry = run_geometry(self.scene_path, self.blender)
                status = "ok" if geometry is not None else "failed"
            self._geometry = geometry
            self._geometry_mtime = mtime
            self._last_run = {"at": datetime.datetime.now().strftime("%H:%M"), "geometry": status}
            return self._context()[0]

    def set_assumption(self, assumption_id, status):
        if status not in ASSUMPTION_STATUSES:
            raise WorkbenchError(400, "status 只能是 open / confirmed / rejected")

        def change(data):
            assumption = next((item for item in data["assumptions"] if item["id"] == assumption_id), None)
            if assumption is None:
                raise WorkbenchError(404, f"没有这条假设：{assumption_id}")
            assumption["status"] = status

        with self._lock:
            self._edit_scene(change)
            return self._context()[0]

    def add_note(self, body):
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise WorkbenchError(400, "请写下批注内容")
        stage, target_id = body.get("stage"), body.get("targetId") or None

        def change(data):
            if stage not in NOTE_STAGES or STAGE_ORDER[stage] > STAGE_ORDER[_stage_of(data)]:
                raise WorkbenchError(400, "批注只能指向当前或之前的阶段")
            if target_id is not None and (not isinstance(target_id, str) or target_id not in {item["id"] for item in _note_targets(data)}):
                raise WorkbenchError(400, "关联对象不存在")
            ids = _all_ids(data)
            note = {"id": next(f"rn_{index}" for index in itertools.count(1) if f"rn_{index}" not in ids), "text": text.strip(), "stage": stage, "status": "open"}
            if target_id is not None:
                note["targetId"] = target_id
            data.setdefault("reviewNotes", []).append(note)

        with self._lock:
            self._edit_scene(change)
            return self._context()[0]

    def set_note(self, note_id, status):
        if status not in NOTE_STATUSES:
            raise WorkbenchError(400, "status 只能是 open / resolved")

        def change(data):
            note = next((item for item in data.get("reviewNotes", []) if item["id"] == note_id), None)
            if note is None:
                raise WorkbenchError(404, f"没有这条批注：{note_id}")
            note["status"] = status

        with self._lock:
            self._edit_scene(change)
            return self._context()[0]

    def approve(self, stage):
        with self._lock:
            state, data = self._context()
            if data is None or stage != data["meta"]["stage"]:
                raise WorkbenchError(409, "只能确认当前阶段")
            if not state["todo"]["canApprove"]:
                raise WorkbenchError(409, f"{STAGE_NAMES[stage]}还有缺项，不能确认")

            def change(scene_data):
                meta = scene_data["meta"]
                meta.setdefault("approvals", {})[stage] = {"by": getpass.getuser(), "date": datetime.date.today().isoformat()}
                meta["stage"] = NEXT_STAGE[stage]

            self._edit_scene(change)
            return self._context()[0]

    def set_navigation(self, body):
        change = _navigation_change(body)
        with self._lock:
            self._edit_scene(change)
            return self._context()[0]

    def render(self, mode=None):
        if mode is not None and mode not in RENDER_MODES:
            raise WorkbenchError(400, "mode 只能是 reach 或 stand")
        if not self.blender:
            raise WorkbenchError(409, "未找到 Blender：设置 ARTPIPELINE_BLENDER 后重启工作台")
        with self._lock:
            data = _read_json_or_none(self.scene_path)
            if mode == "reach" and "spawn" not in ((data or {}).get("navigation") or {}):
                raise WorkbenchError(409, "没有出生点，不能用“从出生点可达”模式出图")
            summary_path = self._resolve(SUMMARY_PATH)
            before = os.stat(summary_path).st_mtime_ns if os.path.isfile(summary_path) else None
            args = ["--update-scene", "--json", summary_path] + (["--mode", mode] if mode else [])
            process = run_render(self.scene_path, self.blender, args)
            written = os.path.isfile(summary_path) and os.stat(summary_path).st_mtime_ns != before
            if process is None or process.returncode != 0 or not written:
                raise WorkbenchError(500, f"出图失败：\n{_tail(process)}")
            _write_json(self._resolve(SNAPSHOT_PATH), _snapshot(_read_json(self.scene_path)))
            return self._context()[0]

    # ---- 看板 ----
    def _board_path(self, board_id): return self._resolve(f"boards/{board_id}/board.json")

    def _read_board(self, board_id):
        board = _read_json_or_none(self._board_path(board_id))
        return board if isinstance(board, dict) else None

    def _board_dirs(self):
        boards_dir = self._resolve("boards")
        if not os.path.isdir(boards_dir):
            return []
        return [name for name in sorted(os.listdir(boards_dir)) if os.path.isfile(os.path.join(boards_dir, name, "board.json"))]

    def _boards(self, data, stage, todo, names, paintover_open):
        """本阶段参考：空间 → 形体（模板 / 无模板形体 / 待办指向的看板 / 盘上已有看板）→ 氛围 → 各机位 paintover 与已确认资产的设定图（阶段二起）。"""
        if not data:
            return []
        assets = _asset_items(data)
        ids = ["space"]
        ids += [f"form_{form.get('template', form['id'])}" for form in data["forms"]]
        ids += [f"form_{entry['id']}" for colony in data["colonies"] for entry in colony["templates"]]
        ids += [group["action"]["board"] for group in todo["user"] + todo["ai"] if group["action"] and group["action"]["type"] == "board" and not group["action"]["board"].startswith(("paintover_", "asset_"))]
        ids += [name for name in self._board_dirs() if name != "mood" and not name.startswith(("paintover_", "asset_"))]
        ids.append("mood")
        if stage != "stage1":
            ids += [f"paintover_{camera['id']}" for camera in data["cameras"]]
            ids += [f"asset_{item['id']}" for item in assets if item["status"] == "confirmed"]
        titles = {**names, **{item["id"]: item["name"] for item in assets}}
        return [self._board_entry(board_id, stage, titles, paintover_open) for board_id in dict.fromkeys(ids)]

    def _board_entry(self, board_id, stage, names, paintover_open):
        board = self._read_board(board_id)
        kind, target = _board_kind(board_id, board)
        locked = (kind == "mood" and stage == "stage1") or (kind == "paintover" and not paintover_open)
        hint = _board_hint(kind, locked)
        confirmed = (board or {}).get("confirmed", [])
        images = (board or {}).get("brief", {}).get("images", [])
        paths = [entry["path"] for entry in confirmed] + [image["path"] for image in images]
        thumbs = [url for url in map(self._url_if_exists, paths) if url][:3]
        status = board.get("status") if board else None
        return {"id": board_id, "kind": kind, "target": target, "title": _board_title(kind, target, names), "hint": hint, "exists": board is not None, "status": status, "confirmed": len(confirmed), "thumbs": thumbs, "locked": locked}

    def _board_detail(self, entry, data):
        board = self._load_board(entry["id"]) or _new_board(entry)
        images = [{"path": image["path"], "url": self._url_if_exists(image["path"]), "note": image.get("note")} for image in board["brief"]["images"]]
        rounds = []
        for round_data in board["rounds"]:
            candidates = [{**candidate, "url": self._url_if_exists(candidate["path"]), "picked": candidate["path"] in round_data["picks"]} for candidate in round_data["candidates"]]
            rounds.append({**round_data, "candidates": candidates})
        confirmed_refs = [] if entry["kind"] in ("paintover", "asset") else self._confirmed_refs(board, data)
        proposal = board.get("proposal")
        if proposal:
            proposal = {**proposal, "inputUrls": [{"path": path, "url": self._url_if_exists(path)} for path in proposal["inputs"]]}
        job = self._jobs.get(entry["id"])
        inputs = [{**item, "url": self._file_url(item["path"])} for item in self._board_inputs(board, data, entry["kind"])]
        meta = {"kind": entry["kind"], "target": entry["target"], "title": entry["title"]}
        detail = {**board, "exists": entry["exists"], "locked": entry["locked"], "images": images, "rounds": rounds, "confirmedRefs": confirmed_refs, "defaults": {"dims": DEFAULT_DIMS[entry["kind"]]}, "meta": meta}
        detail.update(discussion=board.get("discussion", []), proposal=proposal, job=dict(job) if job else None, inputs=inputs, agent=self._agent_info())
        if entry["kind"] == "mood":
            base = board["brief"].get("baseCameras", [])
            detail["cameras"] = [{"id": camera["id"], "name": camera.get("name") or camera["id"], "selected": camera["id"] in base} for camera in data["cameras"]]
        if entry["kind"] == "paintover":
            detail["paintover"] = self._paintover_file(data, entry["target"])
        if entry["kind"] == "asset":
            detail["asset"] = self._asset_view(_find_asset(data, entry["target"]), _display_names(data))
        return detail

    def _confirmed_refs(self, board, data):
        refs = {ref["id"]: ref for ref in data["refs"]}
        result = []
        for item in board["confirmed"]:
            ref = refs.get(item["refId"], {})
            result.append({"refId": item["refId"], "path": item["path"], "url": self._url_if_exists(item["path"]), "dims": ref.get("dims", []), "kind": ref.get("kind"), "trust": ref.get("trust"), "note": ref.get("note")})
        return result

    def _paintover_file(self, data, camera_id):
        """机位已登记的 stage2Paintover；未登记或文件不存在时为 None。"""
        path = (_camera(data, camera_id) or {}).get("stage2Paintover")
        url = self._url_if_exists(path)
        if url is None:
            return None
        return {"path": path, "url": url}

    def _board_inputs(self, board, data, kind):
        """可附给 agent 的图：简报里的图；space / mood 另加机位灰模图（mood 只取 baseCameras）；paintover 另加看板机位的灰模图与氛围参考；asset 另加资产所在机位的 paintover 与灰模（结构资产为其参考图与各机位 paintover）。"""
        inputs = [{"path": image["path"], "label": image.get("note") or "用户上传"} for image in board["brief"]["images"] if self._exists(image["path"])]
        if kind == "form":
            return inputs
        if kind == "paintover":
            return inputs + self._paintover_inputs(data, board["target"])
        if kind == "asset":
            return _unique_inputs(inputs + self._asset_inputs(data, _find_asset(data, board["target"]) or {}))
        cameras = data["cameras"]
        if kind == "mood":
            base = board["brief"].get("baseCameras", [])
            cameras = [camera for camera in cameras if camera["id"] in base]
        return inputs + [{"path": camera["stage1Render"], "label": camera["id"], "camera": camera["id"]} for camera in cameras if self._exists(camera.get("stage1Render"))]

    def _paintover_inputs(self, data, camera_id):
        """机位灰模图 + 已定氛围的参考图；同一张图挂在多个维度时合并为一项，标签列出各维度。"""
        camera = _camera(data, camera_id) or {}
        inputs = []
        if self._exists(camera.get("stage1Render")):
            inputs.append({"path": camera["stage1Render"], "label": camera_id, "camera": camera_id})
        refs = {ref["id"]: ref for ref in data["refs"]}
        groups = {}
        for dim in ATMOSPHERE_DIMS:
            for ref_id in (data.get("atmosphere") or {}).get(dim, {}).get("refs", []):
                ref = refs.get(ref_id)
                if ref is None or not self._exists(ref["path"]):
                    continue
                group = groups.setdefault(ref["path"], {"note": ref.get("note") or "", "dims": []})
                if ATMOSPHERE_NAMES[dim] not in group["dims"]:
                    group["dims"].append(ATMOSPHERE_NAMES[dim])
        return inputs + [{"path": path, "label": f"氛围参考 · {'、'.join(group['dims'])}：{group['note']}"} for path, group in groups.items()]

    def _asset_inputs(self, data, asset):
        """分析资产：appearsIn 各机位的 paintover 与灰模；结构资产：结构件的参考图与各机位 paintover。"""
        if asset.get("origin") == "structure":
            return self._structure_inputs(data, asset.get("structureOf"))
        inputs = []
        for entry in asset.get("appearsIn", []):
            camera = _camera(data, entry["camera"]) or {}
            if self._exists(camera.get("stage2Paintover")):
                inputs.append({"path": camera["stage2Paintover"], "label": f"{entry['camera']} paintover：{entry.get('note', '')}"})
            if self._exists(camera.get("stage1Render")):
                inputs.append({"path": camera["stage1Render"], "label": f"{entry['camera']} 灰模"})
        return inputs

    def _structure_inputs(self, data, source):
        refs = {ref["id"]: ref for ref in data["refs"]}
        item = _structure_item(data, source) or {}
        known = [refs[ref_id] for ref_id in item.get("refs", []) if ref_id in refs]
        inputs = [{"path": ref["path"], "label": f"参考：{ref.get('note') or ref['kind']}"} for ref in known if self._exists(ref["path"])]
        return inputs + [{"path": camera["stage2Paintover"], "label": f"{camera['id']} paintover"} for camera in data["cameras"] if self._exists(camera.get("stage2Paintover"))]

    def _base_summary(self, data):
        meta = data["meta"]
        cameras = [_camera_summary(camera) for camera in data["cameras"]]
        return {"title": meta.get("title"), "intent": meta.get("intent"), "characterHeight": meta.get("scale", {}).get("characterHeight"), "cameras": cameras}

    def _scene_summary(self, data, kind, target):
        meta = data["meta"]
        summary = self._base_summary(data)
        if kind == "asset":
            return self._asset_summary(data, summary, target)
        if kind in ("mood", "paintover"):
            summary["atmosphere"] = data.get("atmosphere") or {}
        if kind == "paintover":
            summary["target"] = _camera_summary(_camera(data, target) or {})
            return self._with_language(summary, meta, "shadingLanguage")
        if kind != "form":
            return summary
        summary["target"] = next((item for key in ("templates", "forms", "colonies") for item in data[key] if item["id"] == target), None)
        return self._with_language(summary, meta, "formLanguage")

    def _asset_summary(self, data, summary, asset_id):
        """asset 看板：资产本身、氛围、形体与着色语言；结构资产另附结构件数据（地形为 terrain）。"""
        asset = _find_asset(data, asset_id) or {}
        summary["asset"] = _asset_fields(asset)
        summary["atmosphere"] = data.get("atmosphere") or {}
        if asset.get("origin") == "structure":
            summary["structure"] = _structure_item(data, asset.get("structureOf"))
        self._with_language(summary, data["meta"], "formLanguage")
        return self._with_language(summary, data["meta"], "shadingLanguage")

    def _assets_summary(self, data):
        """资产分析用的场景摘要：基本信息、机位、氛围、着色语言与结构件清单。"""
        summary = self._base_summary(data)
        summary["atmosphere"] = data.get("atmosphere") or {}
        self._with_language(summary, data["meta"], "shadingLanguage")
        summary["structure"] = {key: [_structure_brief(item) for item in data[key]] for key in ASSET_ATTACH_KEYS}
        return summary

    def _with_language(self, summary, meta, key):
        """从风格文件取 formLanguage / shadingLanguage 加入摘要；风格文件无效时不加。"""
        style = _read_json_or_none(self._resolve(meta.get("style") or ""))
        if isinstance(style, dict) and key in style:
            summary[key] = style[key]
        return summary

    def _listed_board(self, board_id):
        state, data = self._context()
        if data is None:
            raise WorkbenchError(409, "场景文件无法读取或格式错误，先修正 scene.json")
        return _find_board(state, board_id)

    def _load_board(self, board_id):
        """读看板；生成被中断（状态为 generating 但没有运行中的任务）时按规则恢复并写回。调用方持锁。"""
        board = self._read_board(board_id)
        job = self._jobs.get(board_id)
        if board is None or board.get("status") != "generating" or (job and job["running"]):
            return board
        rounds = board["rounds"]
        if rounds and rounds[-1]["candidates"]:
            board["status"] = "reviewing"
        else:
            board["rounds"] = rounds[:-1]
            board["status"] = "discussing"
        _write_json(self._board_path(board_id), board)
        return board

    def _ensure_board(self, entry):
        if entry["locked"]:
            raise WorkbenchError(409, _locked_message(entry["kind"]))
        if entry["kind"] == "asset":
            self._materialize_asset(entry["target"])
        board = self._load_board(entry["id"])
        if board is not None:
            return board
        if os.path.exists(self._board_path(entry["id"])):
            raise WorkbenchError(409, f"看板文件无法读取：boards/{entry['id']}/board.json")
        board = _new_board(entry)
        _write_json(self._board_path(entry["id"]), board)
        return board

    def _materialize_asset(self, asset_id):
        """调用方持锁：虚拟结构资产写入场景，使 asset 看板的 target 总在 scene.json 里；已写入的不改动场景文件。"""
        asset = _find_asset(_read_json(self.scene_path), asset_id)
        if asset is None or VIRTUAL in asset:
            self._edit_scene(lambda data: _materialize(data, asset_id))

    def _board_result(self, board_id):
        state, data = self._context()
        return {**state, "board": self._board_detail(_find_board(state, board_id), data)}

    def _asset_result(self, asset_id):
        """资产看板仍在列表里时同 _board_result；资产已不是 confirmed（看板不再列出）时只返回状态。"""
        state, data = self._context()
        entry = next((entry for entry in state["boards"] if entry["id"] == f"asset_{asset_id}"), None)
        if entry is None:
            return state
        return {**state, "board": self._board_detail(entry, data)}

    def board(self, board_id):
        with self._lock:
            state, data = self._context()
            if data is None:
                raise WorkbenchError(409, "场景文件无法读取或格式错误，先修正 scene.json")
            return self._board_detail(_find_board(state, board_id), data)

    def create_board(self, board_id):
        with self._lock:
            self._ensure_board(self._listed_board(board_id))
            return self._board_result(board_id)

    def set_brief(self, board_id, text, base_cameras=None):
        if not isinstance(text, str):
            raise WorkbenchError(400, "简报 text 必须是文字")
        with self._lock:
            entry = self._listed_board(board_id)
            board = self._ensure_board(entry)
            board["brief"]["text"] = text
            if base_cameras is not None:
                board["brief"]["baseCameras"] = self._checked_cameras(entry, base_cameras)
            _write_json(self._board_path(board_id), board)
            return self._board_result(board_id)

    def _checked_cameras(self, entry, base_cameras):
        if entry["kind"] != "mood":
            raise WorkbenchError(400, "只有氛围看板可以选底图机位")
        camera_ids = [camera["id"] for camera in _read_json(self.scene_path)["cameras"]]
        if not isinstance(base_cameras, list) or not all(camera_id in camera_ids for camera_id in base_cameras):
            raise WorkbenchError(400, "底图机位只能取场景里的机位")
        return list(dict.fromkeys(base_cameras))

    def add_images(self, board_id, files):
        """files：[(原文件名, 字节)]。全部检查通过后才写入。"""
        if not files:
            raise WorkbenchError(400, "没有收到图片")
        for filename, blob in files:
            _check_image(filename, blob)
        with self._lock:
            board = self._ensure_board(self._listed_board(board_id))
            in_dir = self._resolve(f"boards/{board_id}/in")
            os.makedirs(in_dir, exist_ok=True)
            for filename, blob in files:
                name = _unique_name(in_dir, _safe_filename(filename))
                with open(os.path.join(in_dir, name), "wb") as handle:
                    handle.write(blob)
                board["brief"]["images"].append({"path": f"boards/{board_id}/in/{name}"})
            _write_json(self._board_path(board_id), board)
            return self._board_result(board_id)

    def remove_image(self, board_id, path):
        with self._lock:
            self._listed_board(board_id)
            board = self._read_board(board_id)
            if board is None:
                raise WorkbenchError(404, "看板还没有创建")
            images = board["brief"]["images"]
            if not any(image["path"] == path for image in images):
                raise WorkbenchError(404, "简报里没有这张图")
            board["brief"]["images"] = [image for image in images if image["path"] != path]
            _write_json(self._board_path(board_id), board)
            return self._board_result(board_id)

    # ---- 看板：用户淘汰 / 恢复候选 ----
    def reject_candidate(self, board_id, path, reason):
        if not isinstance(reason, str) or not reason.strip():
            raise WorkbenchError(400, "请写下不要这张的理由")

        def change(round_data, candidate):
            if path in round_data["picks"]:
                raise WorkbenchError(409, "已确认为参考的候选不能淘汰")
            candidate["rejected"] = {"by": "user", "reason": reason.strip()}

        return self._edit_candidate(board_id, path, change)

    def restore_candidate(self, board_id, path):
        """清除淘汰标记，用户与 agent 的淘汰都可恢复。"""
        return self._edit_candidate(board_id, path, lambda round_data, candidate: candidate.pop("rejected", None))

    def _edit_candidate(self, board_id, path, change):
        """改一张候选并写回；看板有任务在跑时报 409，避免与生成线程同时写这一轮。不需要 agent 可用。"""
        with self._lock:
            self._listed_board(board_id)
            job = self._jobs.get(board_id)
            if job and job["running"]:
                raise WorkbenchError(409, "agent 正在处理这个看板")
            board = self._load_board(board_id)
            if board is None:
                raise WorkbenchError(404, "看板还没有创建")
            round_data = _candidate_round(board, path)
            if round_data is None:
                raise WorkbenchError(404, "本看板没有这张候选")
            change(round_data, _candidate(round_data, path))
            _write_json(self._board_path(board_id), board)
            return self._board_result(board_id)

    # ---- 看板 agent：讨论与生成 ----
    def _idle_board(self, board_id):
        """调用方持锁。返回 (看板条目, 看板)；agent 不可用或该看板已有任务在跑时报 409。"""
        entry = self._listed_board(board_id)
        if self.agent is None:
            raise WorkbenchError(409, AGENT_MISSING)
        job = self._jobs.get(board_id)
        if job and job["running"]:
            raise WorkbenchError(409, "agent 正在处理这个看板")
        return entry, self._ensure_board(entry)

    def _update_board(self, board_id, change):
        """任务线程里对 board.json 的读改写，持锁进行。"""
        with self._lock:
            board = self._read_board(board_id)
            if board is None:
                raise WorkbenchError(409, f"看板文件无法读取：boards/{board_id}/board.json")
            change(board)
            _write_json(self._board_path(board_id), board)

    def _call_agent(self, board_id, work): return self._call_agent_in(f"boards/{board_id}/.agent", work)

    def _call_agent_in(self, relative_dir, work):
        """在 <relative_dir>/<uuid> 临时目录里调用 agent，结束后删除目录。"""
        workdir = self._resolve(f"{relative_dir}/{uuid.uuid4().hex}")
        os.makedirs(workdir)
        try:
            return work(workdir)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _start_job(self, board_id, kind, phase, total, work):
        """调用方持锁。work(job) 在后台线程运行。"""
        job = {"kind": kind, "phase": phase, "done": 0, "total": total, "error": None, "running": True}
        self._jobs[board_id] = job
        threading.Thread(target=self._run_job, args=(job, work), daemon=True).start()

    def _run_job(self, job, work):
        try:
            work(job)
        except Exception as error:  # noqa: BLE001 任务线程兜底，错误交给前端显示
            job["error"] = str(error)
        finally:
            with self._lock:
                job["running"] = False

    def discuss(self, board_id, message):
        if not isinstance(message, str):
            raise WorkbenchError(400, "message 必须是文字")
        with self._lock:
            entry, board = self._idle_board(board_id)
            if not message.strip() and board.get("discussion"):
                raise WorkbenchError(400, "请先写下要说的话")
            return self._start_discussion(entry, board, message.strip())

    def revise(self, board_id, comment):
        if not isinstance(comment, str) or not comment.strip():
            raise WorkbenchError(400, "请写下哪里不对、想怎么改")
        with self._lock:
            entry, board = self._idle_board(board_id)
            if board["status"] not in ("reviewing", "confirmed") or not board["rounds"]:
                raise WorkbenchError(409, "只能在有候选待确认或已确认时再来一轮")
            board["rounds"][-1]["comment"] = comment.strip()
            return self._start_discussion(entry, board, comment.strip())

    def _start_discussion(self, entry, board, message):
        """调用方持锁：记下用户消息、回到讨论，后台请 agent 回复。"""
        board_id, kind = entry["id"], entry["kind"]
        text = message or EMPTY_FIRST_MESSAGE
        board.setdefault("discussion", []).append({"role": "user", "text": text})
        board["status"] = "discussing"
        _write_json(self._board_path(board_id), board)
        data = _read_json(self.scene_path)
        inputs = self._board_inputs(board, data, kind)
        # 用户淘汰的候选附在输入图之后，前端给输入图标的“图 N”序号不受影响。
        rejected = [{"path": item["path"], "label": f"用户淘汰：{item['reason']}"} for item in _user_rejections(board) if self._exists(item["path"])]
        attached = inputs[:MAX_ATTACHED] + rejected[:MAX_REJECTED_ATTACHED]
        prompt = discuss_prompt(kind, load_skill(kind), self._scene_summary(data, kind, entry["target"]), board["brief"]["text"], attached, board["discussion"], inputs)
        images = [self._resolve(item["path"]) for item in attached]
        camera_ids = [camera["id"] for camera in data["cameras"]]

        def work(job):
            try:
                answer = self._call_agent(board_id, lambda workdir: self.agent.ask(prompt, images, DISCUSS_SCHEMA, workdir))
            except AgentError as error:
                self._update_board(board_id, lambda current: _drop_message(current, text))
                job.update(error=str(error), restore=message)
                return
            proposal = _proposal(answer, inputs, camera_ids, kind, entry["target"])

            def change(current):
                current.setdefault("discussion", []).append({"role": "agent", "text": str(answer.get("reply") or "")})
                current["proposal"] = proposal

            self._update_board(board_id, change)

        self._start_job(board_id, "discuss", "agent 思考中", 0, work)
        return self._board_result(board_id)

    def generate(self, board_id, count=DEFAULT_CANDIDATES):
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= DEFAULT_CANDIDATES:
            raise WorkbenchError(400, f"count 只能是 1 到 {DEFAULT_CANDIDATES}")
        with self._lock:
            entry, board = self._idle_board(board_id)
            proposal = board.get("proposal")
            if not proposal or not proposal["ready"]:
                raise WorkbenchError(409, "agent 的生成简报还没准备好")
            index = max((round_data["index"] for round_data in board["rounds"]), default=0) + 1
            round_data = {"index": index, "prompt": proposal["prompt"], "inputs": proposal["inputs"], "summary": proposal["summary"], "candidates": [], "picks": []}
            if proposal["camera"]:
                round_data["camera"] = proposal["camera"]
            board["rounds"].append(round_data)
            board["status"] = "generating"
            _write_json(self._board_path(board_id), board)
            labels = {item["path"]: item["label"] for item in self._board_inputs(board, _read_json(self.scene_path), entry["kind"])}
            image_list = [{"path": path, "label": labels.get(path, "")} for path in proposal["inputs"] if self._exists(path)]
            skill = load_skill(entry["kind"])
            prompt = generate_prompt(skill, proposal["prompt"], image_list)
            images = [self._resolve(item["path"]) for item in image_list]
            self._start_job(board_id, "generate", "生成中", count, lambda job: self._generate_round(job, board_id, index, prompt, images, skill, proposal["summary"]))
            return self._board_result(board_id)

    def _generate_round(self, job, board_id, index, prompt, images, skill, summary):
        """每张候选单独生成（最多并发 2 张），完成一张登记一张；全部完成后自检。"""
        errors = []
        with ThreadPoolExecutor(GENERATE_WORKERS) as pool:
            futures = [pool.submit(self._generate_candidate, board_id, index, number, prompt, images) for number in range(1, job["total"] + 1)]
            for future in as_completed(futures):
                job["done"] += 1
                try:
                    path = future.result()
                except (AgentError, OSError) as error:
                    errors.append(str(error))
                    self._update_board(board_id, lambda board: _count_failure(board, index))
                    continue
                self._update_board(board_id, lambda board: _round(board, index)["candidates"].append({"path": path}))
        job["phase"] = "自检中"
        with self._lock:
            paths = [candidate["path"] for candidate in _round(self._read_board(board_id), index)["candidates"]]
        rejections = self._review(job, board_id, paths, skill, summary, errors)
        self._update_board(board_id, lambda board: _finish_round(board, index, rejections))

    def _generate_candidate(self, board_id, index, number, prompt, images): return self._call_agent(board_id, lambda workdir: self._store_candidate(board_id, index, number, self.agent.generate(prompt, images, workdir)))

    def _review(self, job, board_id, paths, skill, summary, errors):
        """agent 按 skill 的「自检」逐张检查；返回 {图号: 淘汰原因}。自检失败时保留候选、只报错。"""
        if not paths:
            job["error"] = "：".join(["这一轮没有生成出图片", *errors[-1:]])
            return {}
        try:
            answer = self._call_agent(board_id, lambda workdir: self.agent.ask(review_prompt(skill, summary, len(paths)), [self._resolve(path) for path in paths], REVIEW_SCHEMA, workdir))
        except AgentError as error:
            job["error"] = f"自检失败：{error}"
            return {}
        return _review_rejections(answer)

    def _store_candidate(self, board_id, index, number, produced):
        """把 agent 产出的图移到 boards/<id>/gen/rNN_cK.<ext>，检查文件头。"""
        extension = os.path.splitext(produced)[1].lower()
        if extension not in IMAGE_SIGNATURES:
            raise AgentError(f"生成的文件不是 png / jpg / jpeg / webp：{os.path.basename(produced)}")
        with open(produced, "rb") as handle:
            head = handle.read(16)
        if not head.startswith(IMAGE_SIGNATURES[extension]):
            raise AgentError(f"生成的文件内容不是 {extension[1:]} 图片")
        relative = f"boards/{board_id}/gen/r{index:02d}_c{number}{extension}"
        os.makedirs(os.path.dirname(self._resolve(relative)), exist_ok=True)
        os.replace(produced, self._resolve(relative))
        return relative

    # ---- 看板：确认为参考 ----
    def confirm_ref(self, board_id, body):
        path, dims = body.get("path"), body.get("dims")
        extras = {key: body[key].strip() for key in ("note", "source") if isinstance(body.get(key), str) and body[key].strip()}
        with self._lock:
            entry = self._listed_board(board_id)
            if entry["locked"]:
                raise WorkbenchError(409, _locked_message(entry["kind"]))
            if entry["kind"] == "paintover":
                return self._confirm_paintover(entry, body.get("path"))
            if entry["kind"] == "asset":
                return self._confirm_design(entry, body.get("path"))
            mood = entry["kind"] == "mood"
            board = self._load_board(board_id)
            if board is None:
                raise WorkbenchError(404, "看板还没有创建")
            round_data = _candidate_round(board, path)
            allowed = _allowed_dims(mood, round_data is not None)
            if not isinstance(dims, list) or not dims or len(set(dims)) != len(dims) or not set(dims) <= set(allowed):
                raise WorkbenchError(400, "请至少勾选一项“这张图回答”，且只能取规定的维度")
            if mood and "note" not in extras:
                raise WorkbenchError(400, "氛围参考请写明要取什么")
            source = self._ref_source(board_id, board, body, round_data)
            if not self._exists(path):
                raise WorkbenchError(409, f"文件不存在：{path}")
            refs_dir = self._resolve("refs")
            os.makedirs(refs_dir, exist_ok=True)
            ref_path = f"refs/{_unique_name(refs_dir, _safe_filename(f'{board_id}_{os.path.basename(path)}'))}"
            shutil.copyfile(self._resolve(path), self._resolve(ref_path))

            def change(data):
                ids = _all_ids(data)
                ref_id = next(f"r_{board_id}_{index}" for index in itertools.count(1) if f"r_{board_id}_{index}" not in ids)
                data["refs"].append({"id": ref_id, "path": ref_path, **source, "dims": dims, **extras})
                if mood:
                    _attach_atmosphere(data, dims, extras["note"], ref_id)
                if entry["kind"] == "form":
                    _attach_ref(data, entry["target"], ref_id)
                return ref_id

            try:
                ref_id = self._edit_scene(change)
            except BaseException:
                os.remove(self._resolve(ref_path))
                raise
            board["confirmed"].append({"path": ref_path, "refId": ref_id})
            if round_data is not None:
                _pick(round_data, path)
            board["status"] = "confirmed"
            _write_json(self._board_path(board_id), board)
            return self._board_result(board_id)

    def _confirm_paintover(self, entry, path):
        """调用方持锁：把候选或简报里的图定为该机位的目标画面，复制到 renders/stage2/<机位>_paintover.<ext> 并写入 stage2Paintover。"""
        board_id = entry["id"]
        board = self._load_board(board_id)
        if board is None:
            raise WorkbenchError(404, "看板还没有创建")
        round_data = _candidate_round(board, path)
        if round_data is None and not any(image["path"] == path for image in board["brief"]["images"]):
            raise WorkbenchError(400, "只能确认简报里的图或本看板的候选")
        if not self._exists(path):
            raise WorkbenchError(409, f"文件不存在：{path}")
        final = f"{PAINTOVER_DIR}/{entry['target']}_paintover{os.path.splitext(path)[1].lower()}"
        old = self._install_paintover(entry["target"], path, final)
        if old and old != final and old.startswith(PAINTOVER_DIR + "/") and self._exists(old):
            os.remove(self._resolve(old))
        for item in board["rounds"]:
            item["picks"] = []
        if round_data is not None:
            round_data["picks"] = [path]
            _clear_user_rejection(round_data, path)
        board["confirmed"] = [{"path": final, "source": path}]
        board["status"] = "confirmed"
        _write_json(self._board_path(board_id), board)
        return self._board_result(board_id)

    def _confirm_design(self, entry, path):
        """调用方持锁：把候选或简报里的图定为资产设定图，复制到 assets/<资产>/design_<文件名> 并加入 designs；可确认多张。"""
        board_id, asset_id = entry["id"], entry["target"]
        board = self._load_board(board_id)
        if board is None:
            raise WorkbenchError(404, "看板还没有创建")
        round_data = _candidate_round(board, path)
        if round_data is None and not any(image["path"] == path for image in board["brief"]["images"]):
            raise WorkbenchError(400, "只能确认简报里的图或本看板的候选")
        if not self._exists(path):
            raise WorkbenchError(409, f"文件不存在：{path}")
        directory = self._resolve(f"{ASSET_DIR}/{asset_id}")
        os.makedirs(directory, exist_ok=True)
        final = f"{ASSET_DIR}/{asset_id}/{_unique_name(directory, 'design_' + _safe_filename(os.path.basename(path)))}"
        shutil.copyfile(self._resolve(path), self._resolve(final))
        try:
            self._edit_scene(lambda data: _materialize(data, asset_id).setdefault("designs", []).append(final))
        except BaseException:
            os.remove(self._resolve(final))
            raise
        board["confirmed"].append({"path": final, "source": path})
        if round_data is not None:
            _pick(round_data, path)
        board["status"] = "confirmed"
        _write_json(self._board_path(board_id), board)
        return self._board_result(board_id)

    def _install_paintover(self, camera_id, source, final):
        """先复制到同目录临时文件，场景写入成功后再换上；返回机位原来的 stage2Paintover。"""
        final_path = self._resolve(final)
        os.makedirs(os.path.dirname(final_path), exist_ok=True)
        handle, temp_path = tempfile.mkstemp(dir=os.path.dirname(final_path), prefix=".tmp_", suffix=os.path.splitext(final)[1])
        os.close(handle)

        def change(data):
            camera = _camera(data, camera_id)
            if camera is None:
                raise WorkbenchError(409, f"机位不存在：{camera_id}")
            old = camera.get("stage2Paintover")
            camera["stage2Paintover"] = final
            return old

        try:
            shutil.copyfile(self._resolve(source), temp_path)
            old = self._edit_scene(change)
        except BaseException:
            os.remove(temp_path)
            raise
        os.replace(temp_path, final_path)
        return old

    def _ref_source(self, board_id, board, body, round_data):
        """参考的来源字段：候选图登记为经用户确认的 AI 图；用户的图须在简报里，并给出 kind 与 trust。"""
        if round_data is not None:
            approval = {"by": "user", "date": datetime.date.today().isoformat()}
            return {"kind": "ai_generated", "trust": "approved", "approval": approval, "origin": {"board": board_id, "round": round_data["index"]}}
        kind, trust = body.get("kind"), body.get("trust")
        if kind not in REF_KINDS:
            raise WorkbenchError(400, "来源 kind 不在可选范围内")
        if trust not in REF_TRUSTS:
            raise WorkbenchError(400, "可信度只能是 canon 或 secondary")
        if not any(image["path"] == body.get("path") for image in board["brief"]["images"]):
            raise WorkbenchError(400, "只能确认简报里的图或本看板的候选")
        return {"kind": kind, "trust": trust}

    # ---- 资产清单 ----
    def analyze_assets(self):
        """把每个有 paintover 的机位的灰模图与 paintover 成对发给 agent，新提议以 proposed 追加。"""
        with self._lock:
            data, stage, _ = self._load()
            if data is None or stage == "stage1":
                raise WorkbenchError(409, "资产分析在阶段二开放")
            if self.agent is None:
                raise WorkbenchError(409, AGENT_MISSING)
            job = self._jobs.get(ASSETS_JOB)
            if job and job["running"]:
                raise WorkbenchError(409, "资产分析进行中")
            image_list = self._analysis_images(data)
            if not image_list:
                raise WorkbenchError(409, NO_PAINTOVER)
            existing = [{key: item.get(key, "") for key in ASSET_SUMMARY_KEYS} for item in _asset_items(data)]
            prompt = assets_prompt(load_skill("assets"), self._assets_summary(data), existing, image_list)
            images = [self._resolve(item["path"]) for item in image_list]
            self._start_job(ASSETS_JOB, "analyze", "分析中", 0, lambda job: self._run_analysis(job, prompt, images))
            return self._context()[0]

    def _analysis_images(self, data):
        """每个有 paintover 的机位：灰模图（有则附）在前，paintover 在后。"""
        images = []
        for camera in data["cameras"]:
            if not self._exists(camera.get("stage2Paintover")):
                continue
            if self._exists(camera.get("stage1Render")):
                images.append({"path": camera["stage1Render"], "label": f"{camera['id']} 灰模"})
            images.append({"path": camera["stage2Paintover"], "label": f"{camera['id']} paintover"})
        return images

    def _run_analysis(self, job, prompt, images):
        try:
            answer = self._call_agent_in(f"{ASSET_DIR}/.agent", lambda workdir: self.agent.ask(prompt, images, ASSETS_SCHEMA, workdir))
        except AgentError as error:
            job["error"] = str(error)
            return
        with self._lock:
            job["added"] = self._edit_scene(lambda data: _add_assets(data, answer))

    def update_asset(self, asset_id, body):
        changes = _asset_changes(body)

        def change(data):
            asset = _materialize(data, asset_id)
            if asset["origin"] == "structure" and set(changes) != {"name"}:
                raise WorkbenchError(400, "结构资产不能改类型或状态")
            asset.update(changes)

        with self._lock:
            self._edit_scene(change)
            return self._context()[0]

    def add_asset_files(self, asset_id, files):
        """files：[(原文件名, 字节)]。全部检查通过后写入 assets/<资产>/，场景写入失败时删掉已写的文件。"""
        if not files:
            raise WorkbenchError(400, "没有收到文件")
        for filename, blob in files:
            _check_asset_file(filename, blob)
        with self._lock:
            data, _, _ = self._load()
            if data is None:
                raise WorkbenchError(409, "场景文件无法读取或格式错误，先修正 scene.json")
            asset = _find_asset(data, asset_id)
            if asset is None:
                raise WorkbenchError(404, f"没有这项资产：{asset_id}")
            if asset["status"] != "confirmed":
                raise WorkbenchError(409, "先确认这项资产")
            directory = self._resolve(f"{ASSET_DIR}/{asset_id}")
            os.makedirs(directory, exist_ok=True)
            written = []
            try:
                for filename, blob in files:
                    name = _unique_name(directory, _safe_filename(filename))
                    with open(os.path.join(directory, name), "wb") as handle:
                        handle.write(blob)
                    written.append(f"{ASSET_DIR}/{asset_id}/{name}")
                self._edit_scene(lambda scene: _materialize(scene, asset_id).setdefault("files", []).extend(written))
            except BaseException:
                for path in written:
                    os.remove(self._resolve(path))
                raise
            return self._asset_result(asset_id)

    def remove_asset_file(self, asset_id, path):
        """从 files 移除；文件在 assets/<资产>/ 下时一并删除，其他位置的文件只移出清单。"""
        def change(data):
            asset = _materialize(data, asset_id)
            files = asset.get("files", [])
            if path not in files:
                raise WorkbenchError(404, "这项资产没有这个文件")
            asset["files"] = [item for item in files if item != path]

        with self._lock:
            self._edit_scene(change)
            owned = os.path.normcase(self._resolve(path)).startswith(os.path.normcase(self._resolve(f"{ASSET_DIR}/{asset_id}")) + os.sep)
            if owned and self._exists(path):
                os.remove(self._resolve(path))
            return self._asset_result(asset_id)
