"""工作台的关卡视口服务：落地几何的查询、快速选取预演，区域修改的发起、后台运行与审阅，分块生成的批量调度。

LevelService 持有 Workbench 实例，共用它的锁与路径。每次请求都重新读盘，不缓存 Level 对象；公开方法全部在 bench._lock 内执行，后台线程里只有短段落持锁。
批量生成只存在内存里（进程重启即丢）：调度线程每轮在锁内更新条目状态并决定启动哪些格子或结构，agent 沿用单个修改的后台任务。
"""
import contextlib
import copy
import datetime
import math
import os
import subprocess
import sys
import threading
import time

from artpipeline import level_edit
from artpipeline.level import CONTEXT, EDIT_DIR, EDITABLE, LEVEL_DIR, LEVEL_FILE, MODE_CELL, MODE_SELECT, STRUCTURE, allowed_box, box_of, file_revision, layer_of, load_level, mode_of, selected_of
from artpipeline.level_edit import KIND_GENERATE, EditError, kind_of, work_dir
from artpipeline.mathutil import aabb_center
from artpipeline.model import load_scene
from artpipeline.region import BLEND_FILE, RENDER_DIR, RESULT_FILE, export_package, matrix_of
from artpipeline.report import Report
from artpipeline.schema import check_schema

from . import level_flow
from .agents import AGENT_LOG, plain_text
from .level_flow import PREVIEW_NAMES, VIEWS, build_blend
from .sessions import SessionController
from .services import ROOT, WorkbenchError

CHECK_TITLES = {
    "edit.object-detached": "物件悬空", "edit.nav-regressed": "可达性退化", "edit.leak-new": "新增漏洞", "edit.geometry-skipped": "几何检查没有运行", "edit.nav-skipped": "跳过了可达性检查",
    "geo.spawn-not-standable": "出生点站不住", "geo.walkable-not-standable": "可行走物件站不上", "geo.walkable-unreached": "可行走物件走不到",
}
CHECK_KEYS = ("errors", "warnings", "info")
RUNNING_MESSAGE = "这个修改正在运行"
NO_BLENDER = "未找到 Blender：设置 ARTPIPELINE_BLENDER 后重启工作台"
NO_AGENT = "未找到 Codex：用 --codex 或环境变量 ARTPIPELINE_CODEX 指定后重启工作台"
NO_EDIT = "没有这个修改"
LOG_LINES = 40
BOOTSTRAP_SCRIPT = os.path.join(ROOT, "tools", "level_bootstrap.py")
BOOTSTRAP_TIMEOUT = 1800
BOOTSTRAP_TAIL = 800
BATCH_TICK = 1.0   # 批量生成调度线程的轮询间隔（秒）
MAX_PARALLEL = 3
MAX_FAILURES = 3   # 连续这么多格失败就停止批次：多半是 agent 或模型本身不可用，继续只会白跑
CONFLICT_MARK = "范围冲突"   # level_edit._check_conflicts 的报错用语：相邻格还在进行，下一轮再试
NO_BATCH = "没有正在进行的生成"


def _silent(message): pass


def _now(): return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _box_view(box): return {"min": list(box[0]), "max": list(box[1])}


def _aabb_view(obj): return {"min": list(obj["aabb"]["min"]), "max": list(obj["aabb"]["max"])}


def _is_int(value): return isinstance(value, int) and not isinstance(value, bool)


def _is_cell(value): return isinstance(value, list) and len(value) == 3 and all(map(_is_int, value))


def _kind_of(item):
    if item["before"] is None:
        return "added"
    if item["after"] is None:
        return "removed"
    return "modified"


@contextlib.contextmanager
def _edit_errors():
    """EditError 一律转成 409。"""
    try:
        yield
    except EditError as error:
        raise WorkbenchError(409, str(error)) from None


