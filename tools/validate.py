"""数据层校验与门槛检查。

python tools/validate.py <scene.json> [--gate stage1|stage2|build] [--json]
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from artpipeline.rules import validate_scene  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="场景数据层校验")
    parser.add_argument("scene")
    parser.add_argument("--gate", choices=["stage1", "stage2", "build"])
    parser.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    args = parser.parse_args()
    report = validate_scene(args.scene, args.gate)
    if args.json:
        print(report.to_json())
    else:
        report.print_text()
    return report.exit_code()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
