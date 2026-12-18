"""落地几何固化（区域编辑规范第 5 节）：把场景的代理体原样转成初始 level/。

python tools/level_bootstrap.py <scene.json> [--cell-size X Y Z] [--blender PATH] [--force]

切块与导出在 Blender 中进行（tools/blender_bootstrap.py），本脚本补上 aabb、写 level.json，再跑落地几何的数据层规则。
level/ 已存在时拒绝运行；--force 删除整个 level/（含修改记录），且只在新结果生成成功之后才删。
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tools")]

from artpipeline import level  # noqa: E402
from artpipeline.glb import GlbError  # noqa: E402
from artpipeline.level_writer import level_writer  # noqa: E402
from artpipeline.model import load_json, load_scene  # noqa: E402
from artpipeline.report import Report  # noqa: E402
from artpipeline.rules import validate_scene  # noqa: E402
from check_all import BLENDER_TIMEOUT, blender_candidates  # noqa: E402

BOOTSTRAP_SCRIPT = os.path.join(ROOT, "tools", "blender_bootstrap.py")
MANIFEST = "manifest.json"
TEMP_PREFIX = "level.tmp-"
OLD_PREFIX = "level.old-"
OUTPUT_TAIL = 3000


def _arguments():
    parser = argparse.ArgumentParser(description="把场景代理体固化为落地几何 level/")
    parser.add_argument("scene")
    parser.add_argument("--cell-size", type=float, nargs=3, metavar=("X", "Y", "Z"), help=f"格子边长，默认 {level.DEFAULT_CELL_SIZE}")
    parser.add_argument("--blender", help="Blender 可执行文件，默认取 ARTPIPELINE_BLENDER 或 PATH 上的 blender")
    parser.add_argument("--force", action="store_true", help="删除已有的整个 level/ 目录（含修改记录）后重新固化")
    args = parser.parse_args()
    if args.cell_size and min(args.cell_size) <= 0:
        parser.error("--cell-size 必须都大于 0")
    return args


def _run_blender(blender, scene_path, out_dir, cell_size):
    """返回 (是否写出了清单, Blender 输出)。"""
    command = [blender, "-b", "--factory-startup", "--python", BOOTSTRAP_SCRIPT, "--", scene_path, out_dir]
    if cell_size:
        command += ["--cell-size", *(str(value) for value in cell_size)]
    try:
        process = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=BLENDER_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)
    output = (process.stdout + process.stderr).decode("utf-8", "replace")
    return process.returncode == 0 and os.path.isfile(os.path.join(out_dir, MANIFEST)), output


def _level_data(scene, out_dir, manifest):
    """清单物件补上 aabb（按导出的 GLB 精确计算），组成 level.json。GlbError 向上抛出。"""
    data = level.new_level_data(scene, manifest["cellSize"])
    for obj in manifest["objects"]:
        low, high = level.object_aabb(os.path.join(out_dir, obj["mesh"]), obj["transform"])
        data["objects"].append({**obj, "aabb": {"min": low, "max": high}})
    return data


def _summary(objects, manifest):
    terrain = sum(level.layer_of(obj) == level.TERRAIN for obj in objects)
    meshes = len({obj["mesh"] for obj in objects})
    line = f"固化完成：物件 {len(objects)} 个（地形切块 {terrain}，结构 {len(objects) - terrain}），网格文件 {meshes} 个，未封闭切块 {manifest['openPieces']}"
    failed = manifest["failed"]
    if not failed:
        return line
    return line + f"，失败 {len(failed)} 个：" + "；".join(f"{item['owner']}（{item['message']}）" for item in failed)


def main():
    args = _arguments()
    if not args.force:
        return bootstrap(args)
    try:
        with level_writer(args.scene):
            return bootstrap(args)
    except level.EditError as error:
        print(error)
        return 1


def bootstrap(args):
    data_report = validate_scene(args.scene)
    if "schema.invalid" in data_report.codes():
        data_report.print_text()
        print("固化跳过：场景结构无效，先修正数据层的 schema.invalid")
        return 1
    scene = load_scene(args.scene)
    level_dir = os.path.join(scene.dir, level.LEVEL_DIR)
    if os.path.exists(level_dir) and not args.force:
        print(f"落地几何已存在：{level_dir}，未做任何改动。重新固化会丢掉已有修改；确需重来请加 --force（会删除整个 level/ 目录，包括修改记录 edits/）")
        return 1
    blenders = [args.blender] if args.blender else blender_candidates()
    if not blenders:
        print("未找到 Blender：用 --blender 指定，或设置环境变量 ARTPIPELINE_BLENDER")
        return 1
    temp_dir = tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=scene.dir)
    old_dir = None
    try:
        produced, output = _run_blender(blenders[0], scene.path, temp_dir, args.cell_size)
        if not produced:
            print(f"Blender 固化失败，输出末尾：\n{output[-OUTPUT_TAIL:]}")
            return 1
        manifest_path = os.path.join(temp_dir, MANIFEST)
        manifest = load_json(manifest_path)
        try:
            data = _level_data(scene, temp_dir, manifest)
        except GlbError as error:
            print(f"读取导出的网格失败：{error}")
            return 1
        level.write_json(os.path.join(temp_dir, level.LEVEL_FILE), data)
        os.remove(manifest_path)
        # 旧目录先改名再换入新目录，最后才删：改名失败（如文件被占用）时旧数据原样保留
        if os.path.exists(level_dir) and not args.force:
            print("固化期间已生成落地几何，保留已有数据。")
            return 1
        if os.path.exists(level_dir):
            old_dir = tempfile.mkdtemp(prefix=OLD_PREFIX, dir=scene.dir)
            os.rmdir(old_dir)
            os.rename(level_dir, old_dir)
        os.rename(temp_dir, level_dir)
    except OSError as error:
        if old_dir and not os.path.exists(level_dir):
            os.rename(old_dir, level_dir)
        print(f"写入落地几何失败，原有 level/ 未改动：{error}")
        return 1
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    if old_dir:
        shutil.rmtree(old_dir, ignore_errors=True)
    report = Report(scene.path, "data")
    level.check(scene, report)
    report.print_text()
    print(_summary(data["objects"], manifest))
    return 1 if report.errors or manifest["failed"] else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
