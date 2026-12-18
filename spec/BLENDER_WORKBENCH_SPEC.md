# Blender 关卡工作台与区域会话设计 v1

状态 2026-12-18，P0a 至 P0e 已接入。第 8.1 节记录当前实现边界，第 10 节记录验收方法。

第一交付目标是让单用户在本机从大关卡选出一小块，在 Blender 内自然语言发起、对比、追问、回退、接受或丢弃，不切换终端，Web 可以接手全局任务和历史。区域语义沿用 [REGION_EDIT_SPEC.md](REGION_EDIT_SPEC.md) 的选区、边界、扩选、patch、撤销，旧文档中标记为待实现的内容以代码为准。阶段门槛不变，见 [SCENE_SPEC.md](SCENE_SPEC.md)。[WORLD_SPEC.md](WORLD_SPEC.md) 中的世界区域是 scene，需要与临时选区和存储块区分。

## 1. 范围与示例

### 1.1 范围边界

本设计采用 A+D。Web 负责全局任务和历史，Blender 负责独立的前台工作窗口、专用工作区和插件。已有 Three.js 继续提供代理体和轻量预览。

首版只针对已经初始化的 level。前台对正式数据的改动只能通过会话完成，用户可在后续阶段手工提交。首版不包含以下内容。

| 不纳入首版 | 边界说明 |
| --- | --- |
| 原生嵌窗 | Blender 使用独立窗口和专用工作区 |
| 逐帧传输 | 传递快照、事件、候选产物和预览数据 |
| MCP | P0 继续使用 Codex CLI、隔离区域工作目录和后台 Blender，不实现 MCP、不引入 SDK，启动和验收都不依赖 MCP |
| 多用户 | 仅处理单用户会话与独占锁 |
| 替换现有存储 | 继续使用现有 level、网格和导出链路 |

### 1.2 木桥示例

以下流程展示一条木桥从选择到接受或回退的完整会话。

1. 用户在 Blender 中点选木桥，必要时用多选补齐桥面和栏杆。
2. 工作台显示木桥的上下文，包括邻接物、范围、当前版本、锁状态和可编辑对象。
3. 用户输入“把这里改成废弃木桥，桥面部分坍塌，但玩家仍能跳到对岸”，按回车提交。
4. 工作台生成 V1 预览。正式 level 尚未改变，候选对象叠加显示。
5. 用户追问“拓宽桥面，并加固右侧断栏”，工作台生成 V2。
6. 用户回到 V1。此时可以基于 V1 重新生成 V3，或者先切回 V2 再接受 V2。
7. 用户执行单次撤销，工作台回到 V0，并保留会话中的上下文和历史。
8. 会话期间用户仍可以在远处区域修改。远处修改只有在范围和版本校验通过时才进入各自会话。

校验告警与跳跃可玩性由引擎验证分开处理。前者反馈几何、资源和约束问题，后者反馈玩家移动与跳跃是否可达，不把两类结果混成一次编辑结论。

## 2. 结构与权威

### 2.1 目标链路

```mermaid
flowchart LR
    WEB[Web] <--> API[FastAPI 工作台]
    FE[前台 Blender] <--> API
    API --> ORCH[会话编排]
    ORCH --> CODEX[Codex CLI]
    CODEX --> WORKDIR[独立工作目录]
    WORKDIR --> BG[后台 Blender]
    BG --> MERGE[合并校验]
    MERGE --> PREVIEW[预览]
    PREVIEW --> ACCEPT[用户接受]
    ACCEPT --> LEVEL[level.json 与 meshes]
```

正式数据的权威路径是 FastAPI 工作台、会话编排和合并校验。候选文件、用户私有 `.blend` 和前台缓存不是正式数据源。

### 2.2 现有代码映射与改动点

