"""区域编辑的 Blender 侧辅助模块。只依赖标准库与 bpy/bmesh/mathutils，原样复制到区域包目录单独使用。

在 Blender 里：
    import region_bpy as region
    region.load()                           # 载入本文件同目录的 region.json（也可传路径）
    obj = region.get("o_a")                 # 按物件 ID 取物体
    region.objects(region.EDITABLE)         # 某个身份集合里的物体
    region.add(new_obj, "blocked")          # 新建的物体放进可改集合并设 nav（生成时还要给 source="<来源 ID>"；可给 layer="terrain"）
    region.remove("o_b")                    # 删除可改物件
    region.request_unlock("o_c", "原因")     # 申请把上下文物件加入选取（提交后 export 只写申请）
    region.render("after")                  # 5 张检查图写到 renders/
    region.render_from("room", (x, y, z), (x, y, z))  # 自定义机位（室内视角）
    region.export("改动说明")                # 写 result.json 与 out/*.glb；告警回传时可带 notes=[{"code", "note"}]
    region.save_blend()                     # load 之后调用：整理成适合手工修改的场景，存为 region.blend

手工修改：打开 region.blend 改完后，在文本编辑器里运行内嵌的 export_region 脚本（Alt+P），
它调用 region.attach()（按当前 .blend 同目录的 region.json 恢复模块状态，不改动场景）再 export。

命令行：
blender -b --factory-startup --python region_bpy.py -- render <区域 json> <name> <out_dir>   # 出图
blender -b --factory-startup --python region_bpy.py -- blend <区域 json>                     # 生成 region.blend

可改集合里物体的最终状态就是提交结果：原始物件按几何签名判断是否改动，其余带 nav 的网格物体作为新增，原始物件消失即删除。
分块生成（region.json 的 kind 为 generate）时：可改集合里每个有面的网格物体都作为新增导出（带 source），全部原始物件删除，原样留着的原件报错。
新增物件的 layer：整格生成为 terrain，结构生成为 structure，普通修改取物体上设的 layer（缺省 structure）。尺寸上限只对地形。
基线（几何签名、nav）存在原始物件的自定义属性 region_sig / region_nav 里，随 .blend 一起保存。
"""
import hashlib
import json
import math
import os
import re
import shutil
import sys

import bmesh
import bpy
from mathutils import Matrix, Vector

NAVS = ("auto", "walkable", "blocked", "decor", "vista")
EDITABLE, CONTEXT = "editable", "context"
IDENTITIES = (EDITABLE, CONTEXT)
TERRAIN, STRUCTURE = "terrain", "structure"
LAYERS = (TERRAIN, STRUCTURE)
CHANGED = "changed"
COLORS = {EDITABLE: (0.75, 0.75, 0.75, 1.0), CHANGED: (1.0, 0.55, 0.15, 1.0), CONTEXT: (0.45, 0.45, 0.45, 1.0)}
EPSILON = 1e-3
USAGE = "用法：\nblender -b --factory-startup --python region_bpy.py -- render <区域 json> <name> <out_dir>\nblender -b --factory-startup --python region_bpy.py -- blend <区域 json>"
GUIDES, BOX, EXPORT_TEXT = "guides", "region_box", "export_region"
EXPORT_SCRIPT = """# 手工修改完成后在文本编辑器里运行本脚本（Alt+P），再回到命令行运行 review。
# 新建的物体要放在 editable 集合里，并设置 nav：region.add(物体, "walkable" / "blocked" / "decor")；地形物体再加 layer="terrain"。
import importlib
import os
import sys

import bpy

sys.path.insert(0, os.path.dirname(bpy.data.filepath))
import region_bpy as region

importlib.reload(region)
region.attach()
region.export("手工修改")
"""

DATA = None
DIR = None
_unlocks = []


class RegionError(Exception):
    """区域编辑操作不合法，消息为中文说明。"""


def _require():
    if DATA is None:
        raise RegionError("还没有载入区域，先调用 region.load()")


def _collection(identity):
    _require()
    if identity not in IDENTITIES:
        raise RegionError(f"身份必须是 {EDITABLE} / {CONTEXT} 之一，收到 {identity!r}")
    collection = bpy.data.collections.get(identity)
    if collection is None:
        raise RegionError(f"集合 {identity} 不存在，先调用 region.load()")
    return collection


def _identity(obj): return next((name for name in IDENTITIES if bpy.data.collections.get(name) and obj.name in bpy.data.collections[name].objects), None)


