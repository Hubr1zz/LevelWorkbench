# 参考图放置说明

把 `scene.json` 里 `refs[]` 登记的参考图放在本目录，文件名必须一致。文件不存在时该参考不算数：数据层报 `ref.file-missing` 告警，`--gate stage1` 视为缺失。

| 文件名 | 参考 ID | 类型 / 可信度 | 应该画出什么 |
|---|---|---|---|
| `bg_board.png` | `r_bg_board` | 背景美术 / canon | 深渊雾景的整体背景板：明度分层、冷灰蓝色板、雾的深度衰减、远景杯株群的剪影构成与画面构图 |
| `cup_design.png` | `r_cup_design` | 设定原画 / canon | 杯状植物的设定图：高杯株、矮杯株与侧生小杯的轮廓和比例，最好带人物比例尺（**stage1 形体依据，必需**） |
| `descent_panel.png` | `r_descent_panel` | 漫画分镜 / canon | 角色沿主杯株侧杯逐级下落的分镜：侧杯的空间排布、相对角色的尺度与镜头构图（**stage1 空间依据，必需**） |
| `ai_mood.png` | `r_ai_mood` | AI 生成 / mood | 只表达色彩与光线意图的氛围图，不作为形体依据 |
