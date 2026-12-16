"""可活动区域判定（规范 3.9 第 2–6 步）。纯 Python，对抽象的射线投射器工作，便于单元测试。

caster 需提供：
- hits_down(x, y)：自上而下的命中列表 [(z, normal_z, owner_id, poly_key), ...]，只含参与碰撞的物体；
- blocked_above(x, y, z, height)：点上方 height 内是否有碰撞体。
owner_info：{owner_id: (group_id, nav)}，地形为 {"terrain": ("terrain", "auto")}。
"""
import math
from collections import deque

from .mathutil import point_in_polygon

DEFAULT_MAX_SLOPE = 45.0
DEFAULT_STEP_HEIGHT = 0.5
DEFAULT_CELL_SIZE = 1.0
TERRAIN = "terrain"

WALKABLE, UNREACHABLE, WATER, BLOCKED = "walkable", "unreachable", "water", "blocked"
SLICE_HEIGHT = 16.0   # 分层俯视分区图的默认层高：与落地几何的默认格高一致
CATEGORIES = (WALKABLE, UNREACHABLE, WATER, BLOCKED)
PRIORITY = {category: rank for rank, category in enumerate(CATEGORIES)}
NEIGHBOURS = ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1))


class Character:
    """navigation.character 加默认值。jump_distance 为 None 表示不能跳。"""

    def __init__(self, scene):
        character = scene.data.get("navigation", {}).get("character", {})
        self.max_slope = character.get("maxSlopeDeg", DEFAULT_MAX_SLOPE)
        self.step_height = character.get("stepHeight", DEFAULT_STEP_HEIGHT)
        self.safe_fall = character.get("safeFall", self.step_height)
        self.jump_height = character.get("jumpHeight", self.step_height)
        self.jump_distance = character.get("jumpDistance")
        self.height = scene.data["meta"]["scale"]["characterHeight"]


class Grid:
    """bounds 平面范围上按 cellSize 划分的格子；格 (i, j) 的中心为 min + (i + 0.5) · cellSize。"""

    def __init__(self, bounds, cell_size):
        self.min_x, self.min_y = bounds["min"][0], bounds["min"][1]
        self.cell_size = cell_size
        self.columns = max(1, math.ceil((bounds["max"][0] - self.min_x) / cell_size - 1e-9))
        self.rows = max(1, math.ceil((bounds["max"][1] - self.min_y) / cell_size - 1e-9))

    def center(self, i, j): return self.min_x + (i + 0.5) * self.cell_size, self.min_y + (j + 0.5) * self.cell_size

    def cell_of(self, x, y): return math.floor((x - self.min_x) / self.cell_size), math.floor((y - self.min_y) / self.cell_size)

    def contains(self, i, j): return 0 <= i < self.columns and 0 <= j < self.rows


def _jump_offsets(jump_distance, cell_size):
    if jump_distance is None:
        return ()
    reach = int(jump_distance / cell_size)
    offsets = []
    for dj in range(-reach, reach + 1):
        for di in range(-reach, reach + 1):
            if (di or dj) and math.hypot(di, dj) * cell_size <= jump_distance + 1e-9:
                offsets.append((di, dj))
    return tuple(offsets)


class NavResult:
    """候选点与分类结果。候选以下标访问：cells、zs、owners、polys、categories 为并列列表。"""

    def __init__(self, grid, mode, owner_info):
        self.grid = grid
        self.mode = mode
        self.owner_info = owner_info
        self.cells, self.zs, self.owners, self.polys, self.categories = [], [], [], [], []
        self.spawn_ok = None

    def counts(self):
        result = dict.fromkeys(CATEGORIES, 0)
        for category in self.categories:
            result[category] += 1
        return result

    def _tally(self, indices):
        """(可站立数, 被搜索到数)。可站立模式下 reached 等于可站立数。"""
        standable = reached = 0
        for index in indices:
            category = self.categories[index]
            if category in (WALKABLE, UNREACHABLE):
                standable += 1
            if category == WALKABLE:
                reached += 1
        return standable, reached

    def group_tally(self, group_id):
        """某个形体或群落（全部实例）的 (可站立数, 被搜索到数)。"""
        return self._tally(index for index, owner in enumerate(self.owners) if self.owner_info[owner][0] == group_id)

    def owner_tally(self, owner_id):
        """单个 owner 的 (可站立数, 被搜索到数)。"""
        return self._tally(index for index, owner in enumerate(self.owners) if owner == owner_id)

    def zone_tally(self, polygon, z_range=None):
        """格心落在多边形内、高度在 z_range 内（不给表示全高）的候选的 (可站立数, 被搜索到数)。"""
        return self._tally(index for index, cell in enumerate(self.cells) if in_range(self.zs[index], z_range) and point_in_polygon(*self.grid.center(*cell), polygon))

    def slices(self, origin_z, height):
        """按层高分层：含可站立候选（可行走或到不了）的层 [(层序号, zMin, zMax)]，自下而上。"""
        layers = sorted({math.floor((z - origin_z) / height) for z, category in zip(self.zs, self.categories) if category in (WALKABLE, UNREACHABLE)})
        return [(layer, origin_z + layer * height, origin_z + (layer + 1) * height) for layer in layers]

    def poly_categories(self):
        """poly_key → 命中它的候选中优先级最高的类别（可行走 > 到不了 > 水体 > 阻挡）。"""
        result = {}
        for poly, category in zip(self.polys, self.categories):
            current = result.get(poly)
            if current is None or PRIORITY[category] < PRIORITY[current]:
                result[poly] = category
        return result

    def terrain_cells(self):
        """格 (i, j) → 该格地形候选的类别（自上而下第一个）；没有地形命中的格不出现。"""
        result = {}
        for cell, owner, category in zip(self.cells, self.owners, self.categories):
            if owner == TERRAIN and cell not in result:
                result[cell] = category
        return result


