"""最小 GLB（二进制 glTF 2.0）读取：网格顶点位置与三角形下标，用于计算世界包围盒和在 Blender 中直接建 BVH。不依赖第三方库。"""
import json
import struct

from . import mathutil

MAGIC = b"glTF"
CHUNK_JSON = 0x4E4F534A
CHUNK_BIN = 0x004E4942
FLOAT = 5126
VEC3_SIZE = 12
INDEX_FORMATS = {5121: "B", 5123: "H", 5125: "I"}
TRIANGLES = 4
DRACO = "KHR_draco_mesh_compression"
IDENTITY_TRANSFORM = (mathutil.IDENTITY, [0.0, 0.0, 0.0])


class GlbError(Exception):
    """GLB 无法读取，消息为中文说明。"""


def load_mesh(path):
    """返回 (points, triangles)：points 为文件内全部网格顶点（已应用节点变换），Z 向上 [[x, y, z], ...]；triangles 为 [(a, b, c), ...]，下标指向 points。

    只有 mode 为三角形（4，缺省值）的图元产生三角形，其他图元只取顶点。坐标转换是旋转，不改变三角形绕向。
    """
    try:
        with open(path, "rb") as handle:
            blob = handle.read()
    except OSError as error:
        raise GlbError(f"无法读取 GLB：{error}") from error
    document, binary = _chunks(blob)
    if DRACO in document.get("extensionsRequired", []):
        raise GlbError("不支持 Draco 压缩（KHR_draco_mesh_compression）")
    try:
        points, triangles = [], []
        for node, transform in _mesh_nodes(document):
            for primitive in document["meshes"][node["mesh"]]["primitives"]:
                positions = _positions(document, binary, primitive)
                offset = len(points)
                points.extend(mathutil.apply(transform, point) for point in positions)
                if primitive.get("mode", TRIANGLES) != TRIANGLES:
                    continue
                indices = _indices(document, binary, primitive, len(positions))
                triangles.extend((offset + indices[k], offset + indices[k + 1], offset + indices[k + 2]) for k in range(0, len(indices) - 2, 3))
    except (KeyError, IndexError, TypeError, ValueError, struct.error) as error:
        raise GlbError(f"GLB 结构无效：{error!r}") from error
    if not points:
        raise GlbError("GLB 内没有网格顶点")
    return [[x, -z, y] for x, y, z in points], triangles


def load_points(path):
    """返回文件内全部网格顶点（已应用节点变换），Z 向上：[[x, y, z], ...]。"""
    return load_mesh(path)[0]


def _chunks(blob):
    """拆出 JSON 与 BIN 块。"""
    if len(blob) < 12 or blob[:4] != MAGIC:
        raise GlbError("不是 GLB 文件（文件头不是 glTF）")
    version, total = struct.unpack_from("<II", blob, 4)
    if version != 2:
        raise GlbError(f"只支持 glTF 2.0，文件版本为 {version}")
    if total > len(blob):
        raise GlbError(f"GLB 文件被截断：声明 {total} 字节，实际 {len(blob)} 字节")
    document, binary, offset = None, None, 12
    while offset + 8 <= total:
        size, kind = struct.unpack_from("<II", blob, offset)
        body = blob[offset + 8:offset + 8 + size]
        if len(body) < size:
            raise GlbError("GLB 块长度超出文件")
        if kind == CHUNK_JSON and document is None:
            document = _parse_json(body)
        elif kind == CHUNK_BIN and binary is None:
            binary = body
        offset += 8 + size
    if document is None:
        raise GlbError("GLB 缺少 JSON 块")
    if binary is None:
        raise GlbError("GLB 缺少 BIN 块")
    return document, binary


def _parse_json(body):
    try:
        document = json.loads(body.decode("utf-8"))
    except ValueError as error:
        raise GlbError(f"GLB 的 JSON 块无法解析：{error}") from error
    if not isinstance(document, dict):
        raise GlbError("GLB 的 JSON 块不是对象")
    return document


