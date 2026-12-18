"""ArtPipeline Blender workbench bridge.

The script is intentionally self contained so it can be run with Blender's
``--python`` option or installed as an add-on.  Network and file I/O are done
by one daemon worker.  All bpy access happens from :func:`tick`, which is
called by Blender's timer (and can also be called manually by tests).
"""

import sys
from array import array
import hashlib
import json

import os
import queue
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

try:
    import bpy
    from bpy.props import FloatVectorProperty, FloatProperty, PointerProperty, StringProperty
    from bpy.types import Operator, Panel, PropertyGroup
    from mathutils import Matrix, Vector
    from bpy_extras import view3d_utils
    _HAS_BPY = True
except ImportError:  # Allows contract tests to import the module outside Blender.
    bpy = None
    _HAS_BPY = False
    Matrix = Vector = None
    view3d_utils = None
    FloatVectorProperty = FloatProperty = PointerProperty = StringProperty = None
    Operator = Panel = PropertyGroup = object


PROTOCOL_VERSION = 1
ADDON_NAME = "ArtPipeline"
MANAGED_COLLECTION = "ArtPipeline Managed"
CANDIDATE_COLLECTION = "ArtPipeline Candidate"

ORIGIN_PREFIX = "blender"
POLL_IDLE_MIN = 0.25
POLL_IDLE_MAX = 4.0
MAX_WORK_PER_TICK = 3

ALLOWED_EVENT_TYPES = {"selection", "focus"}
FACTORY_OBJECT_NAMES = {"Cube", "Cube.001", "Light"}


def _now() -> float:
    return time.monotonic()


def _uuid() -> str:
    return str(uuid.uuid4())