def _safe(name): return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def _import_mesh(path):
    """导入 glb，全部网格物体按各自 matrix_world 烘焙后合并为一个网格数据块，删掉导入产生的物体。"""
    if not os.path.isfile(path):
        raise RegionError(f"网格文件不存在：{path}")
    before = set(bpy.data.objects)
    bpy.ops.import_scene.gltf(filepath=path, merge_vertices=True)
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
    mesh = bpy.data.meshes.new(os.path.splitext(os.path.basename(path))[0])
    bm.to_mesh(mesh)
    bm.free()
    return mesh


def _world_mesh(obj):
    """物体应用修改器并乘上世界矩阵后的网格，用完由调用方删除。"""
    evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    mesh = bpy.data.meshes.new_from_object(evaluated)
    mesh.transform(evaluated.matrix_world)
    if evaluated.matrix_world.determinant() < 0:
        mesh.flip_normals()
    return mesh


def _signature(mesh):
    """世界空间网格的几何签名：顶点坐标（4 位小数，按顶点顺序）与每个多边形顶点下标序列的 sha1。"""
    coords = [0.0] * (len(mesh.vertices) * 3)
    mesh.vertices.foreach_get("co", coords)
    digest = hashlib.sha1(",".join(f"{round(value, 4) + 0.0:.4f}" for value in coords).encode())
    for polygon in mesh.polygons:
        digest.update(("|" + ",".join(map(str, polygon.vertices))).encode())
    return digest.hexdigest()


def _object_signature(obj):
    mesh = _world_mesh(obj)
    signature = _signature(mesh)
    bpy.data.meshes.remove(mesh)
    return signature


def _ensure_collection(name):
    collection = bpy.data.collections.get(name) or bpy.data.collections.new(name)
    if collection.name not in bpy.context.scene.collection.children:
        bpy.context.scene.collection.children.link(collection)
    for obj in list(collection.objects):
        collection.objects.unlink(obj)
    return collection


def _originals(): return {entry["id"]: entry for entry in DATA["objects"] if entry.get("identity") == EDITABLE}


def _read(path):
    """读区域 JSON，设置 DATA / DIR 并清空扩选申请。"""
    global DATA, DIR
    with open(path, encoding="utf-8") as handle:
        DATA = json.load(handle)
    DIR = os.path.dirname(path)
    _unlocks.clear()


def _clear_guides():
    """删掉 save_blend 留下的 guides 集合（连同其中物体）与导出脚本文本。"""
    guides = bpy.data.collections.get(GUIDES)
    if guides:
        for obj in list(guides.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.collections.remove(guides)
    text = bpy.data.texts.get(EXPORT_TEXT)
    if text:
        bpy.data.texts.remove(text)


def load(path=None):
    """载入区域 JSON：清空场景，按身份把物件建到 editable / context 两个集合里。"""
    _read(os.path.abspath(path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "region.json")))
    _clear_guides()
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    collections = {name: _ensure_collection(name) for name in IDENTITIES}
    meshes = {}
    editable = []
    for entry in DATA["objects"]:
        identity = entry.get("identity")
        if identity not in collections:
            raise RegionError(f"物件 {entry['id']} 的 identity 不合法：{identity!r}")
        mesh_path = os.path.normpath(os.path.join(DIR, entry["mesh"]))
        if mesh_path not in meshes:
            meshes[mesh_path] = _import_mesh(mesh_path)
        mesh = meshes[mesh_path].copy() if identity == EDITABLE else meshes[mesh_path]
        obj = bpy.data.objects.new(entry["id"], mesh)
        obj.matrix_world = Matrix(entry["matrix"])
        obj["region_id"] = entry["id"]
        obj["nav"] = entry.get("nav", "auto")
        obj["layer"] = entry.get("layer", STRUCTURE)
        if entry.get("source"):
            obj["source"] = entry["source"]
        if entry.get("changed"):
            obj["region_changed"] = True
        collections[identity].objects.link(obj)
        if identity == EDITABLE:
            editable.append(obj)
    bpy.context.view_layer.update()
    # 基线在矩阵经过 loc/rot/scale 分解并重新求值之后再算，与之后 export / render 的取值方式一致；存进物体属性，随 .blend 保存
    for obj in editable:
        obj["region_sig"] = _object_signature(obj)
        obj["region_nav"] = obj["nav"]
    bpy.context.view_layer.update()


