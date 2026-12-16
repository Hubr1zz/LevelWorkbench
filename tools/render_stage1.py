"""阶段一渲染（规范 3.9、第 7 节），在 Blender 中运行：

blender -b --factory-startup --python tools/render_stage1.py -- <scene.json> [--out <目录>] [--width 1920] [--mode reach|stand] [--update-scene] [--json <summary.json>]

各机位输出灰模图 <cameraId>_clay.png；有 navigation 时另出分区图 <cameraId>_zones.png 和正交俯视分区图 zone_map.png。
另导出工作台 3D 视图用的代理体网格 proxies.glb 与说明 proxies.json（不计入摘要的 outputs）。
"""
import argparse
import json
import math
import os
import sys

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(TOOLS_DIR), TOOLS_DIR]

import bpy  # noqa: E402
from mathutils import Matrix, Vector  # noqa: E402

from artpipeline import navigation  # noqa: E402
from artpipeline.model import load_scene  # noqa: E402
from blender_build import SceneBuild, link_object, mesh_object, primitive_bmesh  # noqa: E402

DEFAULT_WIDTH = 1920
SAMPLES = 16
SLOTS = ("walkable", "unreachable", "water", "blocked", "decor", "vista", "spawn")
SLOT_INDEX = {category: index for index, category in enumerate(SLOTS)}
ZONE_COLORS = {"walkable": "#639922", "unreachable": "#C0DD97", "water": "#5DCAA5", "blocked": "#888780", "decor": "#AFA9EC", "vista": "#B5D4F4", "spawn": "#D85A30"}
CLAY_COLOR = "#8A8A8A"
WORLD_GREY = 0.35
SUN_ELEVATION, SUN_AZIMUTH, SUN_STRENGTH = 50.0, 135.0, 3.0
FALL_WIDTH = 0.6
VOID_FALL_DEPTH = 50.0
# (间距, 线宽, 压暗比例, 开始淡出距离, 完全淡出距离)
GRID_LEVELS = ((1.0, 0.03, 0.10, 40.0, 80.0), (10.0, 0.15, 0.25, 400.0, 800.0))
GRID_NORMAL_LIMIT = 0.9
PROXY_MESH = "proxies.glb"
PROXY_INFO = "proxies.json"
PROXY_TERRAIN_MAX_CELLS = 256  # 3D 视图里地形每边最多的格数；分析与出图仍用原精度
ZONE_PREFIX = "zone_"


