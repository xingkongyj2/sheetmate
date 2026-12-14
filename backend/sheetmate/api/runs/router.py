"""运行记录：列表、详情、实时事件流（SSE）、停止执行、查看中间表（单步查看）、从某一步重跑（断点续跑）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Header
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from sheetmate.api.deps import current_user, parse_last_event_id, sse_response
from sheetmate.api.runs.schemas import RerunBody
from sheetmate.core.config.settings import settings
from sheetmate.core.errors import Forbidden, NotFound, ServiceError
from sheetmate.db.models import Conversation, Customer, RecipeRecord, User
from sheetmate.db.session import get_db, session_scope
from sheetmate.services.execution.jobs import jobs
from sheetmate.services.identity.auth import can_access_customer, require_customer
from sheetmate.services.workflows import replay as replay_service
from sheetmate.services.workflows import runs as run_service

router = APIRouter(prefix="/api/runs", tags=["runs"])


def _check(db: Session, user: User, run) -> None:
    if run.customer_id and can_access_customer(db, user, run.customer_id):
        return
    if run.conversation_id:
        conv = db.get(Conversation, run.conversation_id)
        if conv is not None and conv.user_id == user.id:
            return
    if run.user_id == user.id or user.role == "admin":
        return
    raise Forbidden("你没有权限查看这条运行记录")


def _recipe_context(db: Session, run) -> dict[str, Any]:
    recipe_name = ""
    customer_name = ""
    snapshot = (run.validation or {}).get("recipe_snapshot")
    if isinstance(snapshot, dict) and snapshot.get("name"):
        recipe_name = str(snapshot["name"])
    elif run.recipe_id:
        stmt = select(RecipeRecord.name).where(RecipeRecord.recipe_id == run.recipe_id)
        if run.recipe_version:
            stmt = stmt.where(RecipeRecord.version == run.recipe_version)
        else:
            stmt = stmt.order_by(RecipeRecord.version.desc())
        found = db.scalars(stmt.limit(1)).first()
        if found:
            recipe_name = str(found)
    if run.customer_id:
        customer = db.get(Customer, run.customer_id)
        if customer is not None:
            customer_name = customer.name
    return {"recipe_name": recipe_name, "customer_name": customer_name}


@router.get("")
def list_runs(customer_id: str | None = None, recipe_id: str | None = None,
              db: Session = Depends(get_db), user: User = Depends(current_user)) -> dict[str, Any]:
    if customer_id:
        require_customer(db, user, customer_id)
    runs = [r for r in run_service.list_runs(db, customer_id=customer_id, recipe_id=recipe_id, limit=50)
            if customer_id or r.user_id == user.id or user.role == "admin"]
    reconciled = False
    for r in runs:
        if run_service.reconcile_orphan_run(db, r, active_job_exists=jobs.running(f"run:{r.id}")):
            reconciled = True
    if reconciled:
        db.commit()
    return {"ok": True, "runs": [run_service.run_dict(r, with_steps=False) for r in runs]}


@router.get("/{run_id}")
def get_run(run_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)) -> dict[str, Any]:
    run = run_service.get_run(db, run_id)
    _check(db, user, run)
    active = jobs.running(f"run:{run_id}")
    if run_service.reconcile_orphan_run(db, run, active_job_exists=active):
        db.commit()
    has_tables = (settings.runs_dir / f"{run_id}.duckdb").exists()
    tables = []
    if has_tables and not active:
        # 正在运行的任务持有 DuckDB 写连接，避免同时并发打开只读列表；结束后即可查看中间表。
        tables = [{"name": t.name, "label": t.label, "rows": t.rows, "cols": len(t.columns), "source": t.source}
                  for t in run_service.run_workspaces.get(run_id).list_tables()]
    live = replay_service.live_run_snapshot(run_id)
    context = _recipe_context(db, run)
    data = {**run_service.run_dict(run), **context}
    return {"ok": True, "run": data, "tables": tables, "live": live}


@router.get("/{run_id}/events")
async def run_events(
    run_id: str,
    snapshot: bool = True,
    after_id: int | None = None,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    user: User = Depends(current_user),
):
    """实时订阅某次运行的事件流（支持快照回放与断线续传）；若任务已结束则立刻返回终态。"""
    # 鉴权与状态检查用短事务立即释放，避免 SSE 长连接全程占用数据库连接池。
    with session_scope() as db:
        run = run_service.get_run(db, run_id)
        _check(db, user, run)
        job = jobs.get(f"run:{run_id}")
        if job is None:
            run_service.reconcile_orphan_run(db, run, active_job_exists=False)
            final_status = run.status
        else:
            final_status = ""
    if job is not None:
        cursor = after_id if after_id is not None and after_id > 0 else parse_last_event_id(last_event_id)
        return sse_response(job, snapshot=snapshot and cursor is None, last_event_id=cursor)

    async def finished_stream():
        payload = json.dumps({"type": "done", "run_id": run_id, "status": final_status}, ensure_ascii=False)
        yield f"data: {payload}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        finished_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.post("/{run_id}/stop")
def stop_run(run_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)) -> dict[str, Any]:
    """停止正在执行中的重跑任务。"""
    run = run_service.get_run(db, run_id)
    _check(db, user, run)
    stopped = jobs.stop(f"run:{run_id}")
    if not stopped and run_service.reconcile_orphan_run(db, run, active_job_exists=False):
        db.commit()
        stopped = True
    return {"ok": True, "stopped": stopped}


@router.delete("/{run_id}")
def delete_run(run_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)) -> dict[str, Any]:
    """删除一条运行记录及其专属运行文件与中间工作区（运行中的任务需先停止）。"""
    run = run_service.get_run(db, run_id)
    _check(db, user, run)
    if jobs.running(f"run:{run_id}"):
        raise ServiceError("这条运行记录正在执行中，请先停止后再删除")
    summary = run_service.delete_run(db, run)
    db.commit()
    return {"ok": True, "deleted": True, **summary}


@router.get("/{run_id}/tables/{name}")
def run_table(run_id: str, name: str, offset: int = 0, limit: int = 50,
              db: Session = Depends(get_db), user: User = Depends(current_user)) -> dict[str, Any]:
    run = run_service.get_run(db, run_id)
    _check(db, user, run)
    if not (settings.runs_dir / f"{run_id}.duckdb").exists():
        raise NotFound("这次运行的中间数据已经不在了")
    return {"ok": True, "table": run_service.run_workspaces.get(run_id).page(name, offset, min(limit, 500))}


@router.post("/{run_id}/rerun/{step_id}")
async def rerun_from(run_id: str, step_id: int, body: RerunBody, user: User = Depends(current_user)):
    """从第 step_id 步重跑（可以先改这一步的参数），复用前面已经算好的中间表。"""
    return sse_response(replay_service.start_rerun_from(user, run_id, step_id, body.params, save_recipe=body.save_recipe))