| 当前代码 | 当前职责 | 拟议改动 |
| --- | --- | --- |
| [workbench/__main__.py](../workbench/__main__.py) / [workbench/server.py](../workbench/server.py) | 启动服务并提供 HTTP | 增加工作台、前台配对、事件游标、会话和预览接口 |
| [workbench/level_service.py](../workbench/level_service.py) | 处理 level 服务，已有预演创建、异步任务和批次 | 新增会话轮次并接入既有状态和批次 |
| [workbench/level_flow.py](../workbench/level_flow.py) | 执行流程、校验告警和对比图回传 | 统一候选生成、合并校验、预览和接受前的基线校验 |
| [workbench/agents.py](../workbench/agents.py) | `CodexAgent.edit` 调用 `_run`，执行 `codex exec --ephemeral` | 沿用临时执行并为每轮重放上下文，不建立持久线程 |
| [artpipeline/level.py](../artpipeline/level.py) / [artpipeline/level_edit.py](../artpipeline/level_edit.py) | 判定范围快照、冲突、合并、接受和撤销 | 接入会话轮次、正式版本和独占锁，保持既有撤销语义 |
| [artpipeline/region.py](../artpipeline/region.py) | 导出区域和生成 `preview_data` | 增加快照、候选资源和稳定对象 ID 的工作台数据 |
| [tools/region_bpy.py](../tools/region_bpy.py) | 导入导出 `region_id` | `load` 继续清空所有对象，仅供后台工作区使用，禁止前台复用 |
| [workbench/static/level.js](../workbench/static/level.js) / [workbench/static/level-view.js](../workbench/static/level-view.js) | 现有 Web 交互和关卡视图 | 增加任务历史、轮次对比、接受或丢弃、游标同步和断线恢复 |

正式 `level` 和网格由后端单写。用户私有 `.blend` 永不清空。前台断开不会杀死后端任务。

## 3. Blender 桥接

### 3.1 连接和安全边界

首版工作台启动一个独立且干净的 Blender 进程，传入本机地址、场景 ID 和临时配对凭证。若已有连接实例，优先复用，但必须核对协议版本和场景 ID。缺少依赖时明确报错并停止连接相关逻辑。

桥接只绑定回环地址。配对凭证不进入日志。事件和资源只允许白名单中的类型与资源 ID。桥接不提供远程代码执行，也不接受任意文件路径。

### 3.2 事件与轮询

前台使用 HTTP 短轮询，按 `cursor` 获取增量事件。空闲时逐步退避。网络 I/O 不阻塞 Blender UI，队列中的 `bpy` 操作只在主线程通过 `bpy.app.timers` 限时消费。

事件示例如下。

```json
{
  "sceneId": "scene-main",
  "origin": "blender:pair-7f3a",
  "seq": 1842,
  "levelRevision": 27,
  "type": "candidate",
  "payload": {
    "editId": "edit-bridge-01",
    "turnId": "turn-02",
    "candidateId": "candidate-v2",
    "resourceIds": ["mesh-bridge-deck-v2", "mesh-rail-right-v2"]
  }
}
```

事件类型至少包含以下类别。

| 类型 | 用途 |
| --- | --- |
| `focus` / `selection` | 同步视角、选区和聚焦目标 |
| `locks` | 同步锁的占用、释放和跳转信息 |
| `session` | 同步会话、轮次、错误和恢复状态 |
| `candidate` | 同步候选产物、对比和当前 head |
| `level.patch` | 通过统一入口提交正式 patch、接受或撤销 |

`cursor` 表示事件读取位置，`levelRevision` 表示正式版本，`turnId` 表示会话轮次。三者不能互相替代。事件带有 `origin` 和 `seq`，接收端按来源和序号去重，避免回声。检测到序号断档时，先重连并拉取完整快照，再继续增量事件。

`locks`、`candidate` 和 `level.patch` 只由后端广播已经发生的事实。客户端可以发送选择、聚焦和会话控制请求，但不能通过事件直接写正式数据。

### 3.3 快照与对象生命周期

快照至少包含以下内容。

| 快照字段 | 约束 |
| --- | --- |
| 网格资源 ID | 通过稳定资源 ID 引用，按内容复用网格 |
| 变换矩阵 | 使用米制和 Z 向上坐标系 |
| 对象 ID | 使用稳定 ID，不按名称寻找 |
| 锁 | 包含锁范围、占用会话和锁版本 |
| 会话 | 包含当前会话、轮次、head 和候选状态 |

