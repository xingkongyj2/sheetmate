"""运行时逻辑描述执行器：把「逻辑描述」步骤结合当次真实输入动态编译为可执行步骤（Python / SQL / 公式）。

与步骤修复器不同，逻辑描述步骤本身不固化代码或公式：每次运行都会按本次上传文件的真实结构、
字段映射、业务记忆与输出文件规则重新生成当次处理方案，并在独立沙箱/工作区中执行与校验；
原流程里的「逻辑描述」节点始终保持不变，以便下个月输入变化时继续灵活适配。
"""

from __future__ import annotations

import json
from typing import Any

from sheetmate.agent.llm.prompts import LOGIC_STEP_PROMPT, LOGIC_STEP_SYSTEM
from sheetmate.recipe.definition.output_rules import rule_display_name, rule_summary_text
from sheetmate.recipe.definition.schema import RecipeStep
from sheetmate.recipe.execution.runner import LogicContext


class LLMLogicStepExecutor:
    def __init__(self, llm: Any):
        self.llm = llm

    async def generate(self, ctx: LogicContext) -> RecipeStep:
        rules_text = (
            "\n".join(
                f"- [{ '固定' if rule.mode == 'fixed' else '动态' }] {rule_display_name(rule)}：{rule_summary_text(rule)}"
                + (f"（说明：{rule.description}）" if rule.description else "")
                for rule in ctx.output_rules
            )
            if ctx.output_rules
            else "（无硬性文件规则限制：按处理描述决定输出 1 个或多个文件，也可输出工作区结果表）"
        )
        mapping_text = (
            "\n".join(f"- {std} ← {aliases}" for std, aliases in ctx.field_mapping.items())
            if ctx.field_mapping
            else "（无）"
        )
        expected_tables = (
            json.dumps(ctx.expected_output_tables, ensure_ascii=False)
            if ctx.expected_output_tables
            else "（无下游固定表依赖；以文件交付时将 output_tables 设为 {}）"
        )
        history_text = (
            "\n".join(
                f"- 第 {h['attempt']} 次尝试（{h['formula']}）失败：{h['error']}"
                + (f"\n  错误栈：\n{h['stderr']}" if h.get("stderr") else "")
                for h in ctx.history
            )
            if ctx.history
            else "（首次生成）"
        )
        available_file_aliases = list(ctx.input_files.keys())
        prompt = LOGIC_STEP_PROMPT.format(
            step_id=ctx.step.id,
            step_name=ctx.step.name,
            instruction=ctx.instruction,
            tables=ctx.tables_text or "（无已载入的工作区数据表）",
            files=ctx.files_text or "（无原始文件输入）",
            input_table_names=json.dumps(ctx.input_tables, ensure_ascii=False),
            input_file_aliases=json.dumps(available_file_aliases, ensure_ascii=False),
            output_rules=rules_text,
            expected_output_tables=expected_tables,
            field_mapping=mapping_text,
            memory=ctx.memory_text or "（无）",
            catalog=ctx.library.catalog_text(),
            attempt=ctx.attempt,
            history=history_text,
        )
        result = await self.llm.complete_json(prompt, system=LOGIC_STEP_SYSTEM)
        if not isinstance(result, dict):
            raise ValueError("AI 未返回有效的处理方案 JSON")
        params = result.get("params")
        if not isinstance(params, dict):
            params = {}
        params = dict(params)
        raw_kind = str(result.get("kind") or "").strip().lower()
        formula = str(result.get("formula") or "").strip()
        if not raw_kind:
            if formula == "python_script" or isinstance(params.get("code"), str):
                raw_kind = "python"
            elif formula == "custom_sql" or isinstance(params.get("sql"), str):
                raw_kind = "sql"
            else:
                raw_kind = "formula"
        if raw_kind == "python":
            formula = "python_script"
            if not isinstance(params.get("code"), str) or not params["code"].strip():
                raise ValueError("动态生成的 Python 方案缺少可执行的 params.code")
        elif raw_kind == "sql":
            formula = "custom_sql"
            if not isinstance(params.get("sql"), str) or not params["sql"].strip():
                raise ValueError("动态生成的 SQL 方案缺少 params.sql")
        elif raw_kind == "formula":
            if not formula or not ctx.library.has(formula):
                raise ValueError(f"动态生成的公式「{formula or '空'}」不存在")
        else:
            raise ValueError(f"不支持的动态执行类型「{raw_kind}」，只能返回 python、sql 或 formula")

        explanation = str(result.get("explanation") or "").strip() or "已根据本次输入数据按逻辑描述动态生成处理方案"
        formula_kind = "builtin" if raw_kind in {"python", "sql"} else ctx.library.resolve(formula).kind
        return RecipeStep(
            id=ctx.step.id,
            name=ctx.step.name,
            kind=raw_kind,  # type: ignore[arg-type]
            action=ctx.step.action,
            formula=formula,
            formula_kind=formula_kind,
            params=params,
            output=ctx.step.output,
            description=ctx.step.description,
            explanation=explanation,
            confidence=0.9,
        )
