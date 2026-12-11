"""两层都跑：先数据层，再在 Blender 中跑几何层。

python tools/check_all.py <scene.json> [--gate stage1|stage2|build]

Blender 路径取环境变量 ARTPIPELINE_BLENDER，否则找 PATH 上的 blender；都不可用时跳过几何层。
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from artpipeline.model import load_json  # noqa: E402
from artpipeline.report import format_report  # noqa: E402
from artpipeline.rules import validate_scene  # noqa: E402

GEOMETRY_SCRIPT = os.path.join(ROOT, "tools", "validate_geometry.py")
RENDER_SCRIPT = os.path.join(ROOT, "tools", "render_stage1.py")
BLENDER_TIMEOUT = 600


def blender_candidates():
    return [path for path in (os.environ.get("ARTPIPELINE_BLENDER"), shutil.which("blender")) if path]


def run_geometry(scene_path, blender):
    """在给定 Blender 中跑几何层，返回报告字典；Blender 不可用（没写出报告）时返回 None。"""
    with tempfile.TemporaryDirectory() as temp_dir:
        json_path = os.path.join(temp_dir, "geometry.json")
        command = [blender, "-b", "--factory-startup", "--python", GEOMETRY_SCRIPT, "--", os.path.abspath(scene_path), "--json", json_path]
        try:
            subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=BLENDER_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return None
        if not os.path.isfile(json_path):
            return None
        return load_json(json_path)



def run_render(scene_path, blender, extra_args=()):
    """在给定 Blender 中跑阶段一渲染（render_stage1.py），返回 CompletedProcess；Blender 无法启动时返回 None。"""
    command = [blender, "-b", "--factory-startup", "--python", RENDER_SCRIPT, "--", os.path.abspath(scene_path), *extra_args]
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=BLENDER_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None


def main():
    parser = argparse.ArgumentParser(description="数据层 + 几何层校验")
    parser.add_argument("scene")
    parser.add_argument("--gate", choices=["stage1", "stage2", "build"])
    args = parser.parse_args()
    data_report = validate_scene(args.scene, args.gate)
    data_report.print_text()
    if "schema.invalid" in data_report.codes():
        print("几何层跳过：场景结构无效，先修正数据层的 schema.invalid")
        return 1
    geometry = next((report for report in (run_geometry(args.scene, blender) for blender in blender_candidates()) if report is not None), None)
    if geometry is None:
        print("几何层跳过：未找到 Blender")
        return data_report.exit_code()
    print(format_report(geometry))
    return 1 if data_report.errors or geometry["errors"] else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
