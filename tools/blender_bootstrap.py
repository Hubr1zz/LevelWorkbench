"""落地几何固化（区域编辑规范第 5 节）的 Blender 部分：

blender -b --factory-startup --python tools/blender_bootstrap.py -- <scene.json> <out_dir> [--cell-size X Y Z]

把形体与群落实例的代理体写成 <out_dir>/meshes/*.glb 与 <out_dir>/manifest.json。物件条目不含 aabb，由 tools/level_bootstrap.py 补上。
地形（水平铺开的形体：X 或 Y 跨度超过一格、Z 跨度不超过一格高）沿格面切开，每块一个世界空间网格，标 layer terrain；
其余形体与全部群落实例是结构，不论多大都整件写入、共用模板网格（局部空间），标 layer structure。
地形基底与水体不转换。
"""
import argparse
import json
import math
import os
import sys
from dataclasses import dataclass

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(TOOLS_DIR), TOOLS_DIR]

import bmesh  # noqa: E402
import bpy  # noqa: E402
from mathutils import Vector  # noqa: E402

from artpipeline import level, mathutil  # noqa: E402
from artpipeline.model import load_scene  # noqa: E402
from blender_build import link_object, matrix_of, mesh_bmesh, primitive_bmesh  # noqa: E402

MANIFEST = "manifest.json"
MESH_PREFIX = "boot_"
PLANE_DIST = 1e-4


class BootstrapError(Exception):
    """无法继续固化，消息为中文说明。"""


@dataclass
class Owner:
    id: str           # 形体 ID 或群落实例 ID
    key: str          # 网格键：模板 ID，或自带代理体的形体 ID
    spec: dict        # 传给 scene.form_parts 的形体描述（无变换），得到网格键局部空间的部件
    name: str
    transform: dict   # 写入 level.json 的变换
    nav: str
    is_form: bool     # 形体才可能是地形，群落实例一律是结构

    @property
    def object_key(self): return self.id.replace("#", ".")


def _form_owner(form):
    transform = form.get("transform", {})
    data = {"position": transform.get("position", [0.0, 0.0, 0.0]), **{key: transform[key] for key in ("rotationDeg", "scale") if key in transform}}
    nav = form.get("nav", "auto")
    if "proxy" in form:
        return Owner(form["id"], form["id"], {"id": form["id"], "proxy": form["proxy"]}, form.get("name", form["id"]), data, nav, True)
    return Owner(form["id"], form["template"], {"id": form["template"], "template": form["template"]}, form.get("name", form["id"]), data, nav, True)


def _instance_owner(colony, instance):
    key = instance["templateId"]
    name = f"{colony['name']} {instance['id'].split('#')[1]}" if colony.get("name") else instance["id"]
    data = {"position": instance["position"], "rotationDeg": [0, 0, instance["rotZ"]], "scale": instance["scale"]}
    nav = colony.get("nav", "auto")
    return Owner(instance["id"], key, {"id": key, "template": key}, name, data, nav, False)


def owners(scene):
    """全部形体与群落实例，按场景顺序。"""
    result = [_form_owner(form) for form in scene.data["forms"]]
    for colony in scene.data["colonies"]:
        result.extend(_instance_owner(colony, instance) for instance in scene.instances(colony))
    return result


def _append(target, source):
    """把 source 的几何追加到 target。"""
    mesh = bpy.data.meshes.new("bootstrap_append")
    source.to_mesh(mesh)
    target.from_mesh(mesh)
    bpy.data.meshes.remove(mesh)


def local_bmesh(scene, spec):
    """网格键的局部网格：全部部件变换后合并为一个 bmesh。失败抛异常。"""
    parts = scene.form_parts(spec)
    if not parts:
        raise ValueError("没有可用的部件")
    bm = bmesh.new()
    for part in parts:
        try:
            part_bm = primitive_bmesh(part.proxy) if part.proxy["kind"] == "primitive" else mesh_bmesh(scene.resolve(part.proxy["path"]))
        except Exception as error:  # 导入器抛出的异常类型不固定
            bm.free()
            raise ValueError(f"部件 {part.part_id} 网格导入失败：{error}") from error
        part_bm.transform(matrix_of(part.transform))
        _append(bm, part_bm)
        part_bm.free()
    return bm


