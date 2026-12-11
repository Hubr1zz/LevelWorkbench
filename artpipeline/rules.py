"""数据层规则（规范 4.1）。只有本模块（懒加载）依赖 jsonschema。"""
import math
import os

from . import gates, mathutil
from .model import SURFACES, Scene, has_form_basis, load_json, parts_aabb
from .report import Report

SPEC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "spec")
ID_COLLECTIONS = ("refs", "templates", "forms", "colonies", "water", "cameras", "assumptions", "reviewNotes", "assets")
COLLECTION_NAMES = {"refs": "参考", "templates": "模板", "forms": "形体", "colonies": "群落", "water": "水体", "cameras": "机位", "assumptions": "假设", "reviewNotes": "批注", "assets": "资产", "zones": "可活动分区"}
CAPACITY_FACTOR = 0.9
BOARD_TARGETS = {"form": ("templates", "forms", "colonies"), "paintover": ("cameras",), "asset": ("assets",)}
ASSET_STRUCTURES = ("templates", "forms", "water")
ASSET_ATTACH_TARGETS = ("templates", "forms", "colonies", "water")


def validate_scene(path, gate=None):
    """数据层入口：返回 Report。gate 为 stage1 / stage2 / build 时追加门槛检查。"""
    report = Report(os.path.abspath(path), "data", gate)
    try:
        data = load_json(path)
    except (OSError, ValueError) as error:
        report.add("E", "schema.invalid", f"无法读取场景 JSON：{error}")
        return report
    if not _check_schema(data, "scene.schema.json", report, "schema.invalid", "场景"):
        return report
    scene = Scene(path, data)
    style = _load_style(scene, report)
    _Rules(scene, report).run()
    if gate:
        gates.check(scene, style, gate, report)
    return report


def _check_schema(data, schema_name, report, code, label, target=None):
    from jsonschema import Draft202012Validator
    validator = Draft202012Validator(load_json(os.path.join(SPEC_DIR, schema_name)))
    errors = sorted(validator.iter_errors(data), key=lambda error: list(map(str, error.absolute_path)))
    for error in errors:
        location = "/".join(str(item) for item in error.absolute_path) or "(根)"
        report.add("E", code, f"{label}不符合 {schema_name}：{location}：{error.message}", target)
    return not errors


def _load_style(scene, report):
    """返回风格字典；缺失或无效时报 style.missing 并返回 None。"""
    style_path = scene.resolve(scene.data["meta"]["style"])
    if not os.path.isfile(style_path):
        report.add("E", "style.missing", f"风格文件不存在：{style_path}")
        return None
    try:
        style = load_json(style_path)
    except (OSError, ValueError) as error:
        report.add("E", "style.missing", f"风格文件无法解析：{error}")
        return None
    if not _check_schema(style, "style.schema.json", report, "style.missing", "风格文件"):
        return None
    return style


def subject_box(scene, subject_id, form_boxes, colony_boxes):
    """机位主体的包围盒：形体、群落（实例并集）或水体（静水取承载形体在水面处的薄片，瀑布取溢出点到落点的线段）。"""
    if subject_id in form_boxes:
        return form_boxes[subject_id]
    if subject_id in colony_boxes:
        return colony_boxes[subject_id]
    water = scene.index("water").get(subject_id)
    if water is None:
        return None
    if water["kind"] == "pool":
        host = form_boxes.get(water["host"])
        if host is None:
            return None
        return [host[0][0], host[0][1], water["level"]], [host[1][0], host[1][1], water["level"]]
    lip = water["lip"]
    target = scene.index("water").get(water["to"])
    points = [lip]
    if target and target["kind"] == "pool":
        points.append([lip[0], lip[1], target["level"]])
    return mathutil.aabb_of_points(points)


