"""区域修改事务（区域编辑规范 v0 第 4 节）：取出、解锁、合并、接受、丢弃与撤销。不调用 Blender 与 agent。"""
import copy
import math
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime

from .glb import GlbError
from .level import (CONTEXT, EDIT_DIR, EDITABLE, LOCKED, MESH_DIR, MODE_BOX, MODE_CELL, MODE_PICK, EPSILON, allowed_box, box_inside, box_of, boxes_touch, check_object_bounds,
                    check_object_size, classify, entry_hash, file_hash, object_aabb, read_box, rounded, valid_sources, write_boxes, write_json)
from .model import load_json
from .report import Report
from .schema import check_schema

STATUSES = ("draft", "running", "needs-unlock", "review", "accepted", "rejected", "failed", "undone")
ACTIVE = ("draft", "running", "needs-unlock", "review")
KIND_EDIT, KIND_GENERATE = "edit", "generate"   # 区域修改 / 分块生成（第 5 节）
KINDS = (KIND_EDIT, KIND_GENERATE)
GENERATE_INVALID = "edit.generate-invalid"
EDIT_FILE = "edit.json"
WORK_DIR = "work"
EDIT_ID = re.compile(r"e(\d+)")
IDENTITY_NAMES = {EDITABLE: "可改", LOCKED: "锁定", CONTEXT: "上下文"}


class EditError(Exception):
    """修改无法进行，消息为中文说明。"""


@dataclass
class Merge:
    report: Report
    objects: list = None
    patch: list = field(default_factory=list)
    files: list = field(default_factory=list)
    unlock_requests: list = field(default_factory=list)


def edit_dir(level, edit_id): return os.path.join(level.dir, EDIT_DIR, edit_id)


def work_dir(level, edit_id): return os.path.join(edit_dir(level, edit_id), WORK_DIR)


def load_edit(level, edit_id): return load_json(os.path.join(edit_dir(level, edit_id), EDIT_FILE))


def kind_of(edit): return edit.get("kind", KIND_EDIT)  # 早于分块生成的记录没有 kind


def save_edit(level, edit): write_json(os.path.join(edit_dir(level, edit["id"]), EDIT_FILE), edit)


def list_edits(level):
    root = os.path.join(level.dir, EDIT_DIR)
    if not os.path.isdir(root):
        return []
    return [load_edit(level, name) for name in sorted(os.listdir(root)) if os.path.isfile(os.path.join(root, name, EDIT_FILE))]


def _next_id(level):
    root = os.path.join(level.dir, EDIT_DIR)
    names = os.listdir(root) if os.path.isdir(root) else []
    numbers = [int(match.group(1)) for match in map(EDIT_ID.fullmatch, names) if match]
    return f"e{max(numbers, default=0) + 1:04d}"


def _is_number(value): return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _shaped_box(box):
    """成形检查：给出 min / max 各三个有限数，且 min 每轴小于 max。"""
    if not isinstance(box, dict) or not all(isinstance(box.get(key), (list, tuple)) and len(box[key]) == 3 and all(map(_is_number, box[key])) for key in ("min", "max")):
        raise EditError("框选修改必须给出 box：{min: [x, y, z], max: [x, y, z]}")
    low, high = list(box["min"]), list(box["max"])
    if any(high[i] - low[i] <= 0 for i in range(3)):
        raise EditError(f"box 的 min 必须小于 max：{low} / {high}")
    return {"min": low, "max": high}


def _check_edges(level, box):
    """边长检查：各边不小于 minBox、不超过 maxBox。"""
    edges = [box["max"][i] - box["min"][i] for i in range(3)]
    min_box, max_box = level.setting("minBox"), level.setting("maxBox")
    if any(edge < min_box - EPSILON for edge in edges):
        raise EditError(f"box 边长 {edges} 小于下限 {min_box}")
    if any(edges[i] > max_box[i] + EPSILON for i in range(3)):
        raise EditError(f"box 边长 {edges} 超过上限 {max_box}")


def _checked_box(level, box):
    """框选 box：min < max，各边不小于 minBox、不超过 maxBox。"""
    shaped = _shaped_box(box)
    _check_edges(level, shaped)
    return shaped


def _start_box(level, mode, box, picked, cell):
    if mode == MODE_BOX:
        return _checked_box(level, box)
    if mode == MODE_PICK:
        obj = level.index().get(picked)
        if obj is None:
            raise EditError(f"点选的物件不存在：{picked}")
        return {"min": list(obj["aabb"]["min"]), "max": list(obj["aabb"]["max"])}
    if mode == MODE_CELL:
        if cell is None or len(cell) != 3 or not all(isinstance(value, int) for value in cell):
            raise EditError(f"格子必须是三个整数：{cell}")
        low, high = level.cell_box(cell)
        return {"min": low, "max": high}
    raise EditError(f"未知的修改方式：{mode}")