class LevelService:
    def __init__(self, bench):
        self._bench = bench
        self._jobs = {}
        self._sessions = SessionController(self)
        self._bootstrap = {"running": False, "error": None}
        self._batch = None
        level, _ = self._try_open()
        if level is not None:
            self._sessions.recover(level)

    # ---- 读盘 ----
    def _exists(self): return os.path.isfile(os.path.join(self._bench.dir, LEVEL_DIR, LEVEL_FILE))

    def _try_open(self, validate=False):
        """重新读盘：返回 (Level, None)；没有 level.json、读不出或结构无效时返回 (None, 中文说明)。"""
        if not self._exists():
            return None, "还没有落地几何"
        try:
            level = load_level(load_scene(self._bench.scene_path))
        except (OSError, ValueError) as error:
            return None, f"无法读取场景或 level.json：{error}"
        if not validate:
            return level, None
        report = Report(level.path, "data")
        if check_schema(level.data, "level.schema.json", report, "level.schema-invalid", "落地几何"):
            return level, None
        return None, f"level.json 结构无效：{report.errors[0]['message']}"

    def _open(self):
        level, error = self._try_open()
        if level is None:
            raise WorkbenchError(409, error)
        return level

    def _load_edit(self, level, edit_id):
        if not level_edit.EDIT_ID.fullmatch(edit_id):
            raise WorkbenchError(404, NO_EDIT)
        try:
            return level_edit.load_edit(level, edit_id)
        except (OSError, ValueError):
            raise WorkbenchError(404, NO_EDIT) from None

    def _running(self, edit_id):
        job = self._jobs.get(edit_id)
        return bool(job and job["running"])

    def _require_idle(self, edit_id):
        if self._running(edit_id):
            raise WorkbenchError(409, RUNNING_MESSAGE)

    def _require_agent(self):
        if not self._bench.blender:
            raise WorkbenchError(409, NO_BLENDER)
        if self._bench.agent is None:
            raise WorkbenchError(409, NO_AGENT)

    # ---- 视图 ----
    def _mesh_url(self, mesh, sources=None):
        """物件网格的地址：本次新增的网格还在 work/ 里时按 sources（目标路径 → 源绝对路径）找回源文件；文件不存在时为 None。"""
        source = (sources or {}).get(mesh)
        if source is None:
            return self._bench._url_if_exists(f"{LEVEL_DIR}/{mesh}")
        return self._bench._url_if_exists(os.path.relpath(source, self._bench.dir).replace(os.sep, "/"))

    def _obj_view(self, obj, sources=None):
        return {"id": obj["id"], "name": obj.get("name") or obj["id"], "nav": obj["nav"], "layer": layer_of(obj), "aabb": _aabb_view(obj), "matrix": matrix_of(obj["transform"]), "mesh": self._mesh_url(obj["mesh"], sources)}

    def _edit_brief(self, edit):
        result = {"id": edit["id"], "kind": kind_of(edit), "status": edit["status"], "mode": mode_of(edit), "cell": edit.get("cell"), "selected": selected_of(edit), "prompt": edit.get("prompt", ""), "summary": edit.get("summary") or "",
                  "createdAt": edit["createdAt"], "box": edit.get("box"), "running": self._running(edit["id"])}
        result.update(self._sessions.brief(edit, self._running(edit["id"])))
        return result

    def payload(self):
        with self._bench._lock:
            return self._payload()

    def _payload(self):
        bench = self._bench
        result = {"exists": self._exists(), "tools": {"blender": bench.blender is not None, "agent": bench.agent is not None, "agentName": getattr(bench.agent, "name", None)}, "bootstrap": dict(self._bootstrap), "batch": copy.deepcopy(self._batch)}
        if not result["exists"]:
            return result
        level, error = self._try_open(validate=True)
        result["error"] = error
        if level is None:
            result.update(version=self._version(), objects=[], edits=[], cells=[], structures=[])
            return result
        meta = level.scene.data["meta"]
        edits = level_edit.list_edits(level)
        result["batch"] = self._followed_batch(edits)
        result.update(version=self._version(), bounds=meta["bounds"], grid={"origin": level.origin, "cellSize": level.cell_size}, settings={key: level.setting(key) for key in ("snap", "minBox", "contextMargin", "overflow")},
                      characterHeight=meta.get("scale", {}).get("characterHeight"), spawn=self._spawn(level),
                      objects=[self._obj_view(obj) for obj in level.data["objects"]], edits=[self._edit_brief(edit) for edit in reversed(edits)], cells=self._cells(level, edits),
                      structures=self._structures(level, edits))
        return result

    def _spawn(self, level): return (level.scene.data.get("navigation") or {}).get("spawn")

    def _cells(self, level, edits):
        """每个非空地形格子的生成状态：进行中的生成 → active；否则最近一次已接受的生成 → generated；否则 coarse。edited 为格内被已接受的区域修改改动或新增过的物件数。"""
        active, generated, edited = {}, {}, set()
        for edit in edits:   # list_edits 按 ID 升序，后面的覆盖前面的即为最近一次
            if kind_of(edit) != KIND_GENERATE:
                if edit["status"] == "accepted":
                    edited.update(item["id"] for item in edit.get("patch", []) if item["after"] is not None)
                continue
            if mode_of(edit) != MODE_CELL:
                continue
            if edit["status"] in level_edit.ACTIVE:
                active[tuple(edit["cell"])] = edit["id"]
            if edit["status"] == "accepted":
                generated[tuple(edit["cell"])] = edit["id"]
        views = []
        for cell, objects in sorted(level.cells().items()):
            status, edit_id = "coarse", None
            if cell in generated:
                status, edit_id = "generated", generated[cell]
            if cell in active:
                status, edit_id = "active", active[cell]
            views.append({"cell": list(cell), "box": _box_view(level.cell_box(cell)), "objects": [obj["id"] for obj in objects], "status": status, "editId": edit_id, "edited": sum(obj["id"] in edited for obj in objects)})
        return views

    def _structures(self, level, edits):
        """来源为形体的每个结构物件的生成状态（群落实例不列入）：进行中的结构生成选中它 → active；否则由已接受的结构生成新增 → generated；否则 coarse。"""
        forms = level.scene.index("forms")
        active, generated = {}, {}
        for edit in edits:   # list_edits 按 ID 升序，后面的覆盖前面的即为最近一次
            if kind_of(edit) != KIND_GENERATE or mode_of(edit) != MODE_SELECT:
                continue
            if edit["status"] in level_edit.ACTIVE:
                active.update(dict.fromkeys(selected_of(edit), edit["id"]))
            if edit["status"] == "accepted":
                generated.update((item["id"], edit["id"]) for item in edit.get("patch", []) if item["before"] is None)
        views = []
        for obj in level.data["objects"]:
            if layer_of(obj) != STRUCTURE or obj.get("source") not in forms:
                continue
            status, edit_id = "coarse", None
            if obj["id"] in generated:
                status, edit_id = "generated", generated[obj["id"]]
            if obj["id"] in active:
                status, edit_id = "active", active[obj["id"]]
            views.append({"id": obj["id"], "status": status, "editId": edit_id})
        return views

    def _version(self): return file_revision(os.path.join(self._bench.dir, LEVEL_DIR, LEVEL_FILE))

    def _response(self, edit_id):
        """修改类接口统一的返回：{"level": payload, "edit": detail}。调用方持锁。"""
        level = self._open()
        return {"level": self._payload(), "edit": self._detail(level, self._load_edit(level, edit_id))}

    # ---- 修改详情 ----
    def get(self, edit_id):
        with self._bench._lock:
            level = self._open()
            return self._detail(level, self._load_edit(level, edit_id))

    def _changes(self, level, edit):
        """(changes, merged)：review 时重新合并得到 patch，accepted 取 edit["patch"]，其余为 None；合并有错误时 changes 为 None。"""
        if self._sessions.is_session(edit):
            return self._sessions.changes(level, edit)
        if edit["status"] == "accepted":
            return self._changes_of(edit["patch"], []), None
        if edit["status"] != "review":
            return None, None
        result = level_flow.load_result(level, edit)
        if result is None:
            return None, None
        merged = level_edit.merge(level, edit, result)
        if merged.report.errors or merged.objects is None:
            return None, merged
        return self._changes_of(merged.patch, merged.files), merged

    def _changes_of(self, patch, files):
        sources = {destination: source for source, destination in files}
        changes = []
        for item in patch:
            before = self._obj_view(item["before"], sources) if item["before"] else None
            after = self._obj_view(item["after"], sources) if item["after"] else None
            changes.append({"id": item["id"], "name": (after or before)["name"], "kind": _kind_of(item), "before": before, "after": after})
        return changes

    def _undo_state(self, level, edit):
        """(canUndo, undoBlocked)：已接受的修改能否撤销。"""
        if edit["status"] != "accepted":
            return False, None
        try:
            level_edit.check_undo_conflicts(level, edit)
            level_edit.require_state(level, edit["patch"], "after", "物件 {id} 在 " + edit["id"] + " 之后又被改动，需先撤销之后的修改")
        except EditError as error:
            return False, str(error)
        return True, None

    def _check_views(self, edit, names):
        checks = edit.get("checks")
        if not checks:
            return None
        return {key: [self._entry_view(entry, names) for entry in checks.get(key, [])] for key in CHECK_KEYS}

    def _entry_view(self, entry, names):
        target = entry.get("target")
        return {"code": entry["code"], "title": CHECK_TITLES.get(entry["code"]), "message": entry["message"], "target": target, "targetName": names.get(target), "points": entry.get("points") or []}

    def _unlock_requests(self, level, edit):
        if edit["status"] != "needs-unlock":
            return []
        objects, views = level.index(), []
        for request in edit.get("unlockRequests", []):
            obj = objects.get(request["id"])
            if obj is None:
                continue
            allowed = allowed_box(level, {**edit, "selected": selected_of(edit) + [obj["id"]]})
            views.append({"id": obj["id"], "name": obj.get("name") or obj["id"], "reason": request.get("reason", ""), "aabb": _aabb_view(obj), "writeBox": _box_view(allowed)})
        return views

    def _renders(self, level, edit_id):
        """edits/<id>/renders/ 下已有的对比图地址：{"before": {视图名: url}, "after": {…}}；一张都没有时为 None。"""
        renders = {name: {} for name in PREVIEW_NAMES}
        for name in PREVIEW_NAMES:
            for view in VIEWS:
                url = self._bench._url_if_exists(f"{LEVEL_DIR}/{EDIT_DIR}/{edit_id}/{RENDER_DIR}/{name}_{view}.png")
                if url:
                    renders[name][view] = url
        return renders if any(renders.values()) else None

    def _log(self, work):
        path = os.path.join(work, AGENT_LOG)
        if not os.path.isfile(path):
            return None
        with open(path, encoding="utf-8", errors="replace") as handle:
            return "\n".join(plain_text(handle.read()).splitlines()[-LOG_LINES:])

    def _detail(self, level, edit):
        edit_id, status = edit["id"], edit["status"]
        job, work = self._jobs.get(edit_id), work_dir(level, edit_id)
        turn_id = edit.get("pendingTurnId") or edit.get("head")
        if turn_id:
            work = os.path.join(level_edit.edit_dir(level, edit_id), "turns", turn_id, "work")
        changes, _ = self._changes(level, edit)
        can_undo, undo_blocked = self._undo_state(level, edit)
        names = {obj["id"]: obj.get("name") or obj["id"] for obj in level.data["objects"]}
        names.update({item["id"]: item["name"] for item in changes or []})
        blend = os.path.join(work, BLEND_FILE)
        counts = None
        if changes is not None:
            counts = {kind: sum(item["kind"] == kind for item in changes) for kind in ("added", "modified", "removed")}
        result = {
            "id": edit_id, "kind": kind_of(edit), "status": status, "mode": mode_of(edit), "cell": edit.get("cell"), "prompt": edit.get("prompt", ""), "summary": edit.get("summary") or "", "createdAt": edit["createdAt"], "box": edit.get("box"), "selected": selected_of(edit),
            "error": edit.get("error"), "job": dict(job) if job else None, "interrupted": status == "running" and not self._running(edit_id), "hasResult": os.path.isfile(os.path.join(work, RESULT_FILE)),
            "workDir": work, "blend": blend if os.path.isfile(blend) else None, "identities": edit["identities"], "counts": counts, "changes": changes,
            "comparable": (status == "review" and bool(changes)) or (status == "accepted" and can_undo), "canUndo": can_undo, "undoBlocked": undo_blocked,
            "checks": self._check_views(edit, names), "warningNotes": edit.get("warningNotes") or [], "unlockRequests": self._unlock_requests(level, edit), "renders": self._renders(level, edit_id), "log": self._log(work),
        }
        if self._sessions.is_session(edit):
            result.update(self._sessions.detail(edit))
        else:
            result.update(conversational=False, sessionRevision=None, head=None, allowed=None)
        return result

    # ---- 快速选取预演与发起 ----
    def _selection(self, body):
        """请求体里的 (box, selected)，都可缺省；selected 不是字符串列表时 400。box 的成形检查交给 level_edit。"""
        selected = body.get("selected")
        if selected is not None and (not isinstance(selected, list) or not all(isinstance(value, str) for value in selected)):
            raise WorkbenchError(400, "selected 必须是物件 ID 列表")
        return body.get("box"), selected

    def preview(self, body):
        box, selected = self._selection(body)
        with self._bench._lock:
            level = self._open()
            try:
                result = level_edit.preview(level, box, selected)
            except EditError as error:
                raise WorkbenchError(400, str(error)) from None
        identities = result["identities"]
        counts = {identity: sum(value == identity for value in identities.values()) for identity in (EDITABLE, CONTEXT)}
        return {"box": result["box"], "selected": result["selected"], "identities": identities, "counts": counts, "range": result["range"], "allowed": result["allowed"], "error": result["error"]}

    def create(self, body):
        if body.get("conversational") is True:
            return self._sessions.create(body)
        box, selected = self._selection(body)
        prompt, agent = body.get("prompt", ""), bool(body.get("agent"))
        if not isinstance(prompt, str):
            raise WorkbenchError(400, "prompt 必须是文字")
        if agent and not prompt.strip():
            raise WorkbenchError(400, "请先写下要怎么改")
        with self._bench._lock:
            if agent:
                self._require_agent()
            level = self._open()
            with _edit_errors():
                edit = level_edit.begin(level, MODE_SELECT, box=box, selected=selected, prompt=prompt.strip())
            self._start(edit["id"], "agent" if agent else "package")
            return self._response(edit["id"])

    def run(self, edit_id):
        with self._bench._lock:
            level = self._open()
            edit = self._load_edit(level, edit_id)
            if self._sessions.is_session(edit):
                raise WorkbenchError(409, "对话式修改请使用会话操作")
            self._require_idle(edit_id)
            if edit["status"] not in ("draft", "running"):
                raise WorkbenchError(409, f"修改 {edit_id} 状态为 {edit['status']}，不能运行")
            if kind_of(edit) != KIND_GENERATE and not edit.get("prompt", "").strip():
                raise WorkbenchError(400, "请先写下要怎么改")
            self._require_agent()
            self._start(edit_id, "agent")
            return self._response(edit_id)

    def review(self, edit_id):
        with self._bench._lock:
            level = self._open()
            edit = self._load_edit(level, edit_id)
            if self._sessions.is_session(edit):
                raise WorkbenchError(409, "对话式修改请使用会话操作")
            self._require_idle(edit_id)
            if edit["status"] not in level_edit.ACTIVE:
                raise WorkbenchError(409, f"修改 {edit_id} 状态为 {edit['status']}，不能审阅")
            if not os.path.isfile(os.path.join(work_dir(level, edit_id), RESULT_FILE)):
                raise WorkbenchError(409, "还没有 result.json")
            self._start(edit_id, "review")
            return self._response(edit_id)

    def unlock(self, edit_id, body):
        ids = body.get("ids")
        if not isinstance(ids, list) or not all(isinstance(value, str) for value in ids):
            raise WorkbenchError(400, "ids 必须是物件 ID 列表")
        if not ids:
            raise WorkbenchError(400, "至少同意一个，或丢弃这次修改")
        with self._bench._lock:
            level = self._open()
            edit = self._load_edit(level, edit_id)
            if self._sessions.is_session(edit):
                raise WorkbenchError(409, "对话式修改请使用会话操作")
            self._require_idle(edit_id)
            if edit["status"] != "needs-unlock":
                raise WorkbenchError(409, f"修改 {edit_id} 状态为 {edit['status']}，不能扩选")
            edit.pop("unlockRequests", None)
            with _edit_errors():
                level_edit.approve_unlock(level, edit, ids)
            self._start(edit_id, "agent" if self._bench.agent and self._bench.blender else "package")
            return self._response(edit_id)

    def accept(self, edit_id):
        with self._bench._lock:
            level = self._open()
            edit = self._load_edit(level, edit_id)
            if self._sessions.is_session(edit):
                raise WorkbenchError(409, "对话式修改请使用会话操作")
            self._require_idle(edit_id)
            if edit["status"] != "review":
                raise WorkbenchError(409, f"修改 {edit_id} 状态为 {edit['status']}，只能接受待确认的修改")
            with _edit_errors():
                self._accept(level, edit)
            return self._response(edit_id)

    def _accept(self, level, edit):
        """调用方持锁：按 result.json 重新合并并接受。不能接受时抛 EditError。"""
        result = level_flow.load_result(level, edit)
        if result is None:
            raise EditError("没有 result.json")
        level_edit.accept(level, edit, level_edit.merge(level, edit, result))

    def reject(self, edit_id): return self._settle(edit_id, level_edit.reject)

    def undo(self, edit_id): return self._settle(edit_id, level_edit.undo)

    def _settle(self, edit_id, action):
        """丢弃或撤销：没有任务在跑时执行 action(level, edit)。"""
        with self._bench._lock:
            level = self._open()
            edit = self._load_edit(level, edit_id)
            if self._sessions.is_session(edit):
                raise WorkbenchError(409, "对话式修改请使用会话操作")
            self._require_idle(edit_id)
            with _edit_errors():
                action(level, edit)
            return self._response(edit_id)

    def session_op(self, edit_id, op, body=None):
        return self._sessions.operation(edit_id, op, body or {})

    def candidate(self, edit_id, turn_id):
        return self._sessions.candidate(edit_id, turn_id)

    # ---- 后台任务 ----
    def _start(self, edit_id, kind):
        """调用方持锁。"""
        job = {"kind": kind, "phase": "", "startedAt": _now(), "running": True, "error": None}
        self._jobs[edit_id] = job
        threading.Thread(target=self._run_job, args=(edit_id, kind, job), daemon=True).start()

    def _run_job(self, edit_id, kind, job):
        try:
            self._work(edit_id, kind, job)
        except Exception as error:  # noqa: BLE001 任务线程兜底，错误交给前端显示
            job["error"] = str(error)
            self._fail(edit_id, kind, str(error))
        finally:
            with self._bench._lock:
                job["running"] = False

    def _work(self, edit_id, kind, job):
        bench = self._bench

        def enter(name): job["phase"] = name

        with bench._lock:
            level = self._open()
            edit = self._load_edit(level, edit_id)
        if kind == "package":
            self._package(level, edit, enter)
            return
        if kind != "agent":
            level_flow.review(level, edit, bench.blender, say=_silent, lock=bench._lock, on_phase=enter)
            return
        if level_flow.run_agent(level, edit, bench.agent, bench.blender, say=_silent, lock=bench._lock, on_phase=enter):
            level_flow.review(level, edit, bench.blender, say=_silent, lock=bench._lock, on_phase=enter, agent=bench.agent)

    def _package(self, level, edit, enter):
        """只导出区域包（有 Blender 时再生成 region.blend），状态保持 draft。"""
        bench = self._bench
        enter("export")
        with bench._lock:
            work = export_package(level, edit, bench.blender or "blender")
        if bench.blender:
            build_blend(work, bench.blender, say=_silent)

    def _fail(self, edit_id, kind, message):
        """任务异常退出时，agent 任务的 draft / running 状态改记为 failed，免得停在运行中。"""
        with self._bench._lock:
            level = self._open()
            edit = self._load_edit(level, edit_id)
            if kind == "package" or edit["status"] not in ("draft", "running"):
                return
            edit["error"] = message
            level_edit.set_status(level, edit, "failed")

    # ---- 批量生成（第 5 节）----
    def _batch_request(self, body):
        """请求体里的 (cells, structures, prompt, autoAccept, parallel)，格式不对时 400。cells / structures 为 None 表示没有指定。"""
        cells, structures, prompt = body.get("cells"), body.get("structures"), body.get("prompt") or ""
        auto_accept, parallel = body.get("autoAccept", False), body.get("parallel", 1)
        if cells is not None and (not isinstance(cells, list) or not all(map(_is_cell, cells))):
            raise WorkbenchError(400, "cells 必须是格子索引 [i, j, k] 的列表")
        if structures is not None and (not isinstance(structures, list) or not all(isinstance(value, str) for value in structures)):
            raise WorkbenchError(400, "structures 必须是结构物件 ID 列表")
        if not isinstance(prompt, str):
            raise WorkbenchError(400, "prompt 必须是文字")
        if not isinstance(auto_accept, bool):
            raise WorkbenchError(400, "autoAccept 必须是 true 或 false")
        if not _is_int(parallel) or not 1 <= parallel <= MAX_PARALLEL:
            raise WorkbenchError(400, f"parallel 只能是 1–{MAX_PARALLEL}")
        return cells, structures, prompt.strip(), auto_accept, parallel

    def _units(self, level, cells, structures):
        """批次单元 [(cell, structure)]，去重后排序：场景有出生点时按单元中心到出生点由近到远，否则按格子索引（结构取它中心所在的格子）。"""
        objects = level.index()
        missing = [obj_id for obj_id in structures if obj_id not in objects]
        if missing:
            raise WorkbenchError(400, f"结构物件不存在：{'、'.join(missing)}")
        units = [(cell, None, level.cell_box(cell)) for cell in dict.fromkeys(map(tuple, cells))]
        units += [(None, obj_id, box_of(objects[obj_id])) for obj_id in dict.fromkeys(structures)]
        spawn = self._spawn(level)
        if spawn:
            units.sort(key=lambda unit: math.dist(aabb_center(unit[2]), spawn))
        else:
            units.sort(key=lambda unit: unit[0] or level.cell_of(objects[unit[1]]))
        return [(list(cell) if cell else None, structure) for cell, structure, _ in units]

    def generate(self, body):
        cells, structures, prompt, auto_accept, parallel = self._batch_request(body)
        with self._bench._lock:
            self._require_agent()
            if self._batch and self._batch["running"]:
                raise WorkbenchError(409, "已有一批生成在进行")
            level = self._open()
            if cells is None and structures is None:
                edits = level_edit.list_edits(level)
                cells = [view["cell"] for view in self._cells(level, edits) if view["status"] == "coarse"]
                structures = [view["id"] for view in self._structures(level, edits) if view["status"] == "coarse"]
            units = self._units(level, cells or [], structures or [])
            if not units:
                raise WorkbenchError(400, "没有要生成的格子或结构")
            items = [{"cell": cell, "structure": structure, "state": "pending", "editId": None, "error": None, "blocked": False} for cell, structure in units]
            self._batch = {"startedAt": _now(), "running": True, "stopping": False, "autoAccept": auto_accept, "parallel": parallel, "prompt": prompt, "error": None, "failures": 0, "items": items}
            threading.Thread(target=self._run_batch, args=(self._batch,), daemon=True).start()
            return self._payload()

    def _followed_batch(self, edits):
        """批次副本。批次结束后调度线程已退出，停在待确认的条目在这里跟上用户之后的接受或丢弃。"""
        batch = self._batch
        if batch is None or batch["running"]:
            return copy.deepcopy(batch)
        statuses = {edit["id"]: edit["status"] for edit in edits}
        for item in batch["items"]:
            if item["state"] == "review" and statuses.get(item["editId"]) in ("accepted", "rejected"):
                item["state"] = statuses[item["editId"]]
        return copy.deepcopy(batch)

    def stop_batch(self):
        with self._bench._lock:
            if not self._batch or not self._batch["running"]:
                raise WorkbenchError(409, NO_BATCH)
            self._batch["stopping"] = True
            return self._payload()

    def batch(self):
        with self._bench._lock:
            return {"batch": copy.deepcopy(self._batch)}

    def _run_batch(self, batch):
        try:
            while self._batch_round(batch):
                time.sleep(BATCH_TICK)
        except Exception as error:  # noqa: BLE001 调度线程兜底，错误交给前端显示
            with self._bench._lock:
                batch.update(error=str(error), running=False)

    def _batch_round(self, batch):
        """一轮调度（持锁）：收结果、启动新条目、判断是否结束。返回批次是否还在进行。"""
        with self._bench._lock:
            level = self._open()
            for item in batch["items"]:
                self._settle_item(level, batch, item)
            if not batch["stopping"]:
                self._launch(level, batch)
            self._close_if_done(batch)
            return batch["running"]

    def _settle_item(self, level, batch, item):
        """running 的条目在任务结束后按修改状态记下；review 的条目跟随用户的接受或丢弃。"""
        if item["state"] == "running" and not self._running(item["editId"]):
            self._finish_item(level, batch, item)
            return
        if item["state"] != "review":
            return
        status = self._load_edit(level, item["editId"])["status"]
        if status in ("accepted", "rejected"):
            item["state"] = status

    def _finish_item(self, level, batch, item):
        """任务结束：failed → failed；review → review，勾了自动接受且没有错误与告警时直接接受；其他状态 → failed。"""
        edit = self._load_edit(level, item["editId"])
        if edit["status"] != "review":
            item.update(state="failed", error=f"修改停在 {edit['status']} 状态")
            if edit["status"] == "failed":
                item["error"] = edit.get("error") or "校验未通过"
            self._count_failure(batch)
            return
        item["state"] = "review"
        batch["failures"] = 0
        checks = edit.get("checks") or {}
        if not batch["autoAccept"] or checks.get("errors") or checks.get("warnings"):
            return
        try:
            self._accept(level, edit)
        except EditError as error:
            item["error"] = str(error)
            return
        item["state"] = "accepted"

    def _count_failure(self, batch):
        batch["failures"] += 1
        if batch["failures"] < MAX_FAILURES or batch["stopping"]:
            return
        batch.update(stopping=True, error=f"连续 {MAX_FAILURES} 格失败，已停止。先看失败原因，再重新发起。")

    def _launch(self, level, batch):
        """按顺序给 pending 条目取出生成修改并启动 agent，直到运行数达到 parallel。与进行中的修改范围冲突（相邻格、相互接触的结构）的留到下一轮。"""
        running = sum(item["state"] == "running" for item in batch["items"])
        if running >= batch["parallel"]:
            return
        # 被挡住的条目只在进行中的修改有变化之后重试：每次取出都要读一遍全部修改记录，上百格时不能每轮都试
        active = sorted(edit["id"] for edit in level_edit.list_edits(level) if edit["status"] in level_edit.ACTIVE)
        for item in batch["items"]:
            if running >= batch["parallel"]:
                return
            if item["state"] != "pending" or item.get("waiting") == active:
                continue
            try:
                edit = self._begin_unit(level, item, batch["prompt"])
            except EditError as error:
                if CONFLICT_MARK in str(error):
                    item.update(blocked=True, waiting=active)
                    continue
                item.update(state="skipped", error=str(error))
                continue
            item.update(state="running", editId=edit["id"], blocked=False)
            active = sorted(active + [edit["id"]])
            self._start(edit["id"], "agent")
            running += 1

    def _begin_unit(self, level, item, prompt):
        """取出批次单元：格子按整格生成，结构按选中这一个结构生成。"""
        if item["cell"] is not None:
            return level_edit.begin(level, MODE_CELL, cell=item["cell"], prompt=prompt, kind=KIND_GENERATE)
        return level_edit.begin(level, MODE_SELECT, selected=[item["structure"]], prompt=prompt, kind=KIND_GENERATE)

    def _close_if_done(self, batch):
        """没有 running 且（没有 pending 或已在停止）时结束；停止时剩下的 pending 记为 skipped。"""
        states = [item["state"] for item in batch["items"]]
        if "running" in states:
            return
        if not batch["stopping"] and "pending" in states:
            return
        for item in batch["items"]:
            if item["state"] == "pending":
                item.update(state="skipped", error="已停止")
        batch["running"] = False

    # ---- 固化 ----
    def bootstrap(self):
        bench = self._bench
        with bench._lock:
            if self._exists():
                raise WorkbenchError(409, "落地几何已经存在")
            if not bench.blender:
                raise WorkbenchError(409, NO_BLENDER)
            if self._bootstrap["running"]:
                raise WorkbenchError(409, "落地几何正在固化")
            self._bootstrap.update(running=True, error=None)
            threading.Thread(target=self._run_bootstrap, daemon=True).start()
            return self._payload()

    def _run_bootstrap(self):
        bench, error = self._bench, None
        try:
            process = subprocess.run([sys.executable, BOOTSTRAP_SCRIPT, bench.scene_path, "--blender", bench.blender], stdin=subprocess.DEVNULL, capture_output=True, timeout=BOOTSTRAP_TIMEOUT)
            if process.returncode != 0:
                error = (process.stdout + process.stderr).decode("utf-8", "replace").strip()[-BOOTSTRAP_TAIL:] or f"固化失败，退出码 {process.returncode}"
        except (OSError, subprocess.SubprocessError) as caught:
            error = str(caught)
        finally:
            with bench._lock:
                self._bootstrap.update(running=False, error=error)
