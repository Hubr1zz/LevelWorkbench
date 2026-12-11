"""在 Blender 中按规范搭出地形、代理体与群落实例，供几何层校验与阶段一渲染共用。

展开、变换复用 artpipeline.model / expand / mathutil，不另写一份。
"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bmesh  # noqa: E402
import bpy  # noqa: E402
from mathutils import Matrix, Vector  # noqa: E402
from mathutils.bvhtree import BVHTree  # noqa: E402

from artpipeline import mathutil  # noqa: E402
from artpipeline.navigation import DEFAULT_CELL_SIZE, TERRAIN  # noqa: E402

SEGMENTS = 32
SPHERE_RINGS = 16
PLANE_MAX_CELLS = 512
NAV_COLLIDERS = ("auto", "walkable", "blocked")
RAY_STEP = 1e-3
DOWN = Vector((0.0, 0.0, -1.0))
UP = Vector((0.0, 0.0, 1.0))


class Owner:
    """一个形体、群落实例或地形的全部世界空间面。

    pieces 记录多边形下标到 Blender 物体的映射：[(物体, 本 owner 内起始下标, 面数)]，物体内局部下标 = 下标 − 起始下标。
    """

    def __init__(self, owner_id, group, nav):
        self.id = owner_id
        self.group = group
        self.nav = nav
        self.verts = []
        self.polys = []
        self.pieces = []
        self.bvh = None
        self.box = None
        self.nav_offset = None

    def add(self, verts, polys, obj):
        offset = len(self.verts)
        self.pieces.append((obj, len(self.polys), len(polys)))
        self.verts.extend(verts)
        self.polys.extend(tuple(index + offset for index in poly) for poly in polys)

    def finalize(self):
        if not self.verts:
            return
        self.bvh = BVHTree.FromPolygons(self.verts, self.polys)
        self.box = mathutil.aabb_of_points(self.verts)


def _cone(bm, radius_bottom, radius_top, height, base_z):
    bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=False, segments=SEGMENTS, radius1=radius_bottom, radius2=radius_top, depth=height, matrix=Matrix.Translation((0.0, 0.0, base_z + height / 2)))


def _sphere(bm, radius, center_z):
    bmesh.ops.create_uvsphere(bm, u_segments=SEGMENTS, v_segments=SPHERE_RINGS, radius=radius, matrix=Matrix.Translation((0.0, 0.0, center_z)))


def primitive_bmesh(proxy):
    """原点在底面中心、向 +Z 生长的基本体。"""
    bm = bmesh.new()
    shape, dims = proxy["shape"], proxy["dims"]
    if shape == "frustum":
        _cone(bm, dims["radiusBottom"], dims["radiusTop"], dims["height"], 0.0)
    elif shape == "cylinder":
        _cone(bm, dims["radius"], dims["radius"], dims["height"], 0.0)
    elif shape == "box":
        bmesh.ops.create_cube(bm, size=1.0, matrix=Matrix.Diagonal((dims["x"], dims["y"], dims["z"], 1.0)) @ Matrix.Translation((0.0, 0.0, 0.5)))
    elif shape == "sphere":
        _sphere(bm, dims["radius"], dims["radius"])
    elif shape == "capsule":
        radius = min(dims["radius"], dims["height"] / 2)
        body = dims["height"] - 2 * radius
        if body > 0:
            _cone(bm, radius, radius, body, radius)
        _sphere(bm, radius, radius)
        _sphere(bm, radius, dims["height"] - radius)
    return bm


def _mesh_bmesh(path):
    """导入 .glb/.gltf/.obj，合并为一个 bmesh（导入器的世界变换已烘焙）。失败抛异常。"""
    extension = os.path.splitext(path)[1].lower()
    if not os.path.isfile(path):
        raise FileNotFoundError(f"文件不存在：{path}")
    before = set(bpy.data.objects)
    if extension in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif extension == ".obj":
        bpy.ops.wm.obj_import(filepath=path)
    else:
        raise ValueError(f"不支持的网格格式 {extension}")
    bpy.context.view_layer.update()
    imported = [obj for obj in bpy.data.objects if obj not in before]
    bm = bmesh.new()
    for obj in imported:
        if obj.type != "MESH":
            continue
        start = len(bm.verts)
        bm.from_mesh(obj.data)
        bm.verts.ensure_lookup_table()
        for vert in bm.verts[start:]:
            vert.co = obj.matrix_world @ vert.co
    for obj in imported:
        bpy.data.objects.remove(obj, do_unlink=True)
    if not bm.verts:
        bm.free()
        raise ValueError("文件中没有网格")
    return bm


def link_object(name, mesh, matrix=None):
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    if matrix is not None:
        obj.matrix_world = matrix
    return obj


def mesh_object(name, verts, polys):
    """世界坐标顶点与面直接建成物体（单位变换）。"""
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([tuple(vert) for vert in verts], [], polys)
    mesh.update()
    return link_object(name, mesh)


def _heightfield_grid(heightfield):
    """每个像素一个顶点，相邻像素连成四边面。第 j 行自北向南，面按 西北→西南→东南→东北 绕行，法线朝 +Z。"""
    columns, rows = heightfield.width, heightfield.height
    verts = [Vector(heightfield.vertex(i, j)) for j in range(rows) for i in range(columns)]
    polys = [(j * columns + i, (j + 1) * columns + i, (j + 1) * columns + i + 1, j * columns + i + 1) for j in range(rows - 1) for i in range(columns - 1)]
    return verts, polys


def _plane_grid(bounds, elevation, cell_size):
    """bounds 平面范围上 z = elevation 的网格，格边长 max(cellSize, 最大边长 / 512)，法线朝 +Z。"""
    (min_x, min_y), (max_x, max_y) = bounds["min"][:2], bounds["max"][:2]
    step = max(cell_size, max(max_x - min_x, max_y - min_y) / PLANE_MAX_CELLS)
    columns, rows = math.ceil((max_x - min_x) / step - 1e-9), math.ceil((max_y - min_y) / step - 1e-9)
    xs = [min(min_x + i * step, max_x) for i in range(columns + 1)]
    ys = [min(min_y + j * step, max_y) for j in range(rows + 1)]
    verts = [Vector((x, y, elevation)) for y in ys for x in xs]
    width = columns + 1
    polys = [(j * width + i, j * width + i + 1, (j + 1) * width + i + 1, (j + 1) * width + i) for j in range(rows) for i in range(columns)]
    return verts, polys


def matrix_of(transform):
    linear, translation = transform
    return Matrix([list(linear[row]) + [translation[row]] for row in range(3)] + [[0.0, 0.0, 0.0, 1.0]])


def _combined_bvh(owners):
    """把若干 owner 拼成一棵 BVH，返回 (bvh, 每个面所属 owner 的 ID 列表)；没有面时 bvh 为 None。"""
    verts, polys, poly_owner = [], [], []
    for owner in owners:
        offset = len(verts)
        verts.extend(owner.verts)
        polys.extend(tuple(index + offset for index in poly) for poly in owner.polys)
        poly_owner.extend([owner.id] * len(owner.polys))
    if not polys:
        return None, poly_owner
    return BVHTree.FromPolygons(verts, polys), poly_owner


class NavCaster:
    """artpipeline.navigation 所需的射线投射器，基于只含碰撞体的 BVH。poly_key 为该 BVH 内的面下标。"""

    def __init__(self, bvh, poly_owner, bounds):
        self._bvh = bvh
        self._poly_owner = poly_owner
        self._top = bounds["max"][2] + 1.0
        self._bottom = bounds["min"][2]

    def hits_down(self, x, y):
        hits = []
        if self._bvh is None:
            return hits
        ray_cast, bottom = self._bvh.ray_cast, self._bottom
        z = self._top
        while z > bottom:
            location, normal, index, _ = ray_cast(Vector((x, y, z)), DOWN, z - bottom)
            if location is None:
                break
            hits.append((location.z, normal.z, self._poly_owner[index], index))
            z = location.z - RAY_STEP
        return hits

    def blocked_above(self, x, y, z, height):
        if self._bvh is None:
            return False
        return self._bvh.ray_cast(Vector((x, y, z + RAY_STEP)), UP, height - RAY_STEP)[0] is not None


class SceneBuild:
    """搭建结果：owners（形体与实例）、terrain、三种 BVH 视图（全局 / 碰撞体 / 每个 owner）。"""

    def __init__(self, scene):
        self.scene = scene
        self.data = scene.data
        self.owners = {}
        self.failed = set()
        self.load_errors = []  # [(owner_id, 信息)]
        self.terrain = None
        self.global_bvh = None
        self.global_poly_owner = []
        self.nav_bvh = None
        self.nav_poly_owner = []

    def build(self):
        for form in self.data["forms"]:
            self._build_owner(form["id"], form["id"], form.get("nav", "auto"), self.scene.form_parts(form))
        for colony in self.data["colonies"]:
            for instance in self.scene.instances(colony):
                self._build_owner(instance["id"], colony["id"], colony.get("nav", "auto"), self.scene.instance_parts(colony, instance))
        self._build_terrain()
        owners = self.all_owners()
        for owner in owners:
            owner.finalize()
        self.global_bvh, self.global_poly_owner = _combined_bvh(owners)
        colliders = [owner for owner in owners if owner.nav in NAV_COLLIDERS]
        offset = 0
        for owner in colliders:
            owner.nav_offset = offset
            offset += len(owner.polys)
        self.nav_bvh, self.nav_poly_owner = _combined_bvh(colliders)
        return self

    def _build_terrain(self):
        base = self.data["terrain"]["base"]
        if self.scene.heightfield is not None:
            verts, polys = _heightfield_grid(self.scene.heightfield)
        elif base["kind"] == "plane":
            cell_size = self.data.get("navigation", {}).get("cellSize", DEFAULT_CELL_SIZE)
            verts, polys = _plane_grid(self.data["meta"]["bounds"], base["elevation"], cell_size)
        else:
            return
        self.terrain = Owner(TERRAIN, TERRAIN, "auto")
        self.terrain.add(verts, polys, mesh_object(TERRAIN, verts, polys))

    def _build_owner(self, owner_id, group, nav, parts):
        owner = self.owners.setdefault(owner_id, Owner(owner_id, group, nav))
        for part in parts:
            try:
                bm = primitive_bmesh(part.proxy) if part.proxy["kind"] == "primitive" else _mesh_bmesh(self.scene.resolve(part.proxy["path"]))
            except Exception as error:  # 导入器抛出的异常类型不固定
                self.failed.add(owner_id)
                self.load_errors.append((owner_id, f"部件 {part.part_id} 网格导入失败：{error}"))
                continue
            mesh = bpy.data.meshes.new(f"{owner_id}/{part.part_id}")
            bm.to_mesh(mesh)
            bm.free()
            obj = link_object(mesh.name, mesh, matrix_of(part.transform))
            owner.add([obj.matrix_world @ vert.co for vert in mesh.vertices], [tuple(poly.vertices) for poly in mesh.polygons], obj)

    def all_owners(self):
        """形体与群落实例，加上地形（有时）。"""
        owners = list(self.owners.values())
        if self.terrain is not None:
            owners.append(self.terrain)
        return owners

    def owner_info(self):
        """navigation.analyze 所需的 {owner_id: (group_id, nav)}，含地形。"""
        info = {owner.id: (owner.group, owner.nav) for owner in self.owners.values()}
        info[TERRAIN] = (TERRAIN, "auto")
        return info

    def caster(self): return NavCaster(self.nav_bvh, self.nav_poly_owner, self.data["meta"]["bounds"])

    def first_hit(self, origin, direction, distance):
        """全局 BVH 上的首个命中：(owner_id, 距离)，未命中为 (None, None)。"""
        if self.global_bvh is None:
            return None, None
        location, _, index, hit_distance = self.global_bvh.ray_cast(origin, direction, distance)
        if location is None:
            return None, None
        return self.global_poly_owner[index], hit_distance