GLB 导入时只做一次轴转换，之后所有事件和快照均使用 Z 向上米制坐标。前台按稳定 ID 更新专属集合。删除操作只能删除由工作台托管的对象，必须保留相机和用户选择。写入共享网格前先复制，候选叠加不污染正式集合。

大关卡先加载索引和包围盒，再根据相机与选区加载附近几何。分块加载留作后续能力，首版不把分块当作正式存储模型。

## 4. 选区与独占

### 4.1 选区交互和预演

Blender 支持点选和多选。用户也可以拖出矩形确定底面，再拉出高度或输入数字。选区允许微调和排除对象。

预演接口为 `POST /api/level/preview`，返回以下字段。

结构按 AABB 与选框接触判定，地形按所属 Cell 的格盒判定。选中即整件可改。保留 box 且 selected 为 `[]` 时允许在空处新增。`selection_box` 取选框和所有选中物件包围盒的外接盒。选中巨型结构时应突出真实影响范围。`allowed` 是 `range` 按 overflow 外扩得到的 min/max 盒，外扩为零时两者相同。

```json
{
  "counts": {"editable": 1, "context": 1},
  "identities": {"obj-bridge-deck": "editable", "obj-rail-right": "context"},
  "range": {"min": [-4.0, -2.0, 0.0], "max": [8.0, 3.0, 6.0]},
  "allowed": {"min": [-5.0, -3.0, -1.0], "max": [9.0, 4.0, 7.0]},
  "error": null
}
```

请求省略 `selected` 时，服务端按矩形框自动框选。请求显式给出 `selected` 时，显式列表是权威，矩形框仍保留用于显示和后续扩选。预演不占锁。

红色锁提示显示占用会话和跳转入口。用户可以跳转查看占用会话，但不能修改被占用对象。

### 4.2 状态视觉和动作

| 状态 | 视觉 | 允许动作 |
| --- | --- | --- |
| 选中 | 蓝色 | 查看、调整范围、发起预演 |
| 工作中 | 红色 | 查看占用会话，禁止写入 |
| 验收中 | 橙色 | 查看候选和校验，仍然锁定 |
| 失败 | 保留原材质并显示警告 | 查看错误、重试或丢弃 |
| 空闲 | 正常材质 | 选择、预演和发起会话 |

状态颜色不通过改材质实现，避免污染艺术材质。用户可聚焦检查对象，但处于工作中或验收中的对象禁止直接修改。

### 4.3 冲突、锁和统一入口

对每个会话定义以下集合。

| 符号 | 含义 |
| --- | --- |
| `W` | `allowed_box`，本会话允许写入的范围 |
| `R` | `read_box`，本会话读取上下文的范围 |
| `E` | `editable_ids`，本会话允许编辑的稳定对象 ID |

若会话 1 与会话 2 满足以下任一条件，则拒绝创建或扩展冲突会话，不自动降级。没有冲突的只读交集仍允许共享。

```text
W1 ∩ R2 ≠ ∅
R1 ∩ W2 ≠ ∅
E1 ∩ E2 ≠ ∅
```

创建会话时，在同一临界区内重新校验正式版本和冲突，再持久化锁。冲突返回 HTTP `409`。Web、Blender、批处理、手工操作和撤销必须进入同一个统一入口，禁止并行 CLI 直接写正式数据。

扩选沿用 `needs-unlock` 和 `approve_unlock`。批准后先重新校验，再扩大锁范围。扩选失败时保留原范围，重建上下文但保留当前候选。锁持续到接受或丢弃。后端接受前执行基线校验，防止脚本绕过会话直接写入。

现有 `ACTIVE` 语义不包含 `failed`。新会话使用独立的持锁状态和轮次错误状态，不全局改变旧任务的状态判断。

## 5. 多轮与状态

### 5.1 会话数据

一个会话对应一条 `edit`，同时只允许一个活动轮次。会话记录至少包含以下字段。

