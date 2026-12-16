"""区域修改的几何层检查（区域编辑规范第 6 节的悬空、6.1、6.2），在 Blender 中运行：

blender -b --factory-startup --python tools/level_geometry.py -- <input.json> [--json <report.json>]

input.json 由 artpipeline.region.check_data 生成。网格用 artpipeline.glb 读出三角形直接建 BVH，不经导入器；可活动区域判定复用 artpipeline.navigation。
"""
import argparse
import math
import os
import sys

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(TOOLS_DIR), TOOLS_DIR]

from mathutils import Vector  # noqa: E402

from artpipeline import glb, mathutil, navigation  # noqa: E402
from artpipeline.level import expand_box  # noqa: E402
from artpipeline.model import load_json, load_scene  # noqa: E402
from artpipeline.navigation import TERRAIN, UNREACHABLE, WALKABLE  # noqa: E402
from artpipeline.report import Report  # noqa: E402
from blender_build import NAV_COLLIDERS, NavCaster, Owner, SceneBuild, combined_bvh  # noqa: E402

EYE_RATIO = 0.9
VISTA = "vista"
EXAMPLES = 3
MARK_LIMIT = 20  # 每条告警最多带多少个位置标记
GOLDEN_ANGLE = math.pi * (3 - math.sqrt(5))


def _directions(count):
    """斐波那契球面上 count 个均匀分布的单位向量。"""
    directions = []
    for k in range(count):
        z = 1 - 2 * (k + 0.5) / count
        radius = math.sqrt(1 - z * z)
        directions.append(Vector((radius * math.cos(k * GOLDEN_ANGLE), radius * math.sin(k * GOLDEN_ANGLE), z)))
    return directions


def _point(values): return "(" + ", ".join(f"{value:.2f}" for value in values) + ")"


def _mark(at, to=None):
    """位置标记：at 为位置，to 为方向（漏洞用），坐标取 3 位小数。"""
    mark = {"at": [round(value, 3) for value in at]}
    if to is not None:
        mark["to"] = [round(value, 3) for value in to]
    return mark


def _hits(bvh, origin, direction, distance): return bvh is not None and bvh.ray_cast(origin, direction, distance)[0] is not None


def _enclosed(bvh, eye, directions, distance):
    """眼点处在封闭的空腔里：每个方向都有命中，且多数方向先打到的是正面（多数是背面说明眼点埋在实体里）。"""
    if bvh is None:
        return False
    back = 0
    for direction in directions:
        location, normal, _, _ = bvh.ray_cast(eye, direction, distance)
        if location is None:
            return False
        back += normal.dot(direction) > 0
    return back * 2 <= len(directions)


def _touching(a, b, tolerance):
    """两个 owner 接触：包围盒间隙不超过容差，且网格相交或任一方有顶点到另一方的距离不超过容差。"""
    if a.bvh is None or b.bvh is None or mathutil.aabb_gap(a.box, b.box) > tolerance:
        return False
    if a.bvh.overlap(b.bvh):
        return True
    return any(b.bvh.find_nearest(vert, tolerance)[0] is not None for vert in a.verts) or any(a.bvh.find_nearest(vert, tolerance)[0] is not None for vert in b.verts)


class _State:
    """修改前或修改后的关卡：owners（物件 ID → Owner）、不含远景（vista）的全局 BVH、碰撞体投射器与 owner_info。"""

    def __init__(self, owners, terrain, bounds):
        self.owners = owners
        self.solids = list(owners.values()) + ([terrain] if terrain is not None else [])
        self.bvh = combined_bvh([owner for owner in self.solids if owner.nav != VISTA])[0]  # 视线打到远景等于看到了场景之外
        self.caster = NavCaster(*combined_bvh([owner for owner in self.solids if owner.nav in NAV_COLLIDERS]), bounds)
        self.owner_info = {owner.id: (owner.group, owner.nav) for owner in owners.values()}
        self.owner_info[TERRAIN] = (TERRAIN, "auto")


