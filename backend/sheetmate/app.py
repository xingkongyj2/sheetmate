"""FastAPI 应用入口。

启动：在 backend 目录执行 `python -m sheetmate`（或 `uvicorn sheetmate.app:app --reload`）。
前端 `npm run build` 之后，产物（frontend/dist）由这里一起托管，单端口访问。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from sheetmate import __version__
from sheetmate.agent.llm.client import LLMError
from sheetmate.api.admin import router as admin_api
from sheetmate.api.auth import router as auth
from sheetmate.api.conversations import router as conversations
from sheetmate.api.customers import router as customers
from sheetmate.api.files import router as files
from sheetmate.api.observability import router as observability
from sheetmate.api.recipes import router as recipes
from sheetmate.api.runs import router as runs
from sheetmate.api.scripts import router as scripts
from sheetmate.api.tool_results import router as tool_results
from sheetmate.api.settings import router as settings_api
from sheetmate.core.config.settings import get_llm_settings, settings
from sheetmate.core.errors import ServiceError
from sheetmate.core.storage import get_storage
from sheetmate.services.bootstrap.seed import bootstrap


@asynccontextmanager
async def lifespan(_: FastAPI):
    # 初始化里会同步跑一遍示例流程（内部用 asyncio.run），放到线程里执行，避免和服务的事件循环冲突
    await asyncio.to_thread(bootstrap)
    from sheetmate.services.privacy import service as privacy_service

    # 脱敏模块：准备令牌库和日志，并自检；自检不通过时拒绝向任何模型发送内容
    await asyncio.to_thread(privacy_service.start)
    from sheetmate.services.conversations.chat import (
        recover_interrupted_executions,
        resume_startup_executions,
    )

    await asyncio.to_thread(recover_interrupted_executions)
    await resume_startup_executions()
    yield
    from sheetmate.services.conversations.service import conversation_workspaces
    from sheetmate.services.workflows.runs import run_workspaces
    from sheetmate.services.execution.jobs import jobs
    from sheetmate.services.conversations.chat import shutdown_background

    from sheetmate.agent.llm.client import close_llm_clients

    await jobs.shutdown()
    await shutdown_background()
    await close_llm_clients()
    conversation_workspaces.close_all()
    run_workspaces.close_all()


def _error(status: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": {"type": kind, "message": message}})


def _conversation_exists(conversation_id: str) -> bool:
    from sheetmate.db.session import SessionLocal
    from sheetmate.db.models import Conversation

    with SessionLocal() as db:
        return db.get(Conversation, conversation_id) is not None


def create_app() -> FastAPI:
    from sheetmate.core.observability.conversation_log import configure_conversation_probe

    configure_conversation_probe(_conversation_exists)
    app = FastAPI(title="SheetMate", version=__version__, lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_credentials=True,
                       allow_methods=["*"], allow_headers=["*"])

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return _error(exc.status_code, exc.error_type, exc.message)

    @app.exception_handler(LLMError)
    async def _llm_error(_: Request, exc: LLMError) -> JSONResponse:
        return _error(400, "llm", str(exc))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        field = ".".join(str(p) for p in first.get("loc", [])[1:])
        return _error(422, "validation", f"参数不正确：{field} {first.get('msg', '')}".strip())

    @app.exception_handler(ValueError)
    async def _value_error(_: Request, exc: ValueError) -> JSONResponse:
        return _error(400, "bad_request", str(exc))

    @app.exception_handler(FileNotFoundError)
    async def _file_not_found(_: Request, _exc: FileNotFoundError) -> JSONResponse:
        return _error(404, "not_found", "文件不存在或已被删除")

    @app.get("/api/health")
    def health() -> dict:
        from sheetmate.db.session import engine

        storage = get_storage()
        return {
            "ok": True,
            "version": __version__,
            "llm_configured": get_llm_settings().configured,
            "db_dialect": engine.dialect.name,
            "storage_backend": storage.name,
            "storage_remote": storage.is_remote,
            "script_sandbox_mode": settings.script_sandbox_mode,
        }

    for module in (auth, admin_api, settings_api, customers, conversations, files, recipes, runs, scripts, observability, tool_results):
        app.include_router(module.router)
    app.include_router(customers.memories_router)

    _mount_frontend(app)
    return app


def _mount_frontend(app: FastAPI) -> None:
    """托管前端构建产物；所有非 /api 的路径都回到 index.html（单页应用路由）。"""
    dist = settings.frontend_dist
    index = dist / "index.html"
    if not index.exists():
        return
    if (dist / "assets").exists():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> FileResponse:
        target = (dist / path).resolve()
        if path and target.is_file() and dist.resolve() in target.parents:
            return FileResponse(target)
        return FileResponse(index, headers={"Cache-Control": "no-cache"})


app = create_app()