def attach(path=None):
    """不改动场景，只恢复模块状态：读区域 JSON（缺省为当前 .blend 同目录的 region.json），用于在打开的 region.blend 里导出。"""
    if not path and not bpy.data.filepath:
        raise RegionError("当前 .blend 还没有保存，找不到同目录的 region.json；先保存到区域包目录，或传入区域 JSON 路径")
    _read(os.path.abspath(path or os.path.join(os.path.dirname(bpy.data.filepath), "region.json")))


def get(obj_id):
    """region_id 等于 obj_id 的物体（优先名字也等于它的那个）。"""
    found = [obj for name in IDENTITIES for obj in _collection(name).objects if obj.get("region_id") == obj_id]
    if not found:
        raise RegionError(f"找不到物件 {obj_id}")
    return next((obj for obj in found if obj.name == obj_id), found[0])


def objects(identity): return list(_collection(identity).objects)


def add(obj, nav, name=None, source=None, layer=None):
    """把新建的物体移进可改集合并设置 nav（以及来源 source：形体 ID 或群落实例 ID；层 layer：terrain / structure），返回该物体。"""
    if nav not in NAVS:
        raise RegionError(f"nav 必须是 {' / '.join(NAVS)} 之一，收到 {nav!r}")
    if layer is not None and layer not in LAYERS:
        raise RegionError(f"layer 必须是 {' / '.join(LAYERS)} 之一，收到 {layer!r}")
    target = _collection(EDITABLE)
    for collection in list(obj.users_collection):
        collection.objects.unlink(obj)
    target.objects.link(obj)
    obj["nav"] = nav
    if name:
        obj.name = name
    if source:
        obj["source"] = source
    if layer:
        obj["layer"] = layer
    return obj


def remove(target):
    """删除可改集合里的物体（传物体或物件 ID）。"""
    obj = get(target) if isinstance(target, str) else target
    identity = _identity(obj)
    if identity == EDITABLE:
        bpy.data.objects.remove(obj, do_unlink=True)
        return
    if identity == CONTEXT:
        raise RegionError(f"{obj.name} 是上下文物件，不能删除；确需改动请用 region.request_unlock 申请加入选取")
    raise RegionError(f"{obj.name} 不在可改集合里，不能删除")


def request_unlock(obj_id, reason):
    """申请把一个上下文物件加入选取。有申请时 export 只提交申请，不导出网格。"""
    _require()
    if not any(entry["id"] == obj_id and entry.get("identity") == CONTEXT for entry in DATA["objects"]):
        raise RegionError(f"{obj_id} 不是上下文物件，不需要也不能申请加入选取")
    _unlocks.append({"id": obj_id, "reason": reason})


def _is_changed(obj):
    if obj.get("region_changed") or obj.get("region_id") not in _originals() or obj.type != "MESH":
        return True
    return _object_signature(obj) != obj.get("region_sig")


def _colorize():
    """按身份设物体颜色（改动过的可改物件用 CHANGED 色）。"""
    for obj in _collection(EDITABLE).objects:
        obj.color = COLORS[CHANGED] if _is_changed(obj) else COLORS[EDITABLE]
    for obj in _collection(CONTEXT).objects:
        obj.color = COLORS[CONTEXT]


def save_blend(path=None):
    """load 之后调用：按身份上色、上下文物体不可选、加允许范围线框与导出脚本、可改集合设为活动集合，保存为 .blend（缺省 <DIR>/region.blend），返回路径。"""
    _require()
    _clear_guides()
    _colorize()
    for obj in _collection(CONTEXT).objects:
        obj.hide_select = True
    # 视口实体模式按物体颜色显示，与检查图一致
    for space in (space for screen in bpy.data.screens for area in screen.areas for space in area.spaces if space.type == "VIEW_3D"):
        space.shading.color_type = "OBJECT"
    guides = bpy.data.collections.new(GUIDES)
    bpy.context.scene.collection.children.link(guides)
    low, high = Vector(DATA["allowed"]["min"]), Vector(DATA["allowed"]["max"])
    box = bpy.data.objects.new(BOX, None)
    box.empty_display_type = "CUBE"
    box.empty_display_size = 1.0
    box.location = (low + high) / 2
    box.scale = (high - low) / 2
    box.hide_select = True
    guides.objects.link(box)
    bpy.context.view_layer.active_layer_collection = bpy.context.view_layer.layer_collection.children[EDITABLE]
    bpy.data.texts.new(EXPORT_TEXT).write(EXPORT_SCRIPT)
    path = os.path.abspath(path or os.path.join(DIR, "region.blend"))
    bpy.ops.wm.save_as_mainfile(filepath=path, check_existing=False)
    return path


