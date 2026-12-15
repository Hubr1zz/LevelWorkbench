"""JSON Schema 结构校验。只有本模块（懒加载）依赖 jsonschema。"""
import os

from .model import load_json

SPEC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "spec")


def check_schema(data, schema_name, report, code, label, target=None):
    """按 spec/<schema_name> 校验 data，每条不符合项记一条 E；全部通过返回 True。"""
    from jsonschema import Draft202012Validator
    validator = Draft202012Validator(load_json(os.path.join(SPEC_DIR, schema_name)))
    errors = sorted(validator.iter_errors(data), key=lambda error: list(map(str, error.absolute_path)))
    for error in errors:
        location = "/".join(str(item) for item in error.absolute_path) or "(根)"
        report.add("E", code, f"{label}不符合 {schema_name}：{location}：{error.message}", target)
    return not errors
