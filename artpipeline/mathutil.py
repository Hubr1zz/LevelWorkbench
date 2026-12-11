"""纯 Python 向量、变换、包围盒与视锥工具。Blender 内外共用，不依赖第三方库。

变换表示为 (linear, translation)：linear 为 3x3 行主序矩阵，world = linear · local + translation。
"""
import math

IDENTITY = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))


def add(a, b): return [a[0] + b[0], a[1] + b[1], a[2] + b[2]]


def sub(a, b): return [a[0] - b[0], a[1] - b[1], a[2] - b[2]]


def mul(a, s): return [a[0] * s, a[1] * s, a[2] * s]


def dot(a, b): return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def cross(a, b): return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def length(a): return math.sqrt(dot(a, a))


def normalize(a):
    size = length(a)
    if size == 0:
        return [0.0, 0.0, 0.0]
    return mul(a, 1.0 / size)


def distance_xy(a, b): return math.hypot(a[0] - b[0], a[1] - b[1])


def mat_mul(a, b):
    return tuple(tuple(sum(a[row][k] * b[k][col] for k in range(3)) for col in range(3)) for row in range(3))


def mat_vec(m, v): return [dot(m[0], v), dot(m[1], v), dot(m[2], v)]


def diag(values): return ((values[0], 0.0, 0.0), (0.0, values[1], 0.0), (0.0, 0.0, values[2]))


def euler_matrix(degrees):
    """Blender XYZ 欧拉：R = Rz · Ry · Rx。"""
    rx, ry, rz = (math.radians(value) for value in degrees)
    cx, sx, cy, sy, cz, sz = math.cos(rx), math.sin(rx), math.cos(ry), math.sin(ry), math.cos(rz), math.sin(rz)
    matrix_x = ((1.0, 0.0, 0.0), (0.0, cx, -sx), (0.0, sx, cx))
    matrix_y = ((cy, 0.0, sy), (0.0, 1.0, 0.0), (-sy, 0.0, cy))
    matrix_z = ((cz, -sz, 0.0), (sz, cz, 0.0), (0.0, 0.0, 1.0))
    return mat_mul(matrix_z, mat_mul(matrix_y, matrix_x))


def make_transform(position=None, rotation_deg=None, scale=None):
    """位置 + 旋转 + 缩放（先缩放后旋转再平移）。scale 可为数字或三元组。"""
    if scale is None:
        scale = 1.0
    if isinstance(scale, (int, float)):
        scale = [scale, scale, scale]
    linear = mat_mul(euler_matrix(rotation_deg or [0, 0, 0]), diag(scale))
    return linear, list(position or [0.0, 0.0, 0.0])


def compose(parent, child):
    """先应用 child，再应用 parent。"""
    parent_linear, parent_translation = parent
    child_linear, child_translation = child
    return mat_mul(parent_linear, child_linear), add(parent_translation, mat_vec(parent_linear, child_translation))


def apply(transform, point):
    linear, translation = transform
    return add(mat_vec(linear, point), translation)


def primitive_local_aabb(proxy):
    """基本体局部包围盒（原点在底面中心，向 +Z 生长）。网格代理返回 None。"""
    if proxy.get("kind") != "primitive":
        return None
    shape, dims = proxy["shape"], proxy["dims"]
    if shape == "frustum":
        radius, height = max(dims["radiusBottom"], dims["radiusTop"]), dims["height"]
    elif shape in ("cylinder", "capsule"):
        radius, height = dims["radius"], dims["height"]
    elif shape == "sphere":
        radius, height = dims["radius"], dims["radius"] * 2
    elif shape == "box":
        return [-dims["x"] / 2, -dims["y"] / 2, 0.0], [dims["x"] / 2, dims["y"] / 2, dims["z"]]
    else:
        return None
    return [-radius, -radius, 0.0], [radius, radius, height]


def aabb_corners(box):
    low, high = box
    return [[x, y, z] for x in (low[0], high[0]) for y in (low[1], high[1]) for z in (low[2], high[2])]


def aabb_of_points(points):
    return [min(p[i] for p in points) for i in range(3)], [max(p[i] for p in points) for i in range(3)]


def transform_aabb(box, transform):
    """旋转局部 8 角后取轴对齐包围盒。"""
    return aabb_of_points([apply(transform, corner) for corner in aabb_corners(box)])


def aabb_union(boxes):
    boxes = list(boxes)
    return [min(b[0][i] for b in boxes) for i in range(3)], [max(b[1][i] for b in boxes) for i in range(3)]


def aabb_center(box): return [(box[0][i] + box[1][i]) / 2 for i in range(3)]


def aabb_gap(a, b):
    """两个包围盒之间的欧氏间隙，相交或接触为 0。"""
    return math.sqrt(sum(max(0.0, a[0][i] - b[1][i], b[0][i] - a[1][i]) ** 2 for i in range(3)))


def point_aabb_distance(point, box):
    return math.sqrt(sum(max(0.0, box[0][i] - point[i], point[i] - box[1][i]) ** 2 for i in range(3)))


def point_in_aabb(point, box): return all(box[0][i] <= point[i] <= box[1][i] for i in range(3))


def aabb_inside(inner, outer): return all(outer[0][i] <= inner[0][i] and inner[1][i] <= outer[1][i] for i in range(3))


def point_in_polygon(x, y, polygon):
    inside = False
    count = len(polygon)
    for index in range(count):
        x1, y1 = polygon[index]
        x2, y2 = polygon[(index + 1) % count]
        if (y1 > y) == (y2 > y):
            continue
        if x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def polygon_area(polygon):
    count = len(polygon)
    twice = sum(polygon[i][0] * polygon[(i + 1) % count][1] - polygon[(i + 1) % count][0] * polygon[i][1] for i in range(count))
    return abs(twice) / 2


def camera_basis(position, target):
    """返回 (forward, right, up)，上方向固定 +Z；正对竖直方向时以 +Y 为参考上方向。"""
    forward = normalize(sub(target, position))
    reference_up = [0.0, 0.0, 1.0]
    if abs(dot(forward, reference_up)) > 0.9999:
        reference_up = [0.0, 1.0, 0.0]
    right = normalize(cross(forward, reference_up))
    return forward, right, cross(right, forward)


def in_frustum(point, position, target, fov_deg, aspect):
    """fov_deg 为水平视场角；竖直视场由画幅宽高比推出。只要求在相机前方，不设远近裁剪面。"""
    forward, right, up = camera_basis(position, target)
    offset = sub(point, position)
    depth = dot(offset, forward)
    if depth <= 0:
        return False
    half_width = math.tan(math.radians(fov_deg) / 2) * depth
    return abs(dot(offset, right)) <= half_width and abs(dot(offset, up)) <= half_width / aspect
