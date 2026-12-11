"""看板 agent 适配层：讨论（按 JSON Schema 回答）与生图。换用其他 agent 时实现 BoardAgent 即可。"""
import glob
import json
import os
import shutil
import subprocess

ASK_TIMEOUT = 240
GENERATE_TIMEOUT = 420
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
STDERR_TAIL_LINES = 5
IGNORED_STDERR = "rmcp"


class AgentError(Exception):
    """agent 调用失败，消息为中文说明。"""


class BoardAgent:
    name = ""

    def ask(self, prompt, images, schema, workdir):
        """images 为图片绝对路径列表；返回符合 schema 的 dict。"""
        raise NotImplementedError

    def generate(self, prompt, images, workdir):
        """返回 workdir 内生成图片的绝对路径。"""
        raise NotImplementedError


def _kill_tree(process):
    if os.name != "nt":
        process.kill()
        return
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


def _stderr_tail(stderr):
    lines = [line.strip() for line in stderr.decode("utf-8", "replace").splitlines() if line.strip() and IGNORED_STDERR not in line]
    return "\n".join(lines[-STDERR_TAIL_LINES:])


class CodexAgent(BoardAgent):
    name = "Codex"

    def __init__(self, executable): self.executable = executable

    def _run(self, options, prompt, images, workdir, timeout):
        """提示词走 stdin（不传 PROMPT 参数时 codex 从 stdin 读取）；-i 放最后，避免多值参数吞掉其他参数。"""
        command = [self.executable, "exec", "--skip-git-repo-check", "--ephemeral", "-C", workdir, "-o", os.path.join(workdir, "last.txt"), *options]
        for image in images:
            command += ["-i", image]
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
        try:
            _, stderr = process.communicate(prompt.encode("utf-8"), timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            process.communicate()
            raise AgentError("agent 超时") from None
        if process.returncode != 0:
            raise AgentError(f"agent 运行失败（退出码 {process.returncode}）：\n{_stderr_tail(stderr)}")

    def ask(self, prompt, images, schema, workdir):
        schema_path = os.path.join(workdir, "schema.json")
        with open(schema_path, "w", encoding="utf-8") as handle:
            json.dump(schema, handle, ensure_ascii=False)
        self._run(["-s", "read-only", "--output-schema", schema_path], prompt, images, workdir, ASK_TIMEOUT)
        try:
            with open(os.path.join(workdir, "last.txt"), encoding="utf-8") as handle:
                answer = json.load(handle)
        except (OSError, ValueError):
            raise AgentError("agent 返回的内容无法解析") from None
        if not isinstance(answer, dict):
            raise AgentError("agent 返回的内容无法解析")
        return answer

    def generate(self, prompt, images, workdir):
        self._run(["-s", "workspace-write"], prompt, images, workdir, GENERATE_TIMEOUT)
        candidate = os.path.join(workdir, "candidate.png")
        if os.path.isfile(candidate):
            return candidate
        produced = [os.path.join(workdir, name) for name in os.listdir(workdir) if os.path.splitext(name)[1].lower() in IMAGE_EXTENSIONS]
        if not produced:
            raise AgentError("没有生成出图片")
        return max(produced, key=os.path.getmtime)


def find_codex(explicit=None):
    """依次取：参数、环境变量 ARTPIPELINE_CODEX、PATH 中的 codex、Codex 桌面版自带的最新 codex.exe。"""
    candidates = [explicit, os.environ.get("ARTPIPELINE_CODEX"), shutil.which("codex")]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        bundled = glob.glob(os.path.join(local, "OpenAI", "Codex", "bin", "*", "codex.exe"))
        candidates += sorted(bundled, key=os.path.getmtime, reverse=True)
    return next((path for path in candidates if path and os.path.isfile(path)), None)
