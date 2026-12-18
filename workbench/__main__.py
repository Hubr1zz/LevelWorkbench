"""python -m workbench <scene.json> [--host 127.0.0.1] [--port 8765] [--blender PATH] [--codex PATH] [--model NAME]"""
import argparse
import os
import sys

import uvicorn
from artpipeline.level_writer import EditError, level_writer

from .agents import CodexAgent, find_codex
from .server import create_app


def main():
    parser = argparse.ArgumentParser(prog="python -m workbench", description="ArtPipeline 本地工作台")
    parser.add_argument("scene", help="场景 JSON 路径")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--blender", help="Blender 可执行文件，缺省取环境变量 ARTPIPELINE_BLENDER")
    parser.add_argument("--codex", help="Codex 可执行文件，缺省取环境变量 ARTPIPELINE_CODEX、PATH 或 Codex 桌面版自带的 codex.exe")
    parser.add_argument("--model", help="agent 使用的模型，缺省取环境变量 ARTPIPELINE_CODEX_MODEL，再缺省用 Codex 自己的配置")
    args = parser.parse_args()
    if not os.path.isfile(args.scene):
        print(f"场景文件不存在：{args.scene}")
        return 1
    try:
        with level_writer(args.scene):
            return serve(args)
    except EditError as error:
        print(error)
        return 1


def serve(args):
    codex = find_codex(args.codex)
    agent = CodexAgent(codex, args.model) if codex else None
    app = create_app(args.scene, args.blender or os.environ.get("ARTPIPELINE_BLENDER"), agent)
    if not app.state.bench.blender:
        print("未找到 Blender：几何层与出图不可用（用 --blender 或环境变量 ARTPIPELINE_BLENDER 指定）")
    if codex:
        print(f"agent：Codex（{codex}）" + (f"，模型 {agent.model}" if agent.model else ""))
    else:
        print("未找到 Codex：看板讨论与生成不可用（用 --codex 或环境变量 ARTPIPELINE_CODEX 指定）")
    print(f"工作台：http://{args.host}:{args.port}/", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
