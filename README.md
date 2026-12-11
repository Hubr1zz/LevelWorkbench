# ArtPipeline 场景校验工具

用一份场景 JSON 描述自然地形场景从概念到落地所需的信息，供人和 AI 共同读写。工具做两件事：

1. **信息门槛**（`--gate`）：每个阶段开始生成前，列出还缺什么、要谁提供（用户 / AI）。
2. **结构校验**：数据层（纯 Python，包围盒判定）和几何层（Blender 内精确网格判定）检查场景是否自洽，比如悬空、水往高处流、机位看不到主体。

## 两阶段流程

`stage1` 形体与空间 → `stage2` 氛围与渲染语言 → `build` 落地。字段、规则代码和门槛条件见 [spec/SCENE_SPEC.md](spec/SCENE_SPEC.md)（v1），结构定义见 `spec/scene.schema.json`、`spec/style.schema.json` 和 `spec/board.schema.json`。

- 地形：`terrain.base` 可以是无地表、水平地面或高度场（PNG，解码与采样见 `artpipeline/heightfield.py`，两层共用）。
- 可活动区域：`purpose: "playable"` 的场景用 `navigation` 描述角色参数、出生点和分区，形体与群落用 `nav` 标注身份。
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

## 指定 Blender

`check_all.py` 和测试优先使用环境变量 `ARTPIPELINE_BLENDER`，没有设置时找 PATH 上的 `blender`；都不可用时跳过几何层。

```powershell
$env:ARTPIPELINE_BLENDER = 'D:\Blender\blender.exe'
```

## 示例

`examples/cup_colony` 是雾中深渊里的杯状植物群落。参考图故意没有放入，所以 `--gate stage1` 会列出缺失的空间和形体参考，需要放入的文件见 `examples/cup_colony/refs/README.md`。