def _check_conflicts(level, edit):
    """4.5 并行：本修改的写入范围与其他进行中修改的读取范围互不接触，反之亦然。"""
    writes, reads = write_boxes(level, edit), read_box(level, edit)
    for other in list_edits(level):
        if other["id"] == edit["id"] or other["status"] not in ACTIVE:
            continue
        other_reads = read_box(level, other)
        if any(boxes_touch(box, other_reads) for box in writes) or any(boxes_touch(box, reads) for box in write_boxes(level, other)):
            raise EditError(f"与进行中的修改 {other['id']} 范围冲突，需等它结束或换一个区域")


def preview(level, mode, box=None, picked=None):
    """不落盘的取出预演：返回 {"mode", "box", "identities", "error"}。box 不成形（缺字段、不是数、min 不小于 max）或点选物件不存在时抛 EditError；边长越限、与进行中的修改冲突记在 error 里，identities 照常给出。"""
    if mode not in (MODE_BOX, MODE_PICK):
        raise EditError(f"未知的修改方式：{mode}")
    if mode == MODE_BOX:
        box = _shaped_box(box)
    else:
        box = _start_box(level, mode, None, picked, None)
    draft = {"id": "", "mode": mode, "box": box, "unlocked": [], "status": "draft"}
    if mode == MODE_PICK:
        draft["picked"] = picked
    identities = classify(level, draft)
    error = None
    try:
        if mode == MODE_BOX:
            _check_edges(level, box)
        _check_conflicts(level, draft)
    except EditError as caught:
        error = str(caught)
    return {"mode": mode, "box": box, "identities": identities, "error": error}


def _check_generate_target(level, mode, picked, cell):
    """生成的取出方式：整格（该格要有可改物件）或点选一个 oversized 物件。"""
    if mode == MODE_BOX:
        raise EditError("生成只能按格子或点选超大物件")
    if mode == MODE_CELL and not level.cells().get(tuple(cell)):
        raise EditError("这一格没有可生成的物件")
    if mode == MODE_PICK and not level.index()[picked].get("oversized"):
        raise EditError("只有超大物件可以单独生成，其余按格子生成")


def begin(level, mode, box=None, picked=None, cell=None, prompt="", kind=KIND_EDIT):
    """取出：建立 edits/<editId>/，记录身份与快照。kind 为 generate 时是分块生成（第 5 节）。"""
    if kind not in KINDS:
        raise EditError(f"未知的修改类型：{kind}")
    edit = {"id": _next_id(level), "createdAt": datetime.now().astimezone().isoformat(timespec="seconds"), "kind": kind, "mode": mode, "box": _start_box(level, mode, box, picked, cell)}
    if kind == KIND_GENERATE:
        _check_generate_target(level, mode, picked, cell)
    if mode == MODE_PICK:
        edit["picked"] = picked
    if mode == MODE_CELL:
        edit["cell"] = list(cell)
    edit.update(prompt=prompt, status="draft", unlocked=[])
    _check_conflicts(level, edit)
    snapshot = {"objects": {obj["id"]: entry_hash(obj) for obj in level.data["objects"]}, "meshes": level.mesh_hashes()}
    edit.update(identities=classify(level, edit), snapshot=snapshot, patch=[], checks=None)
    os.makedirs(work_dir(level, edit["id"]), exist_ok=True)
    save_edit(level, edit)
    return edit


def approve_unlock(level, edit, ids):
    """用户同意解锁：box 不变，把这些锁定物件加进可改集合（4.3）。"""
    if edit["mode"] != MODE_BOX:
        raise EditError("只有框选修改可以解锁物件")
    if edit["status"] not in ACTIVE:
        raise EditError(f"修改 {edit['id']} 状态为 {edit['status']}，不能解锁")
    identities, objects = classify(level, edit), level.index()
    for obj_id in ids:
        if identities.get(obj_id) != LOCKED:
            raise EditError(f"物件 {obj_id} 不是锁定物件，不能解锁")
        if objects[obj_id].get("oversized"):
            raise EditError(f"oversized 物件 {obj_id} 不能通过申请解锁")
    candidate = {**edit, "unlocked": list(dict.fromkeys(edit["unlocked"] + list(ids)))}
    _check_conflicts(level, candidate)
    edit.update(unlocked=candidate["unlocked"], status="draft")
    edit["identities"] = classify(level, edit)
    save_edit(level, edit)
    return edit