| 字段 | 内容 |
| --- | --- |
| `schemaVersion` | 会话数据格式版本 |
| `editId` | 编辑标识 |
| `baselineSnapshot` | 创建时的正式版本、对象和范围快照 |
| `scope` | `allowed_box`、`read_box` 和 `editable_ids` |
| `sessionRevision` | 会话内部修订号 |
| `head` | 当前可用候选或正式基线的指针，无候选时为 `null` |
| `inFlight` | 当前运行中的 `runId`、子进程和取消信息 |
| `messages` | 用户、系统和执行摘要消息 |
| `provider` | 执行提供方 |
| `threadId` | 可选的外部线程标识 |
| `turns` | 轮次记录列表 |

每个轮次记录 `parentTurnId`、`status`、摘要、产物、校验结果和耗时。轮次必须明确指向父轮次，不通过数组位置推断基线。

### 5.2 状态转移

会话状态和轮次状态分开记录。会话状态如下。

| 当前状态 | 事件 | 下一状态 | 约束 |
| --- | --- | --- | --- |
| `draft` | 创建或重试轮次 | `running` | `head` 为 `null` |
| `running` | 生成和校验完成 | `review` | 存在可查看候选 |
| `running` | 需要扩大范围 | `needs-unlock` | 原范围锁仍有效 |
| `needs-unlock` | 批准扩选 | `running` | 重新校验后继续执行 |
| `running` | 轮次失败或取消且有 head | `review` | 保留上个可用 `head` |
| `running` | 轮次失败或取消且无 head | `draft` | 允许重试或拒绝 |
| `review` | 追问或重试 | `running` | 新建轮次并指向当前 head |
| `review` | 接受 | `accepted` | 通过基线校验后写正式数据 |
| `review` | 丢弃 | `rejected` | 释放会话锁 |
| `draft` | 丢弃 | `rejected` | 释放会话锁 |

轮次状态至少包含 `running`、`review`、`recoverable-error`、`failed`、`cancelled` 和 `interrupted`。`running` 只能有一个活动轮次。失败或取消不覆盖上个可用 `head`，并按是否有 head 把会话送回 `review` 或 `draft`。没有候选时不能接受。取消本轮时杀死子进程树，但保留会话和历史。接受（`accepted`）或丢弃（`rejected`）后才解锁。迟到结果必须匹配当前 `runId`，不匹配则丢弃。

`needs-unlock` 可批准后继续执行。拒绝扩选则原范围保持不变，回到有候选的 `review` 或无候选的 `draft`，也可直接丢弃。

断线后重启工作台时恢复持锁会话。若找不到存活任务，将活动轮次标记为 `interrupted`，再按是否有 head 恢复到 `review` 或 `draft` 并允许重试。旧任务的 `failed` 语义保持不变。

### 5.3 Codex 执行策略

首版沿用现有临时执行，通过重放上下文实现多轮效果。每轮输入包含以下信息。

| 输入 | 作用 |
| --- | --- |
| 目标与约束 | 重建本轮编辑意图和不可突破的边界 |
| 历史摘要 | 保留用户已经确认的上下文 |
| 最新指令 | 只把本轮新意图作为当前动作 |
| 当前候选几何 | 让模型在最新可用 head 上工作 |
| 局部只读上下文 | 提供范围外的必要参考但禁止写入 |
| 视角与可选截图 | 对齐用户在 Blender 中看到的对象 |
| 校验结果 | 让生成与修正围绕可验证问题进行 |
| 左右基准 | 明确场景的左右方向和当前观察基准 |

每轮调用 `codex exec --ephemeral`，不沿用持久线程。后续可以增加原生续聊和 Claude Code 适配。不同分支不沿用发生错误的线程。

自动告警修正沿用现有上限。修正只记为当前轮内的尝试，不覆盖上一轮结果和摘要。

## 6. 轮次落盘和提交算法

### 6.1 落盘布局

会话索引唯一落在 `level/edits/<editId>/edit.json`。每个轮次使用独立目录。

