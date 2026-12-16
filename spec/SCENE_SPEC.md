# 场景规范 v1（自然地形）

本规范描述一个场景从概念到落地前所需的全部信息，供人和 AI 共同读写。工作台用它做两件事：

1. **信息门槛**：每个阶段开始生成前，检查用户提供的信息是否足够（`--gate`）。
2. **结构校验**：检查场景数据本身是否自洽（悬空、水往高处流、机位看不到主体、想让人去的地方到不了等）。

v1 相对 v0 的变化：以 `navigation`（可活动区域自动判定）取代 `traversal`（手画节点与连线）；加入高度场地形；加入参考看板（讨论 → 生成 → 确认）；参考可信度新增 `approved`。

## 1. 两阶段流程

| 阶段 | 确定什么 | 输入 | 产出 | 退出条件 |
|---|---|---|---|---|
| `stage1` 形体与空间 | 轮廓、结构、布局、尺度、可活动区域 | 场景意图、尺度、空间参考、形体参考、形体语言、关键机位 | 场景 JSON；各机位中性光灰模图（`cameras[].stage1Render`）；有 `navigation` 时另出各机位分区图（`cameras[].stage1ZoneRender`）和俯视分区图（`navigation.zoneMap`） | 用户在 `meta.approvals.stage1` 签字 |
| `stage2` 氛围与渲染语言 | 明度、色彩、深度介质、光源、远景构成、着色 | 已确认的灰模图、着色语言、氛围参考 | 各关键机位的目标风格 paintover（`cameras[].stage2Paintover`） | 用户在 `meta.approvals.stage2` 签字 |
| `build` 落地 | — | 两阶段全部确认 | 引擎内场景，在同一组机位验收 | — |

两个交叉点：

- **形体语言**（轮廓夸张度、倒角、细节密度）虽属风格，但在 `stage1` 输入，否则结构会因风格返工。
- **氛围会反推结构**。`stage2` 发现要改结构时，写一条 `reviewNotes`（`stage: "stage1"`），状态未关闭前不能进入 `build`。

三类参考图（空间、形体、氛围）都通过参考看板产生，见第 4 节。阶段一的颜色只能表示功能或部件（分区图的分区色、参考图里的区分色），不是视觉风格；配色、光与空气感留到阶段二决定。

## 2. 约定

- 单位米；右手坐标系，**Z 向上**（与 Blender 一致），X 向东，Y 向北。引擎导出时再转换。
- 角度为度。欧拉角顺序与 Blender `XYZ` 模式一致：旋转矩阵 `R = Rz · Ry · Rx`。
- 所有 ID 匹配 `^[A-Za-z0-9][A-Za-z0-9_.-]*$`，全文件唯一（模板内部件 ID 只需模板内唯一）。`#` 保留给群落实例 ID（`<colonyId>#<序号>`）。
- 文件路径一律相对于场景 JSON 所在目录。
- 顶层字段：`schemaVersion`（固定 `1`）、`meta`、`refs`、`terrain`、`templates`、`forms`、`colonies`、`water`、`cameras`、`navigation`（可选）、`atmosphere`（可选）、`assumptions`、`reviewNotes`。
- 参考看板存放在场景目录下的 `boards/<boardId>/board.json`，不写进场景 JSON。

## 3. 字段

### 3.1 `meta`

| 字段 | 必填 | 说明 |
|---|---|---|
| `title` | 是 | 场景名 |
| `intent` | 是 | 一段话：这个场景要让人看到什么、感受到什么。`stage1` 门槛要求非空 |
| `purpose` | 是 | `showcase`（只看）或 `playable`（可走）。`playable` 时 `navigation` 必填 |
| `stage` | 是 | 当前阶段：`stage1` / `stage2` / `build` |
| `style` | 是 | 项目级风格规范文件路径（见第 6 节） |
| `bounds` | 是 | `{ "min": [x,y,z], "max": [x,y,z] }`，所有几何必须落在其中 |
| `scale.characterHeight` | 是 | 尺度基准角色身高，米。同时是可活动区域判定用的角色身高 |
| `tolerance` | 否 | 接触判定容差，默认 `0.1` 米 |
| `render.aspect` | 否 | 机位画幅宽高比，默认 `1.7778`（16:9） |
| `approvals` | 否 | `{ "stage1": {"by","date","note?"}, "stage2": {...} }`，用户确认记录 |

### 3.2 `refs[]` 参考图

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | |
| `path` | 是 | 本地图片路径。文件不存在时该参考**不算数**（只告警，门槛判定时视为缺失） |
| `source` | 否 | 出处，如“设定集第 44 页”“第 10 话 12:31” |
| `kind` | 是 | `background_art` 背景美术 / `film_frame` 成片画面 / `concept_design` 设定原画 / `panel` 漫画分镜 / `photo` 实景照片 / `ai_generated` AI 生成 / `paintover` 灰模上的绘制 / `text` 文字资料截图 |
| `trust` | 是 | `canon` 原作或权威 / `secondary` 二手转译（如官方衍生游戏）/ `mood` 只表意图 / `approved` AI 生成、经用户确认采纳 |
| `approval` | `approved` 时必填 | `{"by","date","note?"}`，用户确认记录 |
| `origin` | 否 | `{"board": "<boardId>", "round": 轮次}`，由哪个看板的哪一轮产生 |
| `dims` | 是 | 这张图回答哪些问题，至少一项：`form` 形体、`space` 空间布局、`scale` 尺度、`composition` 构图、`value` 明度、`palette` 色彩、`depth` 深度介质、`light` 光源、`farVocabulary` 远景构成 |
| `note` | 否 | 要从这张图取什么（如“只取顶光”） |

