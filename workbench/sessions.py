"""区域会话。每个已发布候选保存相对正式基线的累计 patch，切换分支不重放脚本。"""
import copy
import json
import os
import threading
import time
import uuid
from datetime import datetime

from artpipeline import level_edit as edits
from artpipeline.level import EDITABLE, EditError, allowed_box, entry_hash, file_hash, selection_box, write_json
from artpipeline.model import load_json
from artpipeline.region import export_package, task_text, warning_text
from artpipeline.report import Report
from . import level_flow
from .agents import CodexAgent
from .services import WorkbenchError


def _box(bounds): return {"min": list(bounds[0]), "max": list(bounds[1])}


def _root(level, edit, turn_id):
    return os.path.join(edits.edit_dir(level, edit["id"]), "turns", turn_id)


def _objects(level, patch, side="after"):
    objects = level.index()
    for change in patch:
        if change[side] is None:
            objects.pop(change["id"], None)
        else:
            objects[change["id"]] = change[side]
    return list(objects.values())


def _fold(previous, delta):
    changes = {item["id"]: item.copy() for item in previous}
    for item in delta:
        changes.setdefault(item["id"], item.copy())["after"] = item["after"]
    return [item for item in changes.values() if item["before"] != item["after"]]


def _turn(edit, turn_id):
    for turn in edit["turns"]:
        if turn["turnId"] == turn_id:
            return turn
    raise WorkbenchError(404, "找不到这轮修改")


def _candidate(level, edit, turn_id):
    turn = _turn(edit, turn_id)
    if turn["status"] != "review":
        raise WorkbenchError(409, "这轮没有可用候选")
    path = os.path.join(_root(level, edit, turn_id), "candidate.json")
    if not os.path.isfile(path) or file_hash(path) != turn["digest"]:
        raise WorkbenchError(409, "候选清单已变化或丢失")
    data = load_json(path)
    sources = {}
    for destination, resource in data["resources"].items():
        source = level.resolve(resource["path"])
        if not os.path.isfile(source) or file_hash(source) != resource["digest"]:
            raise WorkbenchError(409, "候选网格已变化或丢失，请重新生成")
        sources[destination] = source
    return data, sources


def _files(sources): return [(source, destination) for destination, source in sources.items()]


def _save(level, edit):
    edit["sessionRevision"] += 1
    edits.save_edit(level, edit)


def _prompt(body):
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise WorkbenchError(400, "请先写下要怎么改")
    return prompt.strip()


def _request(op, body):
    key = body.get("requestId")
    if not isinstance(key, str) or not key.strip():
        raise WorkbenchError(400, "缺少 requestId")
    return key, entry_hash([op, body])


def _duplicate(edit, key, digest):
    previous = edit.get("requests", {}).get(key)
    if previous and previous != digest:
        raise WorkbenchError(409, "requestId 已用于不同操作")
    return bool(previous)


def _baseline(level, edit):
    # 使用与旧单轮提交相同的快照检查，允许不相交的已提交修改。
    report = Report(level.path, "edit")
    edits._Merger(level, edit, report).check_fresh()
    if report.errors:
        raise EditError(report.errors[0]["message"])