```text
level/
└── edits/
    └── <editId>/
        ├── edit.json
        └── turns/
            └── <turnId>/
                ├── work/
                │   ├── region.json
                │   ├── result.json
                │   └── logs/
                ├── candidate.json
                ├── checks.json
                └── renders/
```

旧 `work/` 和手工 CLI 产物不迁移。`candidate.json` 只描述相对增量、内容哈希和网格映射，不代替正式 level。

### 6.2 累计候选算法

每一轮遵循以下顺序。

1. 读取 V0 快照，把 `parentTurnId` 物化到隔离的新 `work/`。
2. 使用现有 `edit-result.schema.json` 校验单轮相对 `parentTurnId` 的 `modify`、`add`、`remove`，先校验单轮权限和几何。
3. 以稳定 ID 折叠为相对 V0 的累计 patch。
4. 按原锁边界和只读集合再次校验累计 patch。
5. 校验路径和摘要，生成不可变发布物，再原子替换 `head`。

第二轮相对结果禁止直接套用正式关卡，也不为每一轮重新 `begin`。需要改造 merge 和 `work_dir`，使其接收当前累计候选的视图或路径。现有 `LevelService._changes` 和 `_accept` 只读取单份 `result.json`，新会话必须改为读取当前累计候选，避免预览和提交看到不同结果。

新增对象的 ID 由服务端会话单调序号分配，并包含 `editId`，跨分支不复用，避免并发冲突。示例流程如下。

```text
V0  无护栏
V1  新增护栏       edit-bridge-01_guard-001
V2  修改护栏       edit-bridge-01_guard-001 仍为同一稳定 ID
V3  删除护栏       edit-bridge-01_guard-001 在累计 patch 中抵消 add
```

只读网格和候选网格按内容引用。每轮最多回传一次告警。候选校验、路径和摘要完成后才发布，发布物不可变，最后才原子切换 `head`。

### 6.3 前台预览

前台提供原始、当前和历史候选的同机位切换。被替换或删除的原件隐藏，不删除正式数据。新候选放入独立集合。Web 与 Blender 使用同源候选数据。错误阻止接受，告警必须能定位到对象或范围，不强依赖静态图才能完成审核。

### 6.4 接受、恢复和撤销

接受时在锁内核对正式 `revision`、当前 `head`、`runId`、受影响基线和依赖，再把累计 patch 重新合并到最新正式关卡，保留远处已经接受的改动。暂存过程不能覆盖共享网格。

提交意图记录 patch、目标摘要和原子替换 level 的结果，写入 `accepted` 后广播解锁事件。重启时根据提交前后摘要判断是否已经完成，无法判断则阻止写入并要求人工核对。

丢弃不修改正式数据。`undo` 只逆向一份最终 patch，并重新校验重叠锁和 `after` 值。

## 7. 接口契约

### 7.1 现有接口调整

| 接口 | 类别 | 契约 |
| --- | --- | --- |
| `GET /api/level` | 现有 | 返回正式 level 和数字字符串版本。组合修改时间、文件号和长度以区分 exFAT 上的连续原子替换。客户端只比较相等性 |
| `POST /api/level/preview` | 现有 | 支持选区预演、范围、身份、计数和冲突信息 |
| `POST /api/level/edits` | 现有扩展 | 沿用 `box`、`selected`、`prompt`、`agent`，新增 `conversational`、`requestId`、`expectedLevelRevision`，`mode` 由服务端确定 |
| `GET /api/level/edits/{id}` | 现有扩展 | 返回会话索引、轮次、head、锁和恢复状态 |
| `POST /api/level/edits/{id}/unlock` | 现有扩展 | 保留批准扩选语义，重新校验后扩大锁 |
| `POST /api/level/edits/{id}/accept` | 现有扩展 | 携带期望 `head` 和 `sessionRevision`，只接受当前累计候选，并执行锁内基线校验 |
| `POST /api/level/edits/{id}/reject` | 现有扩展 | 丢弃候选并解锁，不修改正式 level |
| `POST /api/level/edits/{id}/undo` | 现有扩展 | 只逆向最终 patch，并校验 `after` |
| 旧 `run`、`review` 和批量接口 | 现有 | 保留原语义，不能绕过统一锁和提交入口 |