规则要点：`kind: "ai_generated"` 的参考 `trust` 只能是 `mood`（未确认，只表意图）或 `approved`（用户确认采纳，可作形体与空间依据）；`approved` 只用于 AI 生成图且必须带 `approval`；`mood` 参考不能作为形体依据（见 `ref.mood-as-form-basis`）。

### 3.3 `terrain`

| 字段 | 必填 | 说明 |
|---|---|---|
| `base.kind` | 是 | `none` 无地表（深渊、空中）/ `plane` 水平地面 / `heightfield` 高度场 |
| `base.elevation` | `plane` 时必填 | 地面标高 |
| `base.image` | `heightfield` 时必填 | 高度图 PNG 路径 |
| `base.origin` | `heightfield` 时必填 | `[x, y]`，高度图覆盖矩形的西南角 |
| `base.size` | `heightfield` 时必填 | `[sx, sy]`，覆盖矩形的东西、南北尺寸，均 > 0 |
| `base.heightRange` | `heightfield` 时必填 | `[zMin, zMax]`，`zMax > zMin` |
| `bedrock` | 是 | 岩床标高。所有结构最终必须接到地面、岩床或其他已接地的形体上 |

**高度场**是粗地形的主要来源，可以由用户绘制，或由 AI 根据俯视草图生成。

- 格式：PNG，非隔行，宽高均 ≥ 2。支持 8 或 16 位灰度；8 位 RGB / RGBA 取 R 通道。其他格式报 `terrain.heightmap-invalid`。
- 映射：取值归一化到 `v ∈ [0,1]`（8 位除以 255，16 位除以 65535），`z = zMin + v · (zMax − zMin)`。第 `i` 列（0 起）对应 `x = origin.x + i / (W−1) · sx`；第 `j` 行（0 为图像顶部）对应 `y = origin.y + sy − j / (H−1) · sy`，即**图像上方为北**。像素之间双线性插值；覆盖矩形之外没有地表。
- 分辨率建议：可玩区 1–2 米/像素，远景 5–10 米/像素。v1 只支持单张、统一分辨率。
- 数据层与几何层共用同一个解码与采样实现（`artpipeline/heightfield.py`，只依赖标准库）。

锚定到 `terrain` 时的目标标高：`plane` 取 `elevation`；`heightfield` 在数据层取形体原点（`transform.position`）平面坐标处的采样高度，在几何层取与地形网格的最近距离。原点落在覆盖矩形外时报 `anchor.floating`。

洞穴、崖壁、悬垂体用 `forms` 表达（`role: "structure"`）。

### 3.4 `templates[]` 单体模板

同一种主体的变体（如几种杯株）定义为模板，`forms` 和 `colonies` 都可以实例化它。

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` / `name` | 是 | |
| `parts` | 是 | 部件数组，至少 1 项。第一个部件是根部件，其余每个部件必须与此前某个部件接触或相交（`template.part-detached`） |
| `parts[].id` | 是 | 模板内唯一 |
| `parts[].proxy` | 是 | 见“代理体” |
| `parts[].position` | 否 | 部件局部位置，默认 `[0,0,0]` |
| `parts[].rotationDeg` | 否 | 默认 `[0,0,0]` |
| `expectedHeight` | 否 | `[min, max]`，缩放为 1 时整株的合理高度，用于尺度检查 |
| `refs` | 否 | 参考 ID 数组 |

**代理体 `proxy`**：

- 基本体：`{ "kind": "primitive", "shape": ..., "dims": {...} }`。**原点在底面中心，向 +Z 生长。**
  - `frustum` 截锥：`{ "radiusBottom", "radiusTop", "height" }`。`radiusTop` 为 0 即圆锥；上大下小即杯形。
  - `cylinder`：`{ "radius", "height" }`
  - `box`：`{ "x", "y", "z" }`（`x`、`y` 以原点居中）
  - `sphere`：`{ "radius" }`（球心在 `z = radius`）
  - `capsule`：`{ "radius", "height" }`（总高）
- 网格：`{ "kind": "mesh", "path": "proxies/xxx.glb" }`，支持 `.glb` / `.gltf` / `.obj`。数据层无法计算网格包围盒，相关检查交给几何层（输出 info `form.mesh-deferred`）。

### 3.5 `forms[]` 形体元素

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` / `name` | 是 | |
| `role` | 是 | `hero` 主体 / `structure` 结构（崖壁、岩台、洞穴）/ `landmark` 地标 / `filler` 填充 / `backdrop` 背景板 |
| `depthBand` | 是 | `fore` / `mid` / `far` / `sky` |
| `nav` | 否 | 在可活动区域判定中的身份，默认 `auto`，见 3.9 |
| `template` 或 `proxy` | 二选一 | 实例化模板，或直接给一个代理体 |
| `transform.position` | 是 | 世界位置（代理体或模板的原点落在这里） |
| `transform.rotationDeg` | 否 | 默认 `[0,0,0]` |
| `transform.scale` | 否 | 数字或 `[sx,sy,sz]`，默认 `1` |
| `anchor.to` | 是 | `terrain` / `bedrock` / 另一个形体的 ID |
| `anchor.mode` | 是 | `rest` 底部贴合 / `embed` 底部嵌入 / `hang` 顶部挂接（垂藤、悬挂物） |
| `expectedHeight` | 否 | `[min, max]`，世界高度 |
| `refs` | 二选一 | 参考 ID 数组。至少一张是 `dims` 含 `form`、`trust` 非 `mood` 的参考，才算有形体依据 |
| `designFill` | 二选一 | `{ "assumption": "<assumptionId>" }`：没有参考、由设计补全，必须挂一条假设等用户确认 |
| `note` | 否 | |

