"""落地几何（区域编辑规范 v0）：level.json 模型、格子、物件身份与数据层规则。不依赖第三方库（结构校验除外）。"""
import hashlib
import json
import math
import os

from . import glb, mathutil
from .model import load_json
from .schema import check_schema

LEVEL_DIR = "level"
LEVEL_FILE = "level.json"
MESH_DIR = "meshes"
EDIT_DIR = "edits"
DEFAULT_CELL_SIZE = [32.0, 32.0, 16.0]
EDIT_DEFAULTS = {"snap": 1.0, "minBox": 4.0, "maxBox": [64.0, 64.0, 32.0], "contextMargin": 8.0, "overflow": 0.0, "generateOverflow": 4.0, "leakRays": 64}
EXEMPT_ROLES = ("hero", "landmark")
EXEMPT_NAV = "vista"
EPSILON = 1e-3
EDITABLE, LOCKED, CONTEXT = "editable", "locked", "context"
MODE_BOX, MODE_PICK, MODE_CELL = "box", "pick", "cell"


def level_path(scene): return os.path.join(scene.dir, LEVEL_DIR, LEVEL_FILE)


def new_level_data(scene, cell_size=None): return {"schemaVersion": 0, "grid": {"origin": list(scene.data["meta"]["bounds"]["min"]), "cellSize": list(cell_size or DEFAULT_CELL_SIZE)}, "objects": []}


def load_level(scene): return Level(scene, load_json(level_path(scene)))


def box_of(obj): return obj["aabb"]["min"], obj["aabb"]["max"]


def expand_box(box, margin): return [value - margin for value in box[0]], [value + margin for value in box[1]]


def boxes_touch(a, b): return mathutil.aabb_gap(a, b) == 0


def box_inside(inner, outer): return mathutil.aabb_inside(inner, expand_box(outer, EPSILON))


def cells_adjacent(a, b): return all(abs(a[i] - b[i]) <= 1 for i in range(3))


def scene_bounds(scene): return scene.data["meta"]["bounds"]["min"], scene.data["meta"]["bounds"]["max"]


def object_aabb(mesh_path, transform_data):
    """网格顶点经物件变换后的精确世界包围盒：([x, y, z], [x, y, z])。GlbError 向上抛出。"""
    transform = mathutil.make_transform(transform_data.get("position"), transform_data.get("rotationDeg"), transform_data.get("scale"))
    return mathutil.aabb_of_points([mathutil.apply(transform, point) for point in glb.load_points(mesh_path)])


def can_be_oversized(scene, obj):
    """3.2 豁免条件：nav 为 vista，或来源形体的 role 为 hero / landmark。"""
    if obj["nav"] == EXEMPT_NAV:
        return True
    form = scene.index("forms").get(obj.get("source"))
    return form is not None and form.get("role") in EXEMPT_ROLES


def valid_sources(scene):
    """可作为 source 的 ID：全部形体 ID 与群落实例 ID。"""
    sources = {form["id"] for form in scene.data.get("forms", [])}
    for colony in scene.data.get("colonies", []):
        sources.update(instance["id"] for instance in scene.instances(colony))
    return sources


