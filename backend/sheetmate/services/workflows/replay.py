"""重复执行（客户页「用新文件执行」）与断点续跑。

- match：新文件的各个 sheet 分别对应流程的哪个输入（自动匹配，用户可以手动调整）
- start_replay：用新文件执行流程，正常情况下不调用 AI；出错且允许修复时才让 AI 修
- start_rerun_from：在原来的运行工作区里从第 n 步重跑（可以先改这一步的参数），复用前面算好的中间表
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from sheetmate.agent.llm.client import LLMError, get_llm
from sheetmate.agent.tools.workflows.logic_executor import LLMLogicStepExecutor
from sheetmate.agent.tools.workflows.repair import LLMStepRepairer
from sheetmate.core.config.settings import settings
from sheetmate.db.session import session_scope
from sheetmate.db.models import Conversation, FileRecord, RecipeRecord, User
from sheetmate.recipe.execution.runner import InputSource, RecipeRunner, has_reviewable_output
from sheetmate.recipe.learning.matcher import Candidate, match_inputs
from sheetmate.recipe.definition.schema import Recipe
from sheetmate.services.customers import service as customer_service
from sheetmate.services.files import service as file_service
from sheetmate.services.memory import long_term as memory_service
from sheetmate.services.privacy import service as privacy_service
from sheetmate.services.workflows import service as recipe_service
from sheetmate.services.workflows import runs as run_service
from sheetmate.services.identity.auth import require_customer
from sheetmate.core.errors import Forbidden, NotFound, ServiceError
from sheetmate.services.execution.jobs import Job, jobs
from sheetmate.services.scripts.service import require_script_references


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
            return Path(_file_for_user(db, user, file_id).stored_path)
        except NotFound:
            return None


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
                 allow_repair: bool = True, version: int | None = None, save_recipe: bool = False,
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
            sources[alias] = InputSource(alias=alias, path=Path(record.stored_path), sheet=sheet or None,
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
        # 逻辑描述步骤和自动修复都会把输入表格的样例行发给模型：先给这次用到的文件脱敏。
        # 普通流程脱敏没通过时只关闭自动修复、仍在本机执行；含逻辑描述步骤必须先脱敏再调模型。
        if has_logic or allow_repair:
            try:
                async with privacy_service.protecting(list(records), user_id=user.id):
                    await _replay(job, repair=allow_repair, use_ai=True)
                return
            except privacy_service.PrivacyPrepareError as exc:
                if has_logic:
                    await job.emit({"type": "error", "content": f"逻辑描述步骤需要先完成脱敏保护才能调用 AI：{exc}"})
                    await job.emit({"type": "done", "run_id": run_id, "status": "failed"})
                    return
                await job.emit({"type": "activity", "text": f"自动修复已关闭：{exc}"})
        await _replay(job, repair=False, use_ai=False)

    async def _replay(job: Job, *, repair: bool, use_ai: bool) -> None:
        repairer = None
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
        active_sources = sources
        if use_ai:
            from sheetmate.services.privacy.masked_files import masked_path

            async def _mask_source(src: InputSource) -> InputSource:
                if not src.file_id or src.path is None:
                    return src
                resolved = await asyncio.to_thread(masked_path, src.file_id, src.path)
                return replace(src, path=resolved)

            active_sources = {alias: await _mask_source(src) for alias, src in sources.items()}
        with run_service.run_workspaces.hold(run_id) as ws:
            runner = RecipeRunner(recipe, library, ws, field_mapping=mapping, repairer=repairer,
                                  logic_executor=logic_executor, memory_text=memory_text,
                                  field_mapping_authoritative=bool(recipe.customer_id),
                                  max_repair=settings.repair_max_attempts, run_id=run_id)
            async for event in runner.run(active_sources, output_path=out_path, history=history):
                if event.get("type") == "recipe_run_start":
                    event = {**event, "recipe_persisted": True}
                elif event.get("type") == "recipe_run_done":
                    event = {**event, "recipe_persisted": not runner.recipe_changed}
                await job.emit(event)
            await _finish(job, user.id, runner, runner.output_path or out_path, note="执行时自动修复",
                          save_recipe=save_recipe, label=label,
                          customer_id=run_customer_id, conversation_id=run_conversation_id)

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
        resumed = run_service.create_run(db, kind="replay", user_id=user.id, customer_id=run.customer_id,
                                         conversation_id=run.conversation_id, recipe_id=run.recipe_id,
                                         recipe_version=run.recipe_version, input_file_ids=list(run.input_file_ids or []),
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
        logic_executor = None
        if has_logic:
            try:
                logic_executor = LLMLogicStepExecutor(get_llm())
            except LLMError:
                logic_executor = None
        with run_service.run_workspaces.hold(run_id) as original_ws, run_service.run_workspaces.hold(resumed_run_id) as ws:
            for table in original_ws.list_tables():
                metadata = {key: value for key, value in table.to_dict().items() if key not in {"name", "columns", "rows"}}
                ws.put_dataframe(table.name, original_ws.df(table.name), **metadata)
            runner = RecipeRunner(recipe, library, ws, field_mapping=mapping, repairer=None,
                                  logic_executor=logic_executor, memory_text=memory_text,
                                  run_id=resumed_run_id,
                                  field_mapping_authoritative=bool(recipe.customer_id))
            runner.report["inputs"] = []
            runner.restore_sources(kept_inputs, lambda fid: _file_path(fid, user))
            runner.restore_artifacts(kept_artifacts)
            async for event in runner.run(None, start_step=step_id, output_path=out_path):
                if event.get("type") == "recipe_run_start":
                    event = {**event, "recipe_persisted": recipe_persisted}
                elif event.get("type") == "recipe_run_done":
                    event = {**event, "recipe_persisted": recipe_persisted and not runner.recipe_changed}
                await job.emit(event)
            if edited and runner.report["status"] not in {"failed", "escalated"}:
                runner.recipe_changed = True
            runner.report["steps"] = kept_steps + runner.report["steps"]
            runner.report["inputs"] = kept_inputs
            await _finish(job, user.id, runner, runner.output_path or out_path,
                          note=f"手动调整第 {step_id} 步参数后重跑", save_recipe=save_recipe,
                          customer_id=resumed_customer_id, conversation_id=resumed_conversation_id)

    return jobs.start(f"run:{resumed_run_id}", work)


async def _finish(job: Job, user_id: int, runner: RecipeRunner, out_path: Path, note: str, *, save_recipe: bool = False,
                  label: str = "", customer_id: str | None = None, conversation_id: str | None = None) -> None:
    """登记本次输出和执行快照；只有用户要求时才把变更存为重复流程。"""
    report = runner.report
    prepared_script_files: list[dict[str, Any]] | None = None
    out_profile: dict[str, Any] | None = None
    out_sheets = None
    reviewable = has_reviewable_output(report)
    if reviewable:
        script_files = [dict(item) for item in report.get("files", []) if item.get("path")]
        artifact_paths = {str(Path(item["path"]).resolve()) for item in report.get("artifacts", []) if item.get("path")}
        if script_files:
            prepared_script_files = await asyncio.to_thread(
                run_service.prepare_delivery_files,
                report["run_id"],
                script_files,
                customer_id=customer_id,
                conversation_id=conversation_id,
            )
        if out_path.is_file() and str(out_path.resolve()) not in artifact_paths:
            def _prep_main() -> tuple[Any, dict[str, Any]]:
                s = None
                if out_path.suffix.lower() != ".zip":
                    try:
                        s = file_service.read_file_sheets(out_path)
                    except Exception:
                        s = None
                return s, file_service.profile_file(out_path, sheets=s)
            out_sheets, out_profile = await asyncio.to_thread(_prep_main)
    with session_scope() as db:
        run = run_service.get_run(db, report["run_id"])
        runner.recipe.metadata["last_run"] = {"run_id": run.id, "status": report.get("status")}
        saved = None
        if save_recipe is True and runner.recipe_changed and report["status"] in {"success", "warning"} and not (run.validation or {}).get("recipe_deleted"):
            runner.recipe.metadata["version_note"] = note
            saved = recipe_service.recipe_brief(recipe_service.save_recipe(db, runner.recipe))
            report["recipe_version"] = saved["version"]
        metrics = None
        file_infos: list[dict[str, Any]] = []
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
                file_infos.append(file_service.file_dict(record))
            report["files"] = run_service.register_delivery_files(
                db, run, script_files, user_id=user_id, prepared=prepared_script_files,
                batch_label=runner.recipe.name if len(script_files) > 1 else None,
            )
            file_infos.extend(report["files"])
            report["files"] = file_infos
            metrics = run_service.metrics_of(runner.collect_outputs())
        run_service.finish_run(db, run.id, report, output_file_id=file_infos[-1]["file_id"] if file_infos else None, outputs_metrics=metrics)
        snapshot = runner.recipe.model_copy(deep=True)
        snapshot.metadata["last_run"] = {"run_id": run.id, "status": report.get("status")}
        snapshot.learned_from["input_bindings"] = {
            item["alias"]: {"file_id": item.get("file_id") or (item.get("source") or {}).get("file_id"),
                            "sheet": item.get("sheet")} for item in report.get("inputs", [])}
        run.validation = {**(run.validation or {}), "recipe_snapshot": snapshot.to_dict()}
    for file_info in file_infos:
        await job.emit({"type": "file", **{k: v for k, v in file_info.items() if k != "path"}, "run_id": report["run_id"]})
    if saved:
        await job.emit({"type": "recipe_saved", **saved, "flow": runner.recipe.flow()})
        customer_service.schedule_summary_refresh(runner.recipe.customer_id)
    await job.emit({"type": "done", "run_id": report["run_id"], "status": report["status"]})