def export_glb(bm, path):
    """bmesh 以单位变换导出为 GLB（Y 向上、只含位置与法线，无材质）。"""
    mesh = bpy.data.meshes.new(os.path.basename(path))
    bm.to_mesh(mesh)
    obj = link_object(mesh.name, mesh)
    for other in bpy.context.view_layer.objects:
        other.select_set(False)
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    bpy.ops.export_scene.gltf(filepath=path, export_format="GLB", use_selection=True, export_yup=True, export_materials="NONE", export_apply=False, export_texcoords=False)
    bpy.data.objects.remove(obj, do_unlink=True)
    bpy.data.meshes.remove(mesh)


def _delete_loose(bm):
    bmesh.ops.delete(bm, geom=[edge for edge in bm.edges if not edge.link_faces], context="EDGES")
    bmesh.ops.delete(bm, geom=[vert for vert in bm.verts if not vert.link_edges], context="VERTS")


def _cut(bm, axis, value, keep):
    """沿 坐标[axis] = value 切开，删掉 keep 方向（+1 / −1）的反侧并封住切口。

    恰好落在切面上的面若法线朝保留一侧，说明它是另一侧实体的外表面，一并删掉，免得留下零厚度的孤面。
    """
    normal = Vector((0.0, 0.0, 0.0))
    normal[axis] = 1.0
    result = bmesh.ops.bisect_plane(bm, geom=bm.verts[:] + bm.edges[:] + bm.faces[:], dist=PLANE_DIST, plane_co=normal * value, plane_no=normal, clear_inner=keep > 0, clear_outer=keep < 0)
    cut_edges = [item for item in result["geom_cut"] if isinstance(item, bmesh.types.BMEdge) and item.is_valid]
    bm.normal_update()
    stray = [face for face in bm.faces if face.normal[axis] * keep > 0 and all(abs(vert.co[axis] - value) <= PLANE_DIST for vert in face.verts)]
    bmesh.ops.delete(bm, geom=stray, context="FACES")
    _delete_loose(bm)
    bmesh.ops.holes_fill(bm, edges=[edge for edge in cut_edges if edge.is_valid], sides=0)


def _clip(bm, axis, low, high):
    """bmesh 副本裁到 low ≤ 坐标[axis] ≤ high 的平板内；没有面剩下时返回 None。"""
    piece = bm.copy()
    _cut(piece, axis, low, 1)
    _cut(piece, axis, high, -1)
    if piece.faces:
        return piece
    piece.free()
    return None


def cell_range(box, origin, cell_size, axis):
    """包围盒在该轴上覆盖的格子下标（两端各让 EPSILON，避免浮点误差多出一格）。"""
    start = math.floor((box[0][axis] - origin[axis] + level.EPSILON) / cell_size[axis])
    stop = math.ceil((box[1][axis] - origin[axis] - level.EPSILON) / cell_size[axis])
    return range(start, max(stop, start + 1))


def split(bm, box, origin, cell_size):
    """世界空间网格沿格面切开：返回 [((i, j, k), bmesh)]，跳过没有面的格子。会释放 bm。"""
    pieces = [((), bm)]
    for axis in range(3):
        next_pieces = []
        for cell, piece in pieces:
            for index in cell_range(box, origin, cell_size, axis):
                low = origin[axis] + index * cell_size[axis]
                clipped = _clip(piece, axis, low, low + cell_size[axis])
                if clipped is not None:
                    next_pieces.append((cell + (index,), clipped))
            piece.free()
        pieces = next_pieces
    return pieces


def is_open(bm): return any(not edge.is_manifold for edge in bm.edges)


def is_terrain(owner, box, cell_size):
    """地形：形体的世界包围盒 X 或 Y 跨度大于格子边长，且 Z 跨度不超过格子高。"""
    extent = [box[1][i] - box[0][i] for i in range(3)]
    spread = extent[0] > cell_size[0] + level.EPSILON or extent[1] > cell_size[1] + level.EPSILON
    return owner.is_form and spread and extent[2] <= cell_size[2] + level.EPSILON