# ---- 材质 ----
def _linear(hex_color):
    """sRGB 十六进制 → 线性 RGBA。"""
    channels = [int(hex_color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    return tuple(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels) + (1.0,)


def _node_tree(owner):
    if owner.node_tree is None:
        owner.use_nodes = True
    return owner.node_tree


def _math(tree, operation, first, second):
    """Math 节点：参数为输出插口或常数，返回输出插口。"""
    node = tree.nodes.new("ShaderNodeMath")
    node.operation = operation
    for socket, value in zip(node.inputs, (first, second)):
        if isinstance(value, (int, float)):
            socket.default_value = value
        else:
            tree.links.new(value, socket)
    return node.outputs[0]


def _vector_math(tree, operation, first, second):
    node = tree.nodes.new("ShaderNodeVectorMath")
    node.operation = operation
    tree.links.new(first, node.inputs[0])
    if second is not None:
        node.inputs[1].default_value = (second, second, second)
    return node.outputs["Vector"]


def _separate(tree, vector):
    node = tree.nodes.new("ShaderNodeSeparateXYZ")
    tree.links.new(vector, node.inputs[0])
    return node.outputs


def _grid_group():
    """世界坐标网格线：输出乘到底色上的系数。只画与表面相切的轴向线（地面不画 Z 向线），细线随相机距离淡出。"""
    group = bpy.data.node_groups.new("ap_grid", "ShaderNodeTree")
    group.interface.new_socket("Factor", in_out="OUTPUT", socket_type="NodeSocketFloat")
    geometry = group.nodes.new("ShaderNodeNewGeometry")
    distance = group.nodes.new("ShaderNodeCameraData").outputs["View Distance"]
    normal = _separate(group, _vector_math(group, "ABSOLUTE", geometry.outputs["Normal"], None))
    tangent = [_math(group, "LESS_THAN", normal[axis], GRID_NORMAL_LIMIT) for axis in range(3)]
    factor = 1.0
    for spacing, width, darken, fade_start, fade_end in GRID_LEVELS:
        scaled = _vector_math(group, "ADD", _vector_math(group, "DIVIDE", geometry.outputs["Position"], spacing), 0.5)
        offset = _separate(group, _vector_math(group, "ABSOLUTE", _vector_math(group, "SUBTRACT", _vector_math(group, "FRACTION", scaled, None), 0.5), None))
        lines = [_math(group, "MULTIPLY", _math(group, "LESS_THAN", offset[axis], width / 2 / spacing), tangent[axis]) for axis in range(3)]
        line = _math(group, "MAXIMUM", _math(group, "MAXIMUM", lines[0], lines[1]), lines[2])
        fade = group.nodes.new("ShaderNodeMapRange")
        fade.interpolation_type = "SMOOTHSTEP"
        group.links.new(distance, fade.inputs["Value"])
        fade.inputs["From Min"].default_value, fade.inputs["From Max"].default_value = fade_start, fade_end
        fade.inputs["To Min"].default_value, fade.inputs["To Max"].default_value = 1.0, 0.0
        darkness = _math(group, "MULTIPLY", _math(group, "MULTIPLY", line, fade.outputs["Result"]), -darken)
        factor = _math(group, "MULTIPLY", _math(group, "ADD", darkness, 1.0), factor)
    output = group.nodes.new("NodeGroupOutput")
    group.links.new(factor, output.inputs["Factor"])
    return group


def _material(name, hex_color, grid):
    material = bpy.data.materials.new(name)
    tree = _node_tree(material)
    principled = next(node for node in tree.nodes if node.type == "BSDF_PRINCIPLED")
    principled.inputs["Roughness"].default_value = 1.0
    principled.inputs["Specular IOR Level"].default_value = 0.1
    color = tree.nodes.new("ShaderNodeRGB")
    color.outputs[0].default_value = _linear(hex_color)
    grid_node = tree.nodes.new("ShaderNodeGroup")
    grid_node.node_tree = grid
    scale = tree.nodes.new("ShaderNodeVectorMath")
    scale.operation = "SCALE"
    tree.links.new(color.outputs[0], scale.inputs[0])
    tree.links.new(grid_node.outputs["Factor"], scale.inputs["Scale"])
    tree.links.new(scale.outputs["Vector"], principled.inputs["Base Color"])
    return material


class _Palette:
    """每个网格都有 len(SLOTS) 个材质槽，面按类别取槽位；切换灰模 / 分区只换槽里的材质。"""

    def __init__(self):
        grid = _grid_group()
        self.clay = [_material("clay", CLAY_COLOR, grid)] * len(SLOTS)
        self.zones = [_material(f"{ZONE_PREFIX}{category}", ZONE_COLORS[category], grid) for category in SLOTS]
        self.meshes = []

    def register(self, obj):
        for material in self.clay:
            obj.data.materials.append(material)
        self.meshes.append(obj.data)

    def apply(self, materials):
        for mesh in self.meshes:
            for index, material in enumerate(materials):
                mesh.materials[index] = material


# ---- 着色 ----
def _fill(obj, category): obj.data.polygons.foreach_set("material_index", [SLOT_INDEX[category]] * len(obj.data.polygons))


def _paint_owner(owner, categories):
    for obj, start, count in owner.pieces:
        obj.data.polygons.foreach_set("material_index", [SLOT_INDEX[category] for category in categories[start:start + count]])


def _terrain_categories(terrain, result):
    """地形按判定网格逐格着色：每个面取其中心所在格的类别，没有类别的面为阻挡。"""
    cells = result.terrain_cells()
    categories = []
    for poly in terrain.polys:
        x = sum(terrain.verts[index].x for index in poly) / len(poly)
        y = sum(terrain.verts[index].y for index in poly) / len(poly)
        categories.append(cells.get(result.grid.cell_of(x, y), navigation.BLOCKED))
    return categories


def _owner_categories(build, result):
    """每个 owner 各面的类别：{owner_id: [类别]}，含地形。"""
    poly_categories = result.poly_categories()
    categories = {}
    for owner in build.owners.values():
        if owner.nav_offset is None:
            categories[owner.id] = [owner.nav] * len(owner.polys)
            continue
        categories[owner.id] = [poly_categories.get(owner.nav_offset + index, navigation.BLOCKED) for index in range(len(owner.polys))]
    if build.terrain is not None:
        categories[build.terrain.id] = _terrain_categories(build.terrain, result)
    return categories


def _paint(build, categories):
    for owner in build.all_owners():
        _paint_owner(owner, categories[owner.id])


# ---- 3D 视图用的导出 ----
def _expected_heights(scene):
    """{owner_id: (模板 ID 或 None, 预期世界高度 [min, max] 或 None)}：形体取自身的 expectedHeight，否则取模板的乘以缩放。"""
    templates = scene.index("templates")
    result = {}
    for form in scene.data["forms"]:
        template = templates.get(form.get("template"))
        expected = form.get("expectedHeight")
        if expected is None and template and "expectedHeight" in template:
            scale = form.get("transform", {}).get("scale", 1)
            scale_z = scale if isinstance(scale, (int, float)) else scale[2]
            expected = [value * scale_z for value in template["expectedHeight"]]
        result[form["id"]] = (form.get("template"), expected)
    for colony in scene.data["colonies"]:
        for instance in scene.instances(colony):
            template = templates.get(instance["templateId"])
            expected = [value * instance["scale"] for value in template["expectedHeight"]] if template and "expectedHeight" in template else None
            result[instance["id"]] = (instance["templateId"], expected)
    return result


def _owner_kind(owner):
    if owner.id == navigation.TERRAIN:
        return "terrain"
    return "instance" if owner.group != owner.id else "form"


def _coarse_terrain(terrain, categories, materials):
    """3D 视图用的降采样地形：每边不超过 PROXY_TERRAIN_MAX_CELLS 格，顶点取原网格上的点，粗格的类别取它盖住的原面里最多的一类。
    原网格不超限时返回 None。地形网格的顶点与面都按行排列（见 blender_build 的两个 *_grid）。"""
    columns = max(terrain.polys[0]) - 1
    rows = len(terrain.verts) // columns
    step = math.ceil(max(columns - 1, rows - 1) / PROXY_TERRAIN_MAX_CELLS)
    if step <= 1:
        return None
    picks_i = list(range(0, columns - 1, step)) + [columns - 1]
    picks_j = list(range(0, rows - 1, step)) + [rows - 1]
    verts = [terrain.verts[j * columns + i] for j in picks_j for i in picks_i]
    width = len(picks_i)
    corners = [(index % columns, index // columns) for index in terrain.polys[0]]  # 沿用原网格的绕行方向，法线才朝上
    polys = [tuple((j + dj) * width + i + di for di, dj in corners) for j in range(len(picks_j) - 1) for i in range(width - 1)]
    obj = mesh_object(f"{terrain.id}_coarse", verts, polys)
    for material in materials:
        obj.data.materials.append(material)
    if categories is None:
        return obj
    slots = []
    for j in range(len(picks_j) - 1):
        for i in range(width - 1):
            counts = {}
            for fine_j in range(picks_j[j], picks_j[j + 1]):
                for category in categories[fine_j * (columns - 1) + picks_i[i]:fine_j * (columns - 1) + picks_i[i + 1]]:
                    counts[category] = counts.get(category, 0) + 1
            slots.append(SLOT_INDEX[max(counts, key=counts.get)])
    obj.data.polygons.foreach_set("material_index", slots)
    return obj


def _export_proxies(scene, build, categories, out_dir, palette):
    """全部代理体、地形与标记物导出为一个 GLB（世界坐标、Y 向上）：每个物体带自定义属性 owner，面按材质分组，材质名为 zone_<类别>。
    同目录的 proxies.json 记录每个 owner 的归属、包围盒、各类别面数与预期高度。"""
    expected = _expected_heights(scene)
    owners = []
    for owner in build.all_owners():
        if owner.box is None:
            continue
        for obj, _, _ in owner.pieces:
            obj["owner"] = owner.id
        counts = {}
        for category in (categories or {}).get(owner.id, []):
            counts[category] = counts.get(category, 0) + 1
        template, height = expected.get(owner.id, (None, None))
        box = {"min": [round(value, 3) for value in owner.box[0]], "max": [round(value, 3) for value in owner.box[1]]}
        owners.append({"id": owner.id, "group": owner.group, "kind": _owner_kind(owner), "nav": owner.nav, "template": template, "expectedHeight": height, "aabb": box, "categories": counts})
    coarse = None
    hidden = set()
    if build.terrain is not None:
        coarse = _coarse_terrain(build.terrain, (categories or {}).get(build.terrain.id), palette.zones if categories is not None else palette.clay)
    if coarse is not None:
        coarse["owner"] = build.terrain.id
        hidden = {obj for obj, _, _ in build.terrain.pieces}
    bpy.context.view_layer.update()
    for obj in bpy.data.objects:
        obj.select_set(obj.type == "MESH" and obj not in hidden)
    bpy.ops.export_scene.gltf(filepath=os.path.join(out_dir, PROXY_MESH), export_format="GLB", use_selection=True, export_yup=True, export_materials="EXPORT", export_apply=False, export_texcoords=False, export_extras=True)
    with open(os.path.join(out_dir, PROXY_INFO), "w", encoding="utf-8") as handle:
        json.dump({"zones": categories is not None, "owners": owners}, handle, ensure_ascii=False)
    if coarse is not None:
        bpy.data.meshes.remove(coarse.data)


# ---- 标记物 ----
def _marker(name, proxy, position, category, palette):
    """不进任何 BVH 的标记物（瀑布细条、出生点胶囊）。"""
    bm = primitive_bmesh(proxy)
    mesh = bpy.data.meshes.new(name)
    bm.to_mesh(mesh)
    bm.free()
    obj = link_object(name, mesh, Matrix.Translation(position))
    palette.register(obj)
    _fill(obj, category)


def _add_falls(scene, palette):
    water_index = scene.index("water")
    for water in scene.data["water"]:
        if water["kind"] != "fall":
            continue
        target = water_index.get(water["to"])
        bottom = water["lip"][2] - VOID_FALL_DEPTH
        if target is not None and target["kind"] == "pool":
            bottom = target["level"]
        height = water["lip"][2] - bottom
        if height <= 0:
            continue
        proxy = {"kind": "primitive", "shape": "box", "dims": {"x": FALL_WIDTH, "y": FALL_WIDTH, "z": height}}
        _marker(f"fall/{water['id']}", proxy, [water["lip"][0], water["lip"][1], bottom], "water", palette)


def _add_spawn(scene, palette):
    spawn = scene.data.get("navigation", {}).get("spawn")
    if spawn is None:
        return
    height = scene.data["meta"]["scale"]["characterHeight"]
    proxy = {"kind": "primitive", "shape": "capsule", "dims": {"radius": height / 6, "height": height}}
    _marker("spawn", proxy, spawn, "spawn", palette)


# ---- 场景设置 ----
def _setup_render(width):
    scene = bpy.context.scene
    engines = {item.identifier for item in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items}
    scene.render.engine = "BLENDER_EEVEE_NEXT" if "BLENDER_EEVEE_NEXT" in engines else "BLENDER_EEVEE"
    scene.eevee.taa_render_samples = SAMPLES
    scene.render.film_transparent = False
    scene.render.resolution_percentage = 100
    scene.render.resolution_x = width
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGB"
    scene.view_settings.view_transform = "Standard"
    scene.view_settings.look = "None"
    world = bpy.data.worlds.new("neutral")
    background = next(node for node in _node_tree(world).nodes if node.type == "BACKGROUND")
    background.inputs["Color"].default_value = (WORLD_GREY, WORLD_GREY, WORLD_GREY, 1.0)
    background.inputs["Strength"].default_value = 1.0
    scene.world = world
    sun = bpy.data.lights.new("sun", "SUN")
    sun.energy = SUN_STRENGTH
    sun_object = link_object("sun", sun)
    elevation, azimuth = math.radians(SUN_ELEVATION), math.radians(SUN_AZIMUTH)
    toward_sun = Vector((math.cos(elevation) * math.cos(azimuth), math.cos(elevation) * math.sin(azimuth), math.sin(elevation)))
    sun_object.rotation_euler = toward_sun.to_track_quat("Z", "Y").to_euler()
    return sun


def _camera(name):
    data = bpy.data.cameras.new(name)
    obj = link_object(name, data)
    return obj, data


def _render(camera_object, height, path):
    scene = bpy.context.scene
    scene.camera = camera_object
    scene.render.resolution_y = height
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)


def _perspective(camera, bounds):
    obj, data = _camera(camera["id"])
    data.sensor_fit = "HORIZONTAL"
    data.angle = math.radians(camera["fovDeg"])
    data.clip_start = 0.1
    data.clip_end = (Vector(bounds["max"]) - Vector(bounds["min"])).length * 1.5
    obj.location = camera["position"]
    obj.rotation_euler = (Vector(camera["target"]) - Vector(camera["position"])).to_track_quat("-Z", "Y").to_euler()
    return obj


def _top_view(bounds, width):
    """正交俯视，图像上方为北，覆盖 bounds 平面范围。返回 (相机物体, 像素高度)。"""
    (min_x, min_y, min_z), (max_x, max_y, max_z) = bounds["min"], bounds["max"]
    extent_x, extent_y = max_x - min_x, max_y - min_y
    obj, data = _camera("zone_map")
    data.type = "ORTHO"
    data.ortho_scale = max(extent_x, extent_y)
    data.clip_start = 0.1
    data.clip_end = max_z - min_z + 20.0
    obj.location = ((min_x + max_x) / 2, (min_y + max_y) / 2, max_z + 10.0)
    return obj, max(1, round(width * extent_y / extent_x))


def _slice_view(camera, z_min, z_max):
    """把俯视相机收到一层：只画 z_min ~ z_max 之间的表面。"""
    camera.location.z = z_max
    camera.data.clip_start = 0.01
    camera.data.clip_end = z_max - z_min


def _slice_grid(scene):
    """分层的起点与层高：已有落地几何时取它的格子，否则取场景包围盒底面与默认层高。"""
    level_path = scene.resolve("level/level.json")
    if not os.path.isfile(level_path):
        return scene.data["meta"]["bounds"]["min"][2], navigation.SLICE_HEIGHT
    with open(level_path, encoding="utf-8") as handle:
        grid = json.load(handle)["grid"]
    return grid["origin"][2], grid["cellSize"][2]


# ---- 主流程 ----
def _arguments():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser(prog="render_stage1.py", description="阶段一灰模图与分区图（Blender 内运行）")
    parser.add_argument("scene")
    parser.add_argument("--out", help="输出目录，默认 <场景目录>/renders/stage1")
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    parser.add_argument("--mode", choices=["reach", "stand"])
    parser.add_argument("--update-scene", action="store_true", help="把输出路径写回场景 JSON")
    parser.add_argument("--json", dest="json_path", help="把摘要写入该 JSON 文件")
    return parser.parse_args(argv)


def _relative(scene, path): return os.path.relpath(path, scene.dir).replace("\\", "/")


def _update_scene(scene, outputs, slices):
    data = scene.data
    for camera in data["cameras"]:
        camera["stage1Render"] = _relative(scene, outputs[f"{camera['id']}_clay"])
        if f"{camera['id']}_zones" in outputs:
            camera["stage1ZoneRender"] = _relative(scene, outputs[f"{camera['id']}_zones"])
    if "zone_map" in outputs:
        data["navigation"]["zoneMap"] = _relative(scene, outputs["zone_map"])
        data["navigation"].pop("zoneSlices", None)
        if slices:
            data["navigation"]["zoneSlices"] = [{"zMin": z_min, "zMax": z_max, "path": _relative(scene, path)} for z_min, z_max, path in slices]
    with open(scene.path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def main():
    args = _arguments()
    scene = load_scene(args.scene)
    nav_data = scene.data.get("navigation")
    mode = args.mode or ("reach" if nav_data and "spawn" in nav_data else "stand")
    if mode == "reach" and "spawn" not in (nav_data or {}):
        print("错误：没有 navigation.spawn，不能使用 --mode reach")
        return 1
    out_dir = os.path.abspath(args.out or os.path.join(scene.dir, "renders", "stage1"))
    os.makedirs(out_dir, exist_ok=True)
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    build = SceneBuild(scene).build()
    for owner_id, message in build.load_errors:
        print(f"警告：{owner_id} {message}")
    palette = _Palette()
    for owner in build.all_owners():
        for obj, _, _ in owner.pieces:
            palette.register(obj)
    _add_falls(scene, palette)
    _add_spawn(scene, palette)
    result, categories = None, None
    if nav_data is None:
        print("没有 navigation：只出灰模图，跳过分区图与俯视分区图")
    else:
        result = navigation.analyze(scene, build.caster(), build.owner_info(), mode)
        categories = _owner_categories(build, result)
        _paint(build, categories)
    palette.apply(palette.zones)
    _export_proxies(scene, build, categories, out_dir, palette)
    sun = _setup_render(args.width)
    bounds = scene.data["meta"]["bounds"]
    height = max(1, round(args.width / scene.aspect))
    cameras = [(camera["id"], _perspective(camera, bounds)) for camera in scene.data["cameras"]]
    outputs, slices = {}, []
    passes = [("clay", palette.clay)] + ([("zones", palette.zones)] if result is not None else [])
    for suffix, materials in passes:
        palette.apply(materials)
        sun.use_shadow = suffix == "clay"
        for camera_id, camera_object in cameras:
            path = os.path.join(out_dir, f"{camera_id}_{suffix}.png")
            _render(camera_object, height, path)
            outputs[f"{camera_id}_{suffix}"] = path
    if result is not None:
        top_camera, top_height = _top_view(bounds, args.width)
        path = os.path.join(out_dir, "zone_map.png")
        _render(top_camera, top_height, path)
        outputs["zone_map"] = path
        layers = result.slices(*_slice_grid(scene))
        if len(layers) > 1:  # 只有一层时分层图与全高俯视图相同，不出
            for layer, z_min, z_max in layers:
                _slice_view(top_camera, z_min, z_max)
                path = os.path.join(out_dir, f"zone_map_{layer}.png")
                _render(top_camera, top_height, path)
                outputs[f"zone_map_{layer}"] = path
                slices.append((z_min, z_max, path))
    if args.update_scene:
        _update_scene(scene, outputs, slices)
    summary = {"mode": None, "counts": {}, "spawn_ok": None, "walkable_checks": [], "outputs": list(outputs.values())}
    if result is not None:
        checks = [{"id": target, "standable": standable, "reached": reached} for target, (standable, reached) in navigation.walkable_tallies(scene, result)]
        summary.update(mode=mode, counts=result.counts(), spawn_ok=result.spawn_ok, walkable_checks=checks)
    if args.json_path:
        with open(args.json_path, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, ensure_ascii=False, indent=2)
    _print_summary(summary)
    return 0


def _print_summary(summary):
    print("== 阶段一渲染 ==")
    if summary["mode"] is not None:
        mode_name = "可达性" if summary["mode"] == "reach" else "可站立"
        counts = " · ".join(f"{category} {count}" for category, count in summary["counts"].items())
        print(f"  模式：{mode_name}；候选数：{counts}")
        if summary["spawn_ok"] is False:
            print("  出生点下方没有可站立候选")
        for check in summary["walkable_checks"]:
            print(f"  walkable {check['id']}：可站立 {check['standable']}，搜索到 {check['reached']}")
    print(f"  输出 {len(summary['outputs'])} 张：")
    for path in summary["outputs"]:
        print(f"    {path}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
