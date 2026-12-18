"""看板 agent 适配层：讨论（按 JSON Schema 回答）与生图。换用其他 agent 时实现 BoardAgent 即可。"""
import glob
import json
import os
import re
import shutil
import subprocess
import time

ASK_TIMEOUT = 240
GENERATE_TIMEOUT = 420
EDIT_TIMEOUT = 1800
AGENT_LOG = "agent.log"
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
STDERR_TAIL_LINES = 5
IGNORED_STDERR = "rmcp"
ANSI_CODES = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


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

    def edit(self, prompt, workdir, images=()):
        """在 workdir 内自主完成修改：可读写其中的文件、运行命令；过程输出写入 workdir/agent.log。images 为随指令附上的图片绝对路径。"""
        raise NotImplementedError


def _kill_tree(process):
    if os.name != "nt":
        process.kill()
        return
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


def plain_text(text): return ANSI_CODES.sub("", text)


def _stderr_tail(stderr):
    """错误输出末尾几行：去掉终端颜色码与重复行。"""
    lines = [line.strip() for line in plain_text(stderr.decode("utf-8", "replace")).splitlines() if line.strip() and IGNORED_STDERR not in line]
    return "\n".join(list(dict.fromkeys(lines))[-STDERR_TAIL_LINES:])


class CodexAgent(BoardAgent):
    name = "Codex"

    def __init__(self, executable, model=None):
        self.executable = executable
        self.model = model or os.environ.get("ARTPIPELINE_CODEX_MODEL")

    def _run(self, options, prompt, images, workdir, timeout, log=None, cancel=None):
        """提示词走 stdin（不传 PROMPT 参数时 codex 从 stdin 读取）；-i 放最后，避免多值参数吞掉其他参数。log 为路径时进程结束后写入全部输出。"""
        command = [self.executable, "exec", "--skip-git-repo-check", "--ephemeral", "-C", workdir, "-o", os.path.join(workdir, "last.txt"), *options]
        if self.model:
            command += ["-m", self.model]
        for image in images:
            command += ["-i", image]
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        # 独立 exec 没有父桌面会话的命令服务。保留用户配置、登录和显式沙箱参数。
        env = os.environ.copy()
        for name in ("CODEX_APP_RUNTIME_CLI_PATH", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_APP_TOOLS_PIPE_PATH", "CODEX_WINDOWS_REGISTERED_CORE", "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY"):
            env.pop(name, None)
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags, env=env)
        timed_out = False
        cancelled = False
        started = time.monotonic()
        pending = prompt.encode("utf-8")
        while True:
            try:
                stdout, stderr = process.communicate(pending, timeout=0.5 if cancel is not None else timeout)
                break
            except subprocess.TimeoutExpired:
                pending = None
                if cancel is not None and cancel.is_set():
                    _kill_tree(process)
                    cancelled = True
                    stdout, stderr = process.communicate()
                    break
                if time.monotonic() - started > timeout:
                    _kill_tree(process)
                    timed_out = True
                    stdout, stderr = process.communicate()
                    break
        if log:
            with open(log, "wb") as handle:
                handle.write(stdout + stderr)
        if timed_out:
            raise AgentError("agent 超时")
        if cancelled:
            raise AgentError("agent 已取消")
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

    def edit(self, prompt, workdir, images=(), cancel=None): self._run(["-s", "workspace-write"], prompt, list(images), workdir, EDIT_TIMEOUT, log=os.path.join(workdir, AGENT_LOG), cancel=cancel)


def find_codex(explicit=None):
    """依次取：参数、环境变量 ARTPIPELINE_CODEX、PATH 中的 codex、Codex 桌面版自带的最新 codex.exe。"""
    candidates = [explicit, os.environ.get("ARTPIPELINE_CODEX"), shutil.which("codex")]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        bundled = glob.glob(os.path.join(local, "OpenAI", "Codex", "bin", "*", "codex.exe"))
        candidates += sorted(bundled, key=os.path.getmtime, reverse=True)
    return next((path for path in candidates if path and os.path.isfile(path)), None)