def set_status(level, edit, status):
    if status not in STATUSES:
        raise EditError(f"未知的修改状态：{status}")
    edit["status"] = status
    save_edit(level, edit)
    return edit


def merge(level, edit, result):
    """按 result.json 生成候选清单并校验；只读，不写任何文件。"""
    report = Report(level.path, "edit")
    if not check_schema(result, "edit-result.schema.json", report, "edit.result-invalid", "修改结果"):
        return Merge(report)
    merger = _Merger(level, edit, report)
    merger.check_fresh()
    requests = result.get("unlockRequests", [])
    if requests:
        merger.check_unlock_requests(requests)
        return Merge(report, unlock_requests=copy.deepcopy(requests))
    return merger.apply(result)


def _inside(path, root):
    try:
        return os.path.commonpath([os.path.normcase(path), os.path.normcase(root)]) == os.path.normcase(root)
    except ValueError:
        return False


class _Merger:
    def __init__(self, level, edit, report):
        self.level = level
        self.edit = edit
        self.report = report
        self.identities = classify(level, edit)
        self.objects = level.index()
        self.work = os.path.normpath(work_dir(level, edit["id"]))
        snapshot_meshes = edit["snapshot"]["meshes"]
        self.existing = {}
        for path, digest in sorted(snapshot_meshes.items()):
            self.existing.setdefault(digest, path)
        self.used = set(snapshot_meshes)
        self.new_meshes = {}
        self.files = []
        self.sources = valid_sources(level.scene)

    def _error(self, code, message, target=None): self.report.add("E", code, message, target)

    def check_fresh(self):
        """取出后的变化：可改物件 → edit.stale；其余物件与 meshes/ 已有文件 → edit.outside-changed。
        其他修改经接受或撤销改动的物件不算：4.5 允许范围不相交的修改并行，先接受的那个不应让其余的失效。"""
        before = self.edit["snapshot"]["objects"]
        now = {obj_id: entry_hash(obj) for obj_id, obj in self.objects.items()}
        settled = {item["id"] for other in list_edits(self.level) if other["id"] != self.edit["id"] and other["status"] in ("accepted", "undone") for item in other.get("patch", [])}
        for obj_id in sorted(set(before) | set(now)):
            if before.get(obj_id) == now.get(obj_id):
                continue
            if self.identities.get(obj_id) == EDITABLE:
                self._error("edit.stale", f"可改物件 {obj_id} 在取出后被改动，需要重新取出", obj_id)
                continue
            if obj_id not in settled:
                self._error("edit.outside-changed", f"可改集合之外的物件 {obj_id} 在取出后发生变化", obj_id)
        meshes = self.level.mesh_hashes()
        for path, digest in sorted(self.edit["snapshot"]["meshes"].items()):
            if meshes.get(path) != digest:
                self._error("edit.outside-changed", f"网格文件在取出后被改动或删除：{path}", path)

    def check_unlock_requests(self, requests):
        for request in requests:
            obj_id = request["id"]
            if self.edit["mode"] != MODE_BOX:
                self._error("edit.result-invalid", f"只有框选修改可以申请解锁：{obj_id}", obj_id)
                continue
            if self.identities.get(obj_id) != LOCKED:
                self._error("edit.result-invalid", f"申请解锁的 {obj_id} 不是锁定物件（{IDENTITY_NAMES.get(self.identities.get(obj_id), '区域包之外')}）", obj_id)
                continue
            if self.objects[obj_id].get("oversized"):
                self._error("edit.result-invalid", f"oversized 物件 {obj_id} 不能通过申请解锁", obj_id)

    def apply(self, result):
        modify, remove = result.get("modify", []), result.get("remove", [])
        if kind_of(self.edit) == KIND_GENERATE:
            self._check_generate(result)
        valid = self._check_targets([item["id"] for item in modify], remove)
        removed = [obj_id for obj_id in dict.fromkeys(remove) if obj_id in valid]
        patch = [{"id": obj_id, "before": copy.deepcopy(self.objects[obj_id]), "after": None} for obj_id in removed]
        replaced = {}
        for item in modify:
            if item["id"] not in valid or item["id"] in replaced or item["id"] in removed:
                continue
            entry = self._modified(item)
            if entry is None:
                continue
            replaced[item["id"]] = entry
            patch.append({"id": item["id"], "before": copy.deepcopy(self.objects[item["id"]]), "after": entry})
        objects = [replaced.get(obj["id"], obj) for obj in self.level.data["objects"] if obj["id"] not in removed]
        for index, item in enumerate(result.get("add", [])):
            entry = self._added(index, item)
            if entry is None:
                continue
            objects.append(entry)
            patch.append({"id": entry["id"], "before": None, "after": entry})
        return Merge(self.report, objects, patch, self.files)

    def _check_generate(self, result):
        """生成（第 5 节）：不修改，删除全部可改物件，每个新物件写明它细化的是哪个被替换的来源。"""
        for item in result.get("modify", []):
            self._error(GENERATE_INVALID, f"生成只能新增物件，不能修改：{item['id']}", item["id"])
        editable = [obj_id for obj_id, identity in self.identities.items() if identity == EDITABLE]
        removed = set(result.get("remove", []))
        for obj_id in editable:
            if obj_id not in removed:
                self._error(GENERATE_INVALID, f"生成要替换整格，可改物件 {obj_id} 没有被删除", obj_id)
        sources = sorted({self.objects[obj_id]["source"] for obj_id in editable if "source" in self.objects[obj_id]})
        for index, item in enumerate(result.get("add", [])):
            target = f"add[{index}]"
            if "source" not in item:
                self._error(GENERATE_INVALID, f"{target} 没有写 source", target)
                continue
            if sources and item["source"] not in sources:
                self._error(GENERATE_INVALID, f"{target} 的 source {item['source']} 不是这次被替换的来源（{'、'.join(sources)}）", target)

    def _check_targets(self, modify_ids, remove_ids):
        """modify / remove 的 ID 互不重复且都是可改物件；返回可处理的 ID 集合。"""
        all_ids = modify_ids + list(remove_ids)
        for obj_id in sorted({obj_id for obj_id in all_ids if all_ids.count(obj_id) > 1}):
            self._error("edit.result-invalid", f"物件 {obj_id} 在 modify / remove 中出现多次", obj_id)
        for obj_id in dict.fromkeys(all_ids):
            identity = self.identities.get(obj_id)
            if identity != EDITABLE:
                self._error("edit.locked-touched", f"物件 {obj_id} 不在可改集合内（{IDENTITY_NAMES.get(identity, '区域包之外')}）", obj_id)
        return {obj_id for obj_id in all_ids if self.identities.get(obj_id) == EDITABLE}

    def _modified(self, item):
        old = self.objects[item["id"]]
        entry = copy.deepcopy(old)
        entry.update({key: copy.deepcopy(item[key]) for key in ("mesh", "transform", "nav") if key in item})
        if "mesh" not in item and "transform" not in item:
            return entry  # 只改 nav：几何没变，不重算也不重查范围
        mesh_file = self.level.resolve(old["mesh"])
        if "mesh" in item:
            resolved = self._resolve_mesh(item["mesh"], item["id"])
            if resolved is None:
                return None
            mesh_file, entry["mesh"] = resolved
        entry["aabb"] = self._aabb(mesh_file, entry["transform"], item["id"])
        if entry["aabb"] is None:
            return None
        self._check_entry(entry, old, item["id"])
        return entry

    def _added(self, index, item):
        target = f"add[{index}]"
        entry = {"id": f"o_{self.edit['id']}_{index}"}
        entry.update({key: item[key] for key in ("name", "source") if key in item})
        if "source" in item and item["source"] not in self.sources:
            self._error("id.unknown", f"source 引用了不存在的形体或群落实例：{item['source']}", target)
        resolved = self._resolve_mesh(item["mesh"], target)
        if resolved is None:
            return None
        mesh_file, entry["mesh"] = resolved
        entry.update(transform=copy.deepcopy(item["transform"]), nav=item["nav"])
        if kind_of(self.edit) == KIND_GENERATE and self.edit["mode"] == MODE_PICK:
            entry["oversized"] = True  # 超大物件的替代物仍是超大物件：整体锁定，不归入格子
        entry["aabb"] = self._aabb(mesh_file, entry["transform"], target)
        if entry["aabb"] is None:
            return None
        self._check_entry(entry, None, target)
        if kind_of(self.edit) == KIND_GENERATE and self.edit["mode"] == MODE_CELL and self.level.cell_of(entry) != tuple(self.edit["cell"]):
            self._error(GENERATE_INVALID, f"{target} 的包围盒中心不在本格内，会被算成邻格的物件", target)
        return entry

    def _resolve_mesh(self, mesh, target):
        """work/ 内的 .glb → (绝对源路径, 目标相对路径)；不合法时记错并返回 None。"""
        source = os.path.normpath(os.path.join(self.work, mesh))
        if os.path.isabs(mesh) or not _inside(source, self.work) or not mesh.lower().endswith(".glb"):
            self._error("edit.result-invalid", f"网格路径必须是 work/ 内的 .glb 文件：{mesh}", target)
            return None
        if not os.path.isfile(source):
            self._error("level.mesh-missing", f"网格文件不存在：{mesh}", target)
            return None
        return source, self._destination(source)

    def _destination(self, source):
        """内容与已有网格相同则复用；否则为 meshes/<editId>_<文件名>，重名时加 _2、_3…"""
        digest = file_hash(source)
        if digest in self.existing:
            return self.existing[digest]
        if digest in self.new_meshes:
            return self.new_meshes[digest]
        stem, extension = os.path.splitext(os.path.basename(source))
        name = f"{MESH_DIR}/{self.edit['id']}_{stem}"
        destination, counter = f"{name}{extension}", 2
        while destination in self.used:
            destination, counter = f"{name}_{counter}{extension}", counter + 1
        self.used.add(destination)
        self.new_meshes[digest] = destination
        self.files.append((source, destination))
        return destination

    def _aabb(self, mesh_file, transform, target):
        try:
            low, high = object_aabb(mesh_file, transform)
        except GlbError as error:
            self._error("edit.result-invalid", f"网格无法读取：{error}", target)
            return None
        return {"min": low, "max": high}

    def _check_entry(self, entry, before, target):
        allowed = allowed_box(self.level, self.edit, before)
        if not box_inside(box_of(entry), allowed):
            self._error("edit.out-of-box", f"物件包围盒 {rounded(entry['aabb']['min'])} ~ {rounded(entry['aabb']['max'])} 超出允许范围 {rounded(allowed[0])} ~ {rounded(allowed[1])}", target)
        check_object_size(self.level, entry, self.report, target)
        check_object_bounds(self.level, entry, self.report, target)