def in_range(z, z_range): return z_range is None or z_range[0] <= z <= z_range[1]


def analyze(scene, caster, owner_info, mode):
    """mode 为 `reach`（需要 spawn）或 `stand`。返回 NavResult。"""
    navigation = scene.data.get("navigation", {})
    character = Character(scene)
    grid = Grid(scene.data["meta"]["bounds"], navigation.get("cellSize", DEFAULT_CELL_SIZE))
    tolerance = scene.tolerance
    min_normal_z = math.cos(math.radians(character.max_slope)) - 1e-9
    pool_levels = {}
    for water in scene.data.get("water", []):
        if water["kind"] == "pool":
            pool_levels[water["host"]] = min(water["level"], pool_levels.get(water["host"], math.inf))
    blocked_zones = [(zone["region"], zone.get("zRange")) for zone in navigation.get("zones", []) if zone["kind"] == "blocked"]
    result = NavResult(grid, mode, owner_info)
    cells, zs, owners, polys, categories = result.cells, result.zs, result.owners, result.polys, result.categories
    standable = {}
    hits_down, blocked_above, center = caster.hits_down, caster.blocked_above, grid.center
    for j in range(grid.rows):
        for i in range(grid.columns):
            x, y = center(i, j)
            hits = hits_down(x, y)
            if not hits:
                continue
            blocked_ranges = [z_range for region, z_range in blocked_zones if point_in_polygon(x, y, region)]
            for z, normal_z, owner, poly in hits:
                group, nav = owner_info[owner]
                level = pool_levels.get(group)
                if level is not None and normal_z > 0 and z >= level - tolerance:
                    category = WATER
                elif normal_z < min_normal_z or nav == "blocked" or any(in_range(z, z_range) for z_range in blocked_ranges) or blocked_above(x, y, z, character.height):
                    category = BLOCKED
                else:
                    category = WALKABLE
                    standable.setdefault((i, j), []).append(len(zs))
                cells.append((i, j))
                zs.append(z)
                owners.append(owner)
                polys.append(poly)
                categories.append(category)
    spawn = navigation.get("spawn")
    start = None
    if spawn is not None:
        start = _start_candidate(result, standable, spawn, character.height, tolerance)
        result.spawn_ok = start is not None
    if mode != "reach":
        return result
    reached = _search(result, standable, start, character, _jump_offsets(character.jump_distance, grid.cell_size))
    for index, category in enumerate(categories):
        if category == WALKABLE and not reached[index]:
            categories[index] = UNREACHABLE
    return result


def _start_candidate(result, standable, spawn, height, tolerance):
    """spawn 所在格中 z ∈ [spawn.z − height, spawn.z + tolerance] 且最接近 spawn.z 的可站立候选。"""
    options = [index for index in standable.get(result.grid.cell_of(spawn[0], spawn[1]), ()) if spawn[2] - height <= result.zs[index] <= spawn[2] + tolerance]
    if not options:
        return None
    return min(options, key=lambda index: abs(result.zs[index] - spawn[2]))


def _search(result, standable, start, character, jump_offsets):
    """自 start 广度优先搜索，返回每个候选是否被搜索到（bytearray）。"""
    zs, cells = result.zs, result.cells
    reached = bytearray(len(zs))
    if start is None:
        return reached
    step, fall, jump = character.step_height, -character.safe_fall, character.jump_height
    reached[start] = 1
    queue = deque([start])
    while queue:
        current = queue.popleft()
        i, j = cells[current]
        z = zs[current]
        boundary = False
        for di, dj in NEIGHBOURS:
            walked = False
            for target in standable.get((i + di, j + dj), ()):
                if not fall <= zs[target] - z <= step:
                    continue
                walked = True
                if not reached[target]:
                    reached[target] = 1
                    queue.append(target)
            if not walked:
                boundary = True
        if not boundary:
            continue
        for di, dj in jump_offsets:
            for target in standable.get((i + di, j + dj), ()):
                if not reached[target] and fall <= zs[target] - z <= jump:
                    reached[target] = 1
                    queue.append(target)
    return reached


def walkable_tallies(scene, result):
    """nav 为 walkable 的形体、群落与 walkable 分区：[(ID, (可站立数, 被搜索到数))]。"""
    groups = [item["id"] for key in ("forms", "colonies") for item in scene.data.get(key, []) if item.get("nav") == "walkable"]
    zones = [zone for zone in scene.data.get("navigation", {}).get("zones", []) if zone["kind"] == "walkable"]
    return [(group, result.group_tally(group)) for group in groups] + [(zone["id"], result.zone_tally(zone["region"], zone.get("zRange"))) for zone in zones]
