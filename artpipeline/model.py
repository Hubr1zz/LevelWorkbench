"""场景加载与世界部件构建。不依赖第三方库，Blender 内可直接导入。"""
import functools
import json
import os
from dataclasses import dataclass

from . import mathutil
from .expand import expand_colony
from .heightfield import HeightmapError, load_heightfield

SURFACES = ("terrain", "bedrock")


@dataclass
class Part:
    owner: str        # 形体 ID，或群落实例 ID（<colonyId>#<n>）
    group: str        # 形体 ID，或群落 ID
    part_id: str
    proxy: dict
    transform: tuple  # (linear, translation)

    @property
    def aabb(self):
        local = mathutil.primitive_local_aabb(self.proxy)
        if local is None:
            return None
        return mathutil.transform_aabb(local, self.transform)


class Scene:
    def __init__(self, path, data):
        self.path = os.path.abspath(path)
        self.dir = os.path.dirname(self.path)
        self.data = data
        self._instances = {}

    def resolve(self, relative): return os.path.normpath(os.path.join(self.dir, relative))

    def exists(self, relative): return bool(relative) and os.path.isfile(self.resolve(relative))

    def index(self, key): return {item["id"]: item for item in self.data.get(key, [])}

    @property
    def tolerance(self): return self.data["meta"].get("tolerance", 0.1)

    @property
    def aspect(self): return self.data["meta"].get("render", {}).get("aspect", 1.7778)

    @functools.cached_property
    def _heightfield_state(self):
        base = self.data["terrain"]["base"]
        if base["kind"] != "heightfield":
            return None, None
        if not self.exists(base["image"]):
            return None, "missing"
        try:
            return load_heightfield(self.resolve(base["image"]), base), "ok"
        except HeightmapError as error:
            return None, str(error)

    @property
    def heightfield(self):
        """高度场地表（缓存）；非高度场、文件缺失或无效时为 None。"""
        return self._heightfield_state[0]

    @property
    def heightfield_status(self):
        """非高度场为 None；否则为 `ok`、`missing` 或解码错误信息。"""
        return self._heightfield_state[1]

    def elevation(self, surface):
        """常数标高表面（`bedrock`、`plane` 地面）的标高；无地表或高度场返回 None。"""
        terrain = self.data["terrain"]
        if surface == "bedrock":
            return terrain["bedrock"]
        if surface == "terrain" and terrain["base"]["kind"] == "plane":
            return terrain["base"]["elevation"]
        return None

    def surface_available(self, surface):
        """表面是否可用于锚定：岩床、水平地面或已加载的高度场。"""
        return self.elevation(surface) is not None or (surface == "terrain" and self.heightfield is not None)

    def surface_height(self, surface, x, y):
        """表面在平面坐标处的高度；没有表面（无地表、高度场未加载或在覆盖矩形外）时返回 None。"""
        if surface == "terrain" and self.heightfield is not None:
            return self.heightfield.height_at(x, y)
        return self.elevation(surface)

    def instances(self, colony):
        """群落展开结果（缓存）。锚定表面不可用时返回空列表。"""
        if colony["id"] in self._instances:
            return self._instances[colony["id"]]
        anchor_to = colony["anchor"]["to"]
        result = []
        if self.surface_available(anchor_to):
            result = expand_colony(colony, lambda x, y: self.surface_height(anchor_to, x, y))
        self._instances[colony["id"]] = result
        return result

    def form_parts(self, form):
        transform_data = form.get("transform", {})
        form_transform = mathutil.make_transform(transform_data.get("position"), transform_data.get("rotationDeg"), transform_data.get("scale"))
        if "proxy" in form:
            return [Part(form["id"], form["id"], form["id"], form["proxy"], form_transform)]
        template = self.index("templates").get(form.get("template"))
        if template is None:
            return []
        return _template_parts(template, form_transform, form["id"], form["id"])

    def instance_parts(self, colony, instance):
        template = self.index("templates").get(instance["templateId"])
        if template is None:
            return []
        instance_transform = mathutil.make_transform(instance["position"], [0, 0, instance["rotZ"]], instance["scale"])
        return _template_parts(template, instance_transform, instance["id"], colony["id"])

    def world_parts(self):
        parts = []
        for form in self.data.get("forms", []):
            parts.extend(self.form_parts(form))
        for colony in self.data.get("colonies", []):
            for instance in self.instances(colony):
                parts.extend(self.instance_parts(colony, instance))
        return parts


def _template_parts(template, parent_transform, owner, group):
    parts = []
    for part in template["parts"]:
        local = mathutil.make_transform(part.get("position"), part.get("rotationDeg"))
        parts.append(Part(owner, group, part["id"], part["proxy"], mathutil.compose(parent_transform, local)))
    return parts


def parts_aabb(parts):
    """部件并集包围盒；含网格代理或为空时返回 None。"""
    boxes = [part.aabb for part in parts]
    if not boxes or any(box is None for box in boxes):
        return None
    return mathutil.aabb_union(boxes)


def has_form_basis(item, refs, require_file=None):
    """是否有形体依据：dims 含 form、trust 非 mood 的参考。require_file 给定时还要求文件存在。"""
    for ref_id in item.get("refs", []):
        ref = refs.get(ref_id)
        if ref is None or "form" not in ref["dims"] or ref["trust"] == "mood":
            continue
        if require_file is None or require_file(ref["path"]):
            return True
    return False


def load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def load_scene(path): return Scene(path, load_json(path))