def file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def entry_hash(obj): return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def write_json(path, data):
    """原子写入：先写同目录临时文件，再替换目标。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def rounded(values): return [round(value, 3) for value in values]


def _extent(box): return [box[1][i] - box[0][i] for i in range(3)]


class Level:
    def __init__(self, scene, data):
        self.scene = scene
        self.data = data
        self.dir = os.path.join(scene.dir, LEVEL_DIR)
        self.path = os.path.join(self.dir, LEVEL_FILE)

    def resolve(self, relative): return os.path.normpath(os.path.join(self.dir, relative))

    def index(self): return {obj["id"]: obj for obj in self.data["objects"]}

    @property
    def origin(self): return self.data["grid"]["origin"]

    @property
    def cell_size(self): return self.data["grid"]["cellSize"]

    def setting(self, key): return self.data.get("edit", {}).get(key, EDIT_DEFAULTS[key])

    def cell_of(self, obj):
        """物件所属格子：aabb 中心相对原点按格子边长向下取整（3.1）。"""
        center = mathutil.aabb_center(box_of(obj))
        return tuple(math.floor((center[i] - self.origin[i]) / self.cell_size[i]) for i in range(3))

    def cell_box(self, cell):
        low = [self.origin[i] + cell[i] * self.cell_size[i] for i in range(3)]
        return low, [low[i] + self.cell_size[i] for i in range(3)]

    def cells(self):
        """{格子: [物件条目…]}：只含非 oversized 物件，按 cell_of 归属。空格子不出现。"""
        cells = {}
        for obj in self.data["objects"]:
            if not obj.get("oversized"):
                cells.setdefault(self.cell_of(obj), []).append(obj)
        return cells

    def mesh_hashes(self):
        """meshes/ 下全部文件的哈希：{相对 level 目录的 posix 路径: sha256}。"""
        hashes = {}
        for folder, _, names in os.walk(os.path.join(self.dir, MESH_DIR)):
            for name in names:
                path = os.path.join(folder, name)
                hashes[os.path.relpath(path, self.dir).replace(os.sep, "/")] = file_hash(path)
        return hashes

    def save(self): write_json(self.path, self.data)

    def reload(self): self.data = load_json(self.path)


# ---- 修改范围与身份（4.1、4.3、4.5、第 5 节）----
def _edit_box(edit): return edit["box"]["min"], edit["box"]["max"]


def read_box(level, edit): return expand_box(_edit_box(edit), level.setting("contextMargin"))


def _owned(level, edit, obj):
    """按修改方式直接属于可改集合：点选对象、格子归属，或框选完全在内 / 已解锁。"""
    if edit["mode"] == MODE_PICK:
        return obj["id"] == edit.get("picked")
    if edit["mode"] == MODE_BOX and obj["id"] in edit.get("unlocked", []):
        return True
    if obj.get("oversized"):
        return False
    if edit["mode"] == MODE_CELL:
        return level.cell_of(obj) == tuple(edit["cell"])
    return box_inside(box_of(obj), _edit_box(edit))


def classify(level, edit):
    """{物件 ID: EDITABLE / LOCKED / CONTEXT}；区域包之外的物件不出现。"""
    box, context = _edit_box(edit), read_box(level, edit)
    identities = {}
    for obj in level.data["objects"]:
        if _owned(level, edit, obj):
            identities[obj["id"]] = EDITABLE
        elif boxes_touch(box_of(obj), box):
            identities[obj["id"]] = LOCKED
        elif boxes_touch(box_of(obj), context):
            identities[obj["id"]] = CONTEXT
    return identities


def allowed_box(level, edit, before=None):
    """新增或修改后的物件 aabb 必须落在其中（用 box_inside 判定）。before 为被修改物件修改前的条目。"""
    box = _edit_box(edit)
    if edit["mode"] == MODE_PICK:
        return box
    if edit["mode"] == MODE_CELL:
        return expand_box(box, level.setting("generateOverflow"))
    expanded = expand_box(box, level.setting("overflow"))
    if before is None or before["id"] not in edit.get("unlocked", []):
        return expanded
    return mathutil.aabb_union([box_of(before), expanded])


def write_boxes(level, edit):
    """修改可能写入的范围：允许范围，框选时再加上仍存在的已解锁物件各自的允许范围。"""
    boxes = [allowed_box(level, edit)]
    if edit["mode"] != MODE_BOX:
        return boxes
    objects = level.index()
    boxes.extend(allowed_box(level, edit, objects[obj_id]) for obj_id in edit.get("unlocked", []) if obj_id in objects)
    return boxes


# ---- 数据层规则（第 6 节）----
def check_object_size(level, obj, report, target):
    """非豁免物件 aabb 每轴不超过格子边长。"""
    extent = _extent(box_of(obj))
    if obj.get("oversized") or all(extent[i] <= level.cell_size[i] + EPSILON for i in range(3)):
        return
    report.add("E", "level.object-oversize", f"物件尺寸 {rounded(extent)} 超过格子边长 {rounded(level.cell_size)}", target)


def check_object_bounds(level, obj, report, target):
    bounds = scene_bounds(level.scene)
    if box_inside(box_of(obj), bounds):
        return
    report.add("E", "level.outside-bounds", f"物件包围盒 {rounded(obj['aabb']['min'])} ~ {rounded(obj['aabb']['max'])} 超出场景范围 {bounds[0]} ~ {bounds[1]}", target)


def check_object_mesh(level, obj, report, target):
    """网格文件存在且可读，按网格重算的包围盒与 aabb 每个分量相差不超过容差。"""
    path = level.resolve(obj["mesh"])
    if not os.path.isfile(path):
        report.add("E", "level.mesh-missing", f"网格文件不存在：{obj['mesh']}", target)
        return
    try:
        low, high = object_aabb(path, obj["transform"])
    except glb.GlbError as error:
        report.add("E", "level.mesh-missing", f"网格文件无法读取：{error}", target)
        return
    stored = box_of(obj)
    if all(abs(computed - recorded) <= level.scene.tolerance for computed, recorded in zip(low + high, stored[0] + stored[1])):
        return
    report.add("E", "level.aabb-stale", f"按网格算出的包围盒 {rounded(low)} ~ {rounded(high)} 与记录的 aabb {rounded(stored[0])} ~ {rounded(stored[1])} 相差超过容差 {level.scene.tolerance}", target)


def check(scene, report):
    """落地几何的数据层规则，追加到已有报告。"""
    try:
        data = load_json(level_path(scene))
    except (OSError, ValueError) as error:
        report.add("E", "level.schema-invalid", f"无法读取 level.json：{error}")
        return
    if not check_schema(data, "level.schema.json", report, "level.schema-invalid", "落地几何"):
        return
    level = Level(scene, data)
    sources = valid_sources(scene)
    seen = set()
    for obj in data["objects"]:
        obj_id = obj["id"]
        if obj_id in seen:
            report.add("E", "id.duplicate", f"物件 ID 重复：{obj_id}", obj_id)
        seen.add(obj_id)
        if "source" in obj and obj["source"] not in sources:
            report.add("E", "id.unknown", f"物件 source 引用了不存在的形体或群落实例：{obj['source']}", obj_id)
        check_object_mesh(level, obj, report, obj_id)
        check_object_size(level, obj, report, obj_id)
        if obj.get("oversized") and not can_be_oversized(scene, obj):
            report.add("E", "level.oversized-not-allowed", f"oversized 只允许用于来源形体 role 为 {'/'.join(EXEMPT_ROLES)} 或 nav 为 {EXEMPT_NAV} 的物件（source：{obj.get('source') or '无'}，nav：{obj['nav']}）", obj_id)
        check_object_bounds(level, obj, report, obj_id)
