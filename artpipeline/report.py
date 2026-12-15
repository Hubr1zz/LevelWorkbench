"""校验报告：收集 E/W/I 条目，输出文本或 JSON（规范第 6 节格式）。"""
import json

SEVERITY_KEYS = {"E": "errors", "W": "warnings", "I": "info"}
LAYER_NAMES = {"data": "数据层", "geometry": "几何层", "edit": "修改"}
PROVIDER_NAMES = {"user": "需用户提供", "ai": "可由 AI 补全"}


class Report:
    def __init__(self, scene, layer, gate=None):
        self.scene = scene
        self.layer = layer
        self.gate = gate
        self.entries = {key: [] for key in SEVERITY_KEYS.values()}

    def add(self, severity, code, message, target=None, provider=None, points=None):
        """provider 仅用于门槛条目：`user` 或 `ai`，表示该缺项要谁提供。points 是条目在场景里的位置标记（[{"at": [x, y, z], "to": [dx, dy, dz]}]）。"""
        entry = {"code": code, "message": message, "target": target}
        if provider:
            entry["provider"] = provider
        if points:
            entry["points"] = points
        self.entries[SEVERITY_KEYS[severity]].append(entry)

    @property
    def errors(self): return self.entries["errors"]

    def codes(self): return {entry["code"] for entries in self.entries.values() for entry in entries}

    def exit_code(self): return 1 if self.errors else 0

    def to_dict(self): return {"scene": self.scene, "layer": self.layer, "gate": self.gate, **self.entries}

    def to_json(self): return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    def print_text(self): print(format_report(self.to_dict()))


def _line(severity, entry):
    target = f"（{entry['target']}）" if entry.get("target") else ""
    return f"  [{severity}] {entry['code']}{target} {entry['message']}"


def format_report(report):
    gate = f"，门槛 {report['gate']}" if report.get("gate") else ""
    lines = [f"== {LAYER_NAMES.get(report['layer'], report['layer'])}：{report['scene']}{gate} =="]
    gate_items = []
    for severity, key in SEVERITY_KEYS.items():
        for entry in report[key]:
            if entry.get("provider"):
                gate_items.append((severity, entry))
                continue
            lines.append(_line(severity, entry))
    if gate_items:
        lines.append("  门槛清单（缺什么 / 要谁提供）：")
    for provider, title in PROVIDER_NAMES.items():
        group = [_line(severity, entry) for severity, entry in gate_items if entry["provider"] == provider]
        if group:
            lines.append(f"   {title}：")
            lines.extend("  " + line for line in group)
    lines.append(f"  错误 {len(report['errors'])} · 告警 {len(report['warnings'])} · 提示 {len(report['info'])}")
    return "\n".join(lines)