### 7.2 新增接口

| 接口 | 用途 |
| --- | --- |
| `POST /api/level/edits/{id}/turns` | 创建或追问一个轮次 |
| `POST /api/level/edits/{id}/checkout` | 将历史轮次切为当前 head |
| `POST /api/level/edits/{id}/cancel-turn` | 取消活动轮次并终止子进程树 |
| `GET /api/level/edits/{id}/turns/{turnId}/candidate` | 获取轮次候选与检查结果 |
| `POST /api/bridge/launch` | 启动或复用 Blender 桥接 |
| `GET /api/bridge/snapshot` | 获取前台完整快照 |
| `GET /api/bridge/events?after=...` | 按游标读取增量事件 |
| `POST /api/bridge/events` | 写入白名单事件 |

创建请求示例。

```json
{
  "requestId": "req-1001",
  "expectedLevelRevision": "1800000000000000000",
  "prompt": "把木桥拓宽一米",
  "conversational": true,
  "agent": true,
  "box": {"min": [-4, -2, 0], "max": [8, 3, 6]},
  "selected": ["obj-bridge-deck"]
}
```

`allowed` 和 `read` 只由后端根据 box、selected、对象身份和权限计算，客户端不能提交这两个字段作为权威范围。

追问请求示例。`expectedSessionRevision` 必须使用服务端返回的最新值。

```json
{
  "requestId": "req-1002",
  "expectedSessionRevision": 1,
  "parentTurnId": "turn-01",
  "prompt": "保留 V1 桥面，并加固右侧断栏"
}
```

同一个 `requestId` 和相同参数重复发送时返回原结果。相同 `requestId` 携带不同参数时返回冲突。参数缺失或格式错误返回 `400`，对象不存在返回 `404`，版本、锁或请求幂等性冲突返回 `409`。客户端收到这些错误后先刷新会话和正式版本，再决定重试或重新选择 head。

查看历史只读历史。切换 head 必须显式调用 `checkout`，不能因为读取历史而改变活动候选。

接受请求必须携带期望 `head` 和 `sessionRevision`。仅查看历史时禁止误接受其他版本，服务端发现 head 或修订号不匹配就返回 `409`。

## 8. 分阶段实施

### 8.1 P0 工作台闭环

P0a、P0b、P0c、P0d、P0e 缺一不可。

| 阶段 | 依赖 | 具体模块 | 产出 | 通过条件 |
| --- | --- | --- | --- | --- |
| P0a 桥接 | 现有 Web 服务和 Blender 启动 | `workbench/bridge.py`、`tools/blender_workbench/` 新插件 | 启动握手、快照、选择聚焦和断线恢复 | 可连接正确 scene，断线后游标和快照一致 |
| P0b 选区 | P0a | 预演、锁、输入和现有 Codex 创建路径 | 选框预演并创建第一轮 | 锁、范围、第一轮候选可追踪 |
| P0c 会话 | P0b | 会话轮次、累计合并、续聊和回退 | 多轮 head 与分支 | 多轮累计 patch 与分支回退正确 |
| P0d 视图 | P0c | Blender 视口候选、Web 同步 | 接受、丢弃、撤销 | 双端看到同一候选，正式数据原子更新 |
| P0e 异常 | P0d | 取消、迟到、重启、断线和计时 | 最小异常处理和真实验收 | 异常不误写，计时数据可导出 |

实际入口为本机工作台「3D → 打开 Blender」和独立窗口的 N 面板「ArtPipeline」。插件从服务端获取索引，按视点距离安排网格下载，同一资源只导入一次。首版最终加载整关，尚未实现按视锥卸载或分块流式加载。选择和聚焦按对象 ID 同步，矩形、视口机位与历史查看状态保留在各自客户端。

