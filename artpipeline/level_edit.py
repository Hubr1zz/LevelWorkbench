"""区域修改事务（区域编辑规范 v0 第 4 节）：选取、取出、扩选、合并、接受、丢弃与撤销。不调用 Blender 与 agent。"""
import copy
import math
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime

from .glb import GlbError
from .level import (CONTEXT, EDIT_DIR, EDITABLE, KIND_EDIT, KIND_GENERATE, MESH_DIR, MODE_CELL, MODE_SELECT, STRUCTURE, TERRAIN, EditError, allowed_box, box_inside, box_of,
                    boxes_touch, check_object_bounds, check_terrain_size, classify, editable_ids, entry_hash, file_hash, kind_of, layer_of, mode_of, object_aabb, read_box, rounded,
                    select_by_box, selected_of, selection_box, valid_sources, write_json)
from .model import load_json
from .report import Report
from .schema import check_schema

STATUSES = ("draft", "running", "needs-unlock", "review", "accepted", "rejected", "failed", "undone")
ACTIVE = ("draft", "running", "needs-unlock", "review")
KINDS = (KIND_EDIT, KIND_GENERATE)
GENERATE_INVALID = "edit.generate-invalid"
EDIT_FILE = "edit.json"
WORK_DIR = "work"
EDIT_ID = re.compile(r"e(\d+)")
IDENTITY_NAMES = {EDITABLE: "可改", CONTEXT: "上下文"}
STRUCTURE_ONLY = "结构生成一次只能选一个结构物件"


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
        raise EditError("选框必须是 {min: [x, y, z], max: [x, y, z]}")
    low, high = list(box["min"]), list(box["max"])
    if any(high[i] - low[i] <= 0 for i in range(3)):
        raise EditError(f"box 的 min 必须小于 max：{low} / {high}")
    return {"min": low, "max": high}


def _selection(level, box, selected):
    """选取模式的 (box, selected)：box 可缺省；selected 为 None 时按 box 快速选取，给出时必须都是已有物件。"""
    if box is not None:
        box = _shaped_box(box)
    if selected is None and box is None:
        return None, []
    if selected is None:
        return box, select_by_box(level, box)
    objects = level.index()
    missing = [obj_id for obj_id in selected if obj_id not in objects]
    if missing:
        raise EditError(f"选中的物件不存在：{'、'.join(missing)}")
    return box, list(dict.fromkeys(selected))


def _cell_target(level, cell):
    if cell is None or len(cell) != 3 or not all(isinstance(value, int) and not isinstance(value, bool) for value in cell):
        raise EditError(f"格子必须是三个整数：{cell}")
    low, high = level.cell_box(cell)
    return {"min": low, "max": high}


def _ranges(level, edit):
    """(允许范围, 读取范围, 可改 ID 集合)；选取已无法成立（选中的物件都不在了且没有选框）时为 None。"""
    try:
        return allowed_box(level, edit), read_box(level, edit), set(editable_ids(level, edit))
    except EditError:
        return None


def _check_conflicts(level, edit):
    """4.5 并行：本修改的允许范围与其他进行中修改的读取范围互不接触，反之亦然，且没有共同的可改物件。"""
    writes, reads, owned = allowed_box(level, edit), read_box(level, edit), set(editable_ids(level, edit))
    for other in list_edits(level):
        if other["id"] == edit["id"] or other["status"] not in ACTIVE:
            continue
        ranges = _ranges(level, other)
        if ranges is None:
            continue
        other_writes, other_reads, other_owned = ranges
        if boxes_touch(writes, other_reads) or boxes_touch(other_writes, reads) or owned & other_owned:
            raise EditError(f"与进行中的修改 {other['id']} 范围冲突，需等它结束或换一个区域")


def _box_view(box): return {"min": list(box[0]), "max": list(box[1])}


def preview(level, box=None, selected=None):
    """不落盘的选取预演：返回 {"box", "selected", "identities", "range", "allowed", "error"}。
    box 不成形、selected 里有不存在的物件、什么都没选时抛 EditError；与进行中的修改冲突记在 error 里，其余照常给出。"""
    box, selected = _selection(level, box, selected)
    draft = {"id": "", "kind": KIND_EDIT, "mode": MODE_SELECT, "box": box, "selected": selected, "unlocked": [], "status": "draft"}
    selected_range = selection_box(level, draft)
    error = None
    try:
        _check_conflicts(level, draft)
    except EditError as caught:
        error = str(caught)
    return {"box": box, "selected": selected, "identities": classify(level, draft), "range": _box_view(selected_range), "allowed": _box_view(allowed_box(level, draft)), "error": error}


def _check_generate_target(level, edit):
    """生成的取出方式：整格（该格要有地形物件），或选中恰好一个结构物件。"""
    if mode_of(edit) == MODE_CELL:
        if not level.cells().get(tuple(edit["cell"])):
            raise EditError("这一格没有可生成的地形物件")
        return
    objects = level.index()
    selected = edit["selected"]
    if len(selected) != 1 or layer_of(objects[selected[0]]) != STRUCTURE:
        raise EditError(STRUCTURE_ONLY)