class _Check:
    def __init__(self, scene, data, report):
        self.scene = scene
        self.data = data
        self.report = report
        self.tolerance = scene.tolerance
        self.allowed = data["allowed"]["min"], data["allowed"]["max"]
        self.kinds = {item["id"]: item["kind"] for item in data["patch"]}
        self.meshes = {}
        self.before = None
        self.after = None

    def _warn(self, code, message, target=None, points=None): self.report.add("W", code, message, target or self.data["editId"], points=points)

    # ---- 搭建 ----
    def _mesh(self, path):
        """glb.load_mesh 的结果，按路径缓存；读不出时缓存 GlbError。"""
        if path not in self.meshes:
            try:
                self.meshes[path] = glb.load_mesh(path)
            except glb.GlbError as error:
                self.meshes[path] = error
        return self.meshes[path]

    def _owner(self, entry):
        """物件的世界空间 Owner；网格读不出时报错并返回 None。"""
        mesh = self._mesh(entry["mesh"])
        if isinstance(mesh, glb.GlbError):
            self.report.add("E", "edit.result-invalid", f"网格无法读取：{mesh}", entry["id"])
            return None
        points, triangles = mesh
        transform = mathutil.make_transform(entry["transform"].get("position"), entry["transform"].get("rotationDeg"), entry["transform"].get("scale"))
        owner = Owner(entry["id"], entry["source"].split("#")[0] if "source" in entry else entry["id"], entry["nav"])
        owner.add([mathutil.apply(transform, point) for point in points], triangles, None)
        owner.finalize()
        return owner

    def _state(self, shared, entries, terrain):
        owners = dict(shared)
        owners.update((entry["id"], self._owner(entry)) for entry in entries if entry["id"] in self.kinds)
        return _State({owner_id: owner for owner_id, owner in owners.items() if owner is not None}, terrain, self.scene.data["meta"]["bounds"])

    def build(self):
        """前后两个状态；未出现在 patch 中的物件共用同一个 Owner，地形两边共用。"""
        build = SceneBuild(self.scene)
        build.build_terrain()
        if build.terrain is not None:
            build.terrain.finalize()
        shared = {entry["id"]: self._owner(entry) for entry in self.data["before"] if entry["id"] not in self.kinds}
        self.before = self._state(shared, self.data["before"], build.terrain)
        self.after = self._state(shared, self.data["after"], build.terrain)

    # ---- 检查 ----
    def run(self):
        self._check_detached()
        self._check_navigation()

    def _touches_any(self, state, owner): return any(other is not owner and _touching(owner, other, self.tolerance) for other in state.solids)

    def _check_detached(self):
        for obj_id, kind in self.kinds.items():
            owner = self.after.owners.get(obj_id)
            if kind == "remove" or owner is None or self._touches_any(self.after, owner):
                continue
            self._warn("edit.object-detached", f"{'新增' if kind == 'add' else '修改后'}的物件与其他物件、地形都不接触", obj_id)
        reported = set()
        for obj_id, kind in self.kinds.items():
            removed = self.before.owners.get(obj_id)
            if kind == "add" or removed is None:
                continue
            for other_id, other in self.after.owners.items():
                if other_id in self.kinds or other_id in reported or not _touching(other, removed, self.tolerance) or self._touches_any(self.after, other):
                    continue
                reported.add(other_id)
                self._warn("edit.object-detached", f"修改前与 {obj_id} 接触，修改后不再接触任何物件", other_id)

    def _check_navigation(self):
        if "characterHeight" not in self.scene.data["meta"].get("scale", {}):
            self.report.add("I", "edit.nav-skipped", "场景没有角色身高，跳过可达性与漏洞检查", self.data["editId"])
            return
        mode = "reach" if "spawn" in self.scene.data.get("navigation", {}) else "stand"
        before, after = (navigation.analyze(self.scene, state.caster, state.owner_info, mode) for state in (self.before, self.after))
        if before.spawn_ok is True and after.spawn_ok is False:
            self._warn("geo.spawn-not-standable", "修改后出生点正下方没有可站立候选（修改前有）", points=[_mark(self.scene.data["navigation"]["spawn"])])
        if mode == "reach" and before.spawn_ok and after.spawn_ok:
            self._check_regressed(before, after)
        for obj_id, kind in self.kinds.items():
            owner = self.after.owners.get(obj_id)
            if kind == "remove" or owner is None or owner.nav != "walkable":
                continue
            standable, reached = after.owner_tally(obj_id)
            if standable == 0:
                self._warn("geo.walkable-not-standable", "声明为 walkable，但没有任何可站立格（坡度超过上限、头顶净空不足或面积太小）", obj_id)
            elif mode == "reach" and after.spawn_ok and reached == 0:
                self._warn("geo.walkable-unreached", f"有 {standable} 个可站立候选，但从出生点一个也到不了", obj_id)
        self._check_leaks(after)

    def _check_regressed(self, before, after):
        """6.2：修改前可达、允许范围之外的候选，修改后同一格同一高度（容差内）也要可达。"""
        reachable = {}
        for cell, z, category in zip(after.cells, after.zs, after.categories):
            if category == WALKABLE:
                reachable.setdefault(cell, []).append(z)
        inside = expand_box(self.allowed, self.tolerance)  # 贴着允许范围表面的点算在范围内
        lost = []
        for cell, z, category in zip(before.cells, before.zs, before.categories):
            point = (*before.grid.center(*cell), z)
            if category != WALKABLE or mathutil.point_in_aabb(point, inside) or any(abs(other - z) <= self.tolerance for other in reachable.get(cell, ())):
                continue
            lost.append(point)
        if lost:
            self._warn("edit.nav-regressed", f"修改前可达的 {len(lost)} 个可站立点（允许范围之外）修改后不再可达，例如 {'、'.join(map(_point, lost[:EXAMPLES]))}", points=[_mark(point) for point in lost[:MARK_LIMIT]])

    def _check_leaks(self, after):
        """6.1：允许范围外扩 margin 内修改后的可站立候选，从眼高向均匀方向发射射线；修改前全部被挡住、修改后有射线射出场景的记为新增漏洞。

        修改前就有射线射出的开放空间不算：深渊、室外里任何拆除都会多出几条射出的视线，没有判断价值。
        修改前眼点埋在实体里的也不算：那是拆掉实体后新露出的站立点，不是原有空间漏了。
        """
        area = expand_box(self.allowed, self.data["margin"])
        height = navigation.Character(self.scene).height
        bounds = self.scene.data["meta"]["bounds"]
        distance = mathutil.length(mathutil.sub(bounds["max"], bounds["min"]))
        directions = _directions(self.data["leakRays"])
        leaks = []
        for cell, z, category in zip(after.cells, after.zs, after.categories):
            point = (*after.grid.center(*cell), z)
            if category not in (WALKABLE, UNREACHABLE) or not mathutil.point_in_aabb(point, area):
                continue
            eye = Vector((point[0], point[1], z + EYE_RATIO * height))
            if not _enclosed(self.before.bvh, eye, directions, distance):
                continue
            opened = [direction for direction in directions if not _hits(self.after.bvh, eye, direction, distance)]
            if opened:
                leaks.append((point, eye, opened))
        if not leaks:
            return
        examples = "、".join(f"{_point(point)} 朝 {_point(opened[0])}" for point, _, opened in leaks[:EXAMPLES])
        marks = [_mark(eye, opened[0]) for _, eye, opened in leaks[:MARK_LIMIT]]
        self._warn("edit.leak-new", f"{len(leaks)} 个采样点出现新增漏洞（共 {sum(len(opened) for _, _, opened in leaks)} 个方向）：这些点修改前四周全被挡住，修改后能一直看到场景之外，例如 {examples}", points=marks)


def _arguments():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser(prog="level_geometry.py", description="区域修改的几何层检查（Blender 内运行）")
    parser.add_argument("input", help="artpipeline.region.check_data 生成的 JSON")
    parser.add_argument("--json", dest="json_path", help="把报告写入该 JSON 文件")
    return parser.parse_args(argv)


def main():
    args = _arguments()
    data = load_json(args.input)
    report = Report(data["level"], "edit")
    check = _Check(load_scene(data["scene"]), data, report)
    check.build()
    check.run()
    report.print_text()
    if args.json_path:
        with open(args.json_path, "w", encoding="utf-8") as handle:
            handle.write(report.to_json())
    return report.exit_code()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
