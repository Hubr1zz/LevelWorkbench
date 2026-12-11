"""群落展开算法（规范 3.6）。数据层与几何层共用这一份实现。"""
import math
import random

from .mathutil import point_in_polygon


def _weighted_id(rng, entries):
    return rng.choices([entry["id"] for entry in entries], weights=[entry["weight"] for entry in entries])[0]


def expand_colony(colony, height_at):
    """返回实例列表：{id, templateId, position, rotZ, scale, state}。state 无 states 时为 None。

    height_at(x, y) 给出锚定表面高度，没有表面时返回 None（该点丢弃）。高度查询不消耗随机数。
    """
    rng = random.Random(colony["seed"])
    region = colony["region"]
    min_x, max_x = min(p[0] for p in region), max(p[0] for p in region)
    min_y, max_y = min(p[1] for p in region), max(p[1] for p in region)
    count, spacing = colony["count"], colony["minSpacing"]
    scale_min, scale_max = colony["scaleRange"]
    states = colony.get("states")
    placed = []
    for _ in range(count * 200):
        if len(placed) == count:
            break
        x, y = rng.uniform(min_x, max_x), rng.uniform(min_y, max_y)
        if not point_in_polygon(x, y, region):
            continue
        z = height_at(x, y)
        if z is None:
            continue
        if any(math.hypot(x - item["position"][0], y - item["position"][1]) < spacing for item in placed):
            continue
        template_id = _weighted_id(rng, colony["templates"])
        scale = rng.uniform(scale_min, scale_max)
        rot_z = rng.uniform(0.0, 360.0)
        state = _weighted_id(rng, states) if states else None
        placed.append({"id": f"{colony['id']}#{len(placed)}", "templateId": template_id, "position": [x, y, z], "rotZ": rot_z, "scale": scale, "state": state})
    return placed