锚定语义（容差 `meta.tolerance`）：

- `rest`：最低点与目标表面的间隙和穿插都不超过容差。
- `embed`：最低点在目标表面下方，或与目标形体相交；不允许留缝。
- `hang`：最高点与目标接触或相交。
- 锚定链不能成环，且链的终点必须是 `terrain` 或 `bedrock`。

### 3.6 `colonies[]` 群落

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` / `name` | 是 | |
| `templates` | 是 | `[{ "id": "<templateId>", "weight": 正数 }]` |
| `region` | 是 | 平面多边形 `[[x,y], ...]`，至少 3 点，不自交 |
| `count` | 是 | 实例数 |
| `minSpacing` | 是 | 实例原点之间的最小平面距离 |
| `scaleRange` | 是 | `[min, max]` 均匀缩放范围 |
| `anchor.to` | 是 | `terrain` 或 `bedrock`（`mode` 固定 `rest`） |
| `states` | 否 | `[{ "id", "weight", "waterLevel": 0–1 }]`，例如满溢 1、半杯 0.5、干涸 0 |
| `depthBand` | 是 | |
| `nav` | 否 | 同 `forms`，作用于全部实例 |
| `seed` | 是 | 整数随机种子 |
| `refs` / `designFill` | 二选一 | 同 `forms` |

**展开算法**（数据层和几何层共用同一实现）：`rng = random.Random(seed)`；循环最多 `count × 200` 次：在 `region` 包围盒内均匀取点 → 不在多边形内则丢弃 → 取该点的锚定表面高度，没有表面（高度场覆盖矩形之外）则丢弃 → 与已放置点的平面距离小于 `minSpacing` 则丢弃 → 否则依次抽取模板（按权重）、缩放（`scaleRange` 内均匀）、绕 Z 旋转（0–360 均匀）、状态（按权重，无 `states` 时跳过）。放满 `count` 个即停止。实例原点 Z 为该点的表面高度。实例 ID 为 `<colonyId>#<序号>`，序号从 0 开始。

### 3.7 `water[]` 水体

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` / `name` | 是 | |
| `kind` | 是 | `pool` 静水 / `fall` 瀑布或溢流 |
| `host` | `pool` 必填 | 承载它的形体 ID |
| `level` | `pool` 必填 | 水面标高 |
| `from` | `fall` 必填 | 源水体 ID（`pool`） |
| `lip` | `fall` 必填 | 溢出点 `[x,y,z]` |
| `to` | `fall` 必填 | 目标水体 ID，或 `void`（落入雾中、深处，不可见落点） |
| `refs` / `designFill` | 否 | |

### 3.8 `cameras[]` 关键机位

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` / `name` | 是 | |
| `role` | 是 | `overview` 远景总览 / `mid` 中景 / `close` 近景 / `top` 俯视 / `bottom` 仰视 / `player` 玩家视角 |
| `position` / `target` | 是 | 机位与注视点，上方向固定 +Z |
| `fovDeg` | 是 | **水平**视场角 |
| `subjects` | 是 | 该机位必须看到的形体、群落或水体 ID，至少 1 项 |
| `minVisible` | 否 | 几何层判定时每个主体可见采样点的最低比例，默认 `0.1` |
| `stage1Render` | 否 | 阶段一灰模图路径 |
| `stage1ZoneRender` | 否 | 阶段一分区图路径 |
| `stage2Paintover` | 否 | 阶段二 paintover 路径 |

### 3.9 `navigation` 可活动区域（`purpose: "playable"` 时必填）

只回答一个问题：角色能在哪里活动。不画节点和连线，由几何层在网格上自动判定。

| 字段 | 必填 | 说明 |
|---|---|---|
| `character.maxSlopeDeg` | 否 | 可站立的最大坡度，默认 `45` |
| `character.stepHeight` | 否 | 不用跳就能跨上的高度，默认 `0.5` |
| `character.safeFall` | 否 | 可以主动落下的最大高度；缺省等于 `stepHeight`（不能往下跳） |
| `character.jumpDistance` | 否 | 能跳过的最大平面距离；缺省不能跳过间隙 |
| `character.jumpHeight` | 否 | 跳跃能抬升的最大高度；缺省等于 `stepHeight` |
| `spawn` | 否 | 出生点 `[x,y,z]`。给出时按“可达性”判定，不给时只判定“可站立” |
| `cellSize` | 否 | 判定网格边长，默认 `1.0` 米 |
| `zones` | 否 | `[{ "id", "kind": "walkable" / "blocked", "region": [[x,y], ...], "zRange?": [zMin, zMax], "note?" }]`，平面多边形内的表面生效；写了 `zRange` 时只作用于该高度范围内的表面（多层结构用），不写表示全高 |
| `zoneMap` | 否 | 俯视分区图路径（全高，只看得到最上层表面） |
| `zoneSlices` | 否 | `[{ "zMin", "zMax", "path" }]`，按层高分层的俯视分区图，每层只画该高度范围内的表面。由 `render_stage1.py --update-scene` 写入，不手写；不参与门槛 |

