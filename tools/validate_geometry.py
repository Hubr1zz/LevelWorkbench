"""几何层校验（规范 5.2），在 Blender 中运行：

blender -b --factory-startup --python tools/validate_geometry.py -- <scene.json> [--json <report.json>]

搭建复用 tools/blender_build.py，可活动区域判定复用 artpipeline.navigation。
"""
import argparse
import math
import os
import sys

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(TOOLS_DIR), TOOLS_DIR]

from mathutils import Vector  # noqa: E402

from artpipeline import mathutil, navigation  # noqa: E402
from artpipeline.model import SURFACES, load_scene  # noqa: E402
from artpipeline.report import Report  # noqa: E402
from blender_build import SceneBuild  # noqa: E402

MAX_SAMPLES = 64
SAMPLE_OFFSET = 0.05
DEFAULT_MIN_VISIBLE = 0.1
DOWN = Vector((0.0, 0.0, -1.0))


class _Geometry:
    def __init__(self, scene, report):
        self.scene = scene
        self.data = scene.data
        self.report = report
        self.tolerance = scene.tolerance
        self.build_result = None
        self.owners = {}
        self.failed = set()
        self.terrain = None

    # ---- 搭建 ----
    def build(self):
        self.build_result = SceneBuild(self.scene).build()
        self.owners = self.build_result.owners
        self.failed = self.build_result.failed
        self.terrain = self.build_result.terrain
        for owner_id, message in self.build_result.load_errors:
            self.report.add("E", "geo.mesh-load-failed", message, owner_id)

    def _first_hit(self, origin, direction, distance): return self.build_result.first_hit(origin, direction, distance)

    # ---- 检查 ----
    def run(self):
        self._check_anchor_gaps()
        self._check_intersections()
        self._check_visibility()
        self._check_falls()
        self._check_navigation()

    def _surface_gap(self, owner, surface):
        elevation = self.scene.elevation(surface)
        if elevation is None or owner.box is None:
            return None
        return max(0.0, owner.box[0][2] - elevation, elevation - owner.box[1][2])

    def _mesh_gap(self, source, target):
        if source.bvh.overlap(target.bvh):
            return 0.0
        return min(target.bvh.find_nearest(vert)[3] for vert in source.verts)

    def _anchor_gap(self, owner, anchor_to):
        """与锚定目标的最近距离：高度场按地形网格，岩床与水平地面按标高，形体按网格；目标不可用时返回 None。"""
        if anchor_to == "terrain" and self.scene.heightfield is not None:
            return self._mesh_gap(owner, self.terrain)
        if anchor_to in SURFACES:
            return self._surface_gap(owner, anchor_to)
        target = self.owners.get(anchor_to)
        if target is None or target.bvh is None or anchor_to in self.failed:
            return None
        return self._mesh_gap(owner, target)

    def _check_anchor_gaps(self):
        for form in self.data["forms"]:
            owner = self.owners.get(form["id"])
            anchor_to = form["anchor"]["to"]
            if owner is None or owner.bvh is None or form["id"] in self.failed:
                continue
            gap = self._anchor_gap(owner, anchor_to)
            if gap is not None and gap > self.tolerance:
                self.report.add("E", "geo.anchor-gap", f"与锚定目标 {anchor_to} 的最近距离 {gap:.3f} 米 > 容差 {self.tolerance}", form["id"])
        for colony in self.data["colonies"]:
            for instance in self.scene.instances(colony):
                owner = self.owners.get(instance["id"])
                gap = None if owner is None or owner.bvh is None or instance["id"] in self.failed else self._anchor_gap(owner, colony["anchor"]["to"])
                if gap is not None and gap > self.tolerance:
                    self.report.add("E", "geo.anchor-gap", f"与锚定目标 {colony['anchor']['to']} 的最近距离 {gap:.3f} 米 > 容差 {self.tolerance}", instance["id"])

    def _check_intersections(self):
        anchored = {frozenset((form["id"], form["anchor"]["to"])) for form in self.data["forms"]}
        owners = [owner for owner in self.owners.values() if owner.bvh is not None]
        for index, first in enumerate(owners):
            for second in owners[index + 1:]:
                if frozenset((first.id, second.id)) in anchored or mathutil.aabb_gap(first.box, second.box) > 0:
                    continue
                if first.bvh.overlap(second.bvh):
                    self.report.add("W", "geo.intersect-unintended", f"{first.id} 与 {second.id} 相交，但两者没有锚定关系", first.id)

    def _subject_samples(self, subject_id):
        """返回 (采样点列表, 视为该主体的 owner 集合)。瀑布主体以溢出点本身为唯一采样点。"""
        water = self.scene.index("water").get(subject_id)
        if water and water["kind"] == "fall":
            return [Vector(water["lip"])], set()
        if water:
            subject_id = water["host"]
        owners = [owner for owner in self.owners.values() if subject_id in (owner.id, owner.group)]
        verts = [vert for owner in owners for vert in owner.verts]
        if not verts:
            return [], set()
        stride = max(1, math.ceil(len(verts) / MAX_SAMPLES))
        return verts[::stride][:MAX_SAMPLES], {owner.id for owner in owners}

    def _sample_visible(self, camera, point, subject_owners):
        position = Vector(camera["position"])
        sample = point + (position - point).normalized() * SAMPLE_OFFSET
        if not mathutil.in_frustum(list(sample), camera["position"], camera["target"], camera["fovDeg"], self.scene.aspect):
            return False
        offset = sample - position
        hit_owner, _ = self._first_hit(position, offset.normalized(), offset.length)
        return hit_owner is None or hit_owner in subject_owners

    def _check_visibility(self):
        for camera in self.data["cameras"]:
            min_visible = camera.get("minVisible", DEFAULT_MIN_VISIBLE)
            for subject in camera["subjects"]:
                samples, subject_owners = self._subject_samples(subject)
                if not samples:
                    continue
                visible = sum(self._sample_visible(camera, point, subject_owners) for point in samples)
                ratio = visible / len(samples)
                if ratio < min_visible:
                    self.report.add("E", "geo.subject-occluded", f"主体 {subject} 可见采样比例 {ratio:.2f}（{visible}/{len(samples)}）< minVisible {min_visible}", camera["id"])

    def _check_falls(self):
        water_index = self.scene.index("water")
        floor = self.data["meta"]["bounds"]["min"][2]
        for water in self.data["water"]:
            if water["kind"] != "fall":
                continue
            lip = Vector(water["lip"])
            hit_owner, _ = self._first_hit(lip, DOWN, lip.z - floor + 1.0)
            if water["to"] == "void":
                if hit_owner is not None:
                    self.report.add("E", "geo.fall-misses-target", f"to 为 void，但溢出点下方命中了 {hit_owner}", water["id"])
                continue
            target = water_index.get(water["to"])
            if target is None or target["kind"] != "pool":
                continue
            if hit_owner != target["host"]:
                self.report.add("E", "geo.fall-misses-target", f"溢出点向下首个命中为 {hit_owner or '无'}，不是目标水体 {target['id']} 的承载形体 {target['host']}", water["id"])

    def _check_navigation(self):
        nav_data = self.data.get("navigation")
        if nav_data is None:
            return
        mode = "reach" if "spawn" in nav_data else "stand"
        result = navigation.analyze(self.scene, self.build_result.caster(), self.build_result.owner_info(), mode)
        if result.spawn_ok is False:
            self.report.add("E", "geo.spawn-not-standable", f"出生点 {nav_data['spawn']} 正下方 {navigation.Character(self.scene).height} 米内没有可站立候选")
        for target, (standable, reached) in navigation.walkable_tallies(self.scene, result):
            if standable == 0:
                self.report.add("E", "geo.walkable-not-standable", "声明为 walkable，但没有任何可站立格", target)
            elif mode == "reach" and result.spawn_ok and reached == 0:
                self.report.add("E", "geo.walkable-unreached", f"有 {standable} 个可站立候选，但从出生点一个也到不了", target)


def _arguments():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser(prog="validate_geometry.py", description="场景几何层校验（Blender 内运行）")
    parser.add_argument("scene")
    parser.add_argument("--json", dest="json_path", help="把报告写入该 JSON 文件")
    return parser.parse_args(argv)


def main():
    args = _arguments()
    report = Report(os.path.abspath(args.scene), "geometry")
    try:
        scene = load_scene(args.scene)
    except (OSError, ValueError) as error:
        report.add("E", "schema.invalid", f"无法读取场景 JSON：{error}")
    else:
        geometry = _Geometry(scene, report)
        geometry.build()
        geometry.run()
    report.print_text()
    if args.json_path:
        with open(args.json_path, "w", encoding="utf-8") as handle:
            handle.write(report.to_json())
    return report.exit_code()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