class Bootstrap:
    def __init__(self, scene, out_dir, cell_size):
        self.scene = scene
        self.out_dir = out_dir
        self.cell_size = cell_size
        self.origin = scene.data["meta"]["bounds"]["min"]
        self.locals = {}  # 网格键 → bmesh，失败时为错误信息
        self.shared = {}  # 网格键 → 已导出的共用网格路径
        self.objects = []
        self.failed = []
        self.open_pieces = 0
        self._ids = set()

    def run(self):
        for owner in owners(self.scene):
            self._convert(owner)
        for local in self.locals.values():
            if isinstance(local, bmesh.types.BMesh):
                local.free()
        return self

    def _local(self, owner):
        if owner.key in self.locals:
            return self.locals[owner.key]
        try:
            self.locals[owner.key] = local_bmesh(self.scene, owner.spec)
        except Exception as error:  # 导入器抛出的异常类型不固定
            self.locals[owner.key] = str(error)
        return self.locals[owner.key]

    def _export(self, bm, name):
        relative = f"{level.MESH_DIR}/{MESH_PREFIX}{name}.glb"
        export_glb(bm, os.path.join(self.out_dir, relative))
        return relative

    def _shared_mesh(self, owner, local):
        if owner.key not in self.shared:
            self.shared[owner.key] = self._export(local, owner.key)
        return self.shared[owner.key]

    def _add(self, owner, obj_id, mesh, transform, layer):
        if obj_id in self._ids:
            raise BootstrapError(f"物件 ID 冲突：{obj_id}（来源 {owner.id}）")
        self._ids.add(obj_id)
        self.objects.append({"id": obj_id, "name": owner.name, "source": owner.id, "mesh": mesh, "transform": transform, "nav": owner.nav, "layer": layer})

    def _convert(self, owner):
        local = self._local(owner)
        if isinstance(local, str):
            self.failed.append({"owner": owner.id, "message": local})
            return
        matrix = matrix_of(mathutil.make_transform(owner.transform["position"], owner.transform.get("rotationDeg"), owner.transform.get("scale")))
        box = mathutil.aabb_of_points([matrix @ vert.co for vert in local.verts])
        object_id = f"o_{owner.object_key}"
        if not is_terrain(owner, box, self.cell_size):
            self._add(owner, object_id, self._shared_mesh(owner, local), owner.transform, level.STRUCTURE)
            return
        world = local.copy()
        world.transform(matrix)
        bmesh.ops.recalc_face_normals(world, faces=world.faces[:])
        for cell, piece in split(world, box, self.origin, self.cell_size):
            suffix = "_".join(str(index) for index in cell)
            bmesh.ops.recalc_face_normals(piece, faces=piece.faces[:])
            self.open_pieces += is_open(piece)
            mesh = self._export(piece, f"{owner.object_key}.{suffix}")
            piece.free()
            self._add(owner, f"{object_id}.{suffix}", mesh, {"position": [0.0, 0.0, 0.0]}, level.TERRAIN)

    def manifest(self): return {"cellSize": list(self.cell_size), "objects": self.objects, "failed": self.failed, "openPieces": self.open_pieces}


def _arguments():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser(prog="blender_bootstrap.py", description="落地几何固化（Blender 内运行）")
    parser.add_argument("scene")
    parser.add_argument("out_dir")
    parser.add_argument("--cell-size", type=float, nargs=3, metavar=("X", "Y", "Z"))
    return parser.parse_args(argv)


def main():
    args = _arguments()
    scene = load_scene(args.scene)
    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(os.path.join(out_dir, level.MESH_DIR), exist_ok=True)
    try:
        bootstrap = Bootstrap(scene, out_dir, args.cell_size or level.DEFAULT_CELL_SIZE).run()
    except BootstrapError as error:
        print(f"固化失败：{error}")
        return 1
    with open(os.path.join(out_dir, MANIFEST), "w", encoding="utf-8") as handle:
        json.dump(bootstrap.manifest(), handle, ensure_ascii=False, indent=2)
    print(f"固化：物件 {len(bootstrap.objects)}，网格文件 {len({obj['mesh'] for obj in bootstrap.objects})}，未封闭切块 {bootstrap.open_pieces}，失败 {len(bootstrap.failed)}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
