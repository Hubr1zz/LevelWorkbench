"""FastAPI 路由：只做请求解析与响应，逻辑在 services.py。"""
import os

from fastapi import Body, FastAPI, File, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .services import DEFAULT_CANDIDATES, MAX_ASSET_FILE_BYTES, MAX_UPLOAD_BYTES, Workbench, WorkbenchError
from .bridge import install_bridge

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
NO_CACHE = {"Cache-Control": "no-cache"}


class _NoCacheStatic(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers.update(NO_CACHE)
        return response


def create_app(scene_path, blender, agent=None):
    bench = Workbench(scene_path, blender, agent)
    app = FastAPI(title="ArtPipeline 工作台", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.bench = bench
    install_bridge(app, bench)

    @app.exception_handler(WorkbenchError)
    def _workbench_error(request: Request, error: WorkbenchError): return JSONResponse({"error": error.message}, status_code=error.status)

    @app.exception_handler(RequestValidationError)
    def _invalid_request(request: Request, error: RequestValidationError): return JSONResponse({"error": "请求格式不正确"}, status_code=400)

    @app.get("/api/state")
    def get_state(): return bench.state()

    @app.post("/api/validate")
    def post_validate(): return bench.validate()

    @app.post("/api/assumptions/{assumption_id}")
    def post_assumption(assumption_id: str, body: dict = Body(...)): return bench.set_assumption(assumption_id, body.get("status"))

    @app.post("/api/notes")
    def post_note(body: dict = Body(...)): return bench.add_note(body)

    @app.post("/api/notes/{note_id}")
    def post_note_status(note_id: str, body: dict = Body(...)): return bench.set_note(note_id, body.get("status"))

    @app.post("/api/assets/analyze")
    def post_assets_analyze(): return bench.analyze_assets()

    @app.post("/api/assets/{asset_id}")
    def post_asset(asset_id: str, body: dict = Body(...)): return bench.update_asset(asset_id, body)

    @app.post("/api/assets/{asset_id}/files")
    def post_asset_files(asset_id: str, files: list[UploadFile] = File(...)):
        return bench.add_asset_files(asset_id, [(upload.filename, upload.file.read(MAX_ASSET_FILE_BYTES + 1)) for upload in files])

    @app.post("/api/assets/{asset_id}/files/remove")
    def post_asset_file_remove(asset_id: str, body: dict = Body(...)): return bench.remove_asset_file(asset_id, body.get("path"))

    @app.post("/api/approve")
    def post_approve(body: dict = Body(...)): return bench.approve(body.get("stage"))

    @app.post("/api/navigation")
    def post_navigation(body: dict = Body(...)): return bench.set_navigation(body)

    @app.post("/api/render")
    def post_render(body: dict = Body(default={})): return bench.render(body.get("mode"))

    @app.get("/api/boards/{board_id}")
    def get_board(board_id: str): return bench.board(board_id)

    @app.post("/api/boards/{board_id}/create")
    def post_board_create(board_id: str): return bench.create_board(board_id)

    @app.put("/api/boards/{board_id}/brief")
    def put_board_brief(board_id: str, body: dict = Body(...)): return bench.set_brief(board_id, body.get("text"), body.get("baseCameras"))

    @app.post("/api/boards/{board_id}/images")
    def post_board_images(board_id: str, files: list[UploadFile] = File(...)):
        return bench.add_images(board_id, [(upload.filename, upload.file.read(MAX_UPLOAD_BYTES + 1)) for upload in files])

    @app.post("/api/boards/{board_id}/images/remove")
    def post_board_image_remove(board_id: str, body: dict = Body(...)): return bench.remove_image(board_id, body.get("path"))

    @app.post("/api/boards/{board_id}/reject")
    def post_board_reject(board_id: str, body: dict = Body(...)): return bench.reject_candidate(board_id, body.get("path"), body.get("reason"))

    @app.post("/api/boards/{board_id}/restore")
    def post_board_restore(board_id: str, body: dict = Body(...)): return bench.restore_candidate(board_id, body.get("path"))

    @app.post("/api/boards/{board_id}/confirm")
    def post_board_confirm(board_id: str, body: dict = Body(...)): return bench.confirm_ref(board_id, body)

    @app.post("/api/boards/{board_id}/discuss")
    def post_board_discuss(board_id: str, body: dict = Body(...)): return bench.discuss(board_id, body.get("message"))

    @app.post("/api/boards/{board_id}/generate")
    def post_board_generate(board_id: str, body: dict = Body(default={})): return bench.generate(board_id, body.get("count", DEFAULT_CANDIDATES))

    @app.post("/api/boards/{board_id}/revise")
    def post_board_revise(board_id: str, body: dict = Body(...)): return bench.revise(board_id, body.get("comment"))

    @app.get("/api/level")
    def get_level(): return bench.level.payload()

    @app.post("/api/level/preview")
    def post_level_preview(body: dict = Body(...)): return bench.level.preview(body)

    @app.post("/api/level/bootstrap")
    def post_level_bootstrap(): return bench.level.bootstrap()

    @app.post("/api/level/generate")
    def post_level_generate(body: dict = Body(...)): return bench.level.generate(body)

    @app.post("/api/level/generate/stop")
    def post_level_generate_stop(): return bench.level.stop_batch()

    @app.get("/api/level/batch")
    def get_level_batch(): return bench.level.batch()

    @app.post("/api/level/edits")
    def post_level_edit(body: dict = Body(...)): return bench.level.create(body)

    @app.get("/api/level/edits/{edit_id}")
    def get_level_edit(edit_id: str): return bench.level.get(edit_id)

    @app.post("/api/level/edits/{edit_id}/run")
    def post_level_edit_run(edit_id: str): return bench.level.run(edit_id)

    @app.post("/api/level/edits/{edit_id}/review")
    def post_level_edit_review(edit_id: str): return bench.level.review(edit_id)

    @app.get("/api/level/edits/{edit_id}/turns/{turn_id}/candidate")
    def get_candidate(edit_id: str, turn_id: str): return bench.level.candidate(edit_id, turn_id)

    @app.post("/api/level/edits/{edit_id}/{op}")
    def post_session_operation(edit_id: str, op: str, body: dict = Body(default={})):
        if op not in ("turns", "checkout", "cancel-turn", "accept", "reject", "undo", "unlock"):
            raise WorkbenchError(404, "未知会话操作")
        return bench.level.session_op(edit_id, op, body)

    @app.get("/files/{relative:path}")
    def get_file(relative: str):
        path = bench.file_path(relative)
        if path is None:
            return JSONResponse({"error": "文件不存在"}, status_code=404)
        return FileResponse(path, headers=NO_CACHE)

    app.mount("/", _NoCacheStatic(directory=STATIC_DIR, html=True), name="static")
    return app