class SessionController:
    def __init__(self, service):
        self.service = service
        self.bench = service._bench
        self.cancels = {}

    def is_session(self, edit): return bool(edit.get("conversational"))

    def brief(self, edit, running=False):
        return dict(conversational=self.is_session(edit), sessionRevision=edit.get("sessionRevision"), head=edit.get("head"), running=running, allowed=edit.get("allowed"))

    def detail(self, edit):
        return dict(self.brief(edit, self.service._running(edit["id"])), turns=edit["turns"], pendingTurnId=edit.get("pendingTurnId"), provider=edit.get("provider"))

    def changes(self, level, edit):
        if edit["status"] == "accepted":
            return self.service._changes_of(edit["patch"], []), None
        if not edit.get("head") or edit["status"] not in edits.ACTIVE:
            return None, None
        try:
            data, sources = _candidate(level, edit, edit["head"])
        except WorkbenchError as error:
            edit["error"] = error.message
            return None, None
        return self.service._changes_of(data["patch"], _files(sources)), None

    def candidate(self, edit_id, turn_id):
        with self.bench._lock:
            level = self.service._open()
            edit = self.service._load_edit(level, edit_id)
            if not self.is_session(edit):
                raise WorkbenchError(404, "不是区域会话")
            data, sources = _candidate(level, edit, turn_id)
            return dict(changes=self.service._changes_of(data["patch"], _files(sources)), checks=data["checks"], summary=data["summary"])

    def create(self, body):
        if body.get("agent") is not True:
            raise WorkbenchError(400, "区域会话需要 agent")
        prompt = _prompt(body)
        key, digest = _request("create", body)
        box, selected = self.service._selection(body)
        with self.bench._lock:
            level = self.service._open()
            for edit in edits.list_edits(level):
                if _duplicate(edit, key, digest):
                    return self.service._response(edit["id"])
            self.service._require_agent()
            if body.get("expectedLevelRevision") != self.service._version():
                raise WorkbenchError(409, "关卡版本已变化，请刷新选区")
            try:
                edit = edits.begin(level, edits.MODE_SELECT, box=box, selected=selected, prompt=prompt)
            except EditError as error:
                raise WorkbenchError(409, str(error)) from None
            edit.update(conversational=True, schemaVersion=1, provider=getattr(self.bench.agent, "name", None), baselineRevision=body["expectedLevelRevision"], sessionRevision=0, turns=[], requests={key: digest}, head=None, allowed=_box(allowed_box(level, edit)))
            self._start(level, edit, prompt, body.get("view"))
            return self.service._response(edit["id"])

    def _start(self, level, edit, prompt, view):
        self.service._require_agent()
        edit_id = edit["id"]
        turn_id = f"t{len(edit['turns']) + 1:04d}"
        run_id = uuid.uuid4().hex
        turn = dict(turnId=turn_id, parentTurnId=edit["head"], runId=run_id, prompt=prompt, view=view, status="running", error=None, summary="", timings={})
        edit["turns"].append(turn)
        edit.update(status="running", pendingTurnId=turn_id, error=None, unlockRequests=[])
        _save(level, edit)
        job = dict(kind="agent", startedAt=datetime.now().astimezone().isoformat(), phase="export", running=True, error=None, runId=run_id)
        self.service._jobs[edit_id] = job
        cancel = self.cancels[edit_id] = threading.Event()
        threading.Thread(target=self._run, args=(level, copy.deepcopy(edit), job, cancel), daemon=True).start()

    def _run(self, level, edit, job, cancel):
        turn = edit["turns"][-1]
        edit_id = edit["id"]
        started = time.monotonic()
        try:
            result = self._generate(level, edit, turn, job, cancel)
            if result.unlock_requests:
                turn["status"] = "needs-unlock"
                edit.update(status="needs-unlock", unlockRequests=result.unlock_requests)
            else:
                self._select(level, edit, turn["turnId"])
        except Exception as error:
            turn.update(status="failed", error=str(error))
            self._restore(edit, str(error))
        finally:
            with self.bench._lock:
                if not cancel.is_set() and self.service._jobs.get(edit_id) is job:
                    turn["timings"]["total"] = time.monotonic() - started
                    job["running"] = False
                    self.cancels.pop(edit_id, None)
                    _save(level, edit)

    def _generate(self, level, edit, turn, job, cancel):
        started = time.monotonic()
        root = _root(level, edit, turn["turnId"])
        parent, sources = {"patch": []}, {}
        if edit["head"]:
            parent, sources = _candidate(level, edit, edit["head"])
        view = copy.copy(level)
        view.data = dict(level.data, objects=_objects(level, parent["patch"]))
        identities = dict(edit["identities"])
        for item in parent["patch"]:
            if item["after"] is None:
                identities.pop(item["id"], None)
            elif item["before"] is None:
                identities[item["id"]] = EDITABLE
        history = []
        ancestor = turn["parentTurnId"]
        while ancestor:
            prior = _turn(edit, ancestor)
            history.append([prior["prompt"], prior["summary"]])
            ancestor = prior["parentTurnId"]
        context = dict(original=edit["prompt"], history=history[::-1], previousChecks=edit.get("checks"), view=turn.get("view"))
        prompt = "当前区域已包含父轮结果。不要重复之前的指令。左右按 view.right 判断。\n" + json.dumps(context, ensure_ascii=False) + "\n本轮要求：" + turn["prompt"]
        selected = [key for key, identity in identities.items() if identity == EDITABLE]
        draft = dict(edit, prompt=prompt, selected=selected, sessionIdentities=identities, sessionBox=_box(selection_box(level, edit)), sessionAllowed=edit["allowed"])
        work = export_package(view, draft, self.bench.blender, work=os.path.join(root, "work"), sources=sources, identities=identities)
        timings = turn["timings"]
        timings["export"] = time.monotonic() - started
        task = task_text(view, draft)
        for attempt in range(2):
            if cancel.is_set():
                raise EditError("已取消")
            job["phase"] = "agent"
            started = time.monotonic()
            agent = self.bench.agent
            if isinstance(agent, CodexAgent):
                agent.edit(task, work, cancel=cancel)
            else:
                agent.edit(task, work)
            timings["agent"] = timings.get("agent", 0) + time.monotonic() - started
            if cancel.is_set():
                raise EditError("已取消")
            job["phase"] = "merge"
            started = time.monotonic()
            try:
                result = load_json(os.path.join(work, "result.json"))
            except FileNotFoundError:
                output = os.path.join(work, "last.txt")
                reason = ""
                if os.path.isfile(output):
                    with open(output, encoding="utf-8", errors="replace") as stream:
                        reason = stream.read().strip()[-600:]
                raise EditError(f"未生成 result.json。{reason}") from None
            except PermissionError:
                raise EditError("无法读取本轮 result.json。请检查工作台与 Agent 对区域目录的读写权限。") from None
            delta = edits.merge(view, draft, result, work=work, original_level=level, identities=identities, id_prefix=f"{edit['id']}_{turn['turnId']}", sources=sources)
            if delta.report.errors:
                raise EditError(delta.report.errors[0]["message"])
            if delta.unlock_requests:
                return delta
            patch = _fold(parent["patch"], delta.patch)
            resources = {**sources, **{dest: src for src, dest in delta.files}}
            used = {item["after"]["mesh"] for item in patch if item["after"]}
            resources = {dest: src for dest, src in resources.items() if dest in used}
            merged = edits.Merge(delta.report, _objects(level, patch), patch, _files(resources))
            job["phase"] = "geometry"
            level_flow.geometry_check(level, edit, merged, self.bench.blender)
            timings["check"] = timings.get("check", 0) + time.monotonic() - started
            if merged.report.errors:
                raise EditError(merged.report.errors[0]["message"])
            warnings = level_flow.warning_items(merged.report)
            if attempt or not warnings:
                break
            write_json(os.path.join(work, level_flow.CHECKS_FILE), warnings)
            task = warning_text(draft, warnings)
        checks = merged.report.to_dict()
        manifest = {dest: dict(path=os.path.relpath(src, level.dir), digest=file_hash(src)) for dest, src in resources.items()}
        path = os.path.join(root, "candidate.json")
        write_json(os.path.join(root, "checks.json"), checks)
        write_json(path, dict(patch=patch, resources=manifest, checks=checks, summary=result.get("summary", ""), warningNotes=result.get("warningNotes", [])))
        turn.update(digest=file_hash(path), summary=result.get("summary", ""), status="review")
        return merged

    def _select(self, level, edit, turn_id):
        data, _ = _candidate(level, edit, turn_id)
        edit.update(head=turn_id, status="review", pendingTurnId=None, summary=data["summary"], checks=data["checks"], warningNotes=data["warningNotes"], error=None)

    def _restore(self, edit, message):
        edit.update(status="review" if edit["head"] else "draft", error=message, pendingTurnId=None, unlockRequests=[])

    def operation(self, edit_id, op, body):
        with self.bench._lock:
            level = self.service._open()
            edit = self.service._load_edit(level, edit_id)
            if self.is_session(edit):
                key, digest = _request(op, body)
                if _duplicate(edit, key, digest):
                    return self.service._response(edit_id)
                if body.get("expectedSessionRevision") != edit["sessionRevision"] or body.get("parentTurnId") != edit["head"]:
                    raise WorkbenchError(409, "会话已变化，请刷新后操作")
                edit["requests"][key] = digest
                try:
                    self._operate(level, edit, op, body)
                except EditError as error:
                    raise WorkbenchError(409, str(error)) from None
                return self.service._response(edit_id)
        if op == "unlock":
            return self.service.unlock(edit_id, body)
        if op in ("accept", "reject", "undo"):
            return getattr(self.service, op)(edit_id)
        raise WorkbenchError(409, "此修改不支持多轮操作")

    def _operate(self, level, edit, op, body):
        status = edit["status"]
        edit_id = edit["id"]
        if op == "undo" and status == "accepted":
            self._commit(level, edit, undo=True)
            return
        if status not in edits.ACTIVE:
            raise EditError("会话已结束")
        if op == "cancel-turn" and status in ("running", "needs-unlock"):
            cancel = self.cancels.pop(edit_id, None)
            if cancel:
                cancel.set()
                self.service._jobs[edit_id]["running"] = False
            _turn(edit, edit["pendingTurnId"]).update(status="cancelled", error="已取消")
            self._restore(edit, None)
            _save(level, edit)
            return
        self.service._require_idle(edit_id)
        if op == "reject":
            edit.update(status="rejected", pendingTurnId=None, error=None)
            _save(level, edit)
            return
        if op == "unlock" and status == "needs-unlock":
            ids = body.get("ids")
            requested = {item["id"] for item in edit["unlockRequests"]}
            if not isinstance(ids, list) or not ids or not all(isinstance(key, str) and key in requested for key in ids):
                raise WorkbenchError(400, "请选择申请中的物件")
            self.service._require_agent()
            prior = _turn(edit, edit["pendingTurnId"])
            edits.approve_unlock(level, edit, ids)
            edit["allowed"] = _box(allowed_box(level, edit))
            self._start(level, edit, prior["prompt"], prior["view"])
            return
        if status not in ("review", "draft"):
            raise EditError("请先处理扩选申请")
        if op == "turns":
            self._start(level, edit, _prompt(body), body.get("view"))
        elif op == "checkout":
            self._select(level, edit, body.get("turnId"))
            _save(level, edit)
        elif op == "accept" and status == "review":
            self._commit(level, edit)
        else:
            raise EditError("操作与当前状态不匹配")

    def _commit(self, level, edit, undo=False):
        if undo:
            edits.check_undo_conflicts(level, edit)
            patch = edit["patch"]
            edits.require_state(level, patch, "after", "物件 {id} 已变化")
        else:
            _baseline(level, edit)
            data, sources = _candidate(level, edit, edit["head"])
            patch = data["patch"]
            edits.require_state(level, patch, "before", "物件 {id} 已变化")
            report = Report(level.path, "edit")
            for key in report.entries:
                report.entries[key] = data["checks"][key]
            merged = edits.Merge(report, _objects(level, patch), patch, _files(sources))
        after = _objects(level, patch, "before" if undo else "after")
        target = "undone" if undo else "accepted"
        edit["intent"] = dict(before=entry_hash(level.data["objects"]), after=entry_hash(after), status=target, patch=patch)
        edits.save_edit(level, edit)
        try:
            if undo:
                edits.undo(level, edit)
            else:
                edits.accept(level, edit, merged)
        except Exception:
            self._recover_commit(self.service._open(), edit)
            raise
        edit.pop("intent")
        edit["error"] = None
        _save(level, edit)

    def _recover_commit(self, level, edit):
        intent = edit.pop("intent")
        digest = entry_hash(level.data["objects"])
        if digest == intent["after"]:
            edit.update(status=intent["status"], patch=intent["patch"])
        elif digest == intent["before"]:
            edit["error"] = "提交中断，正式数据未变化，请重试"
            edit["requests"].pop(next(reversed(edit["requests"])))
        else:
            raise EditError(f"{edit['id']} 提交中断且关卡与前后快照均不一致，请核对后再启动")
        _save(level, edit)

    def _reconcile(self, level, edit):
        if not self.is_session(edit):
            return
        if edit.get("intent"):
            self._recover_commit(level, edit)
        if edit["status"] == "running" and not self.service._running(edit["id"]):
            _turn(edit, edit["pendingTurnId"]).update(status="interrupted", error="工作台重启")
            self._restore(edit, "上一轮中断，请重新发送")
            _save(level, edit)

    def recover(self, level):
        for edit in edits.list_edits(level):
            self._reconcile(level, edit)