def require_state(level, patch, key, conflict):
    """重新读盘，确认 patch 涉及的物件当前都处于 patch[key] 状态；不符时以 conflict（含 {id}）拒绝。"""
    level.reload()
    current = level.index()
    changed = next((item["id"] for item in patch if current.get(item["id"]) != item[key]), None)
    if changed is not None:
        raise EditError(conflict.format(id=changed))


def _apply_patch(level, patch, key):
    """只把 patch 涉及的物件换成 patch[key] 状态并保存；其余物件原样保留，并行的其他修改不受影响。"""
    dropped = {item["id"] for item in patch if item[key] is None}
    placed = {item["id"]: item[key] for item in patch if item[key] is not None}
    objects = [placed.pop(obj["id"], obj) for obj in level.data["objects"] if obj["id"] not in dropped]
    objects.extend(placed.values())
    level.data["objects"] = objects
    level.save()


def accept(level, edit, merged):
    """接受：复制新网格到 meshes/（从不覆盖），把 patch 应用到当前 level.json，记录 patch 与校验结果。"""
    if edit["status"] not in ACTIVE:
        raise EditError(f"修改 {edit['id']} 状态为 {edit['status']}，不能接受")
    if merged.report.errors or merged.unlock_requests or merged.objects is None:
        raise EditError("合并结果有错误或待处理的解锁申请，不能接受")
    require_state(level, merged.patch, "before", "物件 {id} 在合并之后又被改动，需要重新合并")
    pending = [(source, level.resolve(destination), destination) for source, destination in merged.files]
    for source, target, destination in pending:
        if os.path.isfile(target) and file_hash(target) != file_hash(source):
            raise EditError(f"网格文件已存在且内容不同，不覆盖：{destination}")
    for source, target, _ in pending:
        if os.path.isfile(target):
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(source, target)
    _apply_patch(level, merged.patch, "after")
    edit.update(patch=merged.patch, checks=merged.report.to_dict(), status="accepted")
    save_edit(level, edit)
    return edit


def reject(level, edit):
    if edit["status"] not in ACTIVE:
        raise EditError(f"修改 {edit['id']} 状态为 {edit['status']}，不能丢弃")
    return set_status(level, edit, "rejected")


def undo(level, edit):
    """撤销：反向应用 patch。之后的修改动过同一批物件时拒绝。网格文件不删除。"""
    if edit["status"] != "accepted":
        raise EditError(f"只能撤销已接受的修改，{edit['id']} 状态为 {edit['status']}")
    require_state(level, edit["patch"], "after", "物件 {id} 在 " + edit["id"] + " 之后又被改动，需先撤销之后的修改")
    _apply_patch(level, edit["patch"], "before")
    edit["status"] = "undone"
    save_edit(level, edit)
    return edit