def begin(level, mode, box=None, selected=None, cell=None, prompt="", kind=KIND_EDIT):
    """取出：建立 edits/<editId>/，记录身份与快照。select 模式下 selected 为 None 时按 box 快速选取；kind 为 generate 时是分块生成（第 5 节）。"""
    if kind not in KINDS:
        raise EditError(f"未知的修改类型：{kind}")
    edit = {"id": _next_id(level), "createdAt": datetime.now().astimezone().isoformat(timespec="seconds"), "kind": kind, "mode": mode}
    if mode == MODE_SELECT:
        edit["box"], edit["selected"] = _selection(level, box, selected)
    elif mode == MODE_CELL:
        edit.update(box=_cell_target(level, cell), cell=list(cell))
    else:
        raise EditError(f"未知的修改方式：{mode}")
    selection_box(level, edit)  # 什么都没选时在这里报错
    if kind == KIND_GENERATE:
        _check_generate_target(level, edit)
    edit.update(prompt=prompt, status="draft", unlocked=[])
    _check_conflicts(level, edit)
    snapshot = {"objects": {obj["id"]: entry_hash(obj) for obj in level.data["objects"]}, "meshes": level.mesh_hashes()}
    edit.update(identities=classify(level, edit), snapshot=snapshot, patch=[], checks=None)
    os.makedirs(work_dir(level, edit["id"]), exist_ok=True)
    save_edit(level, edit)
    return edit


def approve_unlock(level, edit, ids):
    """用户同意扩选：把这些上下文物件加进 selected（同时记入 unlocked），范围随之重算（4.3）。"""
    if mode_of(edit) != MODE_SELECT:
        raise EditError("只有选取修改可以扩选")
    if edit["status"] not in ACTIVE:
        raise EditError(f"修改 {edit['id']} 状态为 {edit['status']}，不能扩选")
    identities = classify(level, edit)
    for obj_id in ids:
        if identities.get(obj_id) != CONTEXT:
            raise EditError(f"物件 {obj_id} 不是上下文物件，不能加入选取")
    candidate = {**edit, "selected": list(dict.fromkeys(selected_of(edit) + list(ids))), "unlocked": list(dict.fromkeys(edit.get("unlocked", []) + list(ids)))}
    _check_conflicts(level, candidate)
    edit.update(selected=candidate["selected"], unlocked=candidate["unlocked"], status="draft")
    edit["identities"] = classify(level, edit)
    save_edit(level, edit)
    return edit


def set_status(level, edit, status):
    if status not in STATUSES:
        raise EditError(f"未知的修改状态：{status}")
    edit["status"] = status
    save_edit(level, edit)
    return edit