当前落盘沿用 `edit.json` 的 `id`、`snapshot`、`identities`、`selected`、`box`，另存 `baselineRevision`、`allowed`、`sessionRevision`、`pendingTurnId`、`head` 和 `turns`。每轮的 `prompt`、`summary`、`error` 构成对话记录。进程与取消句柄只在内存中保存，重启不自动重新扣用模型额度。每轮使用一次独立工作目录，告警最多回传一次。候选清单与所引用网格在查看、切换及接受时核对摘要。

工作台与 CLI 通过场景目录的进程锁互斥。短暂断网后可重新拉快照，服务重启生成新配对凭证，需要从 Web 重新打开 Blender。没有引入 MCP SDK 或常驻的模型会话。

### 8.2 后续里程碑

| 阶段 | 范围 |
| --- | --- |
| P1 | 大场景性能和手工提交 |
| P2 | UV 及引擎交付 |
| P3 | stage2 轻量预演 |
| P4 | 按实测决定分块和共享资产迁移 |
| 按需接入 ArtPipeline MCP | 复用 P0 的区域业务操作，触发条件见 9.4，与分块迁移独立 |

研发顺序不同于内容流程 `stage1 → stage2 → build`。Claude 适配按后续需要处理，不阻塞 P0。

## 9. 后续细节

### 9.1 性能和分块边界

当前 `level_edit.begin` 和 `check_fresh` 使用全量快照，`level.mesh_hashes` 扫描全目录。首版先记录冷启动、热启动耗时和读取字节，再依据实测逐步增加以下能力。

| 后续能力 | 目的 |
| --- | --- |
| 按写入计算哈希 | 减少无关网格扫描 |
| 外部变更失效 | 及时阻止过期接受 |
| 空间索引 | 加速范围和邻接查询 |
| 局部依赖校验 | 缩短候选检查 |
| 新物件侵入检测 | 发现范围外新增或越界 |

手工提交复用同一把锁。

`asset`、`instance`、`chunk`、`cell`、`edit region` 和引擎加载保持独立概念。`32×32×16m` 的 Cell、`128×128m` 的 Chunk 仅作示例，不在 P0 固化为协议。跨块桥由单一属主负责，引用和增量按锁合并，同块可并行。`chunk.json` 和 `source.blend` 按需生成。资产使用库 Link 与实例，变体局部复制，全局修改必须显式确认，避免每个物件一份源文件。迁移只有在样本对比通过后才切换。

### 9.2 UV 和引擎交付

灰模可用简化投影。build 阶段保留已有 UV0，缺失时按资产类型展开，检查面角覆盖、退化和纹理尺度。平铺 UV 允许重叠。UV1 按引擎烘焙需求生成并检查重叠和间距。

`tools/blender_bootstrap.py` 和 `tools/region_bpy.py` 当前都设置 `export_texcoords=False`。正式导出须开启纹理坐标，网格变更签名还须加入各 UV 层顺序和每个面角的坐标，否则仅修改 UV 会被跳过。用纯 UV 修改做 GLB 往返测试，在 Unity 核对 UV、材质语义槽和面组。预览 Shader 不导出。

### 9.3 stage2 轻量预演

沿用 `style.shadingLanguage`、`atmosphere` 和 `stage2Paintover`。预置共享木、石、金属、植被、水和发光材质，支持批量参数、灯光、雾色调、EEVEE 漫游和关键机位。

stage2 不逐件生成，也不替代引擎验收。记录耗时和调用量。

### 9.4 后续接入 ArtPipeline MCP

前台 Blender 桥接服务于用户的选区、聚焦、会话和验收。后续需要常驻后台 Blender 进行多轮视觉迭代、按需局部查询，或多个 Harness 复用同一组工具时，再自建面向 Agent 的 ArtPipeline MCP。工具按区域任务组织，避免逐项暴露通用 Blender 操作。

P0 只分离已使用的业务操作与 HTTP 路由、Blender 界面、Harness 协议。区域查询、执行、渲染、校验和候选提交各自复用后端规则，Web、前台桥接、CLI 和将来的 MCP 共享这些约束。无需提前创建空适配器。