def _mesh_nodes(document):
    """默认场景下所有带网格的节点及其世界变换（glTF 空间）。"""
    nodes = document.get("nodes", [])
    scenes = document.get("scenes", [])
    if scenes:
        roots = scenes[document.get("scene", 0)].get("nodes", [])
    else:
        children = {child for node in nodes for child in node.get("children", [])}
        roots = [index for index in range(len(nodes)) if index not in children]
    result = []
    for index in roots:
        _walk(nodes, index, IDENTITY_TRANSFORM, frozenset(), result)
    return result


def _walk(nodes, index, parent, ancestors, result):
    if index in ancestors:
        raise GlbError("GLB 节点层级存在循环")
    node = nodes[index]
    transform = mathutil.compose(parent, _node_transform(node))
    if "mesh" in node:
        result.append((node, transform))
    for child in node.get("children", []):
        _walk(nodes, child, transform, ancestors | {index}, result)


def _node_transform(node):
    """节点局部变换：matrix（列主序）或 T·R·S。"""
    if "matrix" in node:
        m = node["matrix"]
        return tuple(tuple(m[col * 4 + row] for col in range(3)) for row in range(3)), [m[12], m[13], m[14]]
    x, y, z, w = node.get("rotation", [0.0, 0.0, 0.0, 1.0])
    rotation = (
        (1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)),
        (2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)),
        (2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)),
    )
    return mathutil.mat_mul(rotation, mathutil.diag(node.get("scale", [1.0, 1.0, 1.0]))), list(node.get("translation", [0.0, 0.0, 0.0]))


def _positions(document, binary, primitive):
    """图元的 POSITION 顶点（局部、glTF 空间）。"""
    if DRACO in primitive.get("extensions", {}):
        raise GlbError("不支持 Draco 压缩（KHR_draco_mesh_compression）")
    accessor_index = primitive["attributes"].get("POSITION")
    if accessor_index is None:
        return []
    accessor = document["accessors"][accessor_index]
    if "bufferView" not in accessor or "sparse" in accessor:
        raise GlbError("POSITION 访问器缺少 bufferView 或使用了 sparse，不支持")
    if accessor["componentType"] != FLOAT or accessor["type"] != "VEC3":
        raise GlbError("POSITION 必须是 float32 的 VEC3")
    count = accessor["count"]
    start, stride = _view_range(document, binary, accessor, VEC3_SIZE, count, "POSITION")
    return [list(struct.unpack_from("<3f", binary, start + stride * index)) for index in range(count)]


def _view_range(document, binary, accessor, item_size, count, name):
    """访问器数据在 BIN 块内的 (起点, 步长)；越界时抛 GlbError。"""
    view = document["bufferViews"][accessor["bufferView"]]
    if view["buffer"] != 0 or "uri" in document["buffers"][0]:
        raise GlbError("只支持由 BIN 块承载的 buffer 0")
    stride = view.get("byteStride", item_size)
    view_start = view.get("byteOffset", 0)
    start = view_start + accessor.get("byteOffset", 0)
    if count and start + stride * (count - 1) + item_size > min(view_start + view["byteLength"], len(binary)):
        raise GlbError(f"{name} 数据超出缓冲范围")
    return start, stride


def _indices(document, binary, primitive, vertex_count):
    """三角形图元的顶点下标；没有 indices 时按顶点顺序。glTF 不允许下标缓冲带 byteStride，忽略步长。"""
    if "indices" not in primitive:
        return list(range(vertex_count))
    accessor = document["accessors"][primitive["indices"]]
    code = INDEX_FORMATS.get(accessor["componentType"])
    if code is None or "bufferView" not in accessor or "sparse" in accessor:
        raise GlbError("indices 访问器必须是无符号 8 / 16 / 32 位整型、带 bufferView 且不用 sparse")
    count = accessor["count"]
    start, _ = _view_range(document, binary, accessor, struct.calcsize(code), count, "indices")
    indices = struct.unpack_from(f"<{count}{code}", binary, start)
    if indices and max(indices) >= vertex_count:
        raise GlbError(f"indices 下标超出顶点数 {vertex_count}")
    return indices