角色身高取 `meta.scale.characterHeight`。角色参数随时可调，调整后重新判定即可。

**`nav` 身份**（`forms[].nav`、`colonies[].nav`）：

| `nav` | 参与碰撞 | 分区 |
|---|---|---|
| `auto`（默认） | 是 | 按规则逐格判定为可站立或阻挡 |
| `walkable` | 是 | 同 `auto`，并声明意图：这里必须有可活动区域（见 `geo.walkable-*`） |
| `blocked` | 是 | 全部为阻挡，即使平坦也不可站立 |
| `decor` | 否 | 装饰，不影响移动 |
| `vista` | 否 | 远景，永远到不了的背景 |

`zones` 里的 `walkable` 与 `nav: "walkable"` 意义相同，作用于多边形内的表面；`blocked` 使多边形内所有格子不可站立。

**判定算法**（几何层，规范性）：

1. 碰撞体：地形（`plane` 取 `bounds` 平面范围内的水平面，`heightfield` 取高度场网格）加上 `nav` 为 `auto` / `walkable` / `blocked` 的形体和群落实例。`decor`、`vista` 不参与。
2. 在 `bounds` 平面范围内按 `cellSize` 划格，从每格中心自 `bounds.max.z` 竖直向下逐层射线，收集所有命中点。每个命中点是一个候选。
3. 候选为**水体**：命中面属于某个 `pool` 的承载形体、法线朝上，且命中高度 ≥ `level − tolerance`（粗模不区分杯沿与杯内；被上方物体遮住的部分同样算水体）。水体不可站立。
4. 候选**可站立**，需同时满足：命中面法线与 +Z 夹角 ≤ `maxSlopeDeg`；所属物体 `nav` 不是 `blocked`；不在 `blocked` 分区内；不是水体；自命中点向上 `characterHeight` 内没有碰撞体。
5. **连通**（仅有 `spawn` 时）：从 `spawn` 正下方 `characterHeight` 内最近的可站立候选出发，按以下有向边做广度优先搜索。设 `Δz = 终点高度 − 起点高度`：
   - 走：相邻 8 格，`−safeFall ≤ Δz ≤ stepHeight`。
   - 跳：格心平面距离 ≤ `jumpDistance` 的格子，`−safeFall ≤ Δz ≤ jumpHeight`。不检查跳跃路线上的遮挡。为控制计算量，跳跃边只从**边界候选**出发：其相邻 8 格中至少有一格没有可经“走”到达的可站立候选。
6. 分类与配色：

| 类别 | 颜色 | 条件 |
|---|---|---|
| 可行走 | `#639922` | 可达性模式：可站立且被搜索到；可站立模式：可站立 |
| 可站但到不了 | `#C0DD97` | 仅可达性模式：可站立但没有被搜索到 |
| 阻挡 | `#888780` | 参与碰撞但不可站立的表面（含没有被网格命中的立面） |
| 装饰 | `#AFA9EC` | `nav: "decor"` |
| 远景 | `#B5D4F4` | `nav: "vista"` |
| 水体 | `#5DCAA5` | 水体格；瀑布画成从 `lip` 到落点的竖直细条 |
| 出生点 | `#D85A30` | `spawn` 标记 |

面的着色取命中它的候选中优先级最高的类别：可行走 > 可站但到不了 > 水体 > 阻挡。地形（`plane` / `heightfield`）按判定网格逐格着色。分区图叠加世界坐标网格线（1 米细线、10 米粗线，细线随相机距离淡出），保证画面可读出尺度。出生点画成一个高 `characterHeight` 的胶囊体，兼作人物比例尺；灰模图里同样放置，取灰色。有 `spawn` 时，视图可在可达性与可站立两种模式间切换；没有 `spawn` 时只有可站立模式。

**阶段一渲染**（`tools/render_stage1.py`）：灰模图与分区图使用同一套中性光（一盏固定方向的平行光加均匀环境光，无雾），色彩管理用 Standard，保证分区色与上表一致；分区图关闭投影，避免阴影压暗后与其他分区色混淆。默认输出到场景目录下 `renders/stage1/`：`<cameraId>_clay.png`、`<cameraId>_zones.png`、`zone_map.png`（正交俯视，覆盖 `bounds` 平面范围）。含可站立表面的高度层多于一层时，另出分层俯视分区图 `zone_map_<层序号>.png`：层高取落地几何的格高（没有 `level/` 时为 16 米，自场景包围盒底面起算），只出含可站立表面的层。同一次出图还导出工作台 3D 视图用的 `proxies.glb`（全部代理体、地形与出生点、瀑布标记，世界坐标；每个物体带所属形体或实例的 ID，面按分区类别分组；地形每边超过 256 格时降采样到 256 格以内，粗格的类别取它盖住的原面里最多的一类，分析与出图仍用原精度）与 `proxies.json`（每个形体、实例的包围盒、各类别面数、模板与预期高度）；它们不写回场景 JSON，与图共用同一份过期判定。