def _prepare():
    """设置 workbench 渲染与按身份着色，返回场景。"""
    _require()
    scene = bpy.context.scene
    scene.render.engine = "BLENDER_WORKBENCH"
    scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage = 960, 720, 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGB"
    scene.render.film_transparent = False
    shading = scene.display.shading
    shading.light = "STUDIO"
    shading.color_type = "OBJECT"
    shading.show_cavity = True
    if scene.world:
        scene.world.color = (0.85, 0.85, 0.85)
    _colorize()
    return scene


def _out_dir(out_dir):
    out_dir = os.path.abspath(out_dir or os.path.join(DIR, "renders"))
    os.makedirs(out_dir, exist_ok=True)
    return out_dir


def _shoot(scene, path, position, direction, clip_start, clip_end, ortho_scale=None, fov_deg=50):
    """临时相机从 position 朝 direction 渲染一张图，渲染完删除相机。"""
    data = bpy.data.cameras.new("region_camera")
    data.clip_start, data.clip_end = clip_start, clip_end
    if ortho_scale is None:
        data.angle = math.radians(fov_deg)
    else:
        data.type = "ORTHO"
        data.ortho_scale = ortho_scale
    camera = bpy.data.objects.new("region_camera", data)
    scene.collection.objects.link(camera)
    camera.location = position
    camera.rotation_euler = Vector(direction).to_track_quat("-Z", "Y").to_euler()
    scene.camera = camera
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    bpy.data.objects.remove(camera, do_unlink=True)
    bpy.data.cameras.remove(data)
    return path


def render(name, out_dir=None):
    """出 5 张检查图：两张斜视（iso_a / iso_b）、贴 box 顶面的俯视（top）、过 box 中心的剖切（cut_x / cut_y）。返回路径列表。"""
    scene = _prepare()
    out_dir = _out_dir(out_dir)
    low, high = Vector(DATA["box"]["min"]), Vector(DATA["box"]["max"])
    center, size = (low + high) / 2, high - low
    radius = (size + Vector((4.0, 4.0, 4.0))).length / 2
    clip_end = 10 * radius + 1000
    iso_a, iso_b = (Vector(axis).normalized() * 2.6 * radius for axis in ((1, -1, 0.8), (-1, 1, 0.8)))
    views = [
        ("iso_a", center + iso_a, -iso_a, 0.1, None),
        ("iso_b", center + iso_b, -iso_b, 0.1, None),
        ("top", Vector((center.x, center.y, high.z + 0.01)), (0, 0, -1), 0.01, max(size.x, size.y) + 16),
        ("cut_x", center, (1, 0, 0), 0.01, max(size.y, size.z) + 16),
        ("cut_y", center, (0, 1, 0), 0.01, max(size.x, size.z) + 16),
    ]
    return [_shoot(scene, os.path.join(out_dir, f"{name}_{view}.png"), position, direction, clip_start, clip_end, scale) for view, position, direction, clip_start, scale in views]


def render_from(name, position, target, fov_deg=70, out_dir=None):
    """自定义透视机位出一张 <name>.png（如室内视角），返回路径。"""
    scene = _prepare()
    low, high = Vector(DATA["box"]["min"]), Vector(DATA["box"]["max"])
    clip_end = 10 * (high - low + Vector((4.0, 4.0, 4.0))).length / 2 + 1000
    return _shoot(scene, os.path.join(_out_dir(out_dir), f"{name}.png"), Vector(position), Vector(target) - Vector(position), 0.05, clip_end, None, fov_deg)


def _write(path, data):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)


def _export_glb(mesh, relative):
    """世界空间网格以单位变换导出为 GLB（Y 向上、只含位置与法线，无材质），返回 relative。"""
    obj = bpy.data.objects.new("region_export", mesh)
    bpy.context.scene.collection.objects.link(obj)
    for other in bpy.context.view_layer.objects:
        other.select_set(False)
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    bpy.ops.export_scene.gltf(filepath=os.path.join(DIR, relative), export_format="GLB", use_selection=True, export_yup=True, export_materials="NONE", export_apply=False, export_texcoords=False)
    bpy.data.objects.remove(obj, do_unlink=True)
    return relative


