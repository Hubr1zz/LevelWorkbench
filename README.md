# ArtPipeline 场景校验工具

用一份场景 JSON 描述自然地形场景从概念到落地所需的信息，供人和 AI 共同读写。工具做两件事：

1. **信息门槛**（`--gate`）：每个阶段开始生成前，列出还缺什么、要谁提供（用户 / AI）。
2. **结构校验**：数据层（纯 Python，包围盒判定）和几何层（Blender 内精确网格判定）检查场景是否自洽，比如悬空、水往高处流、机位看不到主体。

## 两阶段流程

`stage1` 形体与空间 → `stage2` 氛围与渲染语言 → `build` 落地。字段、规则代码和门槛条件见 [spec/SCENE_SPEC.md](spec/SCENE_SPEC.md)（v1），结构定义见 `spec/scene.schema.json`、`spec/style.schema.json` 和 `spec/board.schema.json`。

- 地形：`terrain.base` 可以是无地表、水平地面或高度场（PNG，解码与采样见 `artpipeline/heightfield.py`，两层共用）。
- 可活动区域：`purpose: "playable"` 的场景用 `navigation` 描述角色参数、出生点和分区，形体与群落用 `nav` 标注身份。
- 3D 查看：工作台中栏的「3D」页签直接显示代理体（出图时一并导出），可切换分区着色与灰模、点形体看名称与高度、点机位缩略图飞到该机位视角；机位灰模图仍是签字和 paintover 的依据。
- 参考看板：空间、形体、氛围参考图在场景目录的 `boards/<id>/board.json` 里迭代，确认后登记到 `refs`；数据层会校验看板结构及其与 `refs` 的对应。

## 安装

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

几何层用 Blender 自带的 Python，不需要额外安装依赖。

## 命令

```powershell
# 数据层（可加门槛检查和 JSON 输出）
.venv\Scripts\python tools\validate.py examples\cup_colony\scene.json [--gate stage1|stage2|build] [--json]

# 几何层（在 Blender 中运行）
blender -b --factory-startup --python tools\validate_geometry.py -- examples\cup_colony\scene.json [--json report.json]

# 两层都跑
.venv\Scripts\python tools\check_all.py examples\cup_colony\scene.json [--gate stage1]

# 阶段一灰模图与分区图（默认输出到场景目录 renders/stage1/，--update-scene 把路径写回场景 JSON）
blender -b --factory-startup --python tools\render_stage1.py -- examples\cup_colony\scene.json [--width 1920] [--mode reach|stand] [--update-scene] [--json summary.json]
```

有错误时退出码为 1。测试：`.venv\Scripts\python tests\run_tests.py`。

## 落地几何

`build` 阶段的产出放在场景目录的 `level/`：物件清单 `level.json` 加网格文件，按区域修改，规则见 [spec/REGION_EDIT_SPEC.md](spec/REGION_EDIT_SPEC.md)。初始的 `level/` 由代理体固化而来（超过一格的非豁免形体沿格面切块，群落实例共用模板网格）：

```powershell
.venv\Scripts\python tools\level_bootstrap.py examples\cup_colony\scene.json [--cell-size 32 32 16] [--blender D:\Blender\blender.exe] [--force]
```

`level/` 已存在时拒绝运行；`--force` 会删除整个 `level/`，包括修改记录。`level/` 存在时 `tools\validate.py` 自动校验它。

## 区域修改

拖一个 box、用一句话描述修改，agent（Codex）在 Blender 中只改 box 内的物件，系统合并校验后由你接受或丢弃。

在工作台里做（`python -m workbench <scene.json> [--model NAME]`）：中栏切到「3D」（落地阶段显示落地几何），用「框选」在视口里点一处表面放置选区（拖方块调大小、拖箭头移动），或用「点选」选一个物件；在右栏写下要怎么改，点「开始修改」。完成后视口可以切换修改前 / 修改后，告警位置会标在场景里，右栏接受或丢弃；已接受的修改可以撤销。视口还支持第一人称漫游、剖切和按高度分层。模型取 `--model` 或环境变量 `ARTPIPELINE_CODEX_MODEL`。

同样的流程也可以用命令行：

```powershell
.venv\Scripts\python tools\region_edit.py start examples\cup_colony\scene.json --box 100 100 0 120 120 16 --prompt "在空地上加一段台阶" [--no-agent]
```

```powershell
.venv\Scripts\python tools\region_edit.py review examples\cup_colony\scene.json e0001
```

```powershell
.venv\Scripts\python tools\region_edit.py accept examples\cup_colony\scene.json e0001
```

```powershell
.venv\Scripts\python tools\region_edit.py reject examples\cup_colony\scene.json e0001
```

```powershell
.venv\Scripts\python tools\region_edit.py undo examples\cup_colony\scene.json e0001
```

```powershell
.venv\Scripts\python tools\region_edit.py unlock examples\cup_colony\scene.json e0001 <物件 ID>
```

前后对比图在 `level/edits/<id>/renders/`。`--pick ID` / `--cell I J K` 代替 `--box` 可点选单个物件或整格重做；`--no-agent` 只导出区域包（`level/edits/<id>/work/`）并生成 `region.blend` 供手工修改：在 Blender 里打开它，改完在文本编辑器里运行内嵌的 `export_region` 脚本，再运行 `review`；`list` 列出全部修改。agent 用的模型取 `--model`，否则取环境变量 `ARTPIPELINE_CODEX_MODEL`，都没有时用 Codex 自己的默认配置。

`review`（以及只读的 `check`）在合并没有错误时，会在 Blender 中对比修改前后的整个关卡，给出物件悬空、可达性退化、新增漏洞、walkable 物件站不上或走不到等告警；告警只供参考，不阻止接受。找不到 Blender 时跳过这项检查，并在报告里提示 `edit.geometry-skipped`。

## 分块生成

固化出来的 `level/` 是粗层灰模。分块生成逐格让 agent 把粗层替换成正式模型，每格是一次可以审阅、接受、丢弃、撤销的修改。

在工作台的「3D」视图里用「格子」工具：视口画出全部格子（灰色未生成、绿色已生成、蓝色进行中），点物件选中它所在的格子，可以多选；右栏点「生成所选」或「生成全部未生成的格子」。默认每格停在待确认，相邻的格子要等它确认后才开始；勾选"没有告警时自动接受"可以让没有告警的格子直接接受。超大物件不属于格子，用「点选」选中后单独生成。每格大约是一次 4–8 分钟、8–9 万 token 的 agent 运行。

命令行生成一格（之后同样用 `review` / `accept` / `reject` / `undo`）：

```powershell
.venv\Scripts\python tools\region_edit.py start examples\cup_colony\scene.json --generate --cell 12 10 3
```

## 指定 Blender

`check_all.py` 和测试优先使用环境变量 `ARTPIPELINE_BLENDER`，没有设置时找 PATH 上的 `blender`；都不可用时跳过几何层。

```powershell
$env:ARTPIPELINE_BLENDER = 'D:\Blender\blender.exe'
```

## 示例

`examples/cup_colony` 是雾中深渊里的杯状植物群落。参考图故意没有放入，所以 `--gate stage1` 会列出缺失的空间和形体参考，需要放入的文件见 `examples/cup_colony/refs/README.md`。