class _Rules:
    def __init__(self, scene, report):
        self.scene = scene
        self.data = scene.data
        self.report = report
        self.tolerance = scene.tolerance
        self.refs = scene.index("refs")
        self.templates = scene.index("templates")
        self.forms = scene.index("forms")
        self.colonies = scene.index("colonies")
        self.water = scene.index("water")
        self.cameras = scene.index("cameras")
        self.assumptions = scene.index("assumptions")
        self.assets = scene.index("assets")
        self.navigation = self.data.get("navigation")
        self.kinds = {}
        self.form_parts = {form_id: scene.form_parts(form) for form_id, form in self.forms.items()}
        self.form_boxes = {form_id: parts_aabb(parts) for form_id, parts in self.form_parts.items()}
        self.instance_parts = {colony_id: [(instance, scene.instance_parts(colony, instance)) for instance in scene.instances(colony)] for colony_id, colony in self.colonies.items()}
        self.colony_boxes = {colony_id: self._colony_box(items) for colony_id, items in self.instance_parts.items()}

    def _error(self, code, message, target=None): self.report.add("E", code, message, target)

    def _warn(self, code, message, target=None): self.report.add("W", code, message, target)

    @staticmethod
    def _colony_box(items):
        boxes = [parts_aabb(parts) for _, parts in items]
        if not boxes or any(box is None for box in boxes):
            return None
        return mathutil.aabb_union(boxes)

    def run(self):
        self._check_ids()
        self._check_references()
        self._check_assets()
        self._check_refs()
        self._check_provenance()
        self._check_mesh_deferred()
        self._check_terrain()
        self._check_bounds()
        self._check_templates()
        self._check_anchor_cycles()
        self._check_anchors()
        self._check_heights()
        self._check_colonies()
        self._check_water()
        self._check_cameras()
        self._check_navigation()
        self._check_boards()
        self._check_reviews()

    # ---- ID ----
    def _check_ids(self):
        groups = [(key, self.data.get(key, [])) for key in ID_COLLECTIONS]
        groups.append(("zones", (self.navigation or {}).get("zones", [])))
        for key, items in groups:
            for item in items:
                if item["id"] in self.kinds:
                    self._error("id.duplicate", f"ID 重复：{item['id']}（{COLLECTION_NAMES[key]}与{COLLECTION_NAMES[self.kinds[item['id']]]}）", item["id"])
                    continue
                self.kinds[item["id"]] = key
        for template in self.data["templates"]:
            seen = set()
            for part in template["parts"]:
                if part["id"] in seen:
                    self._error("id.duplicate", f"模板 {template['id']} 内部件 ID 重复：{part['id']}", template["id"])
                seen.add(part["id"])

    def _expect(self, value, allowed, where, target):
        if self.kinds.get(value) in allowed:
            return True
        names = "/".join(COLLECTION_NAMES[key] for key in allowed)
        self._error("id.unknown", f"{where}引用了不存在的{names}：{value}", target)
        return False

    def _expect_surface(self, value, where, target):
        """锚定目标为 terrain/bedrock 时，确认对应表面存在（高度场算作有地表）。"""
        if value == "bedrock" or self.data["terrain"]["base"]["kind"] != "none":
            return
        self._error("id.unknown", f"{where}引用了 {value}，但场景没有地表（terrain.base.kind 为 none）", target)

    def _expect_assumption(self, assumption_id, where, target):
        if not self._expect(assumption_id, ("assumptions",), where, target):
            return
        if self.assumptions[assumption_id]["status"] == "rejected":
            self._error("assumption.rejected-in-use", f"{where}引用了已被否决的假设 {assumption_id}", target)

    def _expect_refs(self, item, where):
        for ref_id in item.get("refs", []):
            self._expect(ref_id, ("refs",), where, item["id"])
        if "designFill" in item:
            self._expect_assumption(item["designFill"]["assumption"], f"{where} designFill ", item["id"])

    def _check_references(self):
        for template in self.data["templates"]:
            self._expect_refs(template, f"模板 {template['id']} ")
        for form in self.data["forms"]:
            where = f"形体 {form['id']} "
            if "template" in form:
                self._expect(form["template"], ("templates",), where, form["id"])
            self._expect_refs(form, where)
            anchor_to = form["anchor"]["to"]
            if anchor_to in SURFACES:
                self._expect_surface(anchor_to, f"{where}anchor ", form["id"])
            else:
                self._expect(anchor_to, ("forms",), f"{where}anchor ", form["id"])
        for colony in self.data["colonies"]:
            where = f"群落 {colony['id']} "
            for entry in colony["templates"]:
                self._expect(entry["id"], ("templates",), where, colony["id"])
            self._expect_refs(colony, where)
            self._expect_surface(colony["anchor"]["to"], f"{where}anchor ", colony["id"])
        for water in self.data["water"]:
            where = f"水体 {water['id']} "
            self._expect_refs(water, where)
            if water["kind"] == "pool":
                self._expect(water["host"], ("forms",), f"{where}host ", water["id"])
                continue
            self._expect(water["from"], ("water",), f"{where}from ", water["id"])
            if water["to"] != "void":
                self._expect(water["to"], ("water",), f"{where}to ", water["id"])
        for camera in self.data["cameras"]:
            for subject in camera["subjects"]:
                self._expect(subject, ("forms", "colonies", "water"), f"机位 {camera['id']} subjects ", camera["id"])
        for assumption in self.data["assumptions"]:
            for target in assumption.get("targets", []):
                if target not in self.kinds:
                    self._error("id.unknown", f"假设 {assumption['id']} targets 引用了不存在的 ID：{target}", assumption["id"])
        for note in self.data["reviewNotes"]:
            if "targetId" in note and note["targetId"] not in self.kinds:
                self._error("id.unknown", f"批注 {note['id']} targetId 引用了不存在的 ID：{note['targetId']}", note["id"])
        for dim, entry in (self.data.get("atmosphere") or {}).items():
            for ref_id in entry.get("refs", []):
                self._expect(ref_id, ("refs",), f"atmosphere.{dim} ", None)
            if "assumption" in entry:
                self._expect_assumption(entry["assumption"], f"atmosphere.{dim} ", None)

    # ---- 资产清单 ----
    def _check_assets(self):
        for asset in self.data.get("assets", []):
            where = f"资产 {asset['id']} "
            self._check_asset_origin(asset)
            if asset.get("structureOf", "terrain") != "terrain":
                self._expect(asset["structureOf"], ASSET_STRUCTURES, f"{where}structureOf ", asset["id"])
            for entry in asset.get("appearsIn", []):
                self._expect(entry["camera"], ("cameras",), f"{where}appearsIn ", asset["id"])
            for target in asset.get("attachTo", []):
                self._expect(target, ASSET_ATTACH_TARGETS, f"{where}attachTo ", asset["id"])
            for path in asset.get("designs", []) + asset.get("files", []):
                if not self.scene.exists(path):
                    self._warn("asset.file-missing", f"资产文件不存在：{path}", asset["id"])

    def _check_asset_origin(self, asset):
        if asset["origin"] == "structure" and ("structureOf" not in asset or asset["category"] != "structure"):
            self._error("asset.invalid", "结构资产必须给出 structureOf，且 category 为 structure", asset["id"])
        if asset["origin"] == "analysis" and asset["category"] == "structure":
            self._error("asset.invalid", "分析资产的 category 不能是 structure", asset["id"])

    # ---- 参考与来源 ----
    def _check_refs(self):
        for ref in self.data["refs"]:
            if not self.scene.exists(ref["path"]):
                self._warn("ref.file-missing", f"参考图文件不存在：{ref['path']}（该参考暂不算数）", ref["id"])
            if ref["kind"] == "ai_generated" and ref["trust"] not in ("mood", "approved"):
                self._error("ref.ai-not-mood", f"AI 生成的参考 trust 只能是 mood 或 approved（经用户确认），当前为 {ref['trust']}", ref["id"])
            if ref["trust"] != "approved":
                continue
            if ref["kind"] != "ai_generated":
                self._error("ref.approved-not-ai", f"approved 只用于经用户确认的 AI 生成图，当前 kind 为 {ref['kind']}；用户自己的图请用 canon 或 secondary", ref["id"])
            if "approval" not in ref:
                self._error("ref.approval-missing", "trust 为 approved 但缺少确认记录 approval（by、date）", ref["id"])

    def _check_provenance(self):
        for item in self.data["forms"] + self.data["colonies"]:
            known = [self.refs[ref_id] for ref_id in item.get("refs", []) if ref_id in self.refs]
            if known and all(ref["trust"] == "mood" for ref in known):
                self._warn("ref.mood-as-form-basis", "只引用了 mood 参考，mood 不能作为形体依据", item["id"])
            if has_form_basis(item, self.refs) or "designFill" in item:
                continue
            self._error("provenance.missing", "既没有形体依据参考（dims 含 form、trust 非 mood），也没有 designFill", item["id"])

    def _check_mesh_deferred(self):
        for form_id, parts in self.form_parts.items():
            if any(part.proxy["kind"] == "mesh" for part in parts):
                self.report.add("I", "form.mesh-deferred", "含网格代理，包围盒相关检查交给几何层", form_id)
        for colony in self.data["colonies"]:
            uses_mesh = any(part["proxy"]["kind"] == "mesh" for entry in colony["templates"] for part in self.templates.get(entry["id"], {}).get("parts", []))
            if uses_mesh:
                self.report.add("I", "form.mesh-deferred", "群落模板含网格代理，包围盒相关检查交给几何层", colony["id"])

    # ---- 地形 ----
    def _check_terrain(self):
        base = self.data["terrain"]["base"]
        status = self.scene.heightfield_status
        if status is None:
            return
        if status == "missing":
            self._warn("terrain.heightmap-missing", f"高度图文件不存在：{base['image']}（锚定到 terrain 的检查与群落展开跳过）")
        elif status != "ok":
            self._error("terrain.heightmap-invalid", f"高度图 {base['image']} 无效：{status}")
        origin, size, height_range = base["origin"], base["size"], base["heightRange"]
        box = ([origin[0], origin[1], height_range[0]], [origin[0] + size[0], origin[1] + size[1], height_range[1]])
        bounds = self.data["meta"]["bounds"]
        if not mathutil.aabb_inside(box, (bounds["min"], bounds["max"])):
            self._error("bounds.outside", "高度场覆盖矩形或 heightRange 超出 meta.bounds")

    # ---- 几何（包围盒） ----
    def _check_bounds(self):
        bounds = self.data["meta"]["bounds"]
        limits = (bounds["min"], bounds["max"])
        for form_id, box in self.form_boxes.items():
            if box is not None and not mathutil.aabb_inside(box, limits):
                self._error("bounds.outside", "形体包围盒超出 meta.bounds", form_id)
        for items in self.instance_parts.values():
            for instance, parts in items:
                box = parts_aabb(parts)
                if box is not None and not mathutil.aabb_inside(box, limits):
                    self._error("bounds.outside", "群落实例包围盒超出 meta.bounds", instance["id"])
        for camera in self.data["cameras"]:
            if not mathutil.point_in_aabb(camera["position"], limits):
                self._error("bounds.outside", "机位位置超出 meta.bounds", camera["id"])
        for water in self.data["water"]:
            if water["kind"] == "fall" and not mathutil.point_in_aabb(water["lip"], limits):
                self._error("bounds.outside", "溢出点 lip 超出 meta.bounds", water["id"])
        spawn = (self.navigation or {}).get("spawn")
        if spawn is not None and not mathutil.point_in_aabb(spawn, limits):
            self._error("bounds.outside", "出生点超出 meta.bounds")

    def _check_templates(self):
        for template in self.data["templates"]:
            boxes = []
            for part in template["parts"]:
                local = mathutil.primitive_local_aabb(part["proxy"])
                box = None if local is None else mathutil.transform_aabb(local, mathutil.make_transform(part.get("position"), part.get("rotationDeg")))
                earlier = [other for other in boxes if other is not None]
                boxes.append(box)
                if box is None or not earlier:
                    continue
                gap = min(mathutil.aabb_gap(box, other) for other in earlier)
                if gap > self.tolerance:
                    self._error("template.part-detached", f"部件 {part['id']} 与此前所有部件都不接触（最小间隙 {gap:.2f} 米）", template["id"])

    def _check_anchor_cycles(self):
        reported = set()
        for form_id in self.forms:
            path = []
            current = form_id
            while current in self.forms and current not in path:
                path.append(current)
                current = self.forms[current]["anchor"]["to"]
            if current not in path:
                continue
            cycle = path[path.index(current):]
            if frozenset(cycle) in reported:
                continue
            reported.add(frozenset(cycle))
            self._error("anchor.cycle", "锚定链成环：" + " → ".join(cycle + [cycle[0]]), cycle[0])

    def _check_anchors(self):
        for form_id, form in self.forms.items():
            box = self.form_boxes[form_id]
            if box is None:
                continue
            anchor_to, mode = form["anchor"]["to"], form["anchor"]["mode"]
            if anchor_to in SURFACES:
                self._check_surface_anchor(form_id, box, anchor_to, mode, form["transform"]["position"])
                continue
            target_box = self.form_boxes.get(anchor_to)
            if target_box is not None:
                self._check_form_anchor(form_id, box, anchor_to, target_box, mode)

    def _check_surface_anchor(self, form_id, box, surface, mode, position):
        """目标标高：岩床与水平地面取常数标高，高度场取形体原点平面坐标处的采样高度。"""
        if not self.scene.surface_available(surface):
            return
        elevation = self.scene.surface_height(surface, position[0], position[1])
        if elevation is None:
            self._error("anchor.floating", f"原点 ({position[0]}, {position[1]}) 在高度场覆盖范围外", form_id)
            return
        bottom, top = box[0][2], box[1][2]
        tolerance = self.tolerance
        if bottom > elevation + tolerance or top < elevation - tolerance:
            gap = max(bottom - elevation, elevation - top)
            self._error("anchor.floating", f"与锚定目标 {surface}（标高 {elevation:g}）之间留缝 {gap:.2f} 米", form_id)
        elif mode == "rest" and bottom < elevation - tolerance:
            self._error("anchor.mode-mismatch", f"rest 要求底部贴合 {surface}，实际穿插 {elevation - bottom:.2f} 米", form_id)
        elif mode == "hang" and top > elevation + tolerance:
            self._error("anchor.mode-mismatch", f"hang 要求顶部挂接在 {surface} 上，实际顶部高出 {top - elevation:.2f} 米", form_id)

    def _check_form_anchor(self, form_id, box, target_id, target_box, mode):
        gap = mathutil.aabb_gap(box, target_box)
        if gap > self.tolerance:
            self._error("anchor.floating", f"与锚定目标 {target_id} 之间留缝 {gap:.2f} 米（包围盒）", form_id)
        elif mode == "rest" and abs(box[0][2] - target_box[1][2]) > self.tolerance:
            self._error("anchor.mode-mismatch", f"rest 要求最低点贴合 {target_id} 顶面，高差 {box[0][2] - target_box[1][2]:.2f} 米", form_id)
        elif mode == "embed" and box[0][2] >= target_box[1][2]:
            self._error("anchor.mode-mismatch", f"embed 要求最低点在 {target_id} 表面下方或与其相交", form_id)
        elif mode == "hang" and box[1][2] > target_box[1][2] + self.tolerance:
            self._error("anchor.mode-mismatch", f"hang 要求顶部挂接在 {target_id} 上，实际顶部高出目标", form_id)

    def _check_heights(self):
        for form_id, form in self.forms.items():
            box = self.form_boxes[form_id]
            if box is None:
                continue
            height = box[1][2] - box[0][2]
            if "expectedHeight" in form:
                self._check_height(height, form["expectedHeight"], "形体 expectedHeight", form_id)
            template = self.templates.get(form.get("template"))
            if template and "expectedHeight" in template:
                scale = form["transform"].get("scale", 1)
                scale_z = scale if isinstance(scale, (int, float)) else scale[2]
                self._check_height(height, [value * scale_z for value in template["expectedHeight"]], f"模板 {template['id']} expectedHeight × 缩放", form_id)
        for colony_id, items in self.instance_parts.items():
            reported = set()
            for instance, parts in items:
                template = self.templates.get(instance["templateId"])
                box = parts_aabb(parts)
                if template is None or "expectedHeight" not in template or box is None or template["id"] in reported:
                    continue
                expected = [value * instance["scale"] for value in template["expectedHeight"]]
                if self._check_height(box[1][2] - box[0][2], expected, f"模板 {template['id']} expectedHeight × 缩放", instance["id"]):
                    continue
                reported.add(template["id"])

    def _check_height(self, height, expected, label, target):
        if expected[0] <= height <= expected[1]:
            return True
        self._error("form.height-out-of-range", f"世界高度 {height:.2f} 米不在{label} [{expected[0]:.2f}, {expected[1]:.2f}] 内", target)
        return False

    def _check_colonies(self):
        for colony_id, colony in self.colonies.items():
            area = mathutil.polygon_area(colony["region"])
            capacity = area / (math.pi * (colony["minSpacing"] / 2) ** 2) * CAPACITY_FACTOR
            if colony["count"] > capacity:
                self._error("colony.infeasible", f"count {colony['count']} 超过区域容量 {capacity:.1f}（面积 {area:.0f} 平方米，minSpacing {colony['minSpacing']}）", colony_id)
            placed = len(self.instance_parts[colony_id])
            if self.scene.surface_available(colony["anchor"]["to"]) and placed < colony["count"]:
                self._error("colony.shortfall", f"按展开算法只放下 {placed}/{colony['count']} 个实例", colony_id)

    def _check_water(self):
        for water in self.data["water"]:
            if water["kind"] == "pool":
                box = self.form_boxes.get(water["host"])
                if box is not None and not box[0][2] <= water["level"] <= box[1][2]:
                    self._error("water.level-outside-host", f"水面 {water['level']} 不在承载形体 {water['host']} 的高度范围 [{box[0][2]:.2f}, {box[1][2]:.2f}] 内", water["id"])
                continue
            source = self.water.get(water["from"])
            if source is None:
                continue
            if source["kind"] != "pool":
                self._error("water.fall-source-not-pool", f"from {water['from']} 不是 pool", water["id"])
                continue
            target = self.water.get(water["to"])
            if target is None or target["kind"] != "pool":
                continue
            if source["level"] <= target["level"]:
                self._error("water.fall-uphill", f"源水面 {source['level']} 不高于目标水面 {target['level']}", water["id"])

    def _check_cameras(self):
        cameras = self.data["cameras"]
        if len(cameras) < gates.MIN_CAMERAS:
            self._warn("camera.too-few", f"只有 {len(cameras)} 个机位，建议至少 {gates.MIN_CAMERAS} 个")
        all_parts = [part for parts in self.form_parts.values() for part in parts]
        all_parts += [part for items in self.instance_parts.values() for _, parts in items for part in parts]
        for camera in cameras:
            for subject in camera["subjects"]:
                box = subject_box(self.scene, subject, self.form_boxes, self.colony_boxes)
                if box is None:
                    continue
                points = [mathutil.aabb_center(box)] + mathutil.aabb_corners(box)
                if not any(mathutil.in_frustum(point, camera["position"], camera["target"], camera["fovDeg"], self.scene.aspect) for point in points):
                    self._error("camera.subject-out-of-frame", f"主体 {subject} 的包围盒中心和 8 个角都不在视锥内", camera["id"])
            inside = next((part for part in all_parts if part.aabb is not None and mathutil.point_in_aabb(camera["position"], part.aabb)), None)
            if inside is not None:
                self._warn("camera.inside-part", f"机位落在 {inside.owner} 的部件 {inside.part_id} 包围盒内", camera["id"])

    # ---- 可活动区域与看板 ----
    def _check_navigation(self):
        if self.navigation is None and self.data["meta"]["purpose"] == "playable":
            self._error("nav.missing", "purpose 为 playable，但没有 navigation")

    def _board_names(self):
        """boards/ 下含 board.json 的目录名（按名称排序）。"""
        boards_dir = self.scene.resolve("boards")
        if not os.path.isdir(boards_dir):
            return []
        return [name for name in sorted(os.listdir(boards_dir)) if os.path.isfile(os.path.join(boards_dir, name, "board.json"))]

    def _check_boards(self):
        names = self._board_names()
        for name in names:
            self._check_board(name, self.scene.resolve(os.path.join("boards", name, "board.json")))
        for ref in self.data["refs"]:
            origin = ref.get("origin")
            if origin and origin["board"] not in names:
                self._error("id.unknown", f"参考 origin 引用了不存在的看板：{origin['board']}", ref["id"])

    def _check_board(self, name, path):
        try:
            board = load_json(path)
        except (OSError, ValueError) as error:
            self._error("board.invalid", f"看板 JSON 无法读取：{error}", name)
            return
        if not _check_schema(board, "board.schema.json", self.report, "board.invalid", "看板", name):
            return
        where = f"看板 {name} "
        if board["id"] != name:
            self._error("board.invalid", f"看板 id {board['id']} 与所在目录名 {name} 不符", name)
        allowed = BOARD_TARGETS.get(board["kind"])
        if allowed and "target" not in board:
            self._error("board.invalid", f"{board['kind']} 看板必须给出 target", name)
        if not allowed and "target" in board:
            self._error("board.invalid", f"{board['kind']} 看板不得有 target", name)
        if allowed and "target" in board:
            self._expect(board["target"], allowed, f"{where}target ", name)
        base_cameras = board["brief"].get("baseCameras")
        if base_cameras is not None and board["kind"] != "mood":
            self._error("board.invalid", f"brief.baseCameras 只用于 mood 看板，当前为 {board['kind']}", name)
        for camera_id in base_cameras or []:
            self._expect(camera_id, ("cameras",), f"{where}brief.baseCameras ", name)
        if board["kind"] == "paintover":
            self._check_paintover_confirmed(board, name)
            return
        if board["kind"] == "asset":
            self._check_asset_confirmed(board, name)
            return
        for entry in board["confirmed"]:
            if "refId" not in entry:
                self._error("board.invalid", f"已确认的 {entry['path']} 缺 refId", name)
                continue
            ref = self.refs.get(entry["refId"])
            if ref is None:
                self._error("board.unregistered", f"已确认的 {entry['path']} 未登记：场景 refs 中没有 {entry['refId']}", name)
                continue
            if os.path.normpath(ref["path"]) != os.path.normpath(entry["path"]):
                self._error("board.unregistered", f"已确认的 {entry['path']} 与参考 {entry['refId']} 的 path（{ref['path']}）不同", name)

    def _check_paintover_confirmed(self, board, name):
        """paintover 看板的已确认条目必须就是目标机位当前的 stage2Paintover。"""
        target = board.get("target")
        paintover = self.cameras.get(target, {}).get("stage2Paintover")
        for entry in board["confirmed"]:
            if paintover is None or os.path.normpath(paintover) != os.path.normpath(entry["path"]):
                self._error("board.unregistered", f"已确认的 paintover {entry['path']} 未写入机位 {target} 的 stage2Paintover", name)

    def _check_asset_confirmed(self, board, name):
        """asset 看板的已确认条目必须在目标资产的 designs 中。"""
        target = board.get("target")
        designs = {os.path.normpath(path) for path in self.assets.get(target, {}).get("designs", [])}
        for entry in board["confirmed"]:
            if os.path.normpath(entry["path"]) not in designs:
                self._error("board.unregistered", f"已确认的设定图 {entry['path']} 不在资产 {target} 的 designs 中", name)

    def _check_reviews(self):
        for note in self.data["reviewNotes"]:
            if note["status"] == "open":
                self._warn("review.open", f"未关闭的批注（{note['stage']}）：{note['text']}", note["id"])