def _range_errors(name, mesh, layer):
    """导出前自查，与合并时的硬规则一致：包围盒在允许范围与场景范围内，地形每轴不超过格子边长。"""
    low = [min(vertex.co[axis] for vertex in mesh.vertices) for axis in range(3)]
    high = [max(vertex.co[axis] for vertex in mesh.vertices) for axis in range(3)]
    box = f"{[round(value, 2) for value in low]} ~ {[round(value, 2) for value in high]}"
    errors = []
    for label, limit in (("允许范围", DATA["allowed"]), ("场景范围", DATA["bounds"])):
        if any(low[axis] < limit["min"][axis] - EPSILON or high[axis] > limit["max"][axis] + EPSILON for axis in range(3)):
            errors.append(f"{name} 的包围盒 {box} 超出{label} {limit['min']} ~ {limit['max']}")
    cell = DATA["grid"]["cellSize"]
    if layer == TERRAIN and any(high[axis] - low[axis] > cell[axis] + EPSILON for axis in range(3)):
        errors.append(f"地形物件 {name} 的包围盒 {box} 有轴超过格子边长 {cell}，需要拆成几件")
    return errors


def _collect(obj, mesh, originals, seen, result, errors):
    """把一个可改网格物体归入 result 的 add / modify，问题记入 errors。没有面的物体不算存在。originals 为 {原始可改 ID: 条目}。"""
    if not mesh.polygons:
        return
    nav = obj.get("nav")
    obj_id = obj.get("region_id")
    if obj_id in originals and obj_id not in seen:
        seen.add(obj_id)
        if nav not in NAVS:
            errors.append(f"{obj.name} 的 nav 不合法：{nav!r}，可选 {' / '.join(NAVS)}")
            return
        entry = {"id": obj_id}
        layer = _layer(obj)
        if layer is None:
            errors.append(f"{obj.name} 的 layer 不合法：{obj.get('layer')!r}，可选 {' / '.join(LAYERS)}")
            return
        if _signature(mesh) != obj.get("region_sig"):
            problems = _range_errors(obj.name, mesh, layer)
            if problems:
                errors.extend(problems)
                return
            entry["mesh"] = _export_glb(mesh, f"out/{_safe(obj_id)}.glb")
            entry["transform"] = {"position": [0.0, 0.0, 0.0]}
        if nav != obj.get("region_nav"):
            entry["nav"] = nav
        if layer != originals[obj_id].get("layer", STRUCTURE):
            entry["layer"] = layer
        if len(entry) > 1:
            result["modify"].append(entry)
        return
    if nav not in NAVS:
        errors.append(f"新物体 {obj.name} 没有设置 nav，用 region.add(obj, nav) 加入")
        return
    layer = _layer(obj)
    if layer is None:
        errors.append(f"新物体 {obj.name} 的 layer 不合法：{obj.get('layer')!r}，可选 {' / '.join(LAYERS)}")
        return
    problems = _range_errors(obj.name, mesh, layer)
    if problems:
        errors.extend(problems)
        return
    _add_entry(obj, mesh, nav, layer, result)


def _layer(obj):
    """普通修改中物体的层：物体上设的 layer，缺省 structure；不合法时为 None。"""
    layer = obj.get("layer", STRUCTURE)
    return layer if layer in LAYERS else None


def _generated_layer():
    """生成时新物件的层：整格生成为地形，结构生成为结构。"""
    return TERRAIN if DATA["mode"] == "cell" else STRUCTURE


def _add_entry(obj, mesh, nav, layer, result):
    """网格导出到 out/ 并作为 add 条目写入 result；物体有 source 时一并写入。"""
    entry = {"name": obj.name}
    if obj.get("source"):
        entry["source"] = obj["source"]
    entry.update(mesh=_export_glb(mesh, f"out/new_{len(result['add']) + 1}_{_safe(obj.name)}.glb"), transform={"position": [0.0, 0.0, 0.0]}, nav=nav, layer=layer)
    result["add"].append(entry)


def _cell_errors(name, mesh):
    """整格生成：包围盒中心在本格 cellBox 内（左闭右开，与按 floor 归属一致）。"""
    if DATA["mode"] != "cell":
        return []
    low = [min(vertex.co[axis] for vertex in mesh.vertices) for axis in range(3)]
    high = [max(vertex.co[axis] for vertex in mesh.vertices) for axis in range(3)]
    center = [(low[axis] + high[axis]) / 2 for axis in range(3)]
    cell = DATA["cellBox"]
    if all(cell["min"][axis] <= center[axis] < cell["max"][axis] for axis in range(3)):
        return []
    return [f"{name} 的包围盒中心 {[round(value, 2) for value in center]} 不在本格 {cell['min']} ~ {cell['max']} 内，会被算成邻格的物件"]