| 候选工具 | 权限与输入输出 |
| --- | --- |
| `get_region`、`inspect_objects` | 返回本轮可改集合、只读上下文与指定对象信息 |
| `get_view`、`render_preview` | 查询机位或生成局部预览，返回资源 ID |
| `execute_blender_script` | 仅在具备进程和文件权限隔离的后台环境运行。无隔离时禁用，禁止在前台或正式关卡执行 |
| `validate_region`、`request_expand_region` | 生成结构化校验结果或扩选理由。须用户批准并重新检查锁后才能扩大范围 |
| `submit_candidate` | 仅提交本轮候选。接受及正式写入只能由用户触发 |

服务端将调用权限绑定到 `editId/turnId/runId`、基线与会话版本。每次调用校验活动轮次、锁、对象身份和资源 ID 所属范围。客户端提供的 ID 本身不授予权限。仅返回结构化结果、版本、资源 ID 或含错误码、目标和可重试标记的错误。过期执行、越界写入、篡改只读上下文和绕过校验的提交一律拒绝。P0 的独立工作目录本身不能替代将来脚本工具所需的进程和文件权限隔离。

## 10. P0 验收矩阵

### 10.1 用例来源和数据隔离

自动测试复用 [tests/run_tests.py](../tests/run_tests.py) 中的 `_level_preview_cases`、`_level_agent_cases` 和 `_level_generate_cases`，Agent 使用伪实现。真实验收使用 `examples/cup_colony` 的临时副本。缺少 level 时只在临时副本中初始化，禁止覆盖原例。

| 类别 | 验收用例 |
| --- | --- |
| 多轮和分支 | 三轮依次新增、修改、删除，切分支、接受、一次撤销、丢弃 |
| 并发 | 并行互斥、远处提交、扩选失败后保留原范围 |
| 幂等和竞态 | 重复发送、双端竞态、终止后迟到结果 |
| 恢复 | 崩溃重启、断线恢复、锁恢复和可重试 |
| 权限边界 | 只读范围越界、候选越界、脚本绕过正式写入 |
| 真实链路 | 真实 Blender 与 Codex 一次端到端 |

### 10.2 首版计时

首版分别记录以下时间，不在未实测前承诺数值。

```text
本地选区 → 反馈
发起 → 持锁
打包
模型执行
校验
候选可见
```

### 10.3 2026-12-18 验收记录

在 `cup_colony` 独立副本上运行 FastAPI、真实 Codex CLI 和 Blender 5.2.1 LTS。Blender 以后台模式加载前台插件，由测试调用插件操作符和计时器，检查实际网格顶点的世界坐标。没有人工检查窗口布局、鼠标拖拽手感或浏览器与 Blender 并排显示的视觉效果。

载入 53 个对象，复用 3 份网格。选框命中 `o_c_far.38` 和一个只读上下文对象。第一轮沿世界 X 正向平移 0.5 米，第二轮保留 X 位移并沿世界 Y 正向平移 0.25 米。两轮都保留该远景物件原有的悬空状态，并给出告警说明。查看第一轮、切换两次、接受第二轮、撤销整次提交均通过。正式 patch 只涉及选中的物件，撤销后物件记录和几何回到初始状态。

| 指标 | 首轮 | 追问 |
| --- | ---: | ---: |
| 选区预演返回 | 42 ms | 沿用选区 |
| 提交至收到持锁响应 | 81 ms | 81 ms |
| 区域打包 | 0.05 s | 0.06 s |
| Codex 执行，含告警复核 | 75.95 s | 83.30 s |
| 合并及几何检查 | 2.58 s | 2.58 s |
| 提交至候选网格可见 | 79.69 s | 87.74 s |

数据为单次实测。后台分项见 `turns[].timings`，插件在候选就绪后向 Blender 控制台输出 `preview`、`ack`、`candidate`，单位为秒。另在 exFAT 上重放真实候选，验证相同修改时间内连续接受和撤销均触发视口刷新。启用 Blender 的自动回归共 404 项通过。
