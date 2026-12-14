"""重复执行（客户页「用新文件执行」）与断点续跑。

- match：新文件的各个 sheet 分别对应流程的哪个输入（自动匹配，用户可以手动调整）
- start_replay：用新文件执行流程；纯录制流程直接本机执行，不阻塞在前置脱敏；仅在含逻辑描述步骤或某步出错触发 AI 修复时按需脱敏并调用模型
- start_rerun_from：在原来的运行工作区里从第 n 步重跑（可以先改这一步的参数），复用前面算好的中间表
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from sheetmate.agent.llm.client import LLMError, get_llm
from sheetmate.agent.tools.workflows.logic_executor import LLMLogicStepExecutor
from sheetmate.agent.tools.workflows.repair import LLMStepRepairer
from sheetmate.core.config.settings import settings
from sheetmate.core.storage import materialize_ref
from sheetmate.core.errors import Forbidden, NotFound, ServiceError
from sheetmate.db.models import Conversation, FileRecord, RecipeRecord, User
from sheetmate.db.session import session_scope
from sheetmate.recipe.definition.schema import Recipe, RecipeStep
from sheetmate.recipe.execution.runner import InputSource, RecipeRunner, RepairContext, has_reviewable_output, repair_version_note
from sheetmate.recipe.learning.matcher import Candidate, match_inputs
from sheetmate.services.customers import service as customer_service
from sheetmate.services.execution.jobs import Job, jobs
from sheetmate.services.files import service as file_service
from sheetmate.services.identity.auth import require_customer
from sheetmate.services.memory import long_term as memory_service
from sheetmate.services.privacy import service as privacy_service
from sheetmate.services.scripts.service import require_script_references
from sheetmate.services.workflows import runs as run_service
from sheetmate.services.workflows import service as recipe_service

# 正在执行中的运行实时状态（内存态），供 GET /api/runs/{run_id} 返回当前阶段、节点进度与脚本输出；
# 任务落库结束后在 finally 里移除，避免内存残留。
_LIVE_STATES: dict[str, dict[str, Any]] = {}


def live_run_snapshot(run_id: str) -> dict[str, Any] | None:
    """获取正在运行中的任务快照；没有活跃任务时返回 None。"""
    job = jobs.get(f"run:{run_id}")
    state = _LIVE_STATES.get(run_id)
    if job is None and state is None:
        return None
    if state is None:
        return {
            "running": job is not None,
            "job_id": job.id if job else None,
            "event_seq": job.event_seq if job else 0,
        }
    started = state.get("_started_monotonic")
    elapsed_ms = int((time.perf_counter() - started) * 1000) if isinstance(started, (int, float)) else 0
    return {
        "running": job is not None,
        "job_id": job.id if job else None,
        "event_seq": job.event_seq if job else 0,
        "stage": state.get("stage", "starting"),
        "stage_message": state.get("stage_message", ""),
        "elapsed_ms": elapsed_ms,
        "recipe_name": state.get("recipe_name", ""),
        "recipe_version": state.get("recipe_version"),
        "steps": [dict(step) for step in state.get("steps", [])],
        "inputs": [dict(item) for item in state.get("inputs", [])],
        "active_step_progress": dict(state["active_step_progress"]) if state.get("active_step_progress") else None,
        "stage_timings": dict(state.get("stage_timings", {})),
        "execution_meta": dict(state.get("execution_meta", {})),
        "timeline": list(state.get("timeline", []))[-200:],
    }


class _RunTelemetry:
    """统一封装运行事件推送、时间线归档与实时快照维护。"""

    def __init__(self, job: Job, run_id: str, recipe: Recipe, *, has_logic: bool) -> None:
        self.job = job
        self.run_id = run_id
        self.started = time.perf_counter()
        self.started_iso = datetime.now().isoformat(timespec="milliseconds")
        self.stage_timings: dict[str, int] = {}
        self.timeline: list[dict[str, Any]] = []
        self.execution_meta: dict[str, Any] = {
            "mode": "ai_logic" if has_logic else "local_recorded",
            "used_ai": has_logic,
            "used_privacy_prep": False,
            "repair_attempts": 0,
            "logic_steps": sum(1 for step in recipe.ordered_steps() if step.kind == "logic"),
            "total_steps": len(recipe.ordered_steps()),
        }
        initial_steps = [
            {
                "step_id": s.id,
                "name": s.name,
                "kind": s.kind,
                "formula": s.formula,
                "formula_name": s.formula,
                "description": s.description,
                "output": s.output,
                "status": "pending",
            }
            for s in recipe.ordered_steps()
        ]
        self.state: dict[str, Any] = {
            "_started_monotonic": self.started,
            "stage": "starting",
            "stage_message": "正在初始化执行环境…",
            "recipe_name": recipe.name,
            "recipe_version": recipe.version,
            "steps": initial_steps,
            "inputs": [],
            "active_step_progress": None,
            "stage_timings": self.stage_timings,
            "execution_meta": self.execution_meta,
            "timeline": self.timeline,
        }
        _LIVE_STATES[run_id] = self.state

    @property
    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self.started) * 1000)

    def cleanup(self) -> None:
        _LIVE_STATES.pop(self.run_id, None)

    def _record_timeline(self, kind: str, title: str, *, level: str = "info", detail: dict[str, Any] | None = None) -> None:
        entry: dict[str, Any] = {
            "ts": datetime.now().isoformat(timespec="milliseconds"),
            "elapsed_ms": self.elapsed_ms,
            "kind": kind,
            "level": level,
            "title": title,
        }
        if detail:
            entry["detail"] = detail
        self.timeline.append(entry)
        if len(self.timeline) > 500:
            del self.timeline[: len(self.timeline) - 500]

    def _find_step(self, step_id: int) -> dict[str, Any] | None:
        for step in self.state["steps"]:
            if step.get("step_id") == step_id:
                return step
        return None

    async def stage(self, stage: str, message: str, *, detail: dict[str, Any] | None = None, record: bool = True) -> None:
        self.state["stage"] = stage
        self.state["stage_message"] = message
        if record:
            self._record_timeline("stage", message, detail={"stage": stage, **(detail or {})})
        await self.emit({
            "type": "run_stage",
            "run_id": self.run_id,
            "stage": stage,
            "message": message,
            **({"detail": detail} if detail else {}),
        })

    async def emit(self, event: dict[str, Any]) -> None:
        stamped = {
            **event,
            "ts": event.get("ts") or datetime.now().isoformat(timespec="milliseconds"),
            "elapsed_ms": event.get("elapsed_ms", self.elapsed_ms),
        }
        etype = stamped.get("type", "")
        if etype == "run_stage":
            self.state["stage"] = stamped.get("stage", self.state["stage"])
            self.state["stage_message"] = stamped.get("message", self.state["stage_message"])
            if stamped.get("stage") in {"loading_inputs", "writing_outputs", "validating"}:
                self._record_timeline("stage", str(stamped.get("message") or etype), detail={"stage": stamped.get("stage")})
        elif etype == "activity":
            text = str(stamped.get("text") or "").strip()
            if text:
                self.state["stage_message"] = text
                self._record_timeline("activity", text)
        elif etype == "recipe_thinking":
            msg = str(stamped.get("message") or "").strip()
            if msg:
                self.state["stage_message"] = msg
                self._record_timeline("ai", msg)
        elif etype == "recipe_input":
            info = {
                "alias": stamped.get("alias"),
                "filename": stamped.get("filename"),
                "sheet": stamped.get("sheet"),
                "rows": stamped.get("rows", 0),
                "columns": len(stamped.get("columns") or []),
                "warnings": stamped.get("warnings") or [],
            }
            self.state["inputs"].append(info)
            rows_part = f"（{info['rows']:,} 行 × {info['columns']} 列）" if info["columns"] else ""
            sheet_part = f" · {info['sheet']}" if info["sheet"] else ""
            self._record_timeline("input", f"已载入输入「{info['filename'] or info['alias']}」{sheet_part}{rows_part}", detail=info)
        elif etype == "recipe_step_start":
            sid = int(stamped.get("step_id") or 0)
            name = str(stamped.get("name") or f"第 {sid} 步")
            self.state["stage"] = "running_step"
            self.state["stage_message"] = f"正在执行第 {sid} 步「{name}」…"
            self.state["active_step_progress"] = {"step_id": sid, "name": name, "elapsed_ms": 0, "phase": "running"}
            target = self._find_step(sid)
            if target is not None:
                target.update(status="running", started_elapsed_ms=self.elapsed_ms,
                              formula_name=stamped.get("formula_name") or target.get("formula_name"))
            self._record_timeline("step_start", f"开始执行第 {sid} 步「{name}」", detail={
                "step_id": sid, "kind": stamped.get("kind"), "formula": stamped.get("formula"),
            })
        elif etype == "recipe_step_progress":
            sid = int(stamped.get("step_id") or 0)
            self.state["active_step_progress"] = {
                "step_id": sid,
                "name": stamped.get("name", ""),
                "phase": stamped.get("phase", "running"),
                "elapsed_ms": stamped.get("elapsed_ms", 0),
                "output_file_count": stamped.get("output_file_count"),
                "rss_mb": stamped.get("rss_mb"),
                "done": stamped.get("done"),
                "total": stamped.get("total"),
                "filename": stamped.get("filename"),
                "stdout_tail": stamped.get("stdout_tail", ""),
                "stderr_tail": stamped.get("stderr_tail", ""),
            }
            if stamped.get("phase") == "validating_outputs" and stamped.get("total"):
                self.state["stage_message"] = f"第 {sid} 步脚本已完成，正在校验生成文件（{stamped.get('done')}/{stamped.get('total')}）…"
            elif stamped.get("output_file_count"):
                self.state["stage_message"] = f"第 {sid} 步「{stamped.get('name', '')}」执行中（已生成 {stamped['output_file_count']} 个文件）…"
        elif etype == "recipe_step_error":
            sid = int(stamped.get("step_id") or 0)
            err = str(stamped.get("error") or "")
            attempt = stamped.get("attempt", 1)
            target = self._find_step(sid)
            if target is not None:
                target.update(status="repairing", error=err)
            self._record_timeline("step_error", f"第 {sid} 步第 {attempt} 次执行出错：{err[:240]}", level="error", detail={
                "step_id": sid, "attempt": attempt, "error": err[:1000],
            })
        elif etype == "recipe_repair":
            sid = int(stamped.get("step_id") or 0)
            status = stamped.get("status")
            attempt = stamped.get("attempt", 1)
            if status == "trying":
                self.execution_meta["used_ai"] = True
                self.execution_meta["repair_attempts"] = int(self.execution_meta.get("repair_attempts", 0)) + 1
                if self.execution_meta.get("mode") == "local_recorded":
                    self.execution_meta["mode"] = "ai_repaired"
                self.state["stage"] = "repairing"
                self.state["stage_message"] = f"第 {sid} 步出错，正在调用 AI 进行第 {attempt} 次自动修复…"
                self._record_timeline("repair", f"开始第 {sid} 步第 {attempt} 次 AI 自动修复", level="warning", detail={"step_id": sid, "attempt": attempt})
            elif status == "retry":
                explanation = str(stamped.get("explanation") or "")
                self._record_timeline("repair", f"第 {sid} 步第 {attempt} 次修复方案已生成，重新执行", level="info", detail={
                    "step_id": sid, "attempt": attempt, "explanation": explanation[:600],
                })
            elif status == "gave_up":
                target = self._find_step(sid)
                if target is not None:
                    target["status"] = "failed"
                self._record_timeline("repair", f"第 {sid} 步自动修复未成功，已停止继续重试", level="error", detail={"step_id": sid, "attempt": attempt})
        elif etype == "recipe_step_done":
            sid = int(stamped.get("step_id") or 0)
            self.state["active_step_progress"] = None
            target = self._find_step(sid)
            if target is not None:
                target.update({
                    "status": stamped.get("status", "success"),
                    "duration_ms": stamped.get("duration_ms", 0),
                    "rows_out": stamped.get("rows_out"),
                    "warnings": stamped.get("warnings") or [],
                    "formula_name": stamped.get("formula_name") or target.get("formula_name"),
                })
            dur = int(stamped.get("duration_ms") or 0)
            files_count = len(stamped.get("output_files") or [])
            extra_txt = f"，耗时 {dur / 1000:.2f}s" if dur >= 1000 else f"，耗时 {dur}ms"
            if files_count:
                extra_txt += f"，产出 {files_count} 个文件"
            elif stamped.get("rows_out") is not None:
                extra_txt += f"，输出 {stamped['rows_out']} 行"
            level = "warning" if stamped.get("status") == "warning" else "info"
            self._record_timeline("step_done", f"第 {sid} 步「{stamped.get('name', '')}」完成{extra_txt}", level=level, detail={
                "step_id": sid, "status": stamped.get("status"), "duration_ms": dur, "rows_out": stamped.get("rows_out"),
            })
        elif etype == "recipe_validation":
            report = stamped.get("report") or {}
            vstatus = report.get("status", "pass")
            level = "error" if vstatus in {"fail", "not_evaluated"} else "warning" if vstatus == "warn" else "info"
            self._record_timeline("validation", f"结果校验：{report.get('summary') or vstatus}", level=level, detail={
                "status": vstatus, "checks": len(report.get("checks") or []),
            })
        elif etype == "error":
            self._record_timeline("error", str(stamped.get("content") or "执行出错"), level="error")
        elif etype == "recipe_run_done":
            report = stamped.get("report") or {}
            if isinstance(report.get("stage_timings"), dict):
                self.stage_timings.update(report["stage_timings"])
            status = stamped.get("status", "")
            level = "error" if status in {"failed", "escalated"} else "warning" if status in {"warning", "cancelled", "interrupted"} else "info"
            self._record_timeline("run_done", f"流程执行结束：{run_service.STATUS_LABELS.get(status, status)}", level=level, detail={
                "status": status, "duration_ms": report.get("duration_ms", self.elapsed_ms),
            })

        await self.job.emit(stamped)


class _LazyGuardedStepRepairer:
    """仅当纯录制流程的某一步实际报错需要 AI 自动修复时，才按需触发脱敏保护与模型调用。

    正常执行全程不触碰脱敏模型与对话模型，避免把纯本地确定性流程卡在脱敏准备阶段；
    一旦触发修复，严格执行 privacy_service.protecting(..., workspace=ws) 再调用 GuardedLLM，确保零明文外发。"""

    def __init__(self, *, file_ids: list[str], user_id: int, ws: Any, telemetry: _RunTelemetry) -> None:
        self.file_ids = list(dict.fromkeys(file_ids))
        self.user_id = user_id
        self.ws = ws
        self.telemetry = telemetry
        self._disabled_reason: str | None = None

    async def repair(self, ctx: RepairContext) -> RecipeStep | None:
        if self._disabled_reason is not None:
            return None
        try:
            llm = get_llm()
        except LLMError as exc:
            self._disabled_reason = str(exc)
            await self.telemetry.emit({"type": "activity", "text": f"自动修复不可用：{exc}"})
            return None

        async def _notify(text: str) -> None:
            await self.telemetry.stage("preparing_privacy", text, record=False)

        privacy_started = time.perf_counter()
        self.telemetry.execution_meta["used_privacy_prep"] = True
        await self.telemetry.stage("preparing_privacy", f"第 {ctx.step.id} 步出错，正在准备脱敏保护后调用 AI 自动修复…")
        try:
            async with privacy_service.protecting(self.file_ids, workspace=self.ws, user_id=self.user_id, notify=_notify):
                self.telemetry.stage_timings["privacy_ms"] = (
                    self.telemetry.stage_timings.get("privacy_ms", 0) + int((time.perf_counter() - privacy_started) * 1000)
                )
                await self.telemetry.stage("repairing", f"脱敏保护就绪，正在请 AI 修复第 {ctx.step.id} 步…")
                return await LLMStepRepairer(llm).repair(ctx)
        except privacy_service.PrivacyPrepareError as exc:
            self._disabled_reason = str(exc)
            await self.telemetry.emit({"type": "activity", "text": f"自动修复已关闭：{exc}"})
            return None


def _normalize_local_sources(sources: dict[str, InputSource]) -> tuple[dict[str, InputSource], list[Path]]:
    """纯本地执行时确保多输入文件的令牌状态一致。

    若全部输入都是原始文件或全部已原地脱敏，零开销直接返回；
    仅当部分旧文件已原地脱敏而新上传的运行文件未脱敏（混合态）时，临时把已脱敏文件还原到副本供本机一致计算。"""
    from sheetmate.privacy import privacy
    from sheetmate.services.privacy.workspace import _has_tokens, restored_download

    if privacy.guard is None or len(sources) <= 1:
        return sources, []
    token_flags: dict[str, bool] = {}
    for alias, src in sources.items():
        if src.path is not None and src.path.is_file():
            token_flags[alias] = _has_tokens(src.path)
    if not token_flags or all(token_flags.values()) or not any(token_flags.values()):
        return sources, []
    normalized: dict[str, InputSource] = {}
    temps: list[Path] = []
    restored_by_path: dict[Path, Path] = {}
    for alias, src in sources.items():
        if src.path is not None and token_flags.get(alias):
            if src.path not in restored_by_path:
                restored_path, is_temp = restored_download(src.path, src.file_id)
                restored_by_path[src.path] = restored_path
                if is_temp:
                    temps.append(restored_path)
            normalized[alias] = replace(src, path=restored_by_path[src.path])
        else:
            normalized[alias] = src
    return normalized, temps


def _candidates(records: list[FileRecord]) -> list[Candidate]:
    items = []
    for record in records:
        items.append(Candidate(key=record.id, columns=[], filename=record.filename, kind="file"))
        for sheet in (record.profile or {}).get("sheets", []):
            items.append(Candidate(key=f"{record.id}::{sheet['sheet']}", columns=[c["name"] for c in sheet.get("columns", [])],
                                   filename=record.filename, sheet=sheet["sheet"], rows=sheet.get("rows", 0)))
    return items


def _file_for_user(db, user: User, file_id: str) -> FileRecord:
    record = file_service.get_file(db, file_id)
    if file_service.can_access_file(db, user, record):
        return record
    raise Forbidden("你没有权限访问这个文件")


def _file_path(file_id: str, user: User) -> Path | None:
    with session_scope() as db:
        try:
            stored = _file_for_user(db, user, file_id).stored_path
        except NotFound:
            return None
    return materialize_ref(stored)


def _load_recipe_for_user(db, user: User, recipe_id: str, version: int | None = None) -> Recipe:
    record = recipe_service.get_record(db, recipe_id, version)
    require_script_references(db, user, record.body)
    recipe = recipe_service.get_recipe(db, recipe_id, version)
    require_script_references(db, user, recipe.to_dict())
    if recipe.customer_id:
        require_customer(db, user, recipe.customer_id)
        recipe_service.resolve_customer_recipe(db, recipe.customer_id, recipe.id)
        recipe_service.ensure_profile(db, recipe_service.get_record(db, recipe.id))
    elif user.role != "admin":
        record = recipe_service.get_record(db, recipe_id)
        conv_id = record.conversation_id or recipe.learned_from.get("conversation_id")
        conv = db.get(Conversation, conv_id) if conv_id else None
        if conv_id and (conv is None or conv.user_id != user.id):
            raise Forbidden("你没有权限访问这个流程")
    return recipe


def match(user: User, recipe_id: str, file_ids: list[str]) -> dict[str, Any]:
    with session_scope() as db:
        recipe = _load_recipe_for_user(db, user, recipe_id)
        records = [_file_for_user(db, user, fid) for fid in dict.fromkeys(file_ids)]
        mapping = memory_service.field_mapping_for(db, recipe.customer_id, recipe_id=recipe.id)
        candidates = _candidates(records)
        hits = match_inputs(recipe, candidates, mapping)
        return {
            "recipe_id": recipe.id,
            "inputs": [
                {"alias": i.alias, "kind": i.kind, "description": i.description, "file_pattern": i.file_pattern,
                 "required_columns": i.required_columns, "match": hits.get(i.alias)}
                for i in recipe.inputs
            ],
            "candidates": [{"key": c.key, "kind": c.kind, "filename": c.filename, "sheet": c.sheet, "rows": c.rows} for c in candidates],
        }


def start_replay(user: User, recipe_id: str, *, file_ids: list[str], inputs: dict[str, str] | None = None,
                 allow_repair: bool = True, version: int | None = None, save_recipe: bool = True,
                 scoped: bool = False, label: str | None = None) -> Job:
    with session_scope() as db:
        recipe = _load_recipe_for_user(db, user, recipe_id, version)
        records = {fid: _file_for_user(db, user, fid) for fid in file_ids}
        mapping = memory_service.field_mapping_for(db, recipe.customer_id, recipe_id=recipe.id)
        chosen: dict[str, str] = dict(inputs or {})
        unknown = set(chosen) - set(recipe.input_aliases())
        if unknown:
            raise ServiceError(f"流程没有这些输入：{sorted(unknown)}")
        pending = [i for i in recipe.inputs if i.alias not in chosen]
        if pending:
            hits = match_inputs(Recipe(name=recipe.name, inputs=pending), _candidates(list(records.values())), mapping)
            chosen.update({alias: hit["key"] for alias, hit in hits.items()})
        missing = [i.alias for i in recipe.inputs if i.alias not in chosen]
        if missing:
            raise ServiceError(f"这些输入没有找到对应的文件：{missing}。请上传对应文件或手动指定")
        sources: dict[str, InputSource] = {}
        definitions = {i.alias: i for i in recipe.inputs}
        for alias, key in chosen.items():
            file_id, _, sheet = key.partition("::")
            record = records.get(file_id) or _file_for_user(db, user, file_id)
            records[file_id] = record
            if definitions[alias].kind == "file":
                sheet = ""
            elif sheet and not any(s.get("sheet") == sheet for s in (record.profile or {}).get("sheets", [])):
                raise ServiceError(f"文件「{record.filename}」没有工作表「{sheet}」")
            sources[alias] = InputSource(alias=alias, path=materialize_ref(record.stored_path), sheet=sheet or None,
                                         file_id=record.id, filename=record.filename)
        library = recipe_service.library_for(db, recipe.customer_id)
        run = run_service.create_run(db, kind="replay", user_id=user.id, customer_id=recipe.customer_id, conversation_id=None,
                                     recipe_id=recipe.id, recipe_version=recipe.version,
                                     request_text=f"用新文件执行「{recipe.name}」", input_file_ids=list(records))
        # 无论从哪里发起重复跑流程，输入输出都留在流程运行记录内，不进客户/聊天的文件 Tab。
        run.validation = {"scope": file_service.RUN_SCOPE}
        label = Path(file_service.safe_filename(label)).stem[:60] if label and label.strip() else ""
        out_path = run_service.output_path(run, file_service.safe_filename(f"{recipe.name}_结果.xlsx"))
        run_id = run.id
        run_customer_id = run.customer_id
        run_conversation_id = run.conversation_id
        history = run_service.history_metrics(db, recipe.id)
        has_logic = any(step.kind == "logic" for step in recipe.ordered_steps())
        memory_text = ""
        if has_logic:
            try:
                memory_text = memory_service.memory_text(
                    db, user_id=user.id, customer_id=recipe.customer_id, conversation_id=None,
                    query=recipe.description or recipe.name, recipe_id=recipe.id,
                )
            except Exception:
                memory_text = ""

    async def work(job: Job) -> None:
        telemetry = _RunTelemetry(job, run_id, recipe, has_logic=has_logic)
        runner: RecipeRunner | None = None
        finalized = False
        temp_restored: list[Path] = []
        await telemetry.emit({
            "type": "run_created",
            "run_id": run_id,
            "recipe_id": recipe.id,
            "recipe_name": recipe.name,
            "recipe_version": recipe.version,
            "started_at": telemetry.started_iso,
            "steps": [dict(step) for step in telemetry.state["steps"]],
        })
        try:
            if has_logic:
                # 含「逻辑描述」步骤：每次运行都会调用 AI，必须先完成脱敏保护并向前端推送脱敏进度。
                async def _notify_privacy(text: str) -> None:
                    await telemetry.stage("preparing_privacy", text, record=False)

                telemetry.execution_meta["used_privacy_prep"] = True
                privacy_started = time.perf_counter()
                await telemetry.stage("preparing_privacy", "流程含动态逻辑步骤，正在准备数据脱敏保护…")
                try:
                    async with privacy_service.protecting(list(records), user_id=user.id, notify=_notify_privacy):
                        telemetry.stage_timings["privacy_ms"] = int((time.perf_counter() - privacy_started) * 1000)
                        runner = await _replay(telemetry, repair=allow_repair, use_ai=True)
                        finalized = True
                except privacy_service.PrivacyPrepareError as exc:
                    err_msg = f"逻辑描述步骤需要先完成脱敏保护才能调用 AI：{exc}"
                    await _persist_failure(
                        run_id, status="failed", error=err_msg, telemetry=telemetry,
                    )
                    finalized = True
                    await telemetry.emit({"type": "error", "content": err_msg})
                    await telemetry.emit({"type": "done", "run_id": run_id, "status": "failed"})
                    return
            else:
                # 纯录制好的确定性流程（SQL / 公式 / Python）：直接本机运行，不前置阻塞脱敏！
                # 仅当某一步实际报错且 allow_repair=True 时，由 _LazyGuardedStepRepairer 按需触发脱敏并调用 AI 修复。
                local_sources, temp_restored = await asyncio.to_thread(_normalize_local_sources, sources)
                runner = await _replay(telemetry, repair=allow_repair, use_ai=False, override_sources=local_sources)
                finalized = True
        except asyncio.CancelledError:
            cancel_status = "cancelled" if job.cancel_source == "user" else "interrupted"
            cancel_msg = "已手动停止执行" if job.cancel_source == "user" else "执行被系统中断"
            if not finalized:
                await _persist_failure(
                    run_id, status=cancel_status, error=cancel_msg, runner=runner, telemetry=telemetry,
                )
                finalized = True
            with suppress(Exception):
                await telemetry.emit({"type": "done", "run_id": run_id, "status": cancel_status})
            raise
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            if not finalized:
                await _persist_failure(
                    run_id, status="failed", error=err_msg, runner=runner, telemetry=telemetry,
                )
                finalized = True
            await telemetry.emit({"type": "error", "content": f"流程执行出错：{err_msg}"})
            await telemetry.emit({"type": "done", "run_id": run_id, "status": "failed"})
        finally:
            for temp_path in temp_restored:
                temp_path.unlink(missing_ok=True)
            if not finalized:
                with suppress(Exception):
                    await _persist_failure(run_id, status="failed", error="流程执行意外中止", runner=runner, telemetry=telemetry)
            telemetry.cleanup()

    async def _replay(
        telemetry: _RunTelemetry,
        *,
        repair: bool,
        use_ai: bool,
        override_sources: dict[str, InputSource] | None = None,
    ) -> RecipeRunner:
        active_sources = override_sources if override_sources is not None else sources
        if use_ai:
            from sheetmate.services.privacy.masked_files import masked_path

            mask_started = time.perf_counter()
            await telemetry.stage("preparing_inputs", f"正在生成 {len(active_sources)} 个脱敏输入副本…")

            async def _mask_source(src: InputSource) -> InputSource:
                if not src.file_id or src.path is None:
                    return src
                resolved = await asyncio.to_thread(masked_path, src.file_id, src.path)
                return replace(src, path=resolved)

            active_sources = {alias: await _mask_source(src) for alias, src in active_sources.items()}
            telemetry.stage_timings["mask_files_ms"] = int((time.perf_counter() - mask_started) * 1000)

        with run_service.run_workspaces.hold(run_id) as ws:
            repairer: Any = None
            logic_executor = None
            if use_ai:
                try:
                    llm = get_llm()
                    if repair:
                        repairer = LLMStepRepairer(llm)
                    if has_logic:
                        logic_executor = LLMLogicStepExecutor(llm)
                except LLMError:
                    repairer = None
                    logic_executor = None
            elif repair:
                repairer = _LazyGuardedStepRepairer(file_ids=list(records), user_id=user.id, ws=ws, telemetry=telemetry)

            replay_max_repair = min(settings.repair_max_attempts, settings.replay_repair_max_attempts)
            runner = RecipeRunner(recipe, library, ws, field_mapping=mapping, repairer=repairer,
                                  logic_executor=logic_executor, memory_text=memory_text,
                                  field_mapping_authoritative=bool(recipe.customer_id),
                                  max_repair=replay_max_repair, run_id=run_id)
            async for event in runner.run(active_sources, output_path=out_path, history=history):
                if event.get("type") == "recipe_run_start":
                    event = {**event, "recipe_persisted": True}
                elif event.get("type") == "recipe_run_done":
                    event = {**event, "recipe_persisted": not runner.recipe_changed}
                await telemetry.emit(event)
            await _finish(telemetry, user.id, runner, runner.output_path or out_path, note="执行时 AI 自动修复",
                          save_recipe=save_recipe, overwrite_recipe=False, label=label,
                          customer_id=run_customer_id, conversation_id=run_conversation_id)
            return runner

    return jobs.start(f"run:{run_id}", work)


def start_rerun_from(user: User, run_id: str, step_id: int, params: dict[str, Any] | None = None, *, save_recipe: bool = False) -> Job:
    with session_scope() as db:
        run = run_service.get_run(db, run_id)
        if not run.recipe_id:
            raise ServiceError("这条运行记录没有关联流程")
        if run.customer_id:
            require_customer(db, user, run.customer_id)
        elif user.role != "admin" and run.user_id != user.id:
            conv = db.get(Conversation, run.conversation_id) if run.conversation_id else None
            if conv is None or conv.user_id != user.id:
                raise Forbidden("你没有权限查看这条运行记录")
        snapshot = (run.validation or {}).get("recipe_snapshot")
        require_script_references(db, user, snapshot)
        require_script_references(db, user, params)
        if not isinstance(snapshot, dict):
            require_script_references(db, user, recipe_service.get_record(db, run.recipe_id, run.recipe_version).body)
        recipe = Recipe.model_validate(snapshot) if isinstance(snapshot, dict) else recipe_service.get_recipe(db, run.recipe_id, run.recipe_version)
        require_script_references(db, user, recipe.to_dict())
        library = recipe_service.library_for(db, recipe.customer_id)
        mapping = memory_service.field_mapping_for(db, recipe.customer_id, recipe_id=recipe.id)
        if not (settings.runs_dir / f"{run_id}.duckdb").exists():
            raise NotFound("这次运行的中间数据已经不在了，请重新执行")
        try:
            recipe.step(step_id)
        except KeyError as exc:
            raise ServiceError(f"流程没有第 {step_id} 步") from exc
        # 断点续跑只重算第 step_id 步及之后；前面步骤的明细和输入信息沿用原记录
        kept_steps = [s for s in (run.steps or []) if int(s.get("step_id") or 0) < step_id]
        kept_inputs = (run.validation or {}).get("inputs", [])
        kept_artifacts = [a for a in (run.validation or {}).get("artifacts", []) if int(a.get("step_id") or 0) < step_id]
        input_file_ids = list(run.input_file_ids or [])
        resumed = run_service.create_run(db, kind="replay", user_id=user.id, customer_id=run.customer_id,
                                         conversation_id=run.conversation_id, recipe_id=run.recipe_id,
                                         recipe_version=run.recipe_version, input_file_ids=input_file_ids,
                                         request_text=f"从第 {step_id} 步重跑「{recipe.name}」")
        resumed.validation = {"resumed_from": {"run_id": run.id, "step_id": step_id}, "scope": file_service.RUN_SCOPE}
        resumed_run_id = resumed.id
        resumed_customer_id = resumed.customer_id
        resumed_conversation_id = resumed.conversation_id
        out_path = run_service.output_path(resumed, file_service.safe_filename(f"{recipe.name}_结果_重跑_{uuid4().hex[:8]}.xlsx"))
        has_logic = any(step.kind == "logic" and step.id >= step_id for step in recipe.ordered_steps())
        memory_text = ""
        if has_logic:
            try:
                memory_text = memory_service.memory_text(
                    db, user_id=user.id, customer_id=recipe.customer_id, conversation_id=run.conversation_id,
                    query=recipe.description or recipe.name, recipe_id=recipe.id,
                )
            except Exception:
                memory_text = ""
    edited = False
    if params:
        step = recipe.step(step_id)
        recipe.steps = [s.model_copy(update={"params": params}) if s.id == step_id else s for s in recipe.steps]
        edited = step.params != params
    with session_scope() as db:
        saved = db.scalars(select(RecipeRecord).where(
            RecipeRecord.recipe_id == recipe.id, RecipeRecord.version == recipe.version,
        )).first()
        recipe_persisted = saved is not None and (
            recipe_service._definition(recipe_service.record_to_recipe(saved)) == recipe_service._definition(recipe))

    async def work(job: Job) -> None:
        telemetry = _RunTelemetry(job, resumed_run_id, recipe, has_logic=has_logic)
        runner: RecipeRunner | None = None
        finalized = False
        await telemetry.emit({
            "type": "run_created",
            "run_id": resumed_run_id,
            "recipe_id": recipe.id,
            "recipe_name": recipe.name,
            "recipe_version": recipe.version,
            "started_at": telemetry.started_iso,
            "steps": [dict(step) for step in telemetry.state["steps"]],
        })

        async def _execute_resumed() -> RecipeRunner:
            logic_executor = None
            if has_logic:
                try:
                    logic_executor = LLMLogicStepExecutor(get_llm())
                except LLMError:
                    logic_executor = None
            with run_service.run_workspaces.hold(run_id) as original_ws, run_service.run_workspaces.hold(resumed_run_id) as ws:
                await telemetry.stage("loading_inputs", f"正在复用前 {step_id - 1} 步的中间表…")
                for table in original_ws.list_tables():
                    metadata = {key: value for key, value in table.to_dict().items() if key not in {"name", "columns", "rows"}}
                    ws.put_dataframe(table.name, original_ws.df(table.name), **metadata)
                local_runner = RecipeRunner(recipe, library, ws, field_mapping=mapping, repairer=None,
                                            logic_executor=logic_executor, memory_text=memory_text,
                                            run_id=resumed_run_id,
                                            field_mapping_authoritative=bool(recipe.customer_id))
                local_runner.report["inputs"] = []
                local_runner.restore_sources(kept_inputs, lambda fid: _file_path(fid, user))
                local_runner.restore_artifacts(kept_artifacts)
                async for event in local_runner.run(None, start_step=step_id, output_path=out_path):
                    if event.get("type") == "recipe_run_start":
                        event = {**event, "recipe_persisted": recipe_persisted}
                    elif event.get("type") == "recipe_run_done":
                        event = {**event, "recipe_persisted": recipe_persisted and not local_runner.recipe_changed}
                    await telemetry.emit(event)
                if edited and local_runner.report["status"] not in {"failed", "escalated"}:
                    local_runner.recipe_changed = True
                local_runner.report["steps"] = kept_steps + local_runner.report["steps"]
                local_runner.report["inputs"] = kept_inputs
                await _finish(telemetry, user.id, local_runner, local_runner.output_path or out_path,
                              note=f"手动调整第 {step_id} 步参数后重跑", save_recipe=save_recipe,
                              customer_id=resumed_customer_id, conversation_id=resumed_conversation_id)
                return local_runner

        try:
            if has_logic:
                async def _notify_privacy(text: str) -> None:
                    await telemetry.stage("preparing_privacy", text, record=False)

                telemetry.execution_meta["used_privacy_prep"] = True
                await telemetry.stage("preparing_privacy", "断点重跑包含逻辑描述步骤，正在准备脱敏保护…")
                try:
                    async with privacy_service.protecting(input_file_ids, user_id=user.id, notify=_notify_privacy):
                        runner = await _execute_resumed()
                        finalized = True
                except privacy_service.PrivacyPrepareError as exc:
                    err_msg = f"逻辑描述步骤需要先完成脱敏保护才能调用 AI：{exc}"
                    await _persist_failure(resumed_run_id, status="failed", error=err_msg, telemetry=telemetry)
                    finalized = True
                    await telemetry.emit({"type": "error", "content": err_msg})
                    await telemetry.emit({"type": "done", "run_id": resumed_run_id, "status": "failed"})
                    return
            else:
                runner = await _execute_resumed()
                finalized = True
        except asyncio.CancelledError:
            cancel_status = "cancelled" if job.cancel_source == "user" else "interrupted"
            cancel_msg = "已手动停止执行" if job.cancel_source == "user" else "执行被系统中断"
            if not finalized:
                await _persist_failure(resumed_run_id, status=cancel_status, error=cancel_msg, runner=runner, telemetry=telemetry)
                finalized = True
            with suppress(Exception):
                await telemetry.emit({"type": "done", "run_id": resumed_run_id, "status": cancel_status})
            raise
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            if not finalized:
                await _persist_failure(resumed_run_id, status="failed", error=err_msg, runner=runner, telemetry=telemetry)
                finalized = True
            await telemetry.emit({"type": "error", "content": f"断点重跑出错：{err_msg}"})
            await telemetry.emit({"type": "done", "run_id": resumed_run_id, "status": "failed"})
        finally:
            if not finalized:
                with suppress(Exception):
                    await _persist_failure(resumed_run_id, status="failed", error="断点重跑意外中止", runner=runner, telemetry=telemetry)
            telemetry.cleanup()

    return jobs.start(f"run:{resumed_run_id}", work)


async def _persist_failure(
    run_id: str,
    *,
    status: str,
    error: str,
    runner: RecipeRunner | None = None,
    telemetry: _RunTelemetry | None = None,
) -> None:
    def _save() -> None:
        with session_scope() as db:
            run_service.fail_run(
                db,
                run_id,
                status=status,
                error=error,
                summary=runner.report.get("escalation", "") if runner else "",
                steps=runner.report.get("steps") if runner else None,
                inputs=runner.report.get("inputs") if runner else None,
                duration_ms=telemetry.elapsed_ms if telemetry else None,
                timeline=telemetry.timeline if telemetry else None,
                stage_timings=telemetry.stage_timings if telemetry else None,
                execution_meta=telemetry.execution_meta if telemetry else None,
            )

    await asyncio.to_thread(_save)


async def _finish(telemetry: _RunTelemetry, user_id: int, runner: RecipeRunner, out_path: Path, note: str, *, save_recipe: bool = False,
                  overwrite_recipe: bool = False, label: str = "", customer_id: str | None = None, conversation_id: str | None = None) -> None:
    """登记本次输出和执行快照；只有用户要求时才把变更存为重复流程。"""
    report = runner.report
    prepared_script_files: list[dict[str, Any]] | None = None
    out_profile: dict[str, Any] | None = None
    out_sheets = None
    reviewable = has_reviewable_output(report)
    deliver_started = time.perf_counter()
    if reviewable:
        script_files = [dict(item) for item in report.get("files", []) if item.get("path")]
        artifact_paths = {str(Path(item["path"]).resolve()) for item in report.get("artifacts", []) if item.get("path")}
        if script_files:
            await telemetry.stage("delivering_files", f"正在整理 {len(script_files)} 个输出文件…")
            loop = asyncio.get_running_loop()

            def _on_delivery_progress(done: int, total: int, filename: str) -> None:
                if total <= 1:
                    return
                msg = f"正在整理输出文件（{done}/{total}）：{filename}"
                detail = {"done": done, "total": total, "filename": filename}

                def _schedule() -> None:
                    asyncio.create_task(telemetry.stage("delivering_files", msg, detail=detail, record=False))

                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(_schedule)

            prepared_script_files = await asyncio.to_thread(
                run_service.prepare_delivery_files,
                report["run_id"],
                script_files,
                customer_id=customer_id,
                conversation_id=conversation_id,
                on_progress=_on_delivery_progress,
            )
        if out_path.is_file() and str(out_path.resolve()) not in artifact_paths:
            await telemetry.stage("delivering_files", f"正在整理结果文件「{out_path.name}」…")

            def _prep_main() -> tuple[Any, dict[str, Any]]:
                s = None
                if out_path.suffix.lower() != ".zip":
                    try:
                        s = file_service.read_file_sheets(out_path)
                    except Exception:
                        s = None
                return s, file_service.profile_file(out_path, sheets=s)

            out_sheets, out_profile = await asyncio.to_thread(_prep_main)
    telemetry.stage_timings["deliver_files_ms"] = int((time.perf_counter() - deliver_started) * 1000)

    def _persist_db() -> tuple[dict[str, Any] | None, str, list[dict[str, Any]]]:
        with session_scope() as db:
            run = run_service.get_run(db, report["run_id"])
            runner.recipe.metadata["last_run"] = {"run_id": run.id, "status": report.get("status")}
            saved_brief = None
            saved_note = ""
            if save_recipe is True and runner.recipe_changed and report["status"] in {"success", "warning"} and not (run.validation or {}).get("recipe_deleted"):
                repaired_steps = report.get("repaired_steps") or []
                version_note = repair_version_note(report, base_note=note) if repaired_steps else note
                saved_note = version_note
                if repaired_steps:
                    runner.recipe.created_by = "ai"
                if overwrite_recipe:
                    runner.recipe.metadata["last_repair_note"] = version_note
                    saved_record = recipe_service.overwrite_recipe_in_place(db, runner.recipe)
                    saved_brief = recipe_service.recipe_brief(saved_record)
                    report["recipe_version"] = saved_brief["version"]
                    telemetry.execution_meta["overwrote_recipe"] = True
                    telemetry.execution_meta["saved_version"] = saved_brief["version"]
                    telemetry.execution_meta["version_note"] = version_note
                    telemetry._record_timeline(
                        "recipe_saved",
                        f"自动修复已直接覆盖原流程/脚本（v{saved_brief['version']}），后续重跑将直接使用修复后的逻辑",
                        detail={"recipe_id": saved_brief["recipe_id"], "version": saved_brief["version"], "overwritten": True, "version_note": version_note},
                    )
                else:
                    runner.recipe.metadata["version_note"] = version_note
                    runner.recipe.metadata.pop("last_repair_note", None)
                    saved_brief = recipe_service.recipe_brief(recipe_service.save_recipe(db, runner.recipe))
                    report["recipe_version"] = saved_brief["version"]
                    telemetry.execution_meta["overwrote_recipe"] = False
                    telemetry.execution_meta["saved_version"] = saved_brief["version"]
                    telemetry.execution_meta["version_note"] = version_note
                    first_line = version_note.splitlines()[0] if version_note else ""
                    timeline_title = (
                        f"已保存为新版本 v{saved_brief['version']}（{first_line}）"
                        if first_line
                        else f"自动修复已保存为新版本 v{saved_brief['version']}，后续重跑将直接使用新版本"
                    )
                    telemetry._record_timeline(
                        "recipe_saved",
                        timeline_title,
                        detail={
                            "recipe_id": saved_brief["recipe_id"],
                            "version": saved_brief["version"],
                            "overwritten": False,
                            "version_note": version_note,
                        },
                    )
            metrics = None
            infos: list[dict[str, Any]] = []
            if reviewable:
                script_files = [dict(item) for item in report.get("files", []) if item.get("path")]
                artifact_paths = {str(Path(item["path"]).resolve()) for item in report.get("artifacts", []) if item.get("path")}
                # 脚本交付只认 runner 完整执行后公布的 files，不能发布失败步骤留下的半成品。
                if out_path.is_file() and str(out_path.resolve()) not in artifact_paths:
                    suffix = ("_结果" if report["status"] in {"success", "warning"} else "_结果_未通过校验") + out_path.suffix
                    stem = f"{runner.recipe.name}_{label}" if label else runner.recipe.name
                    record = file_service.register_output(db, path=out_path, filename=f"{stem}{suffix}",
                                                          customer_id=run.customer_id, conversation_id=run.conversation_id,
                                                          run_id=run.id, user_id=user_id,
                                                          sheets=out_sheets, profile=out_profile)
                    infos.append(file_service.file_dict(record))
                report["files"] = run_service.register_delivery_files(
                    db, run, script_files, user_id=user_id, prepared=prepared_script_files,
                    batch_label=runner.recipe.name if len(script_files) > 1 else None,
                )
                infos.extend(report["files"])
                report["files"] = infos
                metrics = run_service.metrics_of(runner.collect_outputs())
            run_service.finish_run(
                db, run.id, report,
                output_file_id=infos[-1]["file_id"] if infos else None,
                outputs_metrics=metrics,
                timeline=telemetry.timeline,
                stage_timings=telemetry.stage_timings,
                execution_meta=telemetry.execution_meta,
            )
            snapshot = runner.recipe.model_copy(deep=True)
            snapshot.metadata["last_run"] = {"run_id": run.id, "status": report.get("status")}
            snapshot.learned_from["input_bindings"] = {
                item["alias"]: {"file_id": item.get("file_id") or (item.get("source") or {}).get("file_id"),
                                "sheet": item.get("sheet")} for item in report.get("inputs", [])}
            run.validation = {**(run.validation or {}), "recipe_snapshot": snapshot.to_dict()}
            if saved_brief and overwrite_recipe:
                from sheetmate.services.scripts.cleanup import queue_unreferenced_scope_scripts
                queue_unreferenced_scope_scripts(
                    db,
                    customer_ids={run.customer_id} if run.customer_id else None,
                    conversation_ids={run.conversation_id} if run.conversation_id else None,
                )
            return saved_brief, saved_note, infos

    saved, saved_note, file_infos = await asyncio.to_thread(_persist_db)
    for file_info in file_infos:
        await telemetry.emit({"type": "file", **{k: v for k, v in file_info.items() if k != "path"}, "run_id": report["run_id"]})
    if saved:
        await telemetry.emit({
            "type": "recipe_saved",
            **saved,
            "overwritten": overwrite_recipe,
            **({"version_note": saved_note} if saved_note else {}),
            "flow": runner.recipe.flow(),
        })
        customer_service.schedule_summary_refresh(runner.recipe.customer_id)
    await telemetry.emit({"type": "done", "run_id": report["run_id"], "status": report["status"]})
