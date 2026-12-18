"""本机 Blender 工作区。事件只通知客户端刷新，正式写入仍走 LevelService。"""
from collections import deque
import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import time

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from artpipeline.level import EDIT_DIR, LEVEL_DIR, LEVEL_FILE, file_revision
from artpipeline.level_edit import EDIT_FILE
from artpipeline.model import load_json
from .services import ROOT, WorkbenchError

PLUGIN = Path(ROOT, "tools", "blender_workbench", "__init__.py")
PROTOCOL = 1


class Bridge:
    def __init__(self, bench):
        self.bench = bench
        self.scene = hashlib.sha256(os.path.normcase(os.path.realpath(bench.scene_path)).encode()).hexdigest()[:24]
        self.token = secrets.token_urlsafe(32)
        self.process = None
        self.last_seen = 0
        self.events = deque(maxlen=256)
        self.cursor = secrets.randbits(40)
        self.signature = None
        self.ids = set()

    def launch(self, port):
        with self.bench._lock:
            self.bench.level._open()
            if not self.bench.blender or not PLUGIN.is_file():
                raise WorkbenchError(409, "请检查 Blender 路径与工作台插件")
            if self.process is not None and self.process.poll() is None:
                return {"started": False, "connected": self.connected()}
            self.token = secrets.token_urlsafe(32)
            self.last_seen = 0
            env = dict(os.environ, ARTPIPELINE_URL=f"http://127.0.0.1:{port}", ARTPIPELINE_TOKEN=self.token, ARTPIPELINE_SCENE=self.scene)
            try:
                self.process = subprocess.Popen([self.bench.blender, "--factory-startup", "--python-exit-code", "1", "--python", str(PLUGIN)], env=env, stdin=subprocess.DEVNULL)
            except OSError as error:
                raise WorkbenchError(409, f"无法启动 Blender：{error}") from error
            return {"started": True, "connected": False}

    def connected(self):
        return bool(self.last_seen and time.monotonic() - self.last_seen < 10)

    def emit(self, origin, kind, payload):
        self.cursor += 1
        self.events.append(dict(origin=origin, type=kind, payload=payload, sceneId=self.scene, seq=self.cursor, levelRevision=self.signature[0]))

    def observe(self):
        # 包括旧批处理和后台线程，空闲轮询只读取文件元数据。
        root = Path(self.bench.dir, LEVEL_DIR)
        if not (root / LEVEL_FILE).exists():
            return
        version = self.bench.level._version()
        edits = {p.parent.name: file_revision(p) for p in (root / EDIT_DIR).glob(f"e*/{EDIT_FILE}")}
        previous = self.signature
        self.signature = version, edits
        if not previous or version != previous[0]:
            self.ids = set(self.bench.level._open().index())
            self.emit("server", "level.patch", {"version": version})
        if previous and edits != previous[1]:
            changed = [key for key in edits.keys() | previous[1].keys() if edits.get(key) != previous[1].get(key)]
            self.emit("server", "session", {"editIds": changed})
            self.emit("server", "locks", {"editIds": changed})
            for edit_id in changed:
                if edit_id not in edits:
                    continue
                edit = load_json(root / EDIT_DIR / edit_id / EDIT_FILE)
                if edit.get("head") and edit["status"] == "review":
                    self.emit("server", "candidate", {"editId": edit_id, "turnId": edit["head"], "sessionRevision": edit["sessionRevision"]})

    def snapshot(self):
        with self.bench._lock:
            self.observe()
            data = self.bench.level._payload()
            if not data.get("exists") or data.get("error"):
                raise WorkbenchError(409, data.get("error") or "请先固化关卡")
            return dict(data, protocol=PROTOCOL, sceneId=self.scene, cursor=self.cursor)

    def poll(self, after):
        with self.bench._lock:
            self.observe()
            first = self.events[0]["seq"] if self.events else self.cursor + 1
            reset = not first - 1 <= after <= self.cursor
            return {"events": [] if reset else [e for e in self.events if e["seq"] > after], "cursor": self.cursor, "reset": reset, "connected": self.connected()}

    def publish(self, origin, body):
        kind = body.get("type")
        payload = body.get("payload")
        ids = payload.get("ids") if isinstance(payload, dict) else None
        if kind not in ("selection", "focus") or not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            raise WorkbenchError(400, "只允许发送选择或聚焦事件")
        with self.bench._lock:
            self.observe()
            if not self.signature or not self.ids.issuperset(ids):
                raise WorkbenchError(409, "关卡已变化，请刷新选区")
            self.emit(origin, kind, {"ids": list(dict.fromkeys(ids))})
            return {"seq": self.cursor}


def install_bridge(app, bench):
    bridge = app.state.bridge = Bridge(bench)

    @app.middleware("http")
    async def check_pairing(request: Request, call_next):
        # 旧 Blender 在工作台切换场景或重启后不能凭旧配对写入另一个关卡。
        token = request.headers.get("X-Bridge-Token")
        if token is not None:
            if not request.client or request.client.host not in ("127.0.0.1", "::1", "testclient") or not secrets.compare_digest(token.encode(), bridge.token.encode()):
                return JSONResponse({"error": "请从工作台重新连接 Blender"}, status_code=403)
            path = request.url.path
            if path != "/api/level" and not path.startswith(("/api/bridge/", "/api/level/")) and not (path.startswith("/files/level/") and path.lower().endswith(".glb")):
                return JSONResponse({"error": "插件只能访问关卡接口和网格"}, status_code=403)
            bridge.last_seen = time.monotonic()
        return await call_next(request)

    def local(request: Request):
        if "X-Bridge-Token" in request.headers:
            return "blender"
        if not request.client or request.client.host not in ("127.0.0.1", "::1"):
            raise WorkbenchError(403, "桥接仅支持本机")
        if request.url.hostname not in ("127.0.0.1", "localhost", "::1") or request.headers.get("sec-fetch-site") != "same-origin":
            raise WorkbenchError(403, "请从本机工作台操作")
        return "web"

    router = APIRouter(prefix="/api/bridge")

    @router.post("/launch")
    def launch(request: Request, origin=Depends(local)):
        if origin != "web":
            raise WorkbenchError(403, "请从工作台启动")
        return bridge.launch(request.scope["server"][1])

    @router.get("/snapshot")
    def snapshot(origin=Depends(local)): return bridge.snapshot()

    @router.get("/events")
    def events(after: int = 0, origin=Depends(local)): return bridge.poll(after)

    @router.post("/events")
    def send_event(body: dict = Body(...), origin=Depends(local)): return bridge.publish(origin, body)

    app.include_router(router)
