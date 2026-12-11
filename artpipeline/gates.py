"""门槛检查（规范 4.3）。每个缺项注明要谁提供：user 用户 / ai 由 AI 补全。"""
from .model import has_form_basis

FORM_LANGUAGE_KEYS = ("silhouetteExaggeration", "bevel", "detailDensity", "notes")
SHADING_LANGUAGE_KEYS = ("model", "outline", "textureFrequency", "notes")
ATMOSPHERE_DIMS = ("value", "palette", "depth", "light", "farVocabulary")
MIN_CAMERAS = 3


def check(scene, style, gate, report):
    {"stage1": _stage1, "stage2": _stage2, "build": _build}[gate](scene, style, _Gate(report, gate))


class _Gate:
    def __init__(self, report, gate):
        self.report = report
        self.gate = gate

    def missing(self, item, provider, message, target=None): self.report.add("E", f"gate.{self.gate}.{item}", message, target, provider)

    def pending(self, item, provider, message, target=None): self.report.add("W", f"gate.{self.gate}.{item}", message, target, provider)


def _language_gaps(style, key, fields):
    language = (style or {}).get(key) or {}
    return [field for field in fields if field not in language]


def _missing_paths(scene, refs, ref_ids, wanted):
    return [refs[ref_id]["path"] for ref_id in ref_ids if ref_id in refs and wanted(refs[ref_id]) and not scene.exists(refs[ref_id]["path"])]


def _stage1(scene, style, gate):
    data, meta = scene.data, scene.data["meta"]
    refs = scene.index("refs")
    if not meta["intent"].strip():
        gate.missing("intent", "user", "缺场景意图：meta.intent 为空，请用一段话说明要让人看到、感受到什么")
    if not meta["scale"].get("characterHeight"):
        gate.missing("character-height", "user", "缺尺度基准：meta.scale.characterHeight")
    form_gaps = _language_gaps(style, "formLanguage", FORM_LANGUAGE_KEYS)
    if form_gaps:
        gate.missing("form-language", "user", f"缺形体语言：风格文件 formLanguage 缺少 {', '.join(form_gaps)}（风格文件缺失或无效时整体缺失）")
    space_refs = [ref for ref in refs.values() if "space" in ref["dims"] and ref["trust"] != "mood"]
    if not any(scene.exists(ref["path"]) for ref in space_refs):
        absent = [ref["path"] for ref in space_refs]
        hint = f"，请放入：{', '.join(absent)}" if absent else "，请提供空间布局参考图（如分镜、成片画面）并登记到 refs"
        gate.missing("space-ref", "user", f"缺空间布局参考：没有存在的、dims 含 space、trust 非 mood 的参考图{hint}")
    for item in data["forms"] + data["colonies"]:
        if has_form_basis(item, refs, scene.exists):
            continue
        if "designFill" in item:
            gate.pending("design-fill", "user", f"由设计补全，待用户确认假设 {item['designFill']['assumption']}", item["id"])
            continue
        absent = _missing_paths(scene, refs, item.get("refs", []), lambda ref: "form" in ref["dims"] and ref["trust"] != "mood")
        hint = f"，请放入：{', '.join(absent)}" if absent else "，请提供 dims 含 form、trust 非 mood 的参考图，或同意由 AI 挂 designFill 补全"
        gate.missing("form-basis", "user", f"缺形体依据：没有存在的形体参考图{hint}", item["id"])
    cameras = data["cameras"]
    if len(cameras) < MIN_CAMERAS:
        gate.missing("cameras", "ai", f"关键机位不足：当前 {len(cameras)} 个，至少 {MIN_CAMERAS} 个（AI 可先提出机位草案，由用户确认）")
    for camera in cameras:
        if not camera["subjects"]:
            gate.missing("cameras", "ai", "机位没有主体", camera["id"])
    if meta["purpose"] == "playable" and "navigation" not in data:
        gate.missing("navigation", "user", "缺可活动区域设定：playable 场景需要 navigation（角色参数有默认值，出生点可选）")


def _check_closed(scene, gate, stage=None):
    for assumption in scene.data["assumptions"]:
        if (stage is None or assumption["stage"] == stage) and assumption["status"] != "confirmed":
            gate.missing("assumptions", "user", f"假设未确认（{assumption['status']}）：{assumption['text']}", assumption["id"])
    for note in scene.data["reviewNotes"]:
        if (stage is None or note["stage"] == stage) and note["status"] != "resolved":
            gate.missing("review-notes", "ai", f"批注未关闭：{note['text']}（AI 修改后由用户关闭）", note["id"])


def _check_camera_files(scene, gate, key, item, label):
    for camera in scene.data["cameras"]:
        path = camera.get(key)
        if path and scene.exists(path):
            continue
        detail = f"文件不存在：{path}" if path else f"未填写 {key}"
        gate.missing(item, "ai", f"缺{label}：{detail}", camera["id"])


def _check_zone_files(scene, gate):
    navigation = scene.data.get("navigation")
    if navigation is None:
        return
    _check_camera_files(scene, gate, "stage1ZoneRender", "stage1-zone-render", "阶段一分区图")
    zone_map = navigation.get("zoneMap")
    if zone_map and scene.exists(zone_map):
        return
    detail = f"文件不存在：{zone_map}" if zone_map else "未填写 navigation.zoneMap"
    gate.missing("zone-map", "ai", f"缺俯视分区图：{detail}")


def _stage2(scene, style, gate):
    data = scene.data
    if "stage1" not in data["meta"].get("approvals", {}):
        gate.missing("approval-stage1", "user", "阶段一未签字：请在 meta.approvals.stage1 记录确认人与日期")
    _check_closed(scene, gate, "stage1")
    _check_camera_files(scene, gate, "stage1Render", "stage1-render", "阶段一灰模图")
    _check_zone_files(scene, gate)
    shading_gaps = _language_gaps(style, "shadingLanguage", SHADING_LANGUAGE_KEYS)
    if shading_gaps:
        gate.missing("shading-language", "user", f"缺着色语言：风格文件 shadingLanguage 缺少 {', '.join(shading_gaps)}（风格文件缺失或无效时整体缺失）")
    refs = scene.index("refs")
    assumptions = scene.index("assumptions")
    atmosphere = data.get("atmosphere") or {}
    for dim in ATMOSPHERE_DIMS:
        entry = atmosphere.get(dim) or {}
        if not entry.get("decision"):
            gate.missing("atmosphere", "user", f"缺氛围决定：atmosphere.{dim}.decision")
            continue
        has_ref = any(ref_id in refs and dim in refs[ref_id]["dims"] and scene.exists(refs[ref_id]["path"]) for ref_id in entry.get("refs", []))
        confirmed = assumptions.get(entry.get("assumption"), {}).get("status") == "confirmed"
        if not has_ref and not confirmed:
            gate.missing("atmosphere", "user", f"缺氛围依据：atmosphere.{dim} 需要 dims 含 {dim} 的存在参考，或已确认的假设")


def _build(scene, style, gate):
    if "stage2" not in scene.data["meta"].get("approvals", {}):
        gate.missing("approval-stage2", "user", "阶段二未签字：请在 meta.approvals.stage2 记录确认人与日期")
    _check_closed(scene, gate)
    _check_camera_files(scene, gate, "stage2Paintover", "stage2-paintover", "阶段二 paintover")