def _copy_json(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _as_vec(value: Any, fallback=(0.0, 0.0, 0.0)) -> tuple[float, float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return tuple(float(x) for x in fallback)
    try:
        return tuple(float(x) for x in value)
    except (TypeError, ValueError):
        return tuple(float(x) for x in fallback)


def _matrix_rows(value: Any) -> list[list[float]] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    rows: list[list[float]] = []
    try:
        for row in value:
            if not isinstance(row, (list, tuple)) or len(row) != 4:
                return None
            rows.append([float(item) for item in row])
    except (TypeError, ValueError):
        return None
    return rows


def _matrix_from_rows(value: Any):
    rows = _matrix_rows(value)
    if rows is None or not _HAS_BPY:
        return None
    return Matrix(rows)


def _object_record(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"]:
        return None
    record = {"id": value["id"], "name": str(value.get("name") or value["id"]), "mesh": value.get("mesh")}
    matrix = _matrix_rows(value.get("matrix"))
    if matrix is None or not record["mesh"]:
        _STATE.last_error = f"物件 {record['id']} 缺少有效矩阵或网格"
        return None
    record["matrix"] = matrix
    aabb = value.get("aabb")
    if isinstance(aabb, dict):
        record["aabb"] = {"min": list(_as_vec(aabb.get("min"))), "max": list(_as_vec(aabb.get("max")))}
    return record


def _origin_is_self(origin: Any, self_origin: str) -> bool:
    return origin == "blender" or origin == self_origin or (isinstance(origin, str) and origin.startswith(self_origin + ":"))


class _Job:
    __slots__ = ("kind", "method", "path", "body", "job_id", "attempt", "ready_at", "meta", "started")

    def __init__(self, kind: str, method: str, path: str, body: Any = None, meta: dict[str, Any] | None = None):
        self.kind = kind
        self.method = method
        self.path = path
        self.body = body
        self.job_id = _uuid()
        self.started = _now()
        self.attempt = 0
        self.ready_at = 0.0
        self.meta = meta or {}


class _Result:
    __slots__ = ("job", "ok", "data", "status", "error")

    def __init__(self, job: _Job, ok: bool, data: Any = None, status: int = 0, error: str | None = None):
        self.job = job
        self.ok = ok
        self.data = data
        self.status = status
        self.error = error


class _Worker:
    """Single daemon responsible for all urllib calls and mesh downloads."""

    def __init__(self, base_url: str, token: str, cache_dir: Path):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.cache_dir = cache_dir
        self.jobs: queue.Queue[_Job | None] = queue.Queue()
        self.results: queue.Queue[_Result] = queue.Queue()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="artpipeline-bridge", daemon=True)
        self.downloads: dict[str, str] = {}
        self._download_lock = threading.Lock()
        self.thread.start()

    def submit(self, job: _Job) -> str:
        self.jobs.put(job)
        return job.job_id

    def stop(self) -> None:
        self.stop_event.set()
        self.jobs.put(None)
        if self.thread.is_alive():
            self.thread.join(timeout=1.0)

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                job = self.jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            if job is None:
                return
            if job.ready_at > _now():
                self.jobs.put(job)
                time.sleep(min(job.ready_at - _now(), 0.2))
                continue
            try:
                data, status = self._execute(job)
                self.results.put(_Result(job, True, data, status))
            except urllib.error.HTTPError as error:
                body = self._read_error(error)
                if self._retryable(error.code, job):
                    self._retry(job)
                else:
                    self.results.put(_Result(job, False, body, error.code, f"HTTP {error.code}"))
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
                if self._retryable(0, job):
                    self._retry(job)
                else:
                    self.results.put(_Result(job, False, None, 0, str(error)))
            except Exception as error:  # Keep Blender alive even for malformed service responses.
                self.results.put(_Result(job, False, None, 0, str(error)))

    @staticmethod
    def _read_error(error: urllib.error.HTTPError) -> Any:
        try:
            raw = error.read().decode("utf-8")
            return json.loads(raw) if raw else None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    @staticmethod
    def _retryable(status: int, job: _Job) -> bool:
        return job.attempt < 4 and (status == 0 or status == 408 or status == 425 or status == 429 or status >= 500)

    def _retry(self, job: _Job) -> None:
        job.attempt += 1
        job.ready_at = _now() + min(8.0, 0.35 * 2 ** (job.attempt - 1))
        self.jobs.put(job)

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            parsed = urllib.parse.urlparse(path)
            base = urllib.parse.urlparse(self.base_url)
            if parsed.scheme != base.scheme or parsed.netloc != base.netloc:
                raise ValueError("桥接请求必须指向 ARTPIPELINE_URL")
            return path
        if not path.startswith("/"):
            path = "/" + path
        return self.base_url + path

    def _execute(self, job: _Job) -> tuple[Any, int]:
        if job.kind == "download":
            return self._download(job), 200
        url = self._url(job.path)
        headers = {"Accept": "application/json", "X-Bridge-Token": self.token}
        payload = None
        if job.body is not None:
            payload = json.dumps(job.body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=payload, headers=headers, method=job.method)
        with urllib.request.urlopen(request, timeout=8.0) as response:
            raw = response.read()
            if not raw:
                return {}, response.status
            return json.loads(raw.decode("utf-8")), response.status

    def _download(self, job: _Job) -> str:
        url = self._url(job.path)
        parsed = urllib.parse.urlparse(url)
        base = urllib.parse.urlparse(self.base_url)
        if parsed.scheme != base.scheme or parsed.netloc != base.netloc or not parsed.path.startswith("/files/"):
            raise ValueError("仅允许下载同源 /files/ 资源")
        with self._download_lock:
            existing = self.downloads.get(url)
            if existing and os.path.isfile(existing):
                return existing
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        suffix = Path(parsed.path).suffix.lower() or ".bin"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        target = self.cache_dir / f"{digest}{suffix}"
        if target.is_file() and target.stat().st_size > 0:
            with self._download_lock:
                self.downloads[url] = str(target)
            return str(target)
        headers = {"Accept": "model/gltf-binary,application/octet-stream", "X-Bridge-Token": self.token}
        request = urllib.request.Request(url, headers=headers, method="GET")
        temporary = target.with_suffix(target.suffix + ".part")
        with urllib.request.urlopen(request, timeout=30.0) as response, open(temporary, "wb") as stream:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                stream.write(chunk)
        os.replace(temporary, target)
        with self._download_lock:
            self.downloads[url] = str(target)
        return str(target)


class _State:
    def __init__(self):
        self.base_url = os.environ.get("ARTPIPELINE_URL", "http://127.0.0.1:8000").rstrip("/")
        self.token = os.environ.get("ARTPIPELINE_TOKEN", "")
        self.scene_id = os.environ.get("ARTPIPELINE_SCENE", "")
        self.origin = f"{ORIGIN_PREFIX}:{_uuid()}"
        self.worker: _Worker | None = None
        self.cursor = 0
        self.version = ""
        self.snapshot: dict[str, Any] | None = None
        self.objects: dict[str, dict[str, Any]] = {}
        self.selection: list[str] = []
        self.box: dict[str, list[float]] | None = None
        self.edit_ids: list[str] = []
        self.active_edit_id = ""
        self.detail: dict[str, Any] | None = None
        self.last_error = ""
        self.message = ""
        self.preview: dict[str, Any] | None = None
        self.history = None
        self.preview_id = ""
        self.timings = {}
        self.turn_started = {}
        self.needs_snapshot = False
        self.dirty = set()
        self.next_check = 0.0
        self.open_panel = False
        self.candidate_visible = False
        self.mesh_cache: dict[str, list[Any]] = {}
        self.pending_meshes: set[str] = set()
        self.pending_jobs: set[str] = set()

        self.next_poll_at = 0.0
        self.poll_delay = POLL_IDLE_MIN
        self.last_selection_sent: tuple[str, ...] = ()


        self.started = False
        self.stopping = False
        self.draw_handler = None


    def start(self) -> None:
        if self.started:
            return
        if not self.scene_id:
            self.last_error = "缺少 ARTPIPELINE_SCENE，桥接已停止"
            return
        try:
            urllib.parse.urlparse(self.base_url)
            cache = hashlib.sha256(self.scene_id.encode()).hexdigest()
            self.worker = _Worker(self.base_url, self.token, Path(tempfile.gettempdir()) / "artpipeline_blender_cache" / cache)
        except Exception as error:
            self.last_error = f"桥接启动失败：{error}"
            return
        self.started = True
        _queue_snapshot()
        self.next_poll_at = _now() + 0.25

    def stop(self) -> None:
        self.stopping = True
        if self.worker:
            self.worker.stop()
        self.worker = None
        self.started = False

    def submit(self, kind: str, method: str, path: str, body: Any = None, meta: dict[str, Any] | None = None) -> str | None:
        if not self.worker:
            return None
        job = _Job(kind, method, path, body, meta)
        self.pending_jobs.add(job.job_id)
        self.worker.submit(job)
        return job.job_id


_STATE = _State()


def _ensure_collection(name: str, parent: Any = None) -> Any:
    if not _HAS_BPY:
        return None
    collection = bpy.data.collections.get(name)
    if collection is None:
        collection = bpy.data.collections.new(name)
    parent = parent or bpy.context.scene.collection
    if collection.name not in {child.name for child in parent.children}:
        parent.children.link(collection)
    return collection


def _managed_collection() -> Any:
    return _ensure_collection(MANAGED_COLLECTION)


def _candidate_collection() -> Any:
    return _ensure_collection(CANDIDATE_COLLECTION)


def _is_managed(obj: Any) -> bool:
    return bool(obj and obj.get("artpipeline_managed") and obj.get("artpipeline_scene") == _STATE.scene_id)


def _object_id(obj: Any) -> str:
    return str(obj.get("artpipeline_id") or "")


def _unlink_and_remove(obj: Any) -> None:
    if not _HAS_BPY or not obj:
        return
    for collection in list(obj.users_collection):
        collection.objects.unlink(obj)
    bpy.data.objects.remove(obj, do_unlink=True)


def _tag_object(obj: Any, object_id: str, candidate: bool = False) -> None:
    obj.lock_location = obj.lock_rotation = obj.lock_scale = (True, True, True)
    obj["artpipeline_managed"] = True
    obj["artpipeline_scene"] = _STATE.scene_id
    obj["artpipeline_id"] = object_id
    obj["artpipeline_candidate"] = bool(candidate)


def _restore_selection(selected_ids: list[str], active_id: str = "") -> None:
    if not _HAS_BPY:
        return
    selected = set(selected_ids)
    for obj in bpy.context.scene.objects:
        if _is_managed(obj) or obj.get("artpipeline_candidate"):
            obj.select_set(_object_id(obj) in selected)
    active = next((obj for obj in bpy.context.scene.objects if _object_id(obj) == active_id), None)
    if active:
        bpy.context.view_layer.objects.active = active


def _managed_ids_in_scene(candidate: bool = False) -> dict[str, Any]:
    if not _HAS_BPY:
        return {}
    return {_object_id(obj): obj for obj in bpy.context.scene.objects if _object_id(obj) and _is_managed(obj) and bool(obj.get("artpipeline_candidate")) == candidate}


def _prepare_import_collection() -> tuple[Any, set[str]]:
    collection = _managed_collection()
    before = set(bpy.data.objects.keys())
    return collection, before


def _import_mesh_file(path: str, url: str) -> list[Any]:
    """Import a GLB once, returning mesh data templates; never runs off main thread."""
    if not _HAS_BPY or not path or not os.path.isfile(path):
        return []
    cached = _STATE.mesh_cache.get(url)
    if cached is not None:
        return cached
    collection, before = _prepare_import_collection()
    try:
        bpy.ops.import_scene.gltf(filepath=path)
    except Exception as error:
        _STATE.last_error = f"GLB 导入失败：{error}"
        _STATE.mesh_cache[url] = []
        return []
    imported = [obj for obj in bpy.data.objects if obj.name not in before]
    templates: list[Any] = []
    for obj in imported:
        if obj.type == "MESH" and obj.data:
            template = obj.copy()
            template.data = obj.data.copy()
            template.data.transform(obj.matrix_world)
            template.matrix_world = Matrix.Identity(4)
            templates.append(template)
        _unlink_and_remove(obj)
    if len(templates) > 1:
        import bmesh
        combined = bmesh.new()
        for template in templates:
            combined.from_mesh(template.data)
        combined.to_mesh(templates[0].data)
        combined.free()
        for extra in templates[1:]:
            _unlink_and_remove(extra)
        templates = templates[:1]
    if templates:
        mesh = templates[0].data
        mesh["artpipeline_url"] = url
        mesh["artpipeline_geometry"] = _geometry_digest(mesh)
    _STATE.mesh_cache[url] = templates
    return templates


def _new_from_mesh(record: dict[str, Any], mesh_templates: list[Any], candidate: bool = False) -> Any:
    if not _HAS_BPY:
        return None
    collection = _candidate_collection() if candidate else _managed_collection()
    template = mesh_templates[0] if mesh_templates else None
    obj = template.copy() if template else bpy.data.objects.new(record["name"], None)
    if template and template.data:
        obj.data = template.data
    obj.name = record["name"] or record["id"]
    _tag_object(obj, record["id"], candidate)
    if isinstance(record.get("mesh"), str):
        parsed = urllib.parse.urlparse(record["mesh"])
        obj["artpipeline_mesh_url"] = record["mesh"] if parsed.scheme else _STATE.base_url + record["mesh"]
    collection.objects.link(obj)
    matrix = _matrix_from_rows(record.get("matrix"))
    if matrix is not None:
        obj.matrix_world = matrix
    if record.get("aabb"):
        obj["artpipeline_aabb"] = json.dumps(record["aabb"], ensure_ascii=False)
    return obj


def _mesh_urls(records: list[dict[str, Any]]) -> list[str]:
    urls: list[str] = []
    for record in records:
        url = record.get("mesh")
        if not isinstance(url, str) or not url:
            continue
        parsed = urllib.parse.urlparse(url)
        base = urllib.parse.urlparse(_STATE.base_url)
        if parsed.scheme and (parsed.scheme != base.scheme or parsed.netloc != base.netloc):
            _STATE.last_error = f"拒绝非同源网格：{url}"
            continue
        if not parsed.path.startswith("/files/"):
            _STATE.last_error = f"拒绝非 /files/ 网格：{url}"
            continue
        urls.append(url if parsed.scheme else _STATE.base_url + url)
    return list(dict.fromkeys(urls))


def _request_meshes(records: list[dict[str, Any]]) -> None:
    if _HAS_BPY and len(records) > 1:
        eye = _view_payload().get("eye", [0.0, 0.0, 0.0])
        records = sorted(records, key=lambda record: sum(((_as_vec((record.get("aabb") or {}).get("min"))[axis] + _as_vec((record.get("aabb") or {}).get("max"))[axis]) * 0.5 - eye[axis]) ** 2 for axis in range(3)))
    for url in _mesh_urls(records):
        if url in _STATE.pending_meshes or url in _STATE.mesh_cache:
            continue
        _STATE.pending_meshes.add(url)
        _STATE.submit("download", "GET", url, meta={"url": url})


def _apply_snapshot(snapshot: Any) -> None:
    if not isinstance(snapshot, dict):
        _STATE.last_error = "快照不是对象"
        return
    if snapshot.get("protocol") != PROTOCOL_VERSION:
        _STATE.last_error = f"不支持桥接协议：{snapshot.get('protocol')}"
        return
    if snapshot.get("sceneId") != _STATE.scene_id:
        _STATE.last_error = "桥接场景 ID 不匹配，已停止同步"
        _STATE.stop()
        return
    records = [record for raw in snapshot.get("objects", []) if (record := _object_record(raw))]
    first_snapshot = _STATE.snapshot is None
    _STATE.snapshot = snapshot
    _STATE.version = str(snapshot.get("version", ""))
    _STATE.cursor = int(snapshot.get("cursor", 0))
    _STATE.objects = {record["id"]: record for record in records}
    edits = snapshot.get("edits") if isinstance(snapshot.get("edits"), list) else []
    _STATE.edit_ids = [str(item.get("id")) for item in edits if isinstance(item, dict) and item.get("id")]
    if _STATE.active_edit_id and _STATE.active_edit_id not in _STATE.edit_ids:
        _STATE.detail = None
        _STATE.active_edit_id = ""
        _clear_candidate()
    _request_meshes(records)
    _sync_managed_objects()
    if first_snapshot and snapshot.get("bounds"):
        _STATE.open_panel = not bpy.app.background
        bounds = snapshot["bounds"]
        for area in bpy.context.screen.areas if bpy.context.screen else []:
            if area.type == "VIEW_3D":
                space = area.spaces.active
                space.show_region_ui = True
                space.clip_end = max(space.clip_end, 4 * (Vector(bounds["max"]) - Vector(bounds["min"])).length)
                space.region_3d.view_location = (Vector(bounds["min"]) + Vector(bounds["max"])) / 2
                space.region_3d.view_distance = (Vector(bounds["max"]) - Vector(bounds["min"])).length * 0.8
    if _STATE.active_edit_id:
        _queue_detail(_STATE.active_edit_id)
    if not first_snapshot:
        _request_preview()
    _STATE.message = "已同步桥接快照"


def _sync_managed_objects() -> None:
    if not _HAS_BPY:
        return
    existing = _managed_ids_in_scene(False)
    target_ids = set(_STATE.objects)
    for object_id, obj in list(existing.items()):
        if object_id not in target_ids:
            _unlink_and_remove(obj)
    selected = list(_STATE.selection)
    candidate_ids = set()
    if _STATE.candidate_visible:
        preview = _STATE.history or _STATE.detail or {}
        candidate_ids = {change["id"] for change in preview.get("changes") or []}
    for object_id, record in _STATE.objects.items():
        current = existing.get(object_id)
        url = record.get("mesh")
        parsed = urllib.parse.urlparse(url) if isinstance(url, str) else None
        full_url = url if parsed and parsed.scheme else (_STATE.base_url + url if isinstance(url, str) else "")
        templates = _STATE.mesh_cache.get(full_url, []) if full_url else []
        if current is None:
            if url and not templates:
                continue
            current = _new_from_mesh(record, templates)
        if current is None:
            continue
        current_url = str(current.get("artpipeline_mesh_url") or "")
        if templates and full_url and (current_url != full_url or current.data != templates[0].data):
            if current.type == "MESH" and templates[0].data:
                current.data = templates[0].data
            elif current.type != "MESH":
                replacement = _new_from_mesh(record, templates)
                if replacement:
                    _unlink_and_remove(current)
                    current = replacement
            current["artpipeline_mesh_url"] = full_url
        elif full_url and not current_url:
            current["artpipeline_mesh_url"] = full_url
        current.name = record["name"]
        matrix = _matrix_from_rows(record.get("matrix"))
        if matrix is not None:
            current.matrix_world = matrix
        if object_id not in candidate_ids and current.hide_get():
            current.hide_set(False)
    _restore_selection(selected)


def _clear_candidate() -> None:
    if not _HAS_BPY:
        _STATE.candidate_visible = False
        return
    for obj in list(_managed_ids_in_scene(True).values()):
        _unlink_and_remove(obj)
    for obj in _managed_ids_in_scene(False).values():
        obj.hide_set(False)
    _STATE.candidate_visible = False


def _apply_candidate(detail: dict[str, Any]) -> None:
    changes = detail.get("changes") if isinstance(detail, dict) else None
    if not isinstance(changes, list):
        return
    _clear_candidate()
    after_records: list[dict[str, Any]] = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        after = _object_record(change.get("after"))
        if after:
            after_records.append(after)
    _request_meshes(after_records)
    if not _HAS_BPY:
        _STATE.candidate_visible = True
        return
    base_objects = _managed_ids_in_scene(False)
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("id"), str):
            continue
        object_id = change["id"]
        after = _object_record(change.get("after"))
        if after is None:
            if object_id in base_objects:
                base_objects[object_id].hide_set(True)
            continue
        url = after.get("mesh")
        parsed = urllib.parse.urlparse(url) if isinstance(url, str) else None
        full_url = url if parsed and parsed.scheme else (_STATE.base_url + url if isinstance(url, str) else "")
        templates = _STATE.mesh_cache.get(full_url, []) if full_url else []
        if after.get("mesh") and not templates:
            continue
        _new_from_mesh(after, templates, candidate=True)
        if object_id in base_objects:
            base_objects[object_id].hide_set(True)
    _STATE.candidate_visible = True
    if not _STATE.history and all(url in _STATE.mesh_cache for url in _mesh_urls(after_records)):
        started = _STATE.turn_started.pop((detail["id"], detail.get("head")), None)
        if started is not None:
            _STATE.timings["candidate"] = _now() - started
            print("ArtPipeline", detail["id"], detail["head"], json.dumps(_STATE.timings))


def _queue_snapshot() -> None:
    if _STATE.worker:
        _STATE.needs_snapshot = False
        _STATE.submit("snapshot", "GET", "/api/bridge/snapshot")


def _queue_detail(edit_id: str) -> None:
    if not edit_id:
        return
    _STATE.active_edit_id = edit_id
    _STATE.submit("detail", "GET", f"/api/level/edits/{urllib.parse.quote(edit_id, safe='')}", meta={"edit_id": edit_id})


def _queue_candidate(edit_id: str, turn_id: str) -> None:
    if not edit_id or not turn_id:
        return
    path = f"/api/level/edits/{urllib.parse.quote(edit_id, safe='')}/turns/{urllib.parse.quote(turn_id, safe='')}/candidate"
    _STATE.submit("candidate_detail", "GET", path, meta={"edit_id": edit_id, "turn_id": turn_id})


def _process_event(event: Any) -> None:
    if not isinstance(event, dict):
        return
    origin = event.get("origin")
    if _origin_is_self(origin, _STATE.origin):
        return
    if event.get("sceneId", _STATE.scene_id) != _STATE.scene_id:
        return
    if event.get("seq", _STATE.cursor + 1) <= _STATE.cursor:
        return
    event_type = event.get("type")
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    if event_type in {"selection", "focus"}:
        ids = payload.get("ids")
        if isinstance(ids, list):
            _STATE.selection = [str(item) for item in ids if isinstance(item, str) and item in _STATE.objects]
            _STATE.last_selection_sent = tuple(_STATE.selection)
            _restore_selection(_STATE.selection)
            _STATE.box = None
            _request_preview()
        if event_type == "focus":
            _focus_ids(_STATE.selection)
        return
    if event_type in {"reset", "locks", "session", "candidate", "level.patch"}:
        _queue_snapshot()


def _apply_detail(detail):
    if not isinstance(detail, dict):
        return
    previous = _STATE.detail
    if previous and previous["id"] == detail["id"] and previous.get("sessionRevision", 0) > detail.get("sessionRevision", 0):
        return
    changed = not previous or previous["id"] != detail["id"] or previous.get("head") != detail.get("head")
    _STATE.detail = detail
    _STATE.active_edit_id = detail["id"]
    changed = changed or bool(previous and previous["status"] != detail["status"])
    if changed or detail["status"] != "review":
        _STATE.history = None
        _clear_candidate()
    if detail["status"] == "review" and changed:
        _apply_candidate(detail)


def _handle_result(result: _Result) -> None:
    _STATE.pending_jobs.discard(result.job.job_id)
    if not result.ok:
        if result.job.kind in {"snapshot", "detail"}:
            _STATE.needs_snapshot = True
        data = result.data if isinstance(result.data, dict) else {}
        message = data.get("error") if isinstance(data.get("error"), str) else result.error
        _STATE.last_error = str(message or "桥接请求失败")
        if result.job.kind == "download":
            _STATE.pending_meshes.discard(result.job.path)
        if result.status == 409:
            _queue_snapshot()
        if result.job.kind in {"snapshot", "events"}:
            _STATE.next_poll_at = _now() + min(POLL_IDLE_MAX, max(0.5, _STATE.poll_delay * 2.0))
        return
    if result.job.kind == "download":
        url = result.job.meta.get("url", result.job.path)
        _STATE.pending_meshes.discard(url)
        path = result.data
        if isinstance(path, str) and os.path.isfile(path):
            _STATE.mesh_cache[url] = _import_mesh_file(path, url)
            _sync_managed_objects()
            if _STATE.detail and _STATE.candidate_visible:
                _apply_candidate(_STATE.history or _STATE.detail)
        return
    if result.job.kind == "snapshot":
        _apply_snapshot(result.data)
        _STATE.poll_delay = POLL_IDLE_MIN
        _STATE.next_poll_at = _now() + _STATE.poll_delay
        return
    if result.job.kind == "events":
        data = result.data if isinstance(result.data, dict) else {}
        refresh = data.get("reset") or _STATE.needs_snapshot
        for event in data.get("events", []) if isinstance(data.get("events"), list) else []:
            if event.get("origin") == "server":
                refresh = True
            else:
                _process_event(event)
        if refresh:
            _queue_snapshot()
        try:
            _STATE.cursor = max(_STATE.cursor, int(data.get("cursor", 0)))
        except (TypeError, ValueError):
            pass
        _STATE.poll_delay = min(POLL_IDLE_MAX, max(POLL_IDLE_MIN, _STATE.poll_delay * 1.1))
        _STATE.next_poll_at = _now() + _STATE.poll_delay
        return
    if result.job.kind == "detail":
        if result.job.meta["edit_id"] == _STATE.active_edit_id:
            _apply_detail(result.data)
        return
    if result.job.kind == "candidate_detail":
        if result.job.meta["edit_id"] != _STATE.active_edit_id or (_STATE.detail or {}).get("status") != "review":
            return
        _STATE.history = dict(result.data, turnId=result.job.meta["turn_id"])
        _apply_candidate(_STATE.history)
        return
    if result.job.kind == "preview":
        if result.job.job_id != _STATE.preview_id:
            return
        _STATE.timings["preview"] = _now() - result.job.started
        _STATE.preview = result.data
        if "selected" not in result.job.body:
            _STATE.selection = result.data["selected"]
            _restore_selection(_STATE.selection)
            _STATE.last_selection_sent = tuple(_STATE.selection)
            _send_event("selection", _STATE.selection)
        _STATE.message = "预演已更新"
        return
    if result.job.kind in {"edit", "action"}:
        _STATE.last_error = ""
        detail = result.data["edit"]
        prompt = result.job.body.get("prompt", "")
        if prompt and bpy.context.scene.artpipeline_state.prompt.strip() == prompt:
            bpy.context.scene.artpipeline_state.prompt = ""
        if detail.get("pendingTurnId") and detail.get("status") == "running":
            _STATE.timings["ack"] = _now() - result.job.started
            _STATE.turn_started[(detail["id"], detail["pendingTurnId"])] = result.job.started
        if result.job.kind == "edit" or _STATE.active_edit_id == detail["id"]:
            _apply_detail(detail)
        _queue_snapshot()
        _STATE.message = "请求已发送"


def _poll_events_if_due() -> None:
    if not _STATE.started or not _STATE.worker or _now() < _STATE.next_poll_at:
        return
    path = f"/api/bridge/events?after={max(0, int(_STATE.cursor))}"
    _STATE.submit("events", "GET", path)
    _STATE.next_poll_at = _now() + POLL_IDLE_MAX


def _send_event(event_type: str, ids: list[str]) -> None:
    if event_type not in ALLOWED_EVENT_TYPES or not _STATE.started:
        return
    clean_ids = [item for item in ids if item in _STATE.objects]
    _STATE.submit("event_write", "POST", "/api/bridge/events", {"origin": "blender", "type": event_type, "payload": {"ids": clean_ids}})


def _selected_ids_from_bpy() -> list[str]:
    if not _HAS_BPY:
        return []
    return [_object_id(obj) for obj in bpy.context.selected_objects if _is_managed(obj) and _object_id(obj)]


def _sync_selection_from_bpy() -> None:
    ids = tuple(dict.fromkeys(_selected_ids_from_bpy()))
    if ids == _STATE.last_selection_sent:
        return
    _STATE.last_selection_sent = ids
    _STATE.selection = list(ids)
    _send_event("selection", list(ids))
    _request_preview()


def _focus_ids(ids: list[str]) -> None:
    if not _HAS_BPY or not ids:
        return
    targets = [obj for obj in bpy.context.scene.objects if _object_id(obj) in ids]
    if not targets:
        return
    active = bpy.context.view_layer.objects.active
    try:
        bpy.ops.object.select_all(action="DESELECT")
        for obj in targets:
            obj.select_set(True)
        bpy.context.view_layer.objects.active = targets[0]
        for area in bpy.context.screen.areas if bpy.context.screen else []:
            if area.type != "VIEW_3D":
                continue
            region = next((item for item in area.regions if item.type == "WINDOW"), None)
            if region is None:
                continue
            with bpy.context.temp_override(area=area, region=region):
                bpy.ops.view3d.view_selected(use_all_regions=False)
            break
    except RuntimeError:
        pass
    finally:
        if active and active.name in bpy.data.objects:
            bpy.context.view_layer.objects.active = active


def _api_body_box() -> dict[str, Any] | None:
    return _copy_json(_STATE.box) if _STATE.box else None


def _request_preview(auto=False):
    _STATE.preview = None
    _STATE.preview_id = ""
    if not _STATE.started or not (_STATE.box or _STATE.selection):
        return
    body = {"box": _api_body_box()}
    if not auto:
        body["selected"] = list(_STATE.selection)
    _STATE.preview_id = _STATE.submit("preview", "POST", "/api/level/preview", body)


def _request_new_edit(prompt: str):
    if not prompt.strip() or not _STATE.started:
        return
    body = dict(box=_api_body_box(), selected=list(_STATE.selection), prompt=prompt.strip(), agent=True, conversational=True, expectedLevelRevision=_STATE.version, requestId=_uuid(), view=_view_payload())
    _STATE.submit("edit", "POST", "/api/level/edits", body)


def _view_payload() -> dict[str, list[float]]:
    if not _HAS_BPY:
        return {"eye": [0.0, 0.0, 0.0], "target": [0.0, 0.0, 0.0], "right": [1.0, 0.0, 0.0]}
    area = next((item for item in bpy.context.screen.areas if item.type == "VIEW_3D"), None) if bpy.context.screen else None
    if not area:
        return {"eye": [0.0, 0.0, 0.0], "target": [0.0, 0.0, 0.0], "right": [1.0, 0.0, 0.0]}
    space = area.spaces.active
    region_3d = space.region_3d
    eye = region_3d.view_matrix.inverted().translation
    target = eye + region_3d.view_rotation @ Vector((0.0, 0.0, -region_3d.view_distance))
    right = region_3d.view_rotation @ Vector((1.0, 0.0, 0.0))
    return {"eye": list(eye), "target": list(target), "right": list(right)}


def _action_body(prompt: str = "", turn_id: str = "", ids: list[str] | None = None) -> dict[str, Any]:
    detail = _STATE.detail or {}
    if not turn_id:
        pending = detail.get("pendingTurnId")
        turn_id = str(pending) if pending else ""
    body: dict[str, Any] = {"expectedSessionRevision": detail.get("sessionRevision"), "parentTurnId": detail.get("head"), "requestId": _uuid(), "prompt": prompt, "turnId": turn_id, "ids": list(ids or [])}
    return body


def _request_action(action: str, prompt: str = "", turn_id: str = "", ids: list[str] | None = None) -> None:
    edit_id = _STATE.active_edit_id
    if not edit_id or not _STATE.started:
        return
    encoded = urllib.parse.quote(edit_id, safe="")
    path = f"/api/level/edits/{encoded}/{action}"
    method = "POST"
    body = _action_body(prompt, turn_id, ids)
    body["view"] = _view_payload()
    _STATE.submit("action", method, path, body, meta={"action": action, "edit_id": edit_id})


def _box_corners(box: dict[str, Any]) -> list[tuple[float, float, float]]:
    minimum = _as_vec(box.get("min"))
    maximum = _as_vec(box.get("max"))
    return [(x, y, z) for z in (minimum[2], maximum[2]) for y in (minimum[1], maximum[1]) for x in (minimum[0], maximum[0])]


def _draw_line_box(box: dict[str, Any], color: tuple[float, float, float, float]) -> None:
    try:
        import gpu
        from gpu_extras.batch import batch_for_shader
    except ImportError:
        return
    corners = _box_corners(box)
    edges = ((0, 1), (1, 3), (3, 2), (2, 0), (4, 5), (5, 7), (7, 6), (6, 4), (0, 4), (1, 5), (2, 6), (3, 7))
    vertices = [point for first, second in edges for point in (corners[first], corners[second])]
    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    batch = batch_for_shader(shader, "LINES", {"pos": vertices})
    shader.bind()
    shader.uniform_float("color", color)
    batch.draw(shader)


def _draw_overlay() -> None:
    if not _HAS_BPY:
        return
    try:
        import gpu
        gpu.state.blend_set("ALPHA")
        for edit in (_STATE.snapshot or {}).get("edits", []):
            box = edit.get("allowed") or edit.get("box")
            if not box or edit["status"] not in ("draft", "running", "needs-unlock", "review"):
                continue
            color = (1.0, 0.55, 0.1, 1) if edit["status"] == "review" else (1.0, 0.1, 0.08, 1)
            _draw_line_box(box, color)
        if (_STATE.preview or {}).get("allowed"):
            _draw_line_box(_STATE.preview["allowed"], (0.15, 0.75, 1.0, 0.7))
        if _STATE.box:
            _draw_line_box(_STATE.box, (0.15, 0.45, 1.0, 0.95))
    except (RuntimeError, TypeError, ValueError):
        pass
    finally:
        try:
            import gpu
            gpu.state.blend_set("NONE")
        except (ImportError, RuntimeError):
            pass


def _modal_box_from_event(context: Any, start: tuple[int, int], end: tuple[int, int], height: float, region: Any = None, region_3d: Any = None) -> dict[str, list[float]] | None:
    if not _HAS_BPY or view3d_utils is None:
        return None
    region = region or context.region
    region_3d = region_3d or context.space_data.region_3d

    bottom = context.scene.artpipeline_state.bottom

    def floor_point(point: tuple[int, int]) -> Vector | None:
        origin = view3d_utils.region_2d_to_origin_3d(region, region_3d, point)
        direction = view3d_utils.region_2d_to_vector_3d(region, region_3d, point)
        if abs(direction.z) < 1e-6:
            return None
        return origin + direction * ((bottom - origin.z) / direction.z)

    first = floor_point(start)
    second = floor_point(end)
    if first is None or second is None:
        return None
    minimum = [min(first.x, second.x), min(first.y, second.y), bottom]
    maximum = [max(first.x, second.x), max(first.y, second.y), bottom + height]
    return {"min": minimum, "max": maximum}


def _set_box(box):
    _STATE.box = box
    state = bpy.context.scene.artpipeline_state
    if box:
        state.minimum = box["min"]
        state.maximum = box["max"]
    _STATE.selection = []
    _STATE.last_selection_sent = ()
    _restore_selection([])
    _send_event("selection", [])
    _request_preview(auto=True)


if _HAS_BPY:
    class ARTPIPELINE_PG_State(PropertyGroup):
        prompt: StringProperty(name="自然语言", default="")
        box_height: FloatProperty(name="高度", default=3.0, min=0.01)
        bottom: FloatProperty(name="底面 Z", default=0.0)
        minimum: FloatVectorProperty(name="最小", size=3)
        maximum: FloatVectorProperty(name="最大", size=3)


    class ARTPIPELINE_OT_sync(Operator):
        bl_idname = "artpipeline.sync"
        bl_label = "同步快照"

        def execute(self, context):
            _queue_snapshot()
            return {"FINISHED"}


    class ARTPIPELINE_OT_box_select(Operator):
        bl_idname = "artpipeline.box_select"
        bl_label = "拖矩形选区"

        start: tuple[int, int] | None = None
        end: tuple[int, int] | None = None
        previous = None

        def invoke(self, context, event):
            if context.area.type != "VIEW_3D":
                return {"CANCELLED"}
            self.start = None
            self.end = None
            state = context.scene.artpipeline_state
            self.previous = _STATE.box
            self.view_region = next((region for region in context.area.regions if region.type == "WINDOW"), None)
            self.view_region_3d = context.space_data.region_3d
            if self.view_region is None:
                return {"CANCELLED"}
            context.window_manager.modal_handler_add(self)
            return {"RUNNING_MODAL"}

        def modal(self, context, event):
            if event.type in {"ESC", "RIGHTMOUSE"}:
                _STATE.box = self.previous
                return {"CANCELLED"}
            point = (event.mouse_x - self.view_region.x, event.mouse_y - self.view_region.y)
            if event.type == "LEFTMOUSE" and event.value == "PRESS":
                self.start = point
            if self.start and event.type in {"MOUSEMOVE", "LEFTMOUSE"}:
                box = _modal_box_from_event(context, self.start, point, context.scene.artpipeline_state.box_height, self.view_region, self.view_region_3d)
                _STATE.box = box
                context.area.tag_redraw()
                if event.type == "LEFTMOUSE" and event.value == "RELEASE":
                    if not box or any(a >= b for a, b in zip(box["min"], box["max"])):
                        _STATE.box = self.previous
                        self.report({"WARNING"}, "请调整视角后拖出有效选区")
                        return {"CANCELLED"}
                    _set_box(box)
                    return {"FINISHED"}
            return {"RUNNING_MODAL"}


    class ARTPIPELINE_OT_preview(Operator):
        bl_idname = "artpipeline.preview"
        bl_label = "预演选区"

        def execute(self, context):
            _request_preview()
            return {"FINISHED"}


    class ARTPIPELINE_OT_submit(Operator):
        bl_idname = "artpipeline.submit"
        bl_label = "发送修改"

        def execute(self, context):
            _request_new_edit(context.scene.artpipeline_state.prompt)
            return {"FINISHED"}


    class ARTPIPELINE_OT_bounds(Operator):
        bl_idname = "artpipeline.bounds"
        bl_label = "应用范围"

        def execute(self, context):
            state = context.scene.artpipeline_state
            if any(a >= b for a, b in zip(state.minimum, state.maximum)):
                self.report({"WARNING"}, "每个轴的最大值必须大于最小值")
                return {"CANCELLED"}
            _set_box({"min": list(state.minimum), "max": list(state.maximum)})
            return {"FINISHED"}


    class ARTPIPELINE_OT_clear_selection(Operator):
        bl_idname = "artpipeline.clear_selection"
        bl_label = "清除选择"

        def execute(self, context):
            _set_box(None)
            return {"FINISHED"}


    class ARTPIPELINE_OT_focus(Operator):
        bl_idname = "artpipeline.focus"
        bl_label = "聚焦"
        target: StringProperty()

        def execute(self, context):
            ids = [self.target] if self.target else _STATE.selection
            _focus_ids(ids)
            _send_event("focus", ids)
            return {"FINISHED"}


    class ARTPIPELINE_OT_history(Operator):
        bl_idname = "artpipeline.history"
        bl_label = "查看版本"
        turn_id: StringProperty()

        def execute(self, context):
            if self.turn_id:
                _queue_candidate(_STATE.active_edit_id, self.turn_id)
            else:
                _STATE.history = None
                _apply_candidate(_STATE.detail)
            return {"FINISHED"}


    class ARTPIPELINE_OT_edit_action(Operator):
        bl_idname = "artpipeline.edit_action"
        bl_label = "会话操作"
        action: StringProperty(default="")

        def execute(self, context):
            ids = None
            if self.action == "unlock":
                requests = (_STATE.detail or {}).get("unlockRequests", [])
                ids = [str(item.get("id")) for item in requests if isinstance(item, dict) and item.get("id")]
            _request_action(self.action, ids=ids)
            return {"FINISHED"}


    class ARTPIPELINE_OT_turn(Operator):
        bl_idname = "artpipeline.turn"
        bl_label = "追问或重试"

        def execute(self, context):
            _request_action("turns", context.scene.artpipeline_state.prompt)
            return {"FINISHED"}


    class ARTPIPELINE_OT_checkout(Operator):
        bl_idname = "artpipeline.checkout"
        bl_label = "切换历史轮"
        turn_id: StringProperty(default="")

        def execute(self, context):
            _request_action("checkout", turn_id=self.turn_id)
            return {"FINISHED"}


    class ARTPIPELINE_OT_select_edit(Operator):
        bl_idname = "artpipeline.select_edit"
        bl_label = "打开会话"
        edit_id: StringProperty(default="")

        def execute(self, context):
            _queue_detail(self.edit_id)
            return {"FINISHED"}


    class ARTPIPELINE_OT_toggle_candidate(Operator):
        bl_idname = "artpipeline.toggle_candidate"
        bl_label = "切换候选"

        def execute(self, context):
            if _STATE.candidate_visible:
                _clear_candidate()
            elif _STATE.detail:
                _apply_candidate(_STATE.history or _STATE.detail)
            return {"FINISHED"}


    class ARTPIPELINE_PT_main(Panel):
        bl_label = "ArtPipeline"
        bl_idname = "ARTPIPELINE_PT_main"
        bl_space_type = "VIEW_3D"
        bl_region_type = "UI"
        bl_category = "ArtPipeline"

        def draw(self, context):
            layout = self.layout
            state = context.scene.artpipeline_state
            column = layout.column(align=True)
            column.label(text=f"关卡 · {len(_STATE.objects)} 个物件 · 已选 {len(_STATE.selection)}")
            if _STATE.last_error:
                error = column.box()
                error.alert = True
                error.label(text=_STATE.last_error[:120], icon="ERROR")
            if _STATE.message:
                column.label(text=_STATE.message[:120], icon="INFO")
            row = column.row(align=True)
            row.operator("artpipeline.sync", text="同步", icon="FILE_REFRESH")
            row.operator("artpipeline.box_select", text="拖矩形", icon="BORDERMOVE")
            row.operator("artpipeline.preview", text="预演", icon="VIEWZOOM")
            row = column.row(align=True)
            row.operator("artpipeline.focus", text="聚焦选区")
            row.operator("artpipeline.clear_selection", text="清除")
            row = column.row(align=True)
            row.prop(state, "bottom")
            row.prop(state, "box_height")
            if _STATE.box:
                box = column.box()
                box.prop(state, "minimum")
                box.prop(state, "maximum")
                box.operator("artpipeline.bounds")
            if _STATE.preview:
                preview = column.box()
                counts = _STATE.preview.get("counts", {})
                preview.label(text=f"可编辑 {counts.get('editable', 0)} / 上下文 {counts.get('context', 0)}")
                if _STATE.preview.get("error"):
                    preview.label(text=str(_STATE.preview["error"]), icon="ERROR")
            box = column.box()
            box.label(text="自然语言修改")
            box.prop(state, "prompt", text="")
            row = box.row(align=True)
            submit = row.row()
            submit.enabled = bool(state.prompt.strip() and _STATE.preview and not _STATE.preview.get("error"))
            submit.operator("artpipeline.submit", text="新建会话", icon="PLAY")
            detail = _STATE.detail or {}
            status = detail.get("status")
            follow = row.row()
            follow.enabled = bool(state.prompt.strip() and not _STATE.history and status in ("draft", "review"))
            follow.operator("artpipeline.turn", text="追问 / 重试")
            box = column.box()
            box.label(text="区域会话")
            labels = {"draft":"待重试", "running":"修改中", "review":"待验收", "needs-unlock":"请求扩选", "accepted":"已接受", "rejected":"已丢弃", "undone":"已撤销"}
            for edit in (_STATE.snapshot or {}).get("edits", []):
                if not edit.get("conversational"):
                    continue
                title = f"{edit['id']} · {labels.get(edit['status'], edit['status'])} · {edit['prompt'][:12]}"
                box.operator("artpipeline.select_edit", text=title, depress=detail.get("id") == edit["id"]).edit_id = edit["id"]
            if not detail:
                return
            panel = column.box()
            panel.label(text=f"{detail['id']} · {labels.get(status, status)}")
            if detail.get("error"):
                panel.label(text=detail["error"][:100], icon="ERROR")
            for turn in detail.get("turns", []):
                row = panel.row(align=True)
                row.label(text=f"{turn['turnId']} · {turn['prompt'][:22]}")
                if turn["turnId"] == detail.get("head"):
                    row.label(text="当前")
                elif turn["status"] == "review" and status == "review":
                    row.operator("artpipeline.history", text="查看").turn_id = turn["turnId"]
                if turn.get("summary") or turn.get("error"):
                    panel.label(text=(turn.get("error") or turn["summary"])[:60])
            if status == "review":
                panel.operator("artpipeline.toggle_candidate", text="显示原始" if _STATE.candidate_visible else "显示候选")
                if _STATE.history:
                    panel.operator("artpipeline.history", text="返回当前版本").turn_id = ""
                    panel.operator("artpipeline.checkout", text="切换到 " + _STATE.history["turnId"]).turn_id = _STATE.history["turnId"]
                    return
                for warning in (detail.get("checks") or {}).get("warnings", []):
                    panel.operator("artpipeline.focus", text=warning["message"][:50], icon="ERROR").target = warning.get("target") or ""
                panel.operator("artpipeline.edit_action", text="接受当前候选").action = "accept"
            if status == "needs-unlock":
                for item in detail.get("unlockRequests", []):
                    panel.label(text=item["id"] + " · " + item["reason"])
                panel.operator("artpipeline.edit_action", text="批准以上扩选").action = "unlock"
            if status in ("running", "needs-unlock"):
                panel.operator("artpipeline.edit_action", text="取消本轮").action = "cancel-turn"
            if status in ("review", "draft", "needs-unlock"):
                panel.operator("artpipeline.edit_action", text="丢弃会话").action = "reject"
            if detail.get("canUndo"):
                panel.operator("artpipeline.edit_action", text="撤销提交").action = "undo"


_CLASSES = (
    ARTPIPELINE_PG_State,
    ARTPIPELINE_OT_sync,
    ARTPIPELINE_OT_box_select,
    ARTPIPELINE_OT_preview,
    ARTPIPELINE_OT_submit,
    ARTPIPELINE_OT_bounds,
    ARTPIPELINE_OT_focus,
    ARTPIPELINE_OT_history,
    ARTPIPELINE_OT_clear_selection,
    ARTPIPELINE_OT_edit_action,
    ARTPIPELINE_OT_turn,
    ARTPIPELINE_OT_checkout,
    ARTPIPELINE_OT_select_edit,
    ARTPIPELINE_OT_toggle_candidate,
    ARTPIPELINE_PT_main,
) if _HAS_BPY else ()
_REGISTERED = False


def _clean_factory_defaults() -> None:
    """Only remove the exact factory trio; never clear a user scene."""
    if not _HAS_BPY:
        return
    scene = bpy.context.scene
    if scene.get("artpipeline_factory_cleaned"):
        return
    objects = list(scene.objects)
    names = {obj.name for obj in objects}
    if len(objects) == 3 and {"Cube", "Camera", "Light"}.issubset(names) and all(not obj.get("artpipeline_managed") for obj in objects):
        for obj in objects:
            if obj.name in FACTORY_OBJECT_NAMES:
                _unlink_and_remove(obj)
    scene["artpipeline_factory_cleaned"] = True


def _geometry_digest(mesh):
    digest = hashlib.sha256()
    for items, field, code, size in ((mesh.vertices, "co", "f", 3), (mesh.loops, "vertex_index", "i", 1)):
        buffer = array(code, [0]) * (len(items) * size)
        if buffer:
            items.foreach_get(field, buffer)
            digest.update(buffer)
    return digest.hexdigest()


def _watch_meshes(scene, depsgraph):
    # 回调只标记脏数据，导入与恢复留给主线程计时器。
    for update in depsgraph.updates:
        if isinstance(update.id, bpy.types.Mesh) and update.is_updated_geometry:
            url = update.id.get("artpipeline_url")
            if url:
                _STATE.dirty.add(url)


def _guard_workspace():
    if not _STATE.snapshot:
        return
    if _STATE.open_panel:
        for area in bpy.context.screen.areas:
            if area.type != "VIEW_3D":
                continue
            sidebar = next((region for region in area.regions if region.type == "UI"), None)
            if sidebar and sidebar.width > 1:
                _STATE.open_panel = False
                try:
                    sidebar.active_panel_category = ADDON_NAME
                except (AttributeError, RuntimeError, TypeError):
                    _STATE.message = "请在 N 面板中选择 ArtPipeline"
    active = bpy.context.object
    if _is_managed(active) and active.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
        _STATE.last_error = "托管物件为只读，请通过区域会话修改"
    if _now() < _STATE.next_check:
        return
    _STATE.next_check = _now() + 0.6
    damaged = False
    for url in _STATE.dirty:
        templates = _STATE.mesh_cache.get(url)
        if templates and _geometry_digest(templates[0].data) != templates[0].data.get("artpipeline_geometry"):
            _STATE.mesh_cache.pop(url, None)
            damaged = True
    _STATE.dirty.clear()
    tracked = _managed_ids_in_scene()
    for key, record in _STATE.objects.items():
        obj = tracked.get(key)
        if obj is None:
            if not _STATE.pending_meshes:
                damaged = True
            continue
        matrix = _matrix_from_rows(record["matrix"])
        if any(abs(a-b) > 0.0001 for x, y in zip(obj.matrix_world, matrix) for a, b in zip(x, y)):
            damaged = True
            break
    if damaged:
        _request_meshes(list(_STATE.objects.values()))
        _sync_managed_objects()
        if _STATE.candidate_visible:
            _apply_candidate(_STATE.history or _STATE.detail)


def tick() -> float:
    try:
        return _sync_tick()
    except (RuntimeError, ReferenceError, ValueError, OSError) as error:
        # 定时器抛出异常会被 Blender 移除，允许视图切换后恢复。
        _STATE.last_error = str(error)
        return 0.5


def _sync_tick() -> float:
    """Consume worker results on Blender's main thread.

    Tests can call this function repeatedly after executing the script with
    ``runpy.run_path(..., run_name='__main__')``.  It never performs network
    I/O itself.
    """
    if not _HAS_BPY:
        return 0.25
    if not _STATE.started and not _STATE.stopping:
        _STATE.start()
    if _STATE.worker:
        for _ in range(MAX_WORK_PER_TICK):
            try:
                result = _STATE.worker.results.get_nowait()
            except queue.Empty:
                break
            _handle_result(result)
    _poll_events_if_due()
    _guard_workspace()
    _sync_selection_from_bpy()
    for area in bpy.context.screen.areas if bpy.context.screen else []:
        if area.type == "VIEW_3D":
            area.tag_redraw()
    return 0.08 if _STATE.started else 0.5


def register() -> None:
    global _REGISTERED
    if not _HAS_BPY or _REGISTERED:
        return
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.artpipeline_state = PointerProperty(type=ARTPIPELINE_PG_State)
    if "--factory-startup" in sys.argv and _STATE.scene_id:
        _clean_factory_defaults()
    bpy.app.handlers.depsgraph_update_post.append(_watch_meshes)
    _STATE.start()
    try:
        _STATE.draw_handler = bpy.types.SpaceView3D.draw_handler_add(_draw_overlay, (), "WINDOW", "POST_VIEW")
    except (AttributeError, RuntimeError):
        _STATE.draw_handler = None
    try:
        bpy.app.timers.register(tick, first_interval=0.08, persistent=False)
    except ValueError:
        pass
    _REGISTERED = True


def unregister() -> None:
    global _REGISTERED
    if not _HAS_BPY or not _REGISTERED:
        return
    _STATE.stop()
    if _watch_meshes in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_watch_meshes)
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
    if _STATE.draw_handler is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(_STATE.draw_handler, "WINDOW")
        except (AttributeError, RuntimeError):
            pass
        _STATE.draw_handler = None
    if hasattr(bpy.types.Scene, "artpipeline_state"):
        del bpy.types.Scene.artpipeline_state
    for cls in reversed(_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass
    _REGISTERED = False


if _HAS_BPY:
    register()




