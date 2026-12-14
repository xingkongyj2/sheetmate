"""Agent 工具宿主：把数据库、文件、Recipe 存储能力提供给工具和工作流执行模块。

每个方法都开自己的短事务（session_scope），因为工具可能在后台线程里执行。
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from sheetmate.agent.memory.long_term.extraction import supported_memory_value, validate_memory_candidates
from sheetmate.db.session import session_scope
from sheetmate.db.models import Conversation, Customer, FileRecord, FileRecipe, Message, RecipeProfile, RecipeRecord, Run, User
from sheetmate.engine.workbooks.copies import FileCopies
from sheetmate.engine.workbooks.reader import ReadError
from sheetmate.engine.workbooks.builder import write_created_workbook
from sheetmate.engine.workbooks.verify import verify_created_workbook
from sheetmate.engine.tables.workspace import TableInfo, Workspace
from sheetmate.recipe.learning.matcher import Candidate, match_inputs
from sheetmate.recipe.definition.compiler import FileDependency, compile_from_workspace, with_workbook_export
from sheetmate.recipe.execution.runner import has_reviewable_output
from sheetmate.recipe.execution.pipeline import RunHandle
from sheetmate.recipe.definition.schema import Recipe
from sheetmate.services.files import service as file_service
from sheetmate.services.memory import long_term as memory_service
from sheetmate.services.workflows import service as recipe_service
from sheetmate.services.workflows import runs as run_service
from sheetmate.services.execution.workspace import AnalysisWorkspace
from sheetmate.core.errors import Conflict, Forbidden, NotFound, ServiceError
from sheetmate.core.storage import is_remote_ref, materialize_ref, ref_exists

logger = logging.getLogger(__name__)


class MemoryRememberResult(dict):
    """Structured memory write receipt; string compatibility keeps old tools readable."""

    def __str__(self) -> str:
        return str(self.get("scope_label") or "记忆")


class ConversationHost:
    """一次对话请求的宿主（也实现 PipelineHost 协议）。"""

    def __init__(self, *, user_id: int, conversation_id: str, customer_id: str | None, ws: Workspace,
                 recipe_id: str | None = None):
        self.user_id = user_id
        self.conversation_id = conversation_id
        self.customer_id = customer_id
        self.recipe_id = recipe_id
        self.ws = ws
        self.saved_recipes: list[dict[str, Any]] = []
        self.deleted_recipes: list[dict[str, Any]] = []
        self.save_recipe_requested = False
        self.recipe_edit: dict[str, Any] = {}
        self._edit_base_recipe: Recipe | None = None
        self._revision_versions: dict[str, int] = {}
        self.delete_recipe_ids: set[str] = set()
        self._last_recipe: Recipe | None = None
        self.analysis: AnalysisWorkspace | None = None
        self.files: FileCopies | None = None
        self.defer_delivery = False
        self.turn_candidate_ids: set[str] = set()
        self.purged_candidate_ids: set[str] = set()

    def record_turn_candidates(self, file_ids: list[str]) -> None:
        if not self.defer_delivery:
            return
        for fid in file_ids:
            if isinstance(fid, str) and fid:
                self.turn_candidate_ids.add(fid)

    def reclaim_overlapping_candidates(self, db: Any, incoming_names: list[str]) -> list[str]:
        """同一轮对话重试重新生成同名输出时，在登记新批次前清理被覆盖的旧候选，避免中间文件堆积。"""
        if not self.defer_delivery or not self.turn_candidate_ids or not incoming_names:
            return []
        purged = file_service.purge_superseded_turn_candidates(
            db,
            conversation_id=self.conversation_id,
            candidate_ids=self.turn_candidate_ids,
            incoming_names=incoming_names,
        )
        if purged:
            self.turn_candidate_ids.difference_update(purged)
            self.purged_candidate_ids.update(purged)
        return purged

    # ------------------------------------------------------------------
    # 文件
    # ------------------------------------------------------------------

    def inspect_conversation_history(self, *, message_id: int | None = None, query: str = "",
                                     role: str = "", offset: int = 0, limit: int | None = None) -> dict[str, Any]:
        """Recover source messages across summary cursors and earlier tasks."""
        from sheetmate.services.conversations.history import inspect_history

        with session_scope() as db:
            return inspect_history(db, user_id=self.user_id, conversation_id=self.conversation_id,
                                   message_id=message_id, query=query, role=role, offset=offset, limit=limit)

    def assert_live_context_scope(self) -> None:
        """Revalidate access before reading cached execution data or source code."""
        with session_scope() as db:
            self._assert_current_memory_scope(db)

    def resolve_execution_evidence(self, evidence_id: str) -> dict[str, Any] | None:
        """Fetch older exact evidence on demand, always within this conversation."""
        if not isinstance(evidence_id, str) or not evidence_id.startswith("ev_") or len(evidence_id) > 100:
            return None
        with session_scope() as db:
            self._assert_current_memory_scope(db)
            messages = db.scalars(select(Message).where(
                Message.conversation_id == self.conversation_id, Message.role == "assistant",
            ).order_by(Message.id.desc()).execution_options(yield_per=20))
            for message in messages:
                for event in message.events or []:
                    if (event.get("type") == "tool_result" and (event.get("evidence") or {}).get("id") == evidence_id
                            and isinstance(event.get("evidence_record"), dict)):
                        return event["evidence_record"]
        return None

    def persist_tool_result(self, *, tool_name: str, call_id: str, payload: dict[str, Any],
                            execution_id: str | None = None, branch_id: str | None = None) -> dict[str, Any]:
        from sheetmate.db.models import AgentExecution
        from sheetmate.services.execution.tool_results import save_tool_result

        with session_scope() as db:
            try:
                self._assert_current_memory_scope(db)
            except ServiceError as exc:
                raise Forbidden(exc.message) from exc
            if execution_id is None and getattr(self, "request_message_id", None) is not None:
                execution_id = db.scalar(select(AgentExecution.id).where(
                    AgentExecution.conversation_id == self.conversation_id,
                    AgentExecution.request_message_id == self.request_message_id,
                    AgentExecution.user_id == self.user_id,
                ))
            return save_tool_result(db, user_id=self.user_id, conversation_id=self.conversation_id,
                                    tool_name=tool_name, call_id=call_id, payload=payload,
                                    execution_id=execution_id, branch_id=branch_id,
                                    expected_customer_id=self.customer_id)

    def read_tool_result(self, result_id: str, *, section: str = "text", offset: int = 0,
                         limit: int = 4000, branch_id: str | None = None) -> dict[str, Any]:
        from sheetmate.services.execution.tool_results import read_tool_result

        with session_scope() as db:
            self._assert_current_memory_scope(db)
            return read_tool_result(db, user_id=self.user_id, conversation_id=self.conversation_id,
                                    result_id=result_id, section=section, offset=offset, limit=limit,
                                    branch_id=branch_id, expected_customer_id=self.customer_id)

    def resolve_tool_result_events(self, result_id: str, *, branch_id: str | None = None) -> list[dict[str, Any]]:
        from sheetmate.services.execution.tool_results import resolve_tool_result_events

        with session_scope() as db:
            self._assert_current_memory_scope(db)
            return resolve_tool_result_events(db, user_id=self.user_id, conversation_id=self.conversation_id,
                                               result_id=result_id, branch_id=branch_id,
                                               expected_customer_id=self.customer_id)

    def list_files(self) -> list[dict[str, Any]]:
        loaded: dict[str, list[str]] = {}
        for t in self.ws.list_tables():
            if t.file_id:
                loaded.setdefault(t.file_id, []).append(t.name)
        with session_scope() as db:
            records = file_service.list_files(db, customer_id=self.customer_id, conversation_id=self.conversation_id,
                                              kinds=("input", "expected", "output"))
            run_ids = list({r.run_id for r in records if r.run_id})
            script_runs = (
                set(db.scalars(select(run_service.Run.id).where(
                    run_service.Run.id.in_(run_ids), run_service.Run.kind == "script",
                )).all())
                if run_ids else set()
            )
            result = []
            for r in records:
                item = file_service.file_dict(r)
                if r.run_id and r.run_id in script_runs:
                    item["script_run_id"] = r.run_id
                item["tables"] = loaded.get(r.id, [])
                item["scope_label"] = "本会话" if (r.conversation_id == self.conversation_id
                                                   or r.customer_id != self.customer_id) else "客户资料"
                result.append(item)
            return result

    def file_path(self, file_id: str) -> Path | None:
        """供分析工具修改的临时副本；Recipe 模板使用 original_file_path。"""
        path = self.original_file_path(file_id)
        if path is None:
            return None
        if self.analysis:
            return self.analysis.file_copy(path)
        return self.files.file_copy(path) if self.files else path

    def original_file_path(self, file_id: str) -> Path | None:
        """仅供内部 Recipe 定位原件，由执行器复制后读取和写出。"""
        with session_scope() as db:
            try:
                record = file_service.get_file(db, file_id)
                if not file_service.can_access_in_conversation(
                    db, record, conversation_id=self.conversation_id, customer_id=self.customer_id,
                ):
                    return None
                file_service.retain_for_conversation(db, record, self.conversation_id)
                stored_ref = record.stored_path
                file_id = record.id
            except NotFound:
                return None
        source = materialize_ref(stored_ref)
        # AI 能间接碰到原文件的地方（脚本、流程在原文件上改写保留格式）拿到的是令牌版副本；结果文件登记时令牌会换回真实值
        from sheetmate.services.privacy.masked_files import masked_path

        return masked_path(file_id, source)

    def refresh_stale_files(self) -> list[str]:
        """工作区里的表和文件现在的内容对不上（文件被改了：客户文件页里替换、脱敏设置改了原文件……）：
        以文件现在的内容为准，从文件重新载入这些表。返回重新载入的文件。"""
        from sheetmate.services.memory.table_profiles import FILE_VERSION_KEY, stored_content_digest

        candidates: dict[str, tuple[str, str]] = {}
        for info in self.ws.list_tables():
            if info.source == "uploaded" and info.file_id and info.file_version and info.file_id not in candidates:
                candidates[info.file_id] = (info.name, info.file_version)
        if not candidates:
            return []
        records: dict[str, tuple[str, dict[str, Any] | None]] = {}
        with session_scope() as db:
            for record in db.scalars(select(FileRecord).where(FileRecord.id.in_(list(candidates)))).all():
                previous = (record.profile or {}).get(FILE_VERSION_KEY)
                records[record.id] = (record.stored_path, previous if isinstance(previous, dict) else None)
        stale: dict[str, str] = {}
        for file_id, (name, expected_version) in candidates.items():
            entry = records.get(file_id)
            if entry is None:
                continue
            stored_ref, previous = entry
            if is_remote_ref(stored_ref) and isinstance(previous, dict) and previous.get("sha256"):
                if str(previous["sha256"]) != expected_version:
                    stale[file_id] = name
                continue
            if ref_exists(stored_ref) and stored_content_digest(stored_ref, previous=previous) != expected_version:
                stale[file_id] = name
        refreshed = []
        for file_id, name in stale.items():
            try:
                self.load_file(file_id)
                refreshed.append(file_id)
            except Exception:
                logger.exception("文件 %s 已经变了，重新载入表「%s」失败，继续使用旧表", file_id, name)
        return refreshed

    def load_file(self, file_id: str) -> list[TableInfo]:
        with session_scope() as db:
            record = file_service.get_file(db, file_id)
            if not file_service.can_access_in_conversation(
                db, record, conversation_id=self.conversation_id, customer_id=self.customer_id,
            ):
                raise ServiceError("这个文件不属于当前客户或会话")
            file_service.retain_for_conversation(db, record, self.conversation_id)
            if self.customer_id and self.recipe_id:
                file_service.retain_for_recipe(db, record, self.customer_id, self.recipe_id)
            source = materialize_ref(record.stored_path)
            path = self.analysis.file_copy(source) if self.analysis else (self.files.file_copy(source) if self.files else None)
            loaded = file_service.load_into_workspace(self.ws, record, path=path, protect=True)
            is_output = record.kind == "output"
        if is_output:
            dependency = self.file_dependency(file_id)
            if dependency.recipe is not None and dependency.ref:
                recipe = dependency.recipe.model_copy(deep=True)
                namespace = dependency.ref.partition("/")[0]
                producer = next((step for step in recipe.steps if step.output == namespace), None)
                if producer is not None:
                    bindings = dict(producer.params.get("file_tables") or {})
                    for info in loaded:
                        bindings[info.name] = {"ref": dependency.ref, "sheet": info.sheet, "header": info.header}
                    producer.params["file_tables"] = bindings
                    for info in loaded:
                        self.ws.update_meta(info.name, source="computed", role="result",
                                            step={"recipe_snapshot": recipe.to_dict(), "table_ref": info.name,
                                                  "run_id": (recipe.metadata.get("last_run") or {}).get("run_id")})
        return [self.ws.require(info.name) for info in loaded]

    def export_excel(self, sheets: list[tuple[str, str]], filename: str) -> dict[str, Any]:
        for table, _ in sheets:
            self.ws.require(table)
        name = file_service.safe_filename(filename)
        if not name.lower().endswith(".xlsx"):
            name += ".xlsx"
        snapshot = None
        try:
            with session_scope() as db:
                library = recipe_service.library_for(db, self.customer_id)
            snapshot = compile_from_workspace(self.ws, [table for table, _ in sheets], library,
                                              name=f"导出 {name}", customer_id=self.customer_id,
                                              conversation_id=self.conversation_id, field_mapping=self.field_mapping(),
                                              file_resolver=self.file_dependency)
            for spec, (_, sheet) in zip(snapshot.output_spec, sheets):
                spec.name = sheet
        except ValueError:
            # 临时查询仍可导出；没有执行血缘的结果不能冒充完整流程。
            pass
        with session_scope() as db:
            run = run_service.create_run(db, kind="analysis", user_id=self.user_id, customer_id=self.customer_id,
                                         conversation_id=self.conversation_id, request_text=f"导出 {name}")
            path = run_service.output_path(run, name)
            written = file_service.export_tables(self.ws, sheets, path)
            self.reclaim_overlapping_candidates(db, [name])
            record = file_service.register_output(db, path=path, filename=name, customer_id=self.customer_id,
                                                  conversation_id=self.conversation_id, run_id=run.id, user_id=self.user_id,
                                                  delivery_status="candidate" if self.defer_delivery else "final")
            self.record_turn_candidates([record.id])
            run.status = "success"
            run.output_file_id = record.id
            run.finished_at = datetime.now()
            if snapshot is not None:
                snapshot.metadata["last_run"] = {"run_id": run.id, "status": "success"}
                run.recipe_id, run.recipe_version = snapshot.id, snapshot.version
                run.validation = {"recipe_snapshot": snapshot.to_dict(), "plain_export": True}
                self._last_recipe = snapshot
            return {**file_service.file_dict(record), "sheets_written": written}

    def file_dependency(self, file_id: str) -> FileDependency:
        """保留有输入的处理链；从零生成的文件作为后续处理的可替换输入。"""
        with session_scope() as db:
            record = file_service.get_file(db, file_id)
            if not file_service.can_access_in_conversation(
                db, record, conversation_id=self.conversation_id, customer_id=self.customer_id,
            ):
                raise ServiceError("这个文件不属于当前客户或会话")
            file_service.retain_for_conversation(db, record, self.conversation_id)
            dependency = FileDependency(record.id, record.filename)
            run = db.get(Run, record.run_id) if record.run_id else None
            snapshot = (run.validation or {}).get("recipe_snapshot") if run else None
            if not isinstance(snapshot, dict):
                if run is not None and run.kind == "script":
                    legacy_run_id = run.id
                elif record.kind == "output":
                    raise ServiceError("这个结果文件缺少生成步骤，不能将历史输出当作原始输入保存流程")
                else:
                    return dependency
            else:
                legacy_run_id = None
            if legacy_run_id is None:
                recipe = Recipe.model_validate(snapshot)
                if not recipe.inputs:
                    # 样例或模板的生成过程不属于后续文件处理流程；重放时应读取新文件，
                    # 而不是重新执行字面量造数、固定使用上次样例。
                    if run.status not in {"success", "warning"}:
                        raise ServiceError("这个文件的生成记录未成功，不能作为重复流程的输入")
                    dependency.replaceable_source = True
                    return dependency
                validation = run.validation or {}
                outputs = [*validation.get("outputs", []), *validation.get("files", [])]
                match = next((item for item in outputs if item.get("file_id") == file_id and item.get("ref")), None)
                if match:
                    dependency.recipe, dependency.ref = recipe, str(match["ref"])
                else:
                    dependency.recipe, dependency.ref = with_workbook_export(recipe, record.filename, plain=bool(validation.get("plain_export")))
                return dependency
        from sheetmate.services.workflows.capture import capture_legacy_script

        capture_legacy_script(self, legacy_run_id)
        return self.file_dependency(file_id)

    def executed_recipe(self, run_id: str) -> Recipe | None:
        with session_scope() as db:
            run = run_service.get_run(db, run_id)
            if run.conversation_id != self.conversation_id:
                raise ServiceError("这次执行不属于当前会话")
            if (run.validation or {}).get("recipe_deleted"):
                raise ServiceError("这个流程已删除")
            snapshot = (run.validation or {}).get("recipe_snapshot")
            if (run.validation or {}).get("workflow_save_error"):
                raise ServiceError(f"本次处理的依赖记录不完整：{run.validation['workflow_save_error']}")
            if isinstance(snapshot, dict):
                return Recipe.model_validate(snapshot)
            legacy = run.kind == "script"
        if legacy:
            from sheetmate.services.workflows.capture import capture_legacy_script

            return capture_legacy_script(self, run_id)
        return None

    def create_workbook(self, spec: dict[str, Any], filename: str) -> dict[str, Any]:
        from sheetmate.agent.tools.workbooks.skill import prepare_workbook_spec

        request = dict(spec)
        base_id = request.pop("base_file_id", None)
        saved = self.created_workbook_spec(str(base_id)) if base_id is not None else None
        prepare_notes: list[str] = []
        prepared = prepare_workbook_spec(self.ws, request, base=saved["spec"] if saved else None, notes=prepare_notes)
        name = file_service.safe_filename(filename)
        if not name.lower().endswith(".xlsx"):
            name += ".xlsx"
        path: Path | None = None
        written_output = False
        tables: list[TableInfo] = []
        try:
            with session_scope() as db:
                run = run_service.create_run(db, kind="create", user_id=self.user_id, customer_id=self.customer_id,
                                             conversation_id=self.conversation_id, request_text=f"新建 {name}")
                path = run_service.output_path(run, name)
                written = write_created_workbook(path, prepared)
                written_output = True
                mismatches = verify_created_workbook(path, prepared)  # 回读实际文件，与声明逐项比对
                if mismatches:
                    raise ValueError("生成的文件与声明不一致，已放弃交付：" + "；".join(mismatches))
                try:  # 登记画像和载入工作区共用这一次解析；空白工作簿读不出数据时各自按原逻辑处理
                    parsed = file_service.read_file_sheets(path)
                except ReadError:
                    parsed = None
                self.reclaim_overlapping_candidates(db, [name])
                record = file_service.register_output(db, path=path, filename=name, customer_id=self.customer_id,
                                                      conversation_id=self.conversation_id, run_id=run.id, user_id=self.user_id,
                                                      delivery_status="candidate" if self.defer_delivery else "final",
                                                      sheets=parsed)
                self.record_turn_candidates([record.id])
                warnings: list[str] = list(prepare_notes)
                try:
                    tables = file_service.load_into_workspace(self.ws, record, sheets=parsed, protect=True)
                    for table in tables:
                        self.ws.update_meta(table.name, created_by="create_workbook")
                except ReadError:
                    tables = []
                    warnings.append("空白工作簿已生成；尚无可供分析的数据表。")
                run.status = "success"
                run.output_file_id = record.id
                run.tool_sequence = "create_workbook"
                run.steps = [{"tool": "create_workbook", "label": f"新建 {name}", "ok": True,
                              "params": {"filename": name, **spec}, "workbook_spec": prepared.model_dump(mode="json"),
                              "summary": f"新建 {len(written)} 个工作表"}]
                run.summary = f"已新建「{name}」，包含 {len(written)} 个工作表。"
                run.finished_at = datetime.now().replace(microsecond=0)
                result = {**file_service.file_dict(record), "sheets_written": written,
                          "table_names": [table.name for table in tables], "warnings": warnings}
            return result
        except Exception:
            for table in tables:
                self.ws.drop(table.name)
            if written_output and path is not None:
                path.unlink(missing_ok=True)
            raise

    def created_workbook_spec(self, file_id: str) -> dict[str, Any]:
        """仅访问当前会话或已授权客户的建表快照，不把任意上传件当作建表模板。"""
        with session_scope() as db:
            record = file_service.get_file(db, file_id)
            if not file_service.can_access_in_conversation(
                db, record, conversation_id=self.conversation_id, customer_id=self.customer_id,
            ):
                raise ServiceError("这个文件不属于当前客户或会话")
            file_service.retain_for_conversation(db, record, self.conversation_id)
            run = db.get(run_service.Run, record.run_id) if record.run_id else None
            if record.kind != "output" or run is None or run.kind != "create" or run.output_file_id != record.id:
                raise ServiceError("这个文件没有本建表技能保存的布局，请读取资料后新建，或用修改流程处理已有表")
            saved = next((step["workbook_spec"] for step in run.steps or [] if isinstance(step.get("workbook_spec"), dict)), None)
            if saved is None:
                raise ServiceError("未找到这份建表文件的布局快照")
            return {"file": file_service.file_dict(record), "spec": saved}

    # ------------------------------------------------------------------
    # Python 脚本
    # ------------------------------------------------------------------

    def run_python_script(self, *, code: str, description: str, input_tables: list[str], input_files: dict[str, str], cancel_event: Any,
                          title: str = "", script_id: str | None = None) -> dict[str, Any]:
        from sheetmate.services.scripts.execution import execute_for_conversation

        return execute_for_conversation(self, code=code, description=description, input_tables=input_tables,
                                        input_files=input_files, cancel_event=cancel_event, title=title, script_id=script_id)

    def inspect_python_script(self, run_id: str) -> dict[str, Any]:
        from sheetmate.services.scripts.execution import inspect_for_conversation

        self.assert_live_context_scope()
        return inspect_for_conversation(self, run_id)

    # ------------------------------------------------------------------
    # Recipe
    # ------------------------------------------------------------------

    def list_recipes(self) -> list[dict[str, Any]]:
        with session_scope() as db:
            records = recipe_service.latest_records(db, customer_id=self.customer_id) if self.customer_id else []
            records += [r for r in recipe_service.latest_records(db, conversation_id=self.conversation_id)
                        if r.recipe_id not in {x.recipe_id for x in records}]
            for record in records:
                if record.customer_id:
                    recipe_service.ensure_profile(db, record)
            briefs = [recipe_service.recipe_brief(r) for r in records]
            recipes = [recipe_service.record_to_recipe(r) for r in records]
            mappings = [memory_service.field_mapping_for(db, r.customer_id, recipe_id=r.recipe_id) for r in records]
        candidates = [Candidate(key=t.name, columns=t.column_names, filename=t.filename, sheet=t.sheet)
                      for t in self.ws.list_tables() if t.source == "uploaded" and t.role == "input"]
        for brief, recipe, mapping in zip(briefs, recipes, mappings):
            if candidates and recipe.inputs:
                hits = match_inputs(recipe, candidates, mapping)
                if len(hits) == len(recipe.inputs):
                    brief["match"] = "；".join(f"{alias}←{hit['key']}" for alias, hit in hits.items())
        return briefs

    def get_recipe(self, recipe_id: str) -> Recipe | None:
        if self._edit_base_recipe is not None and self._edit_base_recipe.id == recipe_id:
            return self._edit_base_recipe.model_copy(deep=True)
        pending = self._recent_recipe(recipe_id)
        with session_scope() as db:
            try:
                record = recipe_service.get_record(db, recipe_id)
                if record.conversation_id != self.conversation_id and not (self.customer_id and record.customer_id == self.customer_id):
                    return pending
                if record.customer_id:
                    recipe_service.ensure_profile(db, record)
                recipe = recipe_service.get_recipe(db, recipe_id)
                self._revision_versions.setdefault(recipe_id, recipe.version)
            except NotFound:
                self._revision_versions.setdefault(recipe_id, 0)
                return pending
        if recipe.customer_id and recipe.customer_id != self.customer_id and recipe.learned_from.get("conversation_id") != self.conversation_id:
            return None
        if pending is not None and pending.version >= recipe.version:
            from sheetmate.services.workflows.editing import assert_pending_base
            assert_pending_base(pending, recipe)
        return pending if pending is not None and pending.version >= recipe.version else recipe

    def is_recipe_persisted(self, recipe: Recipe) -> bool:
        """A run snapshot or a matching version number alone is not a saved definition."""
        with session_scope() as db:
            record = db.scalars(select(RecipeRecord).where(
                RecipeRecord.recipe_id == recipe.id, RecipeRecord.version == recipe.version,
            )).first()
            if record is None or (record.conversation_id != self.conversation_id and
                                  not (self.customer_id and record.customer_id == self.customer_id)):
                return False
            return recipe_service._definition(recipe_service.record_to_recipe(record)) == recipe_service._definition(recipe)

    def recipe_saved_version(self, recipe_id: str) -> int:
        if self.recipe_edit.get("recipe_id") == recipe_id:
            return self.recipe_edit["saved_version"]
        if recipe_id not in self._revision_versions:
            with session_scope() as db:
                self._assert_current_memory_scope(db)
                try:
                    self._revision_versions[recipe_id] = recipe_service.get_record(db, recipe_id).version
                except NotFound:
                    self._revision_versions[recipe_id] = 0
        return self._revision_versions[recipe_id]

    def prune_recipe_results(self, recipe_id: str, keep_names: set[str]) -> None:
        with session_scope() as db:
            self._assert_current_memory_scope(db)
        if recipe_id != self.recipe_id:
            raise ServiceError("只能更新当前流程的结果表。")
        workspace = self.analysis.source if self.analysis is not None else self.ws
        for table in workspace.list_tables():
            if table.role == "result" and table.created_by == f"recipe:{recipe_id}" and table.name not in keep_names:
                workspace.drop(table.name)

    def latest_conversation_recipe(self) -> Recipe | None:
        if self.recipe_id:
            selected = self.get_recipe(self.recipe_id)
            if selected is not None:
                return selected
        recent = self._recent_recipe()
        if recent is not None:
            return self.get_recipe(recent.id)
        with session_scope() as db:
            records = recipe_service.latest_records(db, conversation_id=self.conversation_id)
            return recipe_service.record_to_recipe(records[0]) if records else None

    def _recent_recipe(self, recipe_id: str | None = None) -> Recipe | None:
        if self._last_recipe is not None and (recipe_id is None or self._last_recipe.id == recipe_id):
            last_run_id = (self._last_recipe.metadata.get("last_run") or {}).get("run_id")
            with session_scope() as db:
                last_run = db.get(Run, last_run_id) if last_run_id else None
                deleted = last_run is not None and (last_run.validation or {}).get("recipe_deleted")
            if not deleted:
                return self._last_recipe.model_copy(deep=True)
            self._last_recipe = None
        # 执行快照只供本会话追问；不会进入客户的可重复流程目录。
        legacy_run_id = None
        with session_scope() as db:
            query = select(Run).where(Run.conversation_id == self.conversation_id,
                                      Run.kind.in_(("modify", "replay", "script", "analysis")),
                                      Run.status.in_(("success", "warning"))).order_by(Run.finished_at.desc(), Run.created_at.desc())
            if recipe_id is not None:
                query = query.where(Run.recipe_id == recipe_id)
            for run in db.scalars(query):
                if (run.validation or {}).get("recipe_deleted") or (run.validation or {}).get("revision_save_conflict"):
                    continue
                if (run.validation or {}).get("workflow_save_error"):
                    raise ServiceError(f"最近一次处理的依赖记录不完整：{run.validation['workflow_save_error']}。请指定要保存的运行记录。")
                snapshot = (run.validation or {}).get("recipe_snapshot")
                if isinstance(snapshot, dict):
                    return Recipe.model_validate(snapshot)
                if run.kind == "script":
                    legacy_run_id = run.id
                    break
        if legacy_run_id:
            from sheetmate.services.workflows.capture import capture_legacy_script

            return capture_legacy_script(self, legacy_run_id)
        return None

    def store_recipe(self, recipe: Recipe, *, note: str = "") -> dict[str, Any]:
        try:
            return self._store_recipe(recipe, note=note)
        except Conflict as exc:
            run_id = (recipe.metadata.get("last_run") or {}).get("run_id")
            if run_id:
                with session_scope() as db:
                    run = db.get(Run, run_id)
                    if run is not None and run.conversation_id == self.conversation_id and run.recipe_id == recipe.id:
                        run.validation = {**(run.validation or {}), "revision_save_conflict": str(exc)}
                if self._last_recipe is not None and (self._last_recipe.metadata.get("last_run") or {}).get("run_id") == run_id:
                    self._last_recipe = None
            raise

    def _store_recipe(self, recipe: Recipe, *, note: str = "") -> dict[str, Any]:
        if self.save_recipe_requested is not True:
            raise ServiceError("用户没有要求保存重复流程，本次只执行处理。")
        if self.recipe_edit and recipe.id != self.recipe_edit["recipe_id"]:
            raise ServiceError("本次对话选中了其他流程，只能保存所选流程的修订。")
        if note:
            recipe.metadata["version_note"] = note
        recipe.customer_id = recipe.customer_id or self.customer_id
        with session_scope() as db:
            # SQLite has no SELECT FOR UPDATE; acquire its writer lock before
            # checking the version and keep that check in the save transaction.
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            self._assert_current_memory_scope(db)
            if recipe.customer_id != self.customer_id:
                raise Forbidden("不能把流程保存到其他客户。")
            previous = db.scalars(select(RecipeRecord).where(RecipeRecord.recipe_id == recipe.id)
                                  .order_by(RecipeRecord.version.desc()).limit(1)).first()
            if previous is not None and (previous.customer_id != self.customer_id or
                    (not self.customer_id and previous.conversation_id != self.conversation_id)):
                raise Forbidden("这个流程不属于当前客户或会话。")
            base_version = recipe.metadata.get("revision_base_version")
            if base_version is not None:
                edit = self.recipe_edit if self.recipe_edit.get("recipe_id") == recipe.id else {}
                expected = edit.get("saved_version", recipe.metadata.get("revision_saved_version",
                                    self._revision_versions.get(recipe.id, base_version)))
                current_version = previous.version if previous is not None else 0
                if current_version != expected:
                    # Recovery may repeat the already committed save after a
                    # disconnect. Only that exact run/definition is idempotent.
                    prior = recipe_service.record_to_recipe(previous) if previous is not None else None
                    same_run = prior is not None and prior.metadata.get("last_run") == recipe.metadata.get("last_run")
                    if not (same_run and recipe_service._definition(prior) == recipe_service._definition(recipe)
                            and prior.learned_from.get("input_bindings") == recipe.learned_from.get("input_bindings")):
                        raise Conflict(f"流程已更新到 v{current_version}，本次修改未覆盖新版本，请刷新后重试。")
            if recipe.customer_id and db.get(Customer, recipe.customer_id) is None:
                conversation = db.get(Conversation, self.conversation_id)
                recipe.customer_id = conversation.customer_id if conversation else None
            last_run_id = (recipe.metadata.get("last_run") or {}).get("run_id")
            last_run = db.get(Run, last_run_id) if last_run_id else None
            if last_run is not None and (last_run.validation or {}).get("recipe_deleted"):
                raise ServiceError("这个流程已删除，不能从历史快照重新保存。")
            if last_run is not None and last_run.status not in {"success", "warning"}:
                raise ServiceError("本次执行未完成，尚不能保存流程。")
            if base_version is not None and (last_run is None or last_run.conversation_id != self.conversation_id
                                            or last_run.recipe_id != recipe.id):
                raise ServiceError("修改后的流程尚未完整重跑，不能保存。")
            if base_version is not None:
                snapshot = (last_run.validation or {}).get("recipe_snapshot")
                executed = Recipe.model_validate(snapshot) if isinstance(snapshot, dict) else None
                if (executed is None or recipe_service._definition(executed) != recipe_service._definition(recipe)
                        or executed.learned_from.get("input_bindings") != recipe.learned_from.get("input_bindings")):
                    raise ServiceError("待保存的修改与本次实际执行的流程不一致，请重新跑完整流程后保存。")
            original_id = recipe.id
            record = recipe_service.save_recipe_if_changed(db, recipe, conversation_id=self.conversation_id)
            saved_version = record.version
            if base_version is not None and self.customer_id and last_run is not None:
                self._sync_revision_files(db, recipe, previous, last_run)
            brief = recipe_service.recipe_brief(record)
            if last_run is not None and last_run.conversation_id == self.conversation_id and last_run.recipe_id == original_id:
                last_run.recipe_id = recipe.id
                last_run.recipe_version = recipe.version
                last_run.validation = {**(last_run.validation or {}), "recipe_snapshot": recipe.to_dict()}
        # The saved version is the baseline for the next revision in this
        # conversation. Leaving the version recorded at first read makes every
        # later revise_recipe look like a concurrent update, whatever
        # base_version it passes (cv_c87018e412).
        for saved_id in {original_id, recipe.id}:
            self._revision_versions[saved_id] = saved_version
        if self.recipe_edit.get("recipe_id") in {original_id, recipe.id}:
            self.recipe_edit["saved_version"] = saved_version
        self.activate_recipe(recipe)
        self._edit_base_recipe = None
        self._last_recipe = recipe.model_copy(deep=True)
        self.saved_recipes = [item for item in self.saved_recipes if item["recipe_id"] != brief["recipe_id"]]
        self.saved_recipes.append(brief)
        return brief

    def _sync_revision_files(self, db, recipe: Recipe, previous: RecipeRecord | None, run: Run) -> None:
        """Change this workflow's active references, preserving source/history files."""
        def file_ids(bindings: dict[str, Any]) -> set[str]:
            return {value if isinstance(value, str) else value.get("file_id")
                    for value in bindings.values() if isinstance(value, (str, dict))} - {None, ""}

        current_inputs = file_ids(recipe.learned_from.get("input_bindings", {}))
        old_inputs = file_ids(((previous.body or {}).get("learned_from", {}).get("input_bindings", {})) if previous else {})
        old_runs = list(db.scalars(select(Run).where(Run.recipe_id == recipe.id, Run.customer_id == self.customer_id,
                                                     Run.id != run.id)))
        old_outputs = {item.output_file_id for item in old_runs if item.output_file_id}
        if old_runs:
            old_outputs.update(db.scalars(select(FileRecord.id).where(
                FileRecord.run_id.in_([item.id for item in old_runs]), FileRecord.kind == "output")))
        current_outputs = {item.get("file_id") for item in (run.validation or {}).get("files", []) if item.get("file_id")}
        if run.output_file_id:
            current_outputs.add(run.output_file_id)
        for file_id in (old_inputs - current_inputs) | (old_outputs - current_outputs):
            link = db.get(FileRecipe, (file_id, recipe.id))
            if link is None:
                db.add(FileRecipe(file_id=file_id, recipe_id=recipe.id, customer_id=self.customer_id, excluded=True))
            else:
                link.excluded = True
        for file_id in current_inputs | current_outputs:
            record = db.get(FileRecord, file_id)
            if record is not None:
                file_service.retain_for_recipe(db, record, self.customer_id, recipe.id)

    def request_recipe_deletion(self, recipe_ids: list[str]) -> dict[str, Any]:
        from sheetmate.services.workflows.deletion import prepare_confirmation

        with session_scope() as db:
            user = db.get(User, self.user_id)
            if user is None:
                raise ServiceError("当前用户不存在")
            return prepare_confirmation(db, user, self.conversation_id, recipe_ids)

    def delete_recipe(self, recipe_id: str) -> dict[str, Any]:
        return self.delete_recipes_confirmed([recipe_id])[0]

    def delete_recipes_confirmed(self, recipe_ids: list[str]) -> list[dict[str, Any]]:
        targets = list(dict.fromkeys(recipe_ids))
        if not targets:
            return []
        if not set(targets) <= self.delete_recipe_ids:
            raise ServiceError("请先确认要删除的流程清单，确认后即可执行。")
        with session_scope() as db:
            user = db.get(User, self.user_id)
            if user is None:
                raise ServiceError("当前用户不存在")
            for recipe_id in targets:
                record = recipe_service.get_record(db, recipe_id)
                if record.conversation_id != self.conversation_id and not (self.customer_id and record.customer_id == self.customer_id):
                    raise ServiceError("这个流程不属于当前客户或会话")
            deleted = [recipe_service.delete_recipe(db, recipe_id, user=user) for recipe_id in targets]
        if self._last_recipe is not None and self._last_recipe.id in targets:
            self._last_recipe = None
        self.saved_recipes[:] = [recipe for recipe in self.saved_recipes if recipe["recipe_id"] not in targets]
        self.delete_recipe_ids.difference_update(targets)
        self.deleted_recipes.extend(deleted)
        return deleted

    # ---- PipelineHost ----

    def pipeline_host(self) -> ConversationHost:
        return self

    def activate_recipe(self, recipe: Recipe) -> None:
        """执行和修订沿用目标流程的资料，避免跨流程读写记忆。"""
        if self.recipe_edit and recipe.id != self.recipe_edit["recipe_id"]:
            raise ServiceError("请在本次选中的流程上修改，不能切换到其他流程执行。")
        with session_scope() as db:
            self._assert_current_memory_scope(db)
            conversation = db.get(Conversation, self.conversation_id)
            if conversation is not None:
                conversation.recipe_id = recipe.id
        self.recipe_id = recipe.id

    def open_run(self, kind: str, recipe: Recipe, request_text: str = "") -> RunHandle:
        self.activate_recipe(recipe)
        input_files = [t.file_id for t in self.ws.list_tables() if t.file_id and t.role == "input"]
        with session_scope() as db:
            run = run_service.create_run(db, kind=kind, user_id=self.user_id, customer_id=self.customer_id,
                                         conversation_id=self.conversation_id, recipe_id=recipe.id, recipe_version=recipe.version,
                                         request_text=request_text, input_file_ids=list(dict.fromkeys(input_files)))
            if kind == "replay":
                # 聊天里发起的重复执行同样只把输入/输出留在流程内部，不进客户与聊天的文件 Tab。
                run.validation = {**(run.validation or {}), "scope": file_service.RUN_SCOPE}
            filename = file_service.safe_filename(f"{recipe.name}_结果.xlsx")
            path = run_service.output_path(run, filename)
        return RunHandle(run_id=run.id, ws=run_service.run_workspaces.get(run.id), output_path=path)

    def finish_run(self, handle: RunHandle, recipe: Recipe, report: dict[str, Any], *,
                   verification: dict[str, Any] | None = None, diff: dict[str, Any] | None = None,
                   register_output: bool = True) -> dict[str, Any] | None:
        with session_scope() as db:
            record: FileRecord | None = None
            delivered: list[dict[str, Any]] = []
            metrics = None
            if register_output and has_reviewable_output(report):
                run = db.get(Run, handle.run_id)
                assert run is not None
                artifacts = [dict(item) for item in report.get("files", [])]
                paths = {str(item["path"]) for item in report.get("artifacts", [])}
                paths.update(str(item["path"]) for item in artifacts)
                if handle.output_path.exists() and str(handle.output_path) not in paths:
                    suffix = ("_结果" if report.get("status") in {"success", "warning"} else "_结果_未通过校验") + handle.output_path.suffix
                    artifacts.append({"path": str(handle.output_path), "name": f"{recipe.name}{suffix}"})
                parsed: dict[str, list[Any]] = {}
                incoming_names = [str(item.get("name") or Path(item["path"]).name) for item in artifacts if item.get("path")]
                self.reclaim_overlapping_candidates(db, incoming_names)
                delivered = run_service.register_delivery_files(db, run, artifacts, user_id=self.user_id,
                    delivery_status="candidate" if self.defer_delivery else "final", sheet_cache=parsed,
                    batch_label=recipe.name if len(artifacts) > 1 else None)
                self.record_turn_candidates([item["file_id"] for item in delivered if item.get("file_id")])
                if delivered:
                    record = db.get(FileRecord, delivered[-1]["file_id"])
                for artifact in artifacts:
                    path = Path(artifact["path"])
                    try:
                        sheets = parsed.get(str(path))
                        if sheets is None:
                            from sheetmate.engine.workbooks.reader import read_workbook

                            sheets = read_workbook(path)
                        # 多文件交付时合并各文件的指标，而不是只保留最后一个文件的统计。
                        metrics = {**(metrics or {}), **run_service.metrics_of({s.name: s.df for s in sheets})}
                    except Exception:
                        logger.warning("无法统计交付文件 %s 的指标", path.name, exc_info=True)
            persisted_report = {**report, "files": delivered} if register_output else report
            run_service.finish_run(db, handle.run_id, persisted_report, verification=verification,
                                   output_file_id=record.id if record else None, diff=diff, outputs_metrics=metrics)
            snapshot = recipe.model_copy(deep=True)
            snapshot.metadata["last_run"] = {"run_id": handle.run_id, "status": report.get("status")}
            snapshot.metadata["verification"] = verification
            snapshot.learned_from["input_bindings"] = {
                item["alias"]: {"file_id": item.get("file_id") or (item.get("source") or {}).get("file_id"),
                                "sheet": item.get("sheet")} for item in report.get("inputs", [])}
            run = db.get(Run, handle.run_id)
            assert run is not None
            actual_inputs = [i.get("file_id") or (i.get("source") or {}).get("file_id") for i in report.get("inputs", [])]
            run.input_file_ids = list(dict.fromkeys(fid for fid in actual_inputs if fid))
            if run.kind == "replay" and self.conversation_id and run.input_file_ids:
                # 聊天里当轮专为重跑流程上传的新输入文件，标记为 run_input 留在流程运行记录内，不污染客户/聊天的文件 Tab。
                baseline_bindings = (recipe.learned_from or {}).get("input_bindings", {})
                baseline_ids = {
                    str(v if isinstance(v, str) else v.get("file_id"))
                    for v in (baseline_bindings.values() if isinstance(baseline_bindings, dict) else [])
                    if (isinstance(v, str) and v) or (isinstance(v, dict) and v.get("file_id"))
                }
                latest_user = db.scalars(
                    select(Message).where(Message.conversation_id == self.conversation_id, Message.role == "user")
                    .order_by(Message.id.desc()).limit(1)
                ).first()
                turn_attachments = set((latest_user.meta or {}).get("attachments", []) if latest_user else [])
                for fid in set(run.input_file_ids) & turn_attachments - baseline_ids:
                    input_rec = db.get(FileRecord, fid)
                    if input_rec is not None:
                        input_rec.profile = {**(input_rec.profile or {}), "run_input": True}
                        if recipe.id:
                            link = db.get(FileRecipe, (fid, recipe.id))
                            if link is not None:
                                db.delete(link)
            run.validation = {**(run.validation or {}), "recipe_snapshot": snapshot.to_dict(), "files": delivered}
            if register_output:
                if run.kind != "replay":
                    recipe.learned_from["input_bindings"] = dict(snapshot.learned_from["input_bindings"])
                if not run.validation.get("recipe_deleted") and report.get("status") in {"success", "warning"}:
                    self._last_recipe = snapshot
                elif self._last_recipe is not None and self._last_recipe.id == recipe.id:
                    self._last_recipe = None
            public = [{key: value for key, value in item.items() if key != "path"} for item in delivered]
            return {**public[-1], "files": public} if public else None

    def save_recipe(self, recipe: Recipe, *, verification: dict[str, Any] | None, run_report: dict[str, Any]) -> dict[str, Any]:
        """用户要求保存时保存正式流程；未通过的执行不保存为可复用流程。"""
        if run_report.get("status") not in {"success", "warning"}:
            raise ServiceError("本次执行未完成，尚不能保存流程。")
        recipe.customer_id = recipe.customer_id or self.customer_id
        note = "AI 生成" if recipe.version <= 1 else "AI 修订"
        return self.store_recipe(recipe, note=note)

    def history_metrics(self, recipe_id: str) -> list[dict[str, Any]]:
        with session_scope() as db:
            return run_service.history_metrics(db, recipe_id)

    # ------------------------------------------------------------------
    # 记忆
    # ------------------------------------------------------------------

    def field_mapping(self) -> dict[str, list[str]]:
        with session_scope() as db:
            self._assert_current_memory_scope(db)
            return memory_service.field_mapping_for(db, self.customer_id, recipe_id=self.recipe_id)

    def field_mapping_authoritative(self) -> bool:
        with session_scope() as db:
            self._assert_current_memory_scope(db)
            return bool(self.customer_id and self.recipe_id and db.get(RecipeProfile, self.recipe_id) is not None)

    def memory_text(self, query: str) -> str:
        with session_scope() as db:
            self._assert_current_memory_scope(db)
            return memory_service.memory_text(db, user_id=self.user_id, customer_id=self.customer_id,
                                              conversation_id=self.conversation_id, recipe_id=self.recipe_id, query=query)

    def repair_experience_text(self, query: str) -> str:
        with session_scope() as db:
            self._assert_current_memory_scope(db)
            return memory_service.repair_experience_text(
                db, user_id=self.user_id, customer_id=self.customer_id,
                conversation_id=self.conversation_id, recipe_id=self.recipe_id, query=query,
            )

    def inspect_saved_memories(self, *, query: str = "", memory_id: int | None = None,
                               offset: int = 0, limit: int | None = None) -> dict[str, Any]:
        """Recover exact scoped memory text without broadening access."""
        with session_scope() as db:
            self._assert_current_memory_scope(db)
            return memory_service.inspect_memories(db, user_id=self.user_id, customer_id=self.customer_id,
                                                    conversation_id=self.conversation_id, recipe_id=self.recipe_id,
                                                    query=query, memory_id=memory_id, offset=offset, limit=limit)

    def _assert_current_memory_scope(self, db) -> None:
        """Fail closed if this host's cached scope changed since construction."""
        from sheetmate.services.conversations import service as conversation_service

        user = db.get(User, self.user_id)
        if user is None:
            raise ServiceError("当前用户不存在，无法读取会话记忆")
        conversation = conversation_service.get_conversation(db, user, self.conversation_id)
        if (conversation.customer_id != self.customer_id or conversation.recipe_id != self.recipe_id):
            raise ServiceError("会话的客户或流程范围已变化，请按当前范围重试记忆检索")

    def remember(self, category: str, key: str, value: str, *, source_message_id: int | None = None,
                 source_turn_id: str | None = None, evidence_span: str = "") -> MemoryRememberResult:
        source_message_id = source_message_id if source_message_id is not None else getattr(self, "request_message_id", None)
        source_turn_id = source_turn_id or getattr(self, "request_turn_id", None)
        with session_scope() as db:
            self._assert_current_memory_scope(db)
            message = db.get(Message, source_message_id) if source_message_id is not None else None
            conversation = db.get(Conversation, self.conversation_id)
            valid_source = (message is not None and message.role == "user"
                            and message.conversation_id == self.conversation_id
                            and conversation is not None and conversation.user_id == self.user_id)
            quote = evidence_span.strip()
            # Older tool callers may omit evidence only when the whole proposed
            # value is itself an exact quote from this request's user message.
            if valid_source and not quote and value.strip() in message.content:
                quote = value.strip()
            reason = ""
            if category == "history_insights":
                # This tool has no verifiable execution-event reference yet.
                # Do not promote a model's interpretation of a tool result into
                # a durable operational rule merely because some tool succeeded.
                reason = "经验记忆需要关联已验证的执行结果和适用范围；当前工具不能验证这些证据，因此未保存。用户明确确认的规则可用 domain_knowledge 并引用用户原话。"
            elif not valid_source or not quote or quote not in message.content:
                reason = "未找到本会话用户消息中的确切原话。请提供支持该记忆的 evidence_span，或先请用户确认；不能把助手推断保存为长期规则。"
            elif len(value.strip()) > 500 or len(quote) > 8_000:
                reason = "记忆或证据过长，请拆成含义完整的单条规则并附对应用户原话；本次未截断保存。"
            supported_value = supported_memory_value(message.content, value, quote) if valid_source else None
            if not reason and supported_value is None:
                reason = "记忆内容必须与用户原话一致并保留完整条件；本次、临时或例外要求不能升级为长期规则。请引用完整原句或请用户明确长期适用范围。"
            if reason:
                return MemoryRememberResult(status="needs_evidence", key=key, reason=reason)
            candidates = validate_memory_candidates(message.content, [{
                "category": category, "key": key, "value": supported_value, "evidence_span": supported_value,
            }], existing=memory_service.memories_for(
                db, user_id=self.user_id, customer_id=self.customer_id,
                conversation_id=self.conversation_id, recipe_id=self.recipe_id,
            ), target_scope={
                "scope": "customer" if self.customer_id else "conversation",
                "customer_id": self.customer_id,
                "conversation_id": None if self.customer_id else self.conversation_id,
                "user_id": None,
                "recipe_id": self.recipe_id,
            })
            if not candidates:
                return MemoryRememberResult(
                    status="needs_evidence", key=key,
                    reason="未找到可安全保存的完整新规则；修改已有规则时需明确长期修改的目标及完整新口径，不能另起名称绕过原规则。",
                )
            candidate = candidates[0]
            item = memory_service.set_memory(db, category=candidate["category"], key=candidate["key"],
                                             value=candidate["value"], user_id=self.user_id,
                                             customer_id=self.customer_id, conversation_id=self.conversation_id,
                                             recipe_id=self.recipe_id, source_message_id=source_message_id,
                                             source_turn_id=source_turn_id, evidence_span=candidate["evidence_span"],
                                             replaces_memory_id=candidate.get("replaces_memory_id"),
                                             replaces_value=candidate.get("replaces_value"))
            receipt = memory_service.memory_write_result(item)
        receipt["scope_label"] = "客户记忆" if self.customer_id else "本会话记忆"
        return MemoryRememberResult(receipt)

    def save_field_mapping(self, standard: str, aliases: list[str]) -> str:
        if not self.customer_id:
            raise ServiceError("字段映射是按客户保存的：请先把会话绑定到客户")
        with session_scope() as db:
            self._assert_current_memory_scope(db)
            row = memory_service.upsert_field_mapping(db, self.customer_id, standard, aliases, source="ai", recipe_id=self.recipe_id)
            return f"已保存字段映射：{row.standard} ← {'、'.join(row.aliases)}"
