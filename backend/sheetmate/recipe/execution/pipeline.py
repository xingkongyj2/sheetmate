"""Recipe 闭环：学习 → 检查 → 执行与修复 → 校验与比对 → 交付；按用户要求另存可复用流程。

主流程按 SheetAgent：diff 作证据、LLM 生成 Recipe、用训练输入重跑并验证；
执行层按 SheetMate：每一步是公式 + 参数，由 DuckDB 执行，断言 + 内层修复 + 超限上报。

数据库、文件这些和存储有关的事情交给 PipelineHost（服务层实现），这里只管流程。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from sheetmate.engine.formulas import FormulaLibrary
from sheetmate.engine.tables.workspace import Workspace
from sheetmate.recipe.learning.differ import diff_tables, diff_view
from sheetmate.recipe.execution.runner import InputSource, LogicStepExecutor, RecipeRunner, StepRepairer
from sheetmate.recipe.learning.learner import LearnContext, RecipeLearner, learn_policy_problems, revision_problems
from sheetmate.recipe.definition.schema import Recipe, check_recipe, fill_default_tables
from sheetmate.recipe.validation.rules import validate_run
from sheetmate.recipe.validation.comparison import verify_outputs


@dataclass
class _Attempt:
    """生成-执行-比对的一轮。"""

    runner: RecipeRunner
    handle: RunHandle
    verification: dict[str, Any] | None = None
    informational: bool = False  # 修订模式：比对只作参考，不参与选优

    def score(self) -> tuple[int, int, float]:
        """执行成功 > 失败；再比比对状态和匹配率。"""
        executed = 0 if self.runner.report.get("failed_stage") in {"input", "step", "error", "checkpoint"} else 1
        valid = 0 if self.runner.report.get("failed_stage") in {"validation", "output_contract"} else 1
        if self.informational:
            return (executed, valid, 0.0)
        rank = {"pass": 2, "warn": 1, "fail": 0}.get((self.verification or {}).get("status", "pass"), 0)
        return (executed, rank * 2 + valid, (self.verification or {}).get("overall_match_rate", 1.0))


def drop_defective_rules(recipe: Recipe, report: dict[str, Any]) -> list[str]:
    """去掉自己写错、根本没法执行的校验规则（比如对账来源表不存在），返回被去掉的规则描述。

    这类规则没有校验出任何数据问题，却会让整次运行判为失败；模型反复改也常常改不对，
    所以直接去掉并记在流程里，不再把它当作需要模型修正的失败。"""
    checks = (report.get("validation") or {}).get("checks", [])
    ids = {check["rule_id"] for check in checks if check.get("defective") and check.get("rule_id")}
    dropped = [rule for rule in recipe.validation_rules if rule.id in ids]
    if not dropped:
        return []
    recipe.validation_rules = [rule for rule in recipe.validation_rules if rule.id not in ids]
    notes = recipe.metadata.setdefault("dropped_rules", [])
    descriptions = [rule.description or rule.type for rule in dropped]
    notes.extend(descriptions)
    return descriptions


def _only_defective_failures(report: dict[str, Any]) -> bool:
    checks = (report.get("validation") or {}).get("checks", [])
    failing = [c for c in checks if c["status"] in {"fail", "not_evaluated"}]
    return bool(failing) and all(c.get("defective") for c in failing)


STALL_ROUNDS = 4  # 连续这么多轮没有比此前最好的一轮更好，就不再往下修了


def _stalled(attempts: list[_Attempt], window: int = STALL_ROUNDS) -> bool:
    """最近几轮都没能超过此前最好的一轮：再修下去只是白耗时间（每轮要重跑一遍流程、再调用一次模型）。"""
    if len(attempts) <= window:
        return False
    return max(a.score() for a in attempts[-window:]) <= max(a.score() for a in attempts[:-window])


@dataclass
class RunHandle:
    """一次运行的资源：运行 id、独立的 DuckDB 工作区、输出文件路径。"""

    run_id: str
    ws: Workspace
    output_path: Path


class PipelineHost(Protocol):
    def open_run(self, kind: str, recipe: Recipe, request_text: str = "") -> RunHandle: ...

    def finish_run(self, handle: RunHandle, recipe: Recipe, report: dict[str, Any], *,
                   verification: dict[str, Any] | None = None, diff: dict[str, Any] | None = None,
                   register_output: bool = True) -> dict[str, Any] | None:
        """记录运行结果；有输出文件且 register_output 时登记文件并返回 {file_id, filename, ...}。"""

    def save_recipe(self, recipe: Recipe, *, verification: dict[str, Any] | None, run_report: dict[str, Any]) -> dict[str, Any]: ...

    def history_metrics(self, recipe_id: str) -> list[dict[str, Any]]: ...


class RecipePipeline:
    def __init__(self, llm: Any, library: FormulaLibrary, host: PipelineHost, *,
                 repairer: StepRepairer | None = None, logic_executor: LogicStepExecutor | None = None,
                 learner: RecipeLearner | None = None, max_rounds: int = 2, max_repair: int = 3):
        self.llm = llm
        self.library = library
        self.host = host
        self.max_rounds = max_rounds
        self.max_repair = max_repair
        self.learner = learner if learner is not None else RecipeLearner(llm)
        self.repairer = repairer
        self.logic_executor = logic_executor
        self.result: dict[str, Any] = {}

    async def build(self, ctx: LearnContext, *, base: Recipe | None = None, instruction: str | None = None,
                    save_recipe: bool = False) -> AsyncIterator[dict[str, Any]]:
        """生成或修订本次处理步骤并执行；仅显式 save_recipe 时持久化可复用流程。"""
        mode = "revise" if base is not None else "learn"
        revising = base is not None and bool(instruction)
        yield {"type": "recipe_learn_start", "mode": mode, "inputs": list(ctx.input_frames), "expected": list(ctx.expected)}
        if ctx.expected and ctx.diff is None:
            ctx.diff = await asyncio.to_thread(diff_tables, ctx.input_frames, ctx.expected)
        if ctx.diff:
            yield {"type": "recipe_evidence", "diff": diff_view(ctx.diff)}

        # ---- 1. 生成 / 修订（外层：先规划完整步骤）----
        yield {"type": "recipe_thinking", "message": "正在根据需求和差异证据规划处理步骤…" if mode == "learn" else "正在按要求修订流程…"}
        if base is not None and instruction:
            recipe = await self.learner.revise(ctx, base, instruction)
        else:
            recipe = await self.learner.generate(ctx)
        recipe = await self._ensure_structure(ctx, recipe)
        if recipe is None:
            yield {"type": "recipe_failed", "error": self.result["error"]}
            return
        yield {"type": "recipe_generated", "recipe": recipe.to_dict(), "flow": recipe.flow(),
               "questions": recipe.metadata.get("questions", [])}

        # ---- 2. 执行 + 比对（不通过就修正，最多 max_rounds 轮；保留效果最好的一轮）----
        attempts: list[_Attempt] = []
        delivery_contract = _revision_delivery_contract(ctx, base)
        for round_no in range(1, self.max_rounds + 2):
            handle = self.host.open_run("modify", recipe, ctx.requirement)
            runner = RecipeRunner(recipe, self.library, handle.ws, field_mapping=ctx.field_mapping,
                                  repairer=self.repairer, logic_executor=self.logic_executor,
                                  memory_text=ctx.memory_text, max_repair=self.max_repair, run_id=handle.run_id,
                                  delivery_contract=delivery_contract)
            async for event in runner.run(self._sources(ctx), output_path=handle.output_path,
                                          history=self.host.history_metrics(recipe.id)):
                yield {**event, "round": round_no}
            handle.output_path = runner.output_path or handle.output_path
            recipe, report = runner.recipe, runner.report
            attempt = _Attempt(runner, handle, informational=revising)
            attempts.append(attempt)
            stage = report.get("failed_stage")
            if stage in {"input", "step", "error", "checkpoint"}:
                break  # 执行层面的失败（已经过内层修复），交给用户处理
            if stage == "validation" and round_no <= self.max_rounds:
                only_defective = _only_defective_failures(report)
                dropped = drop_defective_rules(recipe, report)
                if dropped:
                    yield {"type": "recipe_thinking",
                           "message": f"校验规则写得有问题、无法执行，已去掉：{'；'.join(dropped)}"
                                      + ("，重新运行" if only_defective else "")}
                    if only_defective:
                        continue  # 失败只来自写错的规则：去掉后直接重跑，不用再请模型修改
            if revising and instruction and not stage and not ctx.output_revision:
                added = await asyncio.to_thread(_keep_requested_columns, recipe, runner, handle, instruction)
                if added:
                    yield {"type": "recipe_thinking", "message": f"按你的要求，输出里保留了新列：{'、'.join(added)}"}
            if stage == "output_contract":
                feedback = _validation_feedback(report["validation"])
            elif ctx.expected and revising:
                # 修订是用户有意改了规则：和原人工结果的对比只作参考（看看改动之外有没有误伤），不据此自动修正
                attempt.verification = await asyncio.to_thread(lambda: verify_outputs(runner.collect_outputs(), ctx.expected))
                attempt.verification["informational"] = True
                yield {"type": "recipe_verify", "report": attempt.verification, "round": round_no, "informational": True}
                if stage != "validation":
                    break
                feedback = _validation_feedback(report["validation"])
            elif ctx.expected:
                attempt.verification = await asyncio.to_thread(lambda: verify_outputs(runner.collect_outputs(), ctx.expected))
                yield {"type": "recipe_verify", "report": attempt.verification, "round": round_no}
                rate = attempt.verification["overall_match_rate"]
                if stage == "validation" and rate >= 0.999:
                    if _relax_rules(recipe, report):
                        stage = ""  # 仅推断性 warning 规则可随人工结果放宽
                if attempt.verification["status"] == "pass" and not stage:
                    break
                feedback = attempt.verification
            elif stage == "validation":
                feedback = _validation_feedback(report["validation"])
            else:
                break
            if round_no > self.max_rounds:
                break
            if _stalled(attempts):
                yield {"type": "recipe_thinking", "message": f"连续 {STALL_ROUNDS} 轮修正都没有比之前更好，先停下，交给你确认"}
                break
            yield {"type": "recipe_refine", "round": round_no + 1, "reason": feedback["summary"]}
            refined = await self.learner.refine(ctx, recipe, feedback)
            refined = await self._ensure_structure(ctx, refined)
            if refined is None:
                break
            recipe = refined
            yield {"type": "recipe_generated", "recipe": recipe.to_dict(), "flow": recipe.flow(),
                   "questions": recipe.metadata.get("questions", []), "round": round_no + 1}

        best = max(attempts, key=lambda a: a.score())
        for other in attempts:  # 没被采用的几轮也记入运行记录（不登记输出文件）
            if other is not best:
                self.host.finish_run(other.handle, other.runner.recipe, other.runner.report,
                                     verification=other.verification, register_output=False)
        if best is not attempts[-1]:
            yield {"type": "recipe_thinking", "message": f"采用效果最好的第 {attempts.index(best) + 1} 轮结果"}
        runner, handle, verification = best.runner, best.handle, best.verification
        recipe = runner.recipe
        report = runner.report
        ok = report["status"] not in {"failed", "escalated"}

        # ---- 3. 前后对比 ----
        def _collect_and_diff() -> tuple[dict[str, pd.DataFrame], dict[str, Any] | None]:
            outs = runner.collect_outputs() if ok else {}
            return outs, (diff_view(diff_tables(ctx.input_frames, outs)) if outs else None)

        outputs, before_after = await asyncio.to_thread(_collect_and_diff)
        if before_after:
            yield {"type": "recipe_diff", "diff": before_after}

        # ---- 4. 记录本次运行与交付；保存重复流程是独立的显式请求 ----
        file_info = self.host.finish_run(handle, recipe, report, verification=verification, diff=before_after,
                                         register_output=report.get("failed_stage") != "output_contract")
        if file_info:
            for item in file_info.get("files", [file_info]):
                yield {"type": "file", **item}
        recipe.metadata["verification"] = _verification_brief(verification)
        recipe.metadata["last_run"] = {"run_id": report["run_id"], "status": report["status"]}
        saved = None
        if save_recipe is True and ok:
            # 用户要求保存时直接保存正式流程，比对结果独立记录。
            saved = self.host.save_recipe(recipe, verification=None if revising else verification, run_report=report)
            recipe.version = saved.get("version", recipe.version)
        yield {"type": "recipe_saved" if saved else "recipe_completed", **(saved or {}),
               "flow": recipe.flow(), "selected_run": {
            "run_id": handle.run_id,
            "round": attempts.index(best) + 1,
            "recipe": recipe.to_dict(),
            "report": report,
            "summary": runner.summary(),
            "verification": verification,
        }}
        self.result = {
            "ok": ok,
            "recipe": recipe,
            "saved": saved,
            "report": report,
            "verification": verification,
            "outputs": outputs,
            "file": file_info,
            "summary": runner.summary(),
        }

    async def _ensure_structure(self, ctx: LearnContext, recipe: Recipe) -> Recipe | None:
        fill_default_tables(recipe, self.library, list(ctx.input_frames))
        problems = check_recipe(recipe, self.library) + revision_problems(ctx, recipe) + learn_policy_problems(ctx, recipe)
        if problems:
            recipe = await self.learner.fix_structure(ctx, recipe, problems)
            problems = check_recipe(recipe, self.library) + revision_problems(ctx, recipe) + learn_policy_problems(ctx, recipe)
        if problems:
            self.result = {"ok": False, "recipe": recipe, "error": "生成的流程结构有问题：" + "；".join(problems)}
            return None
        return recipe

    @staticmethod
    def _sources(ctx: LearnContext) -> dict[str, InputSource]:
        sources = {}
        for alias, df in ctx.input_frames.items():
            meta = ctx.input_meta.get(alias)
            sources[alias] = InputSource(alias=alias, df=df, filename=meta.filename if meta else "",
                                         sheet=meta.sheet if meta else None, file_id=meta.file_id if meta else None,
                                         path=meta.path if meta else None, header=meta.header if meta else None)
        for alias, meta in ctx.input_meta.items():
            if meta.kind == "file":
                sources[alias] = InputSource(alias=alias, filename=meta.filename, file_id=meta.file_id, path=meta.path)
        return sources


def _validation_feedback(validation: dict[str, Any]) -> dict[str, Any]:
    """没有人工结果时，用运行校验的失败项作为修正依据（格式和比对报告一致，方便复用修正提示词）。"""
    bad = [f"{c['description']}：{c.get('message') or c.get('actual')}" for c in validation.get("checks", [])
           if c["status"] in {"fail", "not_evaluated"}]
    return {"status": "fail", "summary": "运行校验未通过", "details": bad, "sheets": [], "overall_match_rate": 0.0}


def _revision_delivery_contract(ctx: LearnContext, base: Recipe | None) -> dict[str, Any]:
    """Resolve output edits against the original flow and executed files."""
    if base is None:
        return {}
    contract: dict[str, Any] = {"protected_files": list(ctx.revision.get("protected_output_files", [])), "removed_files": []}
    target = ctx.revision.get("target") or {}
    contract["validate_declared_files"] = target.get("kind") == "output" and ctx.revision.get("operation") in {
        "add", "modify", "replace",
    }
    if target.get("kind") != "output" or ctx.revision.get("operation") != "remove":
        return contract
    selected_ref = ctx.revision.get("target_file_ref")
    if not selected_ref:
        return contract  # Sheet and ordinary workbook removals use output_spec.
    files = [item for item in base.flow()["output_files"] if item.get("ref")]
    selected = [item for item in files if item["ref"] == selected_ref]
    for name in dict.fromkeys(item["name"] for item in selected):
        # Two steps may produce the same filename. Keep the unselected one's
        # exact reference; a renamed namespace cannot hide the removed file.
        retained_refs = [item["ref"] for item in files if item["name"] == name and item not in selected]
        contract["removed_files"].append({"name": name, "retained_refs": retained_refs})
    return contract


def _relax_rules(recipe: Recipe, report: dict[str, Any]) -> bool:
    """仅明确标记为模型推断的 warning 候选可放宽，不改写 error 约束。"""
    failed_ids = {c["rule_id"] for c in (report.get("validation") or {}).get("checks", []) if c["status"] == "fail"}
    eligible = {rule.id for rule in recipe.validation_rules
                if rule.severity == "warning" and rule.params.get("source") == "model_inferred"}
    if not failed_ids or not failed_ids <= eligible:
        return False
    report["status"] = "warning"
    report["failed_stage"] = ""
    return True


def _keep_requested_columns(recipe: Recipe, runner: RecipeRunner, handle: RunHandle, instruction: str) -> list[str]:
    """修订时的兜底：结果表里有用户在修改要求中点名的新列，但被 output_spec 的列清单过滤掉了 → 补进清单并重写输出文件。"""
    added: list[str] = []
    for spec in recipe.output_spec:
        if not spec.columns or not runner.ws.exists(spec.source):
            continue
        columns = runner.ws.require(spec.source).column_names
        missing = [c for c in columns if c not in spec.columns and c in instruction]
        if missing:
            spec.columns = [*spec.columns, *missing]
            added.extend(missing)
    if added:
        outputs = runner.collect_outputs()
        runner.report["outputs"] = runner.write_outputs(handle.output_path, outputs)
        handle.output_path = runner.output_path or handle.output_path
        runner.report["validation"] = validate_run(recipe, runner.input_frames, outputs)
    return added


def _verification_brief(verification: dict[str, Any] | None) -> dict[str, Any] | None:
    if not verification:
        return None
    return {"status": verification["status"], "match_rate": verification["overall_match_rate"], "summary": verification["summary"],
            "informational": bool(verification.get("informational"))}