def _collect_generated(obj, mesh, originals, seen, result, errors):
    """生成规则：可改集合里每个有面的网格物体都作为新物件导出（改过的原件也算），原样留着的粗层物件报错。seen 不使用，全部原件都删除。"""
    if not mesh.polygons:
        return
    obj_id = obj.get("region_id")
    if obj_id in originals and _signature(mesh) == obj.get("region_sig"):
        errors.append(f"粗层物件 {obj_id} 还原样留着：生成要把它替换掉。改造它，或建好替代物之后 region.remove 它")
        return
    nav, source = obj.get("nav"), obj.get("source")
    sources = [item["id"] for item in DATA.get("sources", [])]
    layer = _generated_layer()
    problems = _range_errors(obj.name, mesh, layer) + _cell_errors(obj.name, mesh)
    if nav not in NAVS:
        problems.append(f"{obj.name} 的 nav 不合法：{nav!r}，可选 {' / '.join(NAVS)}；用 region.add(obj, nav, source=...) 加入")
    if not source:
        problems.append(f"{obj.name} 没有写 source：用 region.add(obj, nav, source=\"<来源 ID>\") 写明它细化的是哪个被替换物件的来源")
    elif sources and source not in sources:
        problems.append(f"{obj.name} 的 source {source} 不是这一块被替换物件的来源（{'、'.join(sources)}）")
    if problems:
        errors.extend(problems)
        return
    _add_entry(obj, mesh, nav, layer, result)


def _checked_notes(notes):
    """告警说明 [{"code", "note"}]：都要是字符串，否则抛 RegionError。"""
    if not isinstance(notes, (list, tuple)) or not all(isinstance(item, dict) and isinstance(item.get("code"), str) and isinstance(item.get("note"), str) for item in notes):
        raise RegionError("notes 必须是 [{\"code\": \"<告警代码>\", \"note\": \"<说明>\"}, ...]")
    return [{"code": item["code"], "note": item["note"]} for item in notes]


def export(summary, notes=None):
    """把可改集合的最终状态写成 result.json 与 out/*.glb，返回写出的 dict。notes 为告警回传后对保留告警的说明，写进 warningNotes。有问题时抛 RegionError 且不写 result.json。"""
    _require()
    warning_notes = _checked_notes(notes) if notes is not None else None
    result_path = os.path.join(DIR, "result.json")
    if os.path.exists(result_path):
        os.remove(result_path)
    shutil.rmtree(os.path.join(DIR, "out"), ignore_errors=True)
    os.makedirs(os.path.join(DIR, "out"))
    if _unlocks:
        result = {"unlockRequests": [dict(item) for item in _unlocks], "summary": summary}
        _write(result_path, result)
        print(f"导出：已提交 {len(_unlocks)} 条扩选申请，未导出网格")
        return result
    originals = _originals()
    seen = set()
    result = {"add": [], "modify": [], "remove": []}
    errors = []
    collect = _collect_generated if DATA.get("kind") == "generate" else _collect
    # 名字仍等于自身 ID 的排在前面：复制品与原件同 ID 时，由原件保留该 ID
    for obj in sorted(_collection(EDITABLE).objects, key=lambda item: (item.name != item.get("region_id"), item.name)):
        if obj.type != "MESH":
            errors.append(f"{obj.name} 不是网格物体，先转换成网格或移出可改集合")
            continue
        mesh = _world_mesh(obj)
        try:
            collect(obj, mesh, originals, seen, result, errors)
        finally:
            bpy.data.meshes.remove(mesh)
    if errors:
        raise RegionError("\n".join(errors))
    result["remove"] = sorted(originals.keys() - seen)
    if warning_notes is not None:
        result["warningNotes"] = warning_notes
    result["summary"] = summary
    _write(result_path, result)
    print(f"导出：新增 {len(result['add'])}，修改 {len(result['modify'])}，删除 {len(result['remove'])}")
    return result


def _main(argv):
    if len(argv) == 4 and argv[0] == "render":
        load(argv[1])
        render(argv[2], argv[3])
        return 0
    if len(argv) == 2 and argv[0] == "blend":
        load(argv[1])
        print(f"已保存：{save_blend()}")
        return 0
    print(USAGE)
    return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(_main(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []))
