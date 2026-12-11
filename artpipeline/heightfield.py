"""高度场（规范 3.3）：PNG 解码与双线性采样。只依赖标准库，数据层与几何层共用。"""
import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
CHANNELS = {0: 1, 2: 3, 6: 4}
SUPPORTED_DEPTHS = {0: (8, 16), 2: (8,), 6: (8,)}


class HeightmapError(Exception):
    pass


def _chunks(blob):
    offset = len(PNG_SIGNATURE)
    while offset + 8 <= len(blob):
        length, kind = struct.unpack(">I4s", blob[offset:offset + 8])
        body = blob[offset + 8:offset + 8 + length]
        if len(body) < length:
            raise HeightmapError(f"PNG 数据块 {kind.decode('latin-1')} 被截断")
        yield kind, body
        offset += 12 + length


def _paeth(left, up, up_left):
    estimate = left + up - up_left
    distance_left, distance_up, distance_up_left = abs(estimate - left), abs(estimate - up), abs(estimate - up_left)
    if distance_left <= distance_up and distance_left <= distance_up_left:
        return left
    if distance_up <= distance_up_left:
        return up
    return up_left


def _unfilter(raw, height, stride, pixel_bytes):
    rows = []
    previous = bytearray(stride)
    for j in range(height):
        start = j * (stride + 1)
        filter_type = raw[start]
        row = bytearray(raw[start + 1:start + 1 + stride])
        if filter_type == 1:
            for i in range(pixel_bytes, stride):
                row[i] = (row[i] + row[i - pixel_bytes]) & 0xFF
        elif filter_type == 2:
            for i in range(stride):
                row[i] = (row[i] + previous[i]) & 0xFF
        elif filter_type == 3:
            for i in range(stride):
                left = row[i - pixel_bytes] if i >= pixel_bytes else 0
                row[i] = (row[i] + (left + previous[i]) // 2) & 0xFF
        elif filter_type == 4:
            for i in range(stride):
                if i >= pixel_bytes:
                    row[i] = (row[i] + _paeth(row[i - pixel_bytes], previous[i], previous[i - pixel_bytes])) & 0xFF
                else:
                    row[i] = (row[i] + previous[i]) & 0xFF
        elif filter_type != 0:
            raise HeightmapError(f"PNG 第 {j} 行的过滤类型 {filter_type} 无效")
        rows.append(row)
        previous = row
    return rows


def decode_png(blob):
    """返回归一化到 [0,1] 的取值行列表（第 0 行为图像顶部）。格式不受支持或数据损坏时抛 HeightmapError。"""
    if not blob.startswith(PNG_SIGNATURE):
        raise HeightmapError("不是 PNG 文件")
    header, idat = None, bytearray()
    for kind, body in _chunks(blob):
        if kind == b"IHDR":
            header = body
        elif kind == b"IDAT":
            idat += body
        elif kind == b"IEND":
            break
    if header is None or len(header) != 13:
        raise HeightmapError("PNG 缺少有效的 IHDR")
    width, height, depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", header)
    if interlace != 0:
        raise HeightmapError("不支持隔行扫描的 PNG")
    if depth not in SUPPORTED_DEPTHS.get(color_type, ()):
        raise HeightmapError(f"不支持的 PNG 格式：color type {color_type}、位深 {depth}（只支持 8/16 位灰度、8 位 RGB/RGBA）")
    if width < 2 or height < 2:
        raise HeightmapError(f"高度图尺寸 {width}×{height} 小于 2×2")
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error as error:
        raise HeightmapError(f"PNG 图像数据解压失败：{error}") from None
    pixel_bytes = CHANNELS[color_type] * depth // 8
    stride = width * pixel_bytes
    if len(raw) < height * (stride + 1):
        raise HeightmapError("PNG 图像数据长度不足")
    rows = _unfilter(raw, height, stride, pixel_bytes)
    if depth == 16:
        return [[(row[i] << 8 | row[i + 1]) / 65535 for i in range(0, stride, 2)] for row in rows]
    return [[row[i] / 255 for i in range(0, stride, pixel_bytes)] for row in rows]


class Heightfield:
    """覆盖矩形 origin..origin+size 上的地表。像素 (i, j) 落在矩形的网格点上，图像上方为北。"""

    def __init__(self, rows, base):
        self.rows = rows
        self.width, self.height = len(rows[0]), len(rows)
        self.origin = base["origin"]
        self.size = base["size"]
        self.height_range = base["heightRange"]

    def _sample(self, u, v):
        """网格坐标（列 u、行 v，可为小数）处的双线性插值高度。"""
        i, j = min(int(u), self.width - 2), min(int(v), self.height - 2)
        fu, fv = u - i, v - j
        rows = self.rows
        top = rows[j][i] * (1 - fu) + rows[j][i + 1] * fu
        bottom = rows[j + 1][i] * (1 - fu) + rows[j + 1][i + 1] * fu
        z_min, z_max = self.height_range
        return z_min + (top * (1 - fv) + bottom * fv) * (z_max - z_min)

    def vertex(self, i, j):
        """第 i 列、第 j 行像素对应的世界位置 (x, y, z)。"""
        x = self.origin[0] + i / (self.width - 1) * self.size[0]
        y = self.origin[1] + self.size[1] - j / (self.height - 1) * self.size[1]
        return x, y, self._sample(i, j)

    def height_at(self, x, y):
        """平面坐标处的地表高度；覆盖矩形（含边界）之外返回 None。"""
        u = (x - self.origin[0]) / self.size[0] * (self.width - 1)
        v = (self.origin[1] + self.size[1] - y) / self.size[1] * (self.height - 1)
        if u < 0 or u > self.width - 1 or v < 0 or v > self.height - 1:
            return None
        return self._sample(u, v)


def load_heightfield(path, base):
    """读取并解码 terrain.base 指定的高度图。文件无法读取、格式不受支持或 heightRange 无效时抛 HeightmapError。"""
    z_min, z_max = base["heightRange"]
    if z_max <= z_min:
        raise HeightmapError(f"heightRange [{z_min}, {z_max}] 无效：zMax 必须大于 zMin")
    try:
        with open(path, "rb") as handle:
            blob = handle.read()
    except OSError as error:
        raise HeightmapError(f"无法读取高度图：{error}") from None
    return Heightfield(decode_png(blob), base)