### 3.10 `atmosphere`（`stage2` 的输入）

五个维度：`value`、`palette`、`depth`、`light`、`farVocabulary`。每个维度：

```json
{ "decision": "一句话决定", "refs": ["<refId>"], "assumption": "<assumptionId>" }
```

`decision` 必填；`refs`（至少一张存在且 `dims` 含该维度的参考）与已确认的 `assumption` 至少有一个。`palette` 可加 `colors: ["#rrggbb"]`，`light` 可加 `sources: [{ "kind", "note" }]`。

### 3.11 `assumptions[]` 与 `reviewNotes[]`

```json
{ "id": "a_far_density", "text": "远景群落数量按设计补全", "stage": "stage1", "status": "open", "targets": ["c_far"] }
{ "id": "rn_1", "text": "远景太空，补一层中景", "stage": "stage1", "status": "open", "targetId": "c_mid" }
```

- 假设 `status`：`open` / `confirmed` / `rejected`。被 `rejected` 的假设仍被引用时报错。
- 批注 `status`：`open` / `resolved`。
- 工作台可以新建批注：`text` 必填；`stage` 只能是 `stage1` / `stage2`，且不晚于当前阶段（写的是要改哪个阶段的内容）；`targetId` 可选，取模板、形体、群落、水体或机位的 ID。批注由用户关闭，关闭后可重新打开。

### 3.12 `assets[]` 资产清单（可选）

落地时要分别制作的资产：结构件的最终模型，以及为还原 paintover 的感觉另外需要的物件、贴花、材质、特效与灯光。清单只用于跟踪，不参与门槛。