def merge(level, edit, result, work=None, original_level=None, identities=None, id_prefix=None, sources=None):
    """按 result.json 生成候选清单并校验；只读，不写任何文件。"""
    report = Report(level.path, "edit")
    if not check_schema(result, "edit-result.schema.json", report, "edit.result-invalid", "修改结果"):
        return Merge(report)
    merger = _Merger(level, edit, report, work=work, original_level=original_level, identities=identities, id_prefix=id_prefix, sources=sources)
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
    def __init__(self, level, edit, report, work=None, original_level=None, identities=None, id_prefix=None, sources=None):
        self.level = level
        self.original_level = original_level or level
        self.edit = edit
        self.report = report
        self.identities = identities if identities is not None else classify(level, edit)
        self.objects = level.index()
        self.work = os.path.normpath(work or work_dir(level, edit["id"]))
        self.id_prefix = id_prefix or edit["id"]
        self.source_files = dict(sources or {})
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
        settled = {item["id"] for other in list_edits(self.original_level) if other["id"] != self.edit["id"] and other["status"] in ("accepted", "undone") for item in other.get("patch", [])}
        current = self.original_level.index()
        now = {obj_id: entry_hash(obj) for obj_id, obj in current.items()}
        for obj_id in sorted(set(before) | set(now)):
            if before.get(obj_id) == now.get(obj_id):
                continue
            if self.identities.get(obj_id) == EDITABLE:
                self._error("edit.stale", f"可改物件 {obj_id} 在取出后被改动，需要重新取出", obj_id)
                continue
            if obj_id not in settled:
                self._error("edit.outside-changed", f"可改集合之外的物件 {obj_id} 在取出后发生变化", obj_id)
        meshes = self.original_level.mesh_hashes()
        for path, digest in sorted(self.edit["snapshot"]["meshes"].items()):
            if meshes.get(path) != digest:
                self._error("edit.outside-changed", f"网格文件在取出后被改动或删除：{path}", path)

    def check_unlock_requests(self, requests):
        for request in requests:
            obj_id = request["id"]
            if mode_of(self.edit) != MODE_SELECT:
                self._error("edit.result-invalid", f"只有选取修改可以申请扩选：{obj_id}", obj_id)
                continue
            if self.identities.get(obj_id) != CONTEXT:
                self._error("edit.result-invalid", f"申请加入选取的 {obj_id} 不是上下文物件（{IDENTITY_NAMES.get(self.identities.get(obj_id), '区域包之外')}）", obj_id)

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
                self._error(GENERATE_INVALID, f"生成要替换全部可改物件，{obj_id} 没有被删除", obj_id)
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
        entry.pop("oversized", None)  # 已废弃，新写出的条目不再带
        entry.update({key: copy.deepcopy(item[key]) for key in ("mesh", "transform", "nav", "layer") if key in item})
        if "mesh" not in item and "transform" not in item:
            if layer_of(entry) == TERRAIN and layer_of(old) != TERRAIN:
                check_terrain_size(self.level, entry, self.report, item["id"])
            return entry  # 只改 nav / layer：几何没变，不重算也不重查范围
        mesh_file = self.source_files.get(old["mesh"], self.level.resolve(old["mesh"]))
        if "mesh" in item:
            resolved = self._resolve_mesh(item["mesh"], item["id"])
            if resolved is None:
                return None
            mesh_file, entry["mesh"] = resolved
        entry["aabb"] = self._aabb(mesh_file, entry["transform"], item["id"])
        if entry["aabb"] is None:
            return None
        self._check_entry(entry, item["id"])
        return entry

    def _added(self, index, item):
        target = f"add[{index}]"
        entry = {"id": f"o_{self.id_prefix}_{index}"}
        entry.update({key: item[key] for key in ("name", "source") if key in item})
        if "source" in item and item["source"] not in self.sources:
            self._error("id.unknown", f"source 引用了不存在的形体或群落实例：{item['source']}", target)
        resolved = self._resolve_mesh(item["mesh"], target)
        if resolved is None:
            return None
        mesh_file, entry["mesh"] = resolved
        entry.update(transform=copy.deepcopy(item["transform"]), nav=item["nav"], layer=self._layer(item))
        entry["aabb"] = self._aabb(mesh_file, entry["transform"], target)
        if entry["aabb"] is None:
            return None
        self._check_entry(entry, target)
        if kind_of(self.edit) == KIND_GENERATE and mode_of(self.edit) == MODE_CELL and self.level.cell_of(entry) != tuple(self.edit["cell"]):
            self._error(GENERATE_INVALID, f"{target} 的包围盒中心不在本格内，会被算成邻格的物件", target)
        return entry

    def _layer(self, item):
        """新增物件的层：整格生成为地形，结构生成为结构（忽略 agent 写的）；普通修改取 agent 写的，缺省为结构。"""
        if kind_of(self.edit) != KIND_GENERATE:
            return item.get("layer", STRUCTURE)
        return TERRAIN if mode_of(self.edit) == MODE_CELL else STRUCTURE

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
        name = f"{MESH_DIR}/{self.id_prefix}_{stem}"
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

    def _check_entry(self, entry, target):
        allowed = allowed_box(self.level, self.edit)
        if not box_inside(box_of(entry), allowed):
            self._error("edit.out-of-box", f"物件包围盒 {rounded(entry['aabb']['min'])} ~ {rounded(entry['aabb']['max'])} 超出允许范围 {rounded(allowed[0])} ~ {rounded(allowed[1])}", target)
        check_terrain_size(self.level, entry, self.report, target)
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
        raise EditError("合并结果有错误或待处理的扩选申请，不能接受")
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


def check_undo_conflicts(level, edit):
    """撤销可能复原已删除物件，旧选区此时已无法从当前清单推算。"""
    touched = {item["id"] for item in edit["patch"]}
    boxes = [box_of(obj) for item in edit["patch"] for obj in (item["before"], item["after"]) if obj]
    for other in list_edits(level):
        if other["id"] == edit["id"] or other["status"] not in ACTIVE:
            continue
        ranges = _ranges(level, other)
        if not ranges:
            continue
        writes, reads, owned = ranges
        if touched & owned or any(boxes_touch(box, reads) or boxes_touch(box, writes) for box in boxes):
            raise EditError(f"撤销会影响进行中的修改 {other['id']}，请先结束该修改")


def undo(level, edit):
    """撤销：反向应用 patch。之后的修改动过同一批物件时拒绝。网格文件不删除。"""
    if edit["status"] != "accepted":
        raise EditError(f"只能撤销已接受的修改，{edit['id']} 状态为 {edit['status']}")
    check_undo_conflicts(level, edit)
    require_state(level, edit["patch"], "after", "物件 {id} 在 " + edit["id"] + " 之后又被改动，需先撤销之后的修改")
    _apply_patch(level, edit["patch"], "before")
    edit["status"] = "undone"
    save_edit(level, edit)
    return edit