```json
{ "id": "as_1", "name": "杯缘苔藓", "category": "scatter", "origin": "analysis", "status": "confirmed",
  "description": "杯缘一圈低矮的青绿苔藓团，拳头大小", "repeat": "many",
  "appearsIn": [{ "camera": "cam_rim", "note": "前景杯缘" }], "attachTo": ["tpl_side_cup"],
  "designs": ["assets/as_1/design_r01_c2.png"], "files": ["assets/as_1/moss.glb"] }
{ "id": "as_tpl_cup_tall", "name": "高杯株", "category": "structure", "origin": "structure", "structureOf": "tpl_cup_tall", "status": "confirmed", "designs": [], "files": [] }
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 全文件唯一 |
| `name` | 是 | 简短中文名 |
| `category` | 是 | `structure` 结构 / `prop` 独特物件 / `kit` 套件 / `scatter` 散布物或植被 / `decal` 贴花 / `material` 材质 / `vfx` 特效 / `lighting` 灯光与天空 |
| `origin` | 是 | `structure`（由场景结构件得出）/ `analysis`（由 paintover 分析得出） |
| `structureOf` | 结构资产必填 | 对应的模板、形体或水体 ID；地形写 `terrain` |
| `status` | 是 | `proposed` 待确认 / `confirmed` 已确认 / `rejected` 已否决。结构资产恒为 `confirmed` |
| `description` | 否 | 外观、尺寸感与用途 |
| `repeat` | 否 | `single` 单个 / `few` 少量 / `many` 大量 |
| `appearsIn` | 否 | `[{ "camera", "note" }]`，出现在哪些机位、画面中的位置 |
| `attachTo` | 否 | 附着或主要出现在哪些模板、形体、群落或水体上 |
| `designs` | 否 | 设定图路径 |
| `files` | 否 | 资产文件路径（模型、贴图、特效序列等，类型不限） |

- 结构资产：每个模板、没有挂模板的形体、每个水体各一项；地形 `base.kind` 不是 `none` 时另有一项。工作台按场景数据自动列出，第一次上传设定图或文件时才写入 `assets`，ID 为 `as_<结构件 ID>`。
- 分析资产：工作台的“分析资产”把每个有 paintover 的机位的灰模图与 paintover 成对发给 agent（规则见 `workbench/skills/assets.md`），连同五个氛围决定和现有清单。新提议以 `proposed` 追加，已有项（包括已否决的）不变；用户逐项确认或否决，可改名、改类型。
- 每项已确认的资产有一个看板（`kind: "asset"`，ID 为 `asset_<assetId>`）产出设定图；资产文件在看板里上传，复制到 `assets/<assetId>/`。

## 4. 参考看板

空间、形体、氛围三类参考图和各机位的 paintover 都在看板里产生，走同一个循环：

| 状态 | 含义 |
|---|---|
| `discussing` 讨论 | agent 按该类看板的 skill 追问，直到能写出生成简报（文字描述 + 选用的参考图） |
| `generating` 生成 | 按简报出一轮候选（默认 4 张）。agent 先自检，违反约束的候选标为淘汰并写明原因 |
| `reviewing` 待确认 | 用户选图或写批注。有批注且未选图时回到 `discussing` 开始下一轮 |
| `confirmed` 已确认 | 选中的图已登记为参考 |

用户自己提供的图可以不经生成直接确认。确认时：图片复制到 `refs/`，在场景 `refs` 中登记；AI 生成的图登记为 `kind: "ai_generated"`、`trust: "approved"`，并带 `approval` 与 `origin`；用户的图按实际来源登记 `kind` 与 `trust`（`canon` / `secondary`）。未确认的候选不进 `refs`。

**五类看板**（每类一份 skill，约束由 skill 执行）：

| `kind` | 阶段 | 数量 | 生图约束 | 确认后登记 |
|---|---|---|---|---|
| `space` | stage1 | 每场景 1 个 | 中性光、不做氛围决定；默认灰度，可用说明了含义的平涂区分色；按关键机位构图；画面中放人物比例尺 | `dims` 含 `space`（通常加 `composition`、`scale`） |
| `form` | stage1 | 每个模板、形体或群落 1 个（`target`） | 中性光、干净背景、侧视或三视；默认灰度，可用说明了含义的平涂区分色 | `dims` 含 `form`，并加入 `target` 的 `refs` |
| `mood` | stage2 | 每场景 1 个 | 以 `baseCameras` 的 `stage1Render` 为底图生成：结构不变，只改光与色 | 每张图由用户标注负责的氛围维度（`dims`）和要取什么（`note`），并加入 `atmosphere` 对应维度的 `refs` |
| `paintover` | stage2 | 每个机位 1 个（`target` 为机位 ID，看板 ID 为 `paintover_<cameraId>`） | 以该机位的 `stage1Render` 为底图，按 `atmosphere` 五个维度的决定、氛围参考和着色语言画目标画面；结构不变 | 不登记为参考：复制为 `renders/stage2/<cameraId>_paintover.<ext>` 并写入该机位的 `stage2Paintover` |
| `asset` | stage2 起 | 每项已确认的资产 1 个（`target` 为资产 ID，看板 ID 为 `asset_<assetId>`） | 按资产类型画设定图：物件类中性光、干净背景、多视角加比例尺；贴花与材质为平铺样张；特效为形态分解；灯光与天空为效果参考 | 不登记为参考：复制为 `assets/<assetId>/design_<文件名>` 并加入该资产的 `designs`，可确认多张 |

**`board.json`**（`spec/board.schema.json`）：

```json
{
  "schemaVersion": 1,
  "id": "space",
  "kind": "space",
  "status": "reviewing",
  "brief": { "text": "主杯株在左三分之一，侧杯沿杯干逐级下降……", "images": [{ "path": "boards/space/in/sketch.png", "note": "构图草图" }] },
  "rounds": [
    { "index": 1, "prompt": "...", "inputs": ["boards/space/in/sketch.png"],
      "candidates": [{ "path": "boards/space/gen/r01_c1.png" }, { "path": "boards/space/gen/r01_c2.png", "rejected": { "by": "agent", "reason": "雾让主体轮廓不可读" } }],
      "picks": ["boards/space/gen/r01_c1.png"], "comment": "侧杯再密一些" }
  ],
  "confirmed": [{ "path": "refs/space_r01_c1.png", "refId": "r_space_1" }]
}
```

- `id` 必须等于所在目录名。`kind: "form"` 时 `target` 必填（模板、形体或群落 ID），`kind: "paintover"` 时 `target` 必填（机位 ID），`kind: "asset"` 时 `target` 必填（资产 ID），其他类型不得有 `target`。`asset` 看板的 `confirmed` 项为 `{ "path", "source" }`，`path` 必须在该资产的 `designs` 中。`paintover` 看板的 `confirmed` 只有一项 `{ "path", "source" }`：`path` 必须等于目标机位的 `stage2Paintover`，`source` 是被选中的候选或用户图；其他看板的 `confirmed` 项为 `{ "path", "refId" }`。`brief.baseCameras`（机位 ID 数组）只用于 `mood`。
- 路径同样相对于场景 JSON 所在目录。
- `discussion`（可选）：讨论记录，`[{ "role": "user" | "agent", "text": "..." }]`。
- `proposal`（可选）：agent 最近一次给出的生成简报，`{ "ready", "summary", "prompt", "camera", "inputs" }`。`ready` 为 true 才能开始生成；`camera` 为所依据的机位 ID 或 null；`inputs` 是本轮要附给生图的图（简报里的图或机位灰模图）。
- 轮次可选字段：`summary`（本轮简报的一句话说明）、`camera`、`failed`（生成失败的张数）。

**流程细则**：

- 每轮讨论都把 skill、场景摘要、简报和完整讨论记录一起发给 agent，不依赖 agent 端的会话记忆，因此 agent 可以替换。
- 每张候选单独生成，完成一张登记一张。全部完成后 agent 按 skill 的「自检」逐张检查，违反约束的标为淘汰。被淘汰的候选仍可由用户确认。
- 待确认时写下批注并要求再来一轮：批注记入该轮 `comment`，同时作为一条用户消息加入讨论，状态回到 `discussing`，agent 据此修改简报。
- 生成过程被中断（例如工作台重启）时，已有候选的轮次转为 `reviewing`，没有候选的轮次删除并回到 `discussing`。
- 用户可以逐张淘汰候选：理由必填，记为 `rejected: { "by": "user", "reason" }`；已确认（在 `picks` 中）的候选不能淘汰。淘汰标记（用户或 agent 的）都可恢复。用户确认自己淘汰过的候选时清除该标记。
- 讨论时，最近一轮里用户淘汰的候选连同理由附在输入图之后发给 agent（最多 4 张），供它修改简报；这些图不能选作生成输入。
- 确认 `mood` 看板的图时 `note` 必填。图的 `dims` 只能取氛围维度；对应维度不存在时新建，以 `note` 作为初始 `decision`。
- `paintover` 看板在阶段二门槛满足后（或已进入 `build`）开放。每个看板只有一张选定的 paintover，重新确认会替换文件与 `stage2Paintover`，所有轮次的 `picks` 只保留新选的那张。用户自己画的图可直接确认。
- 确认 `space` / `form` 看板的 AI 候选时，`dims` 只能取阶段一维度 `form`、`space`、`scale`、`composition`（候选按约束是中性光、不做氛围决定，区分色只表示功能或部件，回答不了氛围问题）；用户自己的图不受此限。

## 5. 规则

严重度：**E** 错误（退出码 1）、**W** 告警、**I** 提示。门槛未过的项以 `gate.*` 报出，均为 E。

### 5.1 数据层（`tools/validate.py`，纯 Python）

| 代码 | 级别 | 规则 |
|---|---|---|
| `schema.invalid` | E | 不符合 `scene.schema.json` |
| `id.duplicate` | E | ID 重复（含 `navigation.zones`） |
| `id.unknown` | E | 引用了不存在的 ID（模板、形体、参考、假设、水体、机位、看板等） |
| `style.missing` | E | `meta.style` 文件不存在或不符合 `style.schema.json` |
| `ref.file-missing` | W | 参考图文件不存在 |
| `ref.ai-not-mood` | E | `ai_generated` 参考的 `trust` 既不是 `mood` 也不是 `approved` |
| `ref.approved-not-ai` | E | `trust: approved` 用在了非 `ai_generated` 的参考上 |
| `ref.approval-missing` | E | `trust: approved` 但缺少 `approval` 确认记录 |
| `ref.mood-as-form-basis` | W | 形体或群落只引用了 `mood` 参考，没有其他形体依据 |
| `provenance.missing` | E | 形体或群落既没有形体依据参考，也没有 `designFill` |
| `assumption.rejected-in-use` | E | 引用了被否决的假设 |
| `terrain.heightmap-missing` | W | 高度图文件不存在；锚定到 `terrain` 的检查与群落展开跳过 |
| `terrain.heightmap-invalid` | E | 高度图格式不受支持或尺寸小于 2×2 |
| `bounds.outside` | E | 几何、机位、出生点或高度场覆盖范围超出 `meta.bounds` |
| `template.part-detached` | E | 模板部件与此前所有部件都不接触（包围盒间隙 > 容差） |
| `anchor.cycle` | E | 锚定链成环 |
| `anchor.floating` | E | 包围盒判定：与锚定目标之间留缝 |
| `anchor.mode-mismatch` | E | 包围盒判定：不符合 `rest` / `embed` / `hang` 的语义 |
| `form.mesh-deferred` | I | 网格代理，检查交给几何层 |
| `form.height-out-of-range` | E | 世界高度不在 `expectedHeight` 内（模板的 `expectedHeight` 乘以缩放） |
| `colony.infeasible` | E | `count` 超过区域容量：`面积 / (π·(minSpacing/2)²) × 0.9` |
| `colony.shortfall` | E | 按展开算法放不满 `count` |
| `water.level-outside-host` | E | 水面不在承载形体的高度范围内 |
| `water.fall-uphill` | E | 源水面不高于目标水面 |
| `water.fall-source-not-pool` | E | `from` 不是 `pool` |
| `camera.too-few` | W | 少于 3 个机位 |
| `camera.subject-out-of-frame` | E | 主体包围盒的中心和 8 个角都不在视锥内 |
| `camera.inside-part` | W | 机位落在某个部件的包围盒内 |
| `nav.missing` | E | `purpose: "playable"` 但没有 `navigation` |
| `nav.zone-range` | E | 分区 `zRange` 的下限不小于上限 |
| `board.invalid` | E | 看板不符合 `board.schema.json`，或 `id` 与目录名不符，或 `target` / `baseCameras` 用法不符合 4 节 |
| `board.unregistered` | E | 看板 `confirmed` 的 `refId` 不在场景 `refs` 中，或该参考的 `path` 与之不同 |
| `review.open` | W | 有未关闭的批注 |
| `asset.file-missing` | W | 资产的设定图或资产文件不存在 |
| `asset.invalid` | E | 结构资产缺 `structureOf` 或 `category` 不是 `structure`，或分析资产用了 `structure` 类型 |

### 5.2 几何层（`tools/validate_geometry.py`，在 Blender 中运行）

在 Blender 里按规范搭出地形、所有代理体和群落实例，再做精确检查：

| 代码 | 级别 | 规则 |
|---|---|---|
| `geo.anchor-gap` | E | 形体网格与锚定目标的最近距离 > 容差（岩床、水平地面按标高判定，高度场按地形网格判定） |
| `geo.intersect-unintended` | W | 两个没有锚定关系的形体或实例网格相交 |
| `geo.subject-occluded` | E | 从机位向主体表面采样点射线检测，首个命中属于该主体的比例 < `minVisible` |
| `geo.fall-misses-target` | E | 从 `lip` 向下射线，首个命中不是目标水体的承载形体（`to: "void"` 时要求不命中任何形体） |
| `geo.mesh-load-failed` | E | 网格代理导入失败 |
| `geo.spawn-not-standable` | E | `spawn` 正下方 `characterHeight` 内没有可站立候选 |
| `geo.walkable-not-standable` | E | `nav: "walkable"` 的物体或 `walkable` 分区内没有任何可站立格 |
| `geo.walkable-unreached` | E | 可达性模式下，`nav: "walkable"` 的物体或 `walkable` 分区有可站立格，但没有一格被搜索到 |

### 5.3 门槛（`--gate <stage>`）

**`--gate stage1`**：可以开始生成形体与空间。

- `meta.intent` 非空，`meta.scale.characterHeight` 已填。
- 风格文件的 `formLanguage` 完整。
- 至少 1 张存在的、`dims` 含 `space`、`trust` 非 `mood` 的参考（未确认的 AI 生成图只表意图，不能当空间依据；经用户确认为 `approved` 后可以）。
- 每个形体和群落都有形体依据（存在的、`dims` 含 `form`、`trust` 非 `mood` 的参考），或挂了 `designFill`。挂 `designFill` 的会以 W 列出待确认项。
- 至少 3 个机位，每个都有主体。
- `purpose: "playable"` 时有 `navigation`（角色参数有默认值，出生点可选）。

**`--gate stage2`**：可以开始生成氛围 paintover。

- `meta.approvals.stage1` 已签。
- `stage: "stage1"` 的假设全部 `confirmed`，`stage: "stage1"` 的批注全部 `resolved`。
- 每个机位的 `stage1Render` 文件存在；有 `navigation` 时，每个机位的 `stage1ZoneRender` 与 `navigation.zoneMap` 文件存在。
- 风格文件的 `shadingLanguage` 完整。
- `atmosphere` 五个维度齐全，每个都有 `decision`，且有对应维度的存在参考或已确认的假设。

**`--gate build`**：可以开始落地。

- `meta.approvals.stage2` 已签，所有假设 `confirmed`，所有批注 `resolved`。
- 每个机位的 `stage2Paintover` 文件存在。

门槛输出按“缺什么、要谁提供”分组列出，作为向用户索要信息的清单。

**签字**：工作台只在当前阶段门槛全部满足时允许签字。签 `stage2` 时还要求 `--gate build` 除 `approval-stage2` 外的各项都满足（每个机位都有 paintover、所有假设已确认、所有批注已关闭），避免签字后进入 `build` 才发现缺项。`--gate stage2` 本身的含义不变，仍是“可以开始生成氛围 paintover”。

## 6. 项目级风格规范（`style.json`）

```json
{
  "schemaVersion": 0,
  "id": "style_x",
  "name": "风格名",
  "formLanguage": {
    "silhouetteExaggeration": "low | medium | high",
    "bevel": "sharp | soft | chunky",
    "detailDensity": "low | medium | high",
    "notes": "形体处理的补充说明",
    "refs": ["相对路径或说明"]
  },
  "shadingLanguage": {
    "model": "pbr | stylized_pbr | toon | painted",
    "outline": "none | thin | bold",
    "textureFrequency": "low | medium | high",
    "paletteConstraints": "色板约束说明",
    "notes": "",
    "refs": []
  }
}
```

`formLanguage` 在 `stage1` 门槛检查，`shadingLanguage` 在 `stage2` 门槛检查。三个枚举字段加 `notes` 为必填，`refs` 可选。风格文件格式 v1 未变，`schemaVersion` 仍为 `0`。

## 7. 命令

```
python tools/validate.py <scene.json> [--gate stage1|stage2|build] [--json]
blender -b --factory-startup --python tools/validate_geometry.py -- <scene.json> [--json <report.json>]
python tools/check_all.py <scene.json> [--gate ...]      # 两层都跑；Blender 路径取环境变量 ARTPIPELINE_BLENDER，否则找 PATH 上的 blender
blender -b --factory-startup --python tools/render_stage1.py -- <scene.json> [--out <目录>] [--width 1920] [--mode reach|stand] [--update-scene] [--json <summary.json>]
```

`render_stage1.py` 的 `--mode` 缺省时有 `spawn` 用 `reach`，否则用 `stand`；无 `spawn` 时指定 `reach` 报错。`--update-scene` 把输出路径写回场景 JSON 的 `cameras[].stage1Render`、`cameras[].stage1ZoneRender`、`navigation.zoneMap`。`--json` 输出各类别的格数与几何层可活动区域规则的结果。

报告格式（`--json`）：

```json
{ "scene": "...", "layer": "data | geometry", "gate": "stage1 | null",
  "errors": [{ "code": "...", "message": "...", "target": "<id 或 null>" }],
  "warnings": [], "info": [] }
```

## 8. v1 不包含

引擎导出、群落溢流自动生成、高度场分块与多分辨率、跳跃路线遮挡检查、攀爬。工作台界面、agent 与生图后端不属于本规范，另行文档说明。
