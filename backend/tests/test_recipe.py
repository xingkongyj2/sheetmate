"""Recipe 层：执行、校验、比对、diff、输入匹配、从分析过程沉淀、修复。"""

from __future__ import annotations

import asyncio

import pandas as pd
import pytest

from sheetmate.services.bootstrap.samples import demo_recipe_body
from sheetmate.engine.formulas import FormulaLibrary
from sheetmate.engine.workbooks.reader import read_workbook
from sheetmate.engine.formulas.runner import apply_formula
from sheetmate.engine.tables.workspace import Workspace
from sheetmate.recipe.definition.compiler import compile_from_workspace
from sheetmate.recipe.learning.differ import diff_tables, diff_to_text
from sheetmate.recipe.execution.runner import InputSource, RecipeRunner, RepairContext, repair_version_note
from sheetmate.recipe.learning.matcher import Candidate, match_inputs
from sheetmate.recipe.definition.schema import Recipe, check_recipe, file_pattern_from_name
from sheetmate.recipe.validation.comparison import verify_outputs


def _run(runner: RecipeRunner, sources, out) -> list[dict]:
    async def go():
        return [e async for e in runner.run(sources, output_path=out)]

    return asyncio.run(go())


def _sources(samples, fee_key="fees_sep"):
    return {
        "运费明细": InputSource("运费明细", path=samples[fee_key], filename=samples[fee_key].name),
        "店铺归属": InputSource("店铺归属", path=samples["owners"], filename=samples["owners"].name),
    }


def test_demo_recipe_reproduces_expected(samples, tmp_path):
    recipe = Recipe(**demo_recipe_body())
    assert check_recipe(recipe, FormulaLibrary()) == []
    runner = RecipeRunner(recipe, FormulaLibrary(), Workspace(None))
    events = _run(runner, _sources(samples), tmp_path / "out.xlsx")
    assert events[-1]["type"] == "recipe_run_done"
    assert runner.report["status"] in {"success", "warning"}
    expected = {s.name: s.df for s in read_workbook(samples["expected_sep"])}
    report = verify_outputs(runner.collect_outputs(), expected)
    assert report["status"] == "pass"
    assert report["overall_match_rate"] == 1.0


def test_replay_next_month_with_field_mapping(samples, tmp_path):
    recipe = Recipe(**demo_recipe_body())
    runner = RecipeRunner(recipe, FormulaLibrary(), Workspace(None), field_mapping={"运单号": ["单号"], "店铺名称": ["店铺"]})
    _run(runner, _sources(samples, "fees_oct"), tmp_path / "oct.xlsx")
    assert runner.report["status"] in {"success", "warning"}
    assert runner.report["inputs"][0]["renames"] == {"单号": "运单号", "店铺": "店铺名称"}
    assert runner.report["inputs"][1]["renames"] == {}  # 对照表本来就叫「店铺」，不能被误改
    assert (tmp_path / "oct.xlsx").exists()


def test_missing_required_column_escalates_with_readable_report(samples, tmp_path):
    recipe = Recipe(**demo_recipe_body())
    runner = RecipeRunner(recipe, FormulaLibrary(), Workspace(None))
    _run(runner, _sources(samples, "fees_oct"), tmp_path / "x.xlsx")
    assert runner.report["status"] == "failed"
    assert "缺少必需的列" in runner.report["error"]
    assert "字段映射" in runner.report["escalation"]


class _FixColumnRepairer:
    """模拟修复器：把错误的列名改回正确的列名。"""

    def __init__(self):
        self.calls = 0

    async def repair(self, ctx: RepairContext):
        self.calls += 1
        params = dict(ctx.step.params)
        params["key"] = "店铺名称"
        return ctx.step.model_copy(update={"params": params, "explanation": "自动修复：列名应为店铺名称"})


def test_step_repair_loop(samples, tmp_path):
    body = demo_recipe_body()
    body["steps"][2]["params"]["key"] = "店铺"  # 故意写错列名
    recipe = Recipe(**body)
    repairer = _FixColumnRepairer()
    runner = RecipeRunner(recipe, FormulaLibrary(), Workspace(None), repairer=repairer)
    events = _run(runner, _sources(samples), tmp_path / "r.xlsx")
    assert repairer.calls == 1
    assert runner.report["repaired_steps"] == [3]
    assert runner.recipe.step(3).params["key"] == "店铺名称"
    assert runner.recipe_changed
    assert any(e["type"] == "recipe_repair" and e["status"] == "retry" for e in events)
    snapshot = next(event["recipe"] for event in events if event["type"] == "recipe_run_start")
    assert next(step for step in snapshot["steps"] if step["id"] == 3)["params"]["key"] == "店铺"
    repaired = next(event for event in events if event["type"] == "recipe_step_done" and event["step_id"] == 3)
    assert repaired["params"]["key"] == "店铺名称"
    assert snapshot["inputs"][0]["alias"] == "运费明细"


def test_repair_gives_up_after_max_attempts(samples, tmp_path):
    class Useless:
        async def repair(self, ctx):
            return ctx.step  # 原样返回，永远修不好：修复器没有任何改动时直接放弃，不再空转到上限

    body = demo_recipe_body()
    body["steps"][2]["params"]["key"] = "不存在的列"
    runner = RecipeRunner(Recipe(**body), FormulaLibrary(), Workspace(None), repairer=Useless(), max_repair=2)
    _run(runner, _sources(samples), tmp_path / "g.xlsx")
    assert runner.report["status"] == "escalated"
    assert "卡在第 3 步" in runner.report["escalation"]
    failed = runner.report["steps"][-1]
    assert failed["status"] == "failed" and len(failed["attempts"]) == 1


def test_differ_finds_pivot_sum_and_lookup_fill(samples):
    inputs = {"运费明细": read_workbook(samples["fees_sep"])[0].df, "店铺归属": read_workbook(samples["owners"])[0].df}
    expected = {s.name: s.df for s in read_workbook(samples["expected_sep"])}
    diff = diff_tables(inputs, expected)
    detail = next(s for s in diff["sheets"] if s["output_sheet"] == "账单明细")
    assert detail["pivot"]["pivot_column"] == "费用类型"
    assert detail["pivot"]["value_column"] == "金额"
    assert any("运费 + 保价费 + 包装费" in c["formula"] for c in detail["computed_columns"])
    lookup = detail["lookups"][0]
    assert lookup["lookup_table"] == "店铺归属" and lookup["possible_fill"]["values"] == ["新食研"]
    text = diff_to_text(diff)
    assert "长转宽" in text and "匹配不到时的填充值" in text


def test_verifier_flags_wrong_values():
    expected = {"s": pd.DataFrame({"id": ["a", "b"], "v": [1.0, 2.0]})}
    generated = {"s": pd.DataFrame({"id": ["b", "a"], "v": [2.0, 9.0]})}
    report = verify_outputs(generated, expected)
    sheet = report["sheets"][0]
    assert sheet["alignment"] == "key:id"
    assert sheet["match_rate"] == 0.75
    assert sheet["mismatches"][0] == {"column": "v", "expected": 1.0, "actual": 9.0, "key": "a"}


def test_matcher_assigns_files_to_inputs():
    recipe = Recipe(**demo_recipe_body())
    candidates = [
        Candidate("f1::归属", ["店铺", "归属", "负责人"], filename="店铺归属表.xlsx", sheet="归属"),
        Candidate("f2::明细", ["单号", "下单日期", "店铺", "费用类型", "金额", "重量(kg)"], filename="运费明细_2026-11.xlsx", sheet="明细"),
    ]
    hits = match_inputs(recipe, candidates, {"运单号": ["单号"], "店铺名称": ["店铺"]})
    assert hits["运费明细"]["key"] == "f2::明细"
    assert hits["店铺归属"]["key"] == "f1::归属"


def test_file_pattern():
    assert file_pattern_from_name("运费明细_2026-09.xlsx") == "运费明细*"
    assert file_pattern_from_name("10月账单.xlsx") == "*月账单*"


def test_compile_recipe_from_analysis(samples):
    ws = Workspace(None)
    lib = FormulaLibrary()
    ws.put_dataframe("运费明细", read_workbook(samples["fees_sep"])[0].df, source="uploaded", filename="运费明细_2026-09.xlsx")
    out = apply_formula(ws, lib, "filter_rows", {"table": "运费明细", "condition": "\"金额\" > 10"}, "大额")
    ws.update_meta("大额", role="derived", step={"formula": "filter_rows", "params": out.params})
    out2 = apply_formula(ws, lib, "group_aggregate", {"table": "大额", "group_by": ["店铺名称"],
                                                      "aggregations": [{"column": "金额", "func": "sum"}]}, "店铺汇总")
    ws.update_meta("店铺汇总", role="derived", step={"formula": "group_aggregate", "params": out2.params})
    recipe = compile_from_workspace(ws, ["店铺汇总"], lib, name="大额汇总")
    assert [s.formula for s in recipe.steps] == ["filter_rows", "group_aggregate"]
    assert recipe.inputs[0].alias == "运费明细" and recipe.inputs[0].file_pattern == "运费明细*"
    assert set(recipe.inputs[0].required_columns) == {"金额", "店铺名称"}
    assert check_recipe(recipe, lib) == []


def test_validator_flags_numbers_stored_as_text():
    from sheetmate.recipe.validation.rules import validate_run

    ws = Workspace(None)
    ws.put_dataframe("t", pd.DataFrame({"金额": [str(i * 1.5) for i in range(20)]}), source="uploaded")
    outputs = {"结果": ws.df("t")}  # 经过 DuckDB 读回（pandas 3 下是 str 类型）
    report = validate_run(Recipe(name="x"), {}, outputs)
    assert any(c["rule_type"] == "type_check" and c["status"] == "warn" for c in report["checks"])


def test_validation_rule_param_aliases_and_bad_rules():
    """模型写规则时参数名不统一：output_column / input_table 也要认；列名写错时报「规则写错了」，不能误报合计对不上。"""
    from sheetmate.recipe.definition.schema import ValidationRule
    from sheetmate.recipe.validation.rules import validate_run

    inputs = {"明细": pd.DataFrame({"金额": [0.1, 0.2, 1.0]})}
    outputs = {"汇总": pd.DataFrame({"合计": [0.30000000000000004, 1.0]})}
    rules = [
        ValidationRule(type="sum_preservation", severity="error",
                       params={"output_column": "合计", "input_table": "明细", "input_column": "金额", "tolerance": 0.0}),
        ValidationRule(type="sum_preservation", severity="error", params={"column": "不存在的列", "input_column": "金额"}),
        ValidationRule(type="no_nulls", severity="error", params={"column": "合计"}),
        ValidationRule(type="unique_check", severity="error", params={"columns": ["合计"], "sheet": "没有这个sheet"}),
    ]
    report = validate_run(Recipe(name="x", validation_rules=rules), inputs, outputs)
    checks = {c["rule_id"]: c for c in report["checks"]}
    first, wrong_col, nulls, wrong_sheet = (checks[r.id] for r in rules)
    assert first["status"] == "pass"  # 别名生效，且浮点误差不算差异
    assert wrong_col["status"] == "not_evaluated" and "规则写错了" in wrong_col["message"]
    assert nulls["status"] == "pass"  # column 自动转成 columns
    assert wrong_sheet["status"] == "not_evaluated" and "没有 sheet" in wrong_sheet["message"]
    assert report["status"] == "not_evaluated"  # 必需校验没有执行，不能声称已通过


def test_sum_preservation_with_input_filter():
    """流程先筛选再汇总时，合计校验要按同样的条件算输入合计。"""
    from sheetmate.recipe.definition.schema import ValidationRule
    from sheetmate.recipe.validation.rules import validate_run

    inputs = {"明细": pd.DataFrame({"状态": ["已完成", "已取消", "已完成"], "金额": [10.0, 99.0, 5.5]})}
    outputs = {"汇总": pd.DataFrame({"金额合计": [15.5]})}
    good = ValidationRule(type="sum_preservation", severity="error",
                          params={"column": "金额合计", "input": "明细", "input_column": "金额", "input_filter": "\"状态\" = '已完成'"})
    naive = ValidationRule(type="sum_preservation", severity="error", params={"column": "金额合计", "input_column": "金额"})
    bad = ValidationRule(type="sum_preservation", severity="error",
                         params={"column": "金额合计", "input_column": "金额", "input_filter": "\"不存在\" = 1"})
    report = validate_run(Recipe(name="x", validation_rules=[good, naive, bad]), inputs, outputs)
    checks = {c["rule_id"]: c for c in report["checks"]}
    assert checks[good.id]["status"] == "pass"
    assert checks[naive.id]["status"] == "fail"  # 不带条件：114.5 vs 15.5，确实对不上
    assert checks[bad.id]["status"] == "not_evaluated" and "规则写错了" in checks[bad.id]["message"]
    assert report["status"] == "fail"  # 真正对账失败仍优先保留，未执行项不能掩盖它


def test_sum_preservation_between_output_sheets():
    from sheetmate.recipe.definition.schema import ValidationRule
    from sheetmate.recipe.validation.rules import validate_run

    outputs = {"订单汇总": pd.DataFrame({"金额合计": [10.0, 5.5]}), "等级汇总": pd.DataFrame({"金额合计": [15.5]})}
    rule = ValidationRule(type="sum_preservation", severity="error",
                          params={"column": "金额合计", "input": "订单汇总", "input_column": "金额合计", "sheet": "等级汇总"})
    report = validate_run(Recipe(name="x", validation_rules=[rule]), {"明细": pd.DataFrame({"金额": [1.0]})}, outputs)
    check = next(c for c in report["checks"] if c["rule_id"] == rule.id)
    assert check["status"] == "pass", check


def test_logic_node_fallback_policy_and_hybrid_runner():
    from sheetmate.agent.tools.registry import _static_tools
    from sheetmate.recipe.definition.schema import LOGIC_FORMULA_ID, RecipeInput, RecipeStep
    from sheetmate.recipe.learning.learner import LearnContext, learn_policy_problems

    lib = FormulaLibrary()
    df = pd.DataFrame({"运单号": ["A1", "A2"], "备注": ["加急件", "普通件"], "金额": [10.0, 20.0]})
    learn_ctx = LearnContext(requirement="整理账单", library=lib, input_frames={"明细": df}, mode="learn")
    revise_ctx = LearnContext(requirement="把这一小步换成逻辑描述", library=lib, input_frames={"明细": df}, mode="revise")

    # 1. 上来整条流程都是 logic：首次学习阶段必须拦截；已有流程检查与修订模式保持兼容
    all_logic = Recipe(
        name="纯逻辑流程",
        inputs=[RecipeInput(alias="明细", kind="table")],
        steps=[RecipeStep(id=1, name="整条逻辑", kind="logic", formula=LOGIC_FORMULA_ID,
                          params={"instruction": "按备注分类并汇总", "input_tables": ["明细"]}, output="结果")],
    )
    assert check_recipe(all_logic, lib) == []
    assert learn_policy_problems(learn_ctx, all_logic)
    assert learn_policy_problems(revise_ctx, all_logic) == []

    # 2. 固定步骤为主 + 仅对局部难以通用的小步骤兜底使用 logic：首次学习允许通过
    hybrid = Recipe(
        name="固定为主含兜底小步",
        inputs=[RecipeInput(alias="明细", kind="table")],
        steps=[
            RecipeStep(id=1, name="清洗筛选", kind="formula", formula="filter_rows",
                       params={"table": "明细", "condition": "\"金额\" > 0"}, output="有效明细"),
            RecipeStep(id=2, name="自由备注归类", kind="logic", formula=LOGIC_FORMULA_ID,
                       params={"instruction": "按自由文本备注归类", "input_tables": ["有效明细"],
                               "output_tables": {"分类结果": "分类明细"}}, output="逻辑归类"),
            RecipeStep(id=3, name="按类汇总", kind="sql", formula="custom_sql",
                       params={"sql": 'SELECT "类别", SUM("金额") AS "金额" FROM "分类明细" GROUP BY 1'}, output="汇总表"),
        ],
    )
    assert check_recipe(hybrid, lib) == []
    assert learn_policy_problems(learn_ctx, hybrid) == []

    # 3. 中间兜底 logic 节点动态生成 SQL/公式时，输出表名对齐下游契约 output_tables
    runner = RecipeRunner(hybrid, lib, Workspace(None))
    sql_candidate = RecipeStep(
        id=2, name="自由备注归类", kind="sql", formula="custom_sql",
        params={"sql": 'SELECT *, \'普通\' AS "类别" FROM "有效明细"'}, output="临时名",
    )
    prepared = runner._prepare_logic_candidate(hybrid.step(2), sql_candidate, ["有效明细"], {}, {"分类结果": "分类明细"})
    assert prepared.output == "分类明细"

    # 4. save_as_recipe 工具不再暴露 mode='logic' / instruction 快捷入口
    save_tool = next(tool for tool in _static_tools() if tool.name == "save_as_recipe")
    props = save_tool.parameters["properties"]
    assert "mode" not in props
    assert "instruction" not in props


def test_repair_version_note_summarizes_cause_and_changes():
    structured_report = {
        "repaired_steps": [1],
        "steps": [
            {
                "step_id": 1,
                "name": "填写账单总表",
                "attempts": [
                    {
                        "attempt": 1,
                        "error": "Traceback (most recent call last):\n  File \"script.py\", line 12\nAttributeError: 'MergedCell' object attribute 'value' is read-only",
                        "explanation": (
                            "修正方案：处理对象：「账单总表.xlsx」\n"
                            "问题依据：脚本执行失败：AttributeError: 'MergedCell' object attribute 'value' is read-only\n"
                            "实际修改：处理字段从「店铺」改为「店铺名称」。\n"
                            "处理对象：账单总表.xlsx\n"
                            "问题依据：写入汇总行时目标单元格位于合并区域内触发只读异常\n"
                            "调整内容：原先直接向合并单元格写入值，现改为先定位所属合并区域左上角锚点单元格后再写入。\n"
                            "校验目标：重新执行后确认金额合计一致。"
                        ),
                    }
                ],
            }
        ],
    }
    note = repair_version_note(structured_report)
    assert "第 1 步「填写账单总表」" in note
    assert "处理字段从「店铺」改为「店铺名称」" in note
    assert "锚点单元格" in note
    assert "触发原因：写入汇总行时目标单元格位于合并区域内触发只读异常" in note
    assert "Traceback" not in note

    multi_report = {
        "repaired_steps": [1, 3],
        "steps": [
            {
                "step_id": 1,
                "name": "清洗订单",
                "attempts": [{"attempt": 1, "error": "列「店铺」不存在", "explanation": "自动修复：列名改为「店铺名称」"}],
            },
            {
                "step_id": 3,
                "name": "金额汇总",
                "attempts": [{"attempt": 1, "error": "金额列含空文本导致求和失败", "explanation": "调整内容：求和前将空文本转为 0"}],
            },
        ],
    }
    multi_note = repair_version_note(multi_report)
    assert "共修复 2 步" in multi_note
    assert "第 1 步「清洗订单」" in multi_note
    assert "第 3 步「金额汇总」" in multi_note
    assert "列名改为「店铺名称」" in multi_note
    assert "求和前将空文本转为 0" in multi_note

    assert repair_version_note({"repaired_steps": [], "steps": []}, base_note="手动调整第 2 步参数后重跑") == "手动调整第 2 步参数后重跑"


def test_replay_auto_repair_creates_new_version_with_clear_note(client, samples, monkeypatch):
    from sheetmate.db.session import session_scope
    from sheetmate.services.workflows import replay as replay_service
    from sheetmate.services.workflows import service as recipe_service
    from tests.conftest import read_sse

    # 1. 创建客户并保存一个故意写错第 3 步列名的 v1 流程
    customer = client.post("/api/customers", json={"name": "自动修复版本测试客户"}).json()["customer"]
    cid = customer["id"]
    body = demo_recipe_body()
    body["customer_id"] = cid
    body["steps"][2]["params"]["key"] = "店铺"  # 触发第 3 步修复
    with session_scope() as db:
        v1_recipe = Recipe(**body)
        v1_recipe.metadata["version_note"] = "初始版本"
        saved_v1 = recipe_service.save_recipe(db, v1_recipe)
        recipe_id = saved_v1.recipe_id

    # 2. 上传样例输入文件
    def _upload(path):
        with open(path, "rb") as fh:
            resp = client.post(f"/api/customers/{cid}/files", files={"file": (path.name, fh)})
        assert resp.status_code == 200
        return resp.json()["file"]["file_id"]

    fee_id = _upload(samples["fees_sep"])
    owner_id = _upload(samples["owners"])

    # 3. 拦截延迟修复器为可控修复器，模拟 AI 修复第 3 步
    class _FakeLazyRepairer:
        def __init__(self, **_kwargs):
            pass

        async def repair(self, ctx: RepairContext):
            params = dict(ctx.step.params)
            params["key"] = "店铺名称"
            return ctx.step.model_copy(update={
                "params": params,
                "explanation": (
                    "修正方案：处理对象：「运费明细」\n"
                    "问题依据：找不到匹配列「店铺」\n"
                    "实际修改：匹配字段从「店铺」改为「店铺名称」。\n"
                    "调整内容：将关联店铺归属表时的匹配列由「店铺」更正为实际存在的「店铺名称」。"
                ),
            })

    monkeypatch.setattr(replay_service, "_LazyGuardedStepRepairer", _FakeLazyRepairer)

    # 4. 执行流程：默认开启自动修复且保存为新版本（不覆盖 v1）
    events = read_sse(client.post(f"/api/recipes/{recipe_id}/run", json={
        "file_ids": [fee_id, owner_id],
        "scoped": True,
    }))
    saved_event = next((e for e in events if e.get("type") == "recipe_saved"), None)
    assert saved_event is not None, events
    assert saved_event["version"] == 2
    assert saved_event["overwritten"] is False
    assert "第 3 步" in saved_event["version_note"]
    assert "匹配字段从「店铺」改为「店铺名称」" in saved_event["version_note"]
    assert "触发原因" in saved_event["version_note"]

    # 5. 检查数据库：v1 保持原样，v2 为新版本且版本说明清晰、来源为 AI
    with session_scope() as db:
        v1 = recipe_service.get_recipe(db, recipe_id, version=1)
        v2 = recipe_service.get_recipe(db, recipe_id, version=2)
        assert v1.step(3).params["key"] == "店铺"
        assert v2.step(3).params["key"] == "店铺名称"
        assert v2.created_by == "ai"
        ver_list = recipe_service.versions(db, recipe_id)
        assert [v["version"] for v in ver_list] == [2, 1]
        assert ver_list[0]["note"] == saved_event["version_note"]
        assert ver_list[1]["note"] == "初始版本"


def test_repair_skips_host_sandbox_error_and_blocks_file_step_sql_downgrade(tmp_path, monkeypatch):
    from sheetmate.recipe.definition.schema import RecipeInput, RecipeStep
    from sheetmate.recipe.execution import runner as runner_mod

    df = pd.DataFrame({"订单号": ["A1"], "金额": [10.0]})
    ws = Workspace(None)
    ws.put_dataframe("订单", df, source="uploaded", filename="订单.xlsx")
    recipe = Recipe(
        name="文件交付脚本",
        inputs=[RecipeInput(alias="订单", kind="table")],
        steps=[
            RecipeStep(
                id=1,
                name="生成账单文件",
                kind="python",
                formula="python_script",
                params={
                    "code": "raise RuntimeError('测试脚本错误')\n",
                    "input_tables": ["订单"],
                    "output_files": [{"ref": "step1/账单总表.xlsx", "name": "账单总表.xlsx"}],
                },
                output="step1",
            )
        ],
        metadata={"explicit_outputs": True},
    )

    # 1. 宿主缺少沙箱基础设施时，绝不调用 AI 自动修复，避免把脚本改成 SQL 绕过沙箱
    class _CountingRepairer:
        def __init__(self):
            self.calls = 0

        async def repair(self, ctx: RepairContext):
            self.calls += 1
            return ctx.step.model_copy(update={
                "kind": "sql",
                "formula": "custom_sql",
                "params": {"sql": 'SELECT * FROM "订单"', "inputs": ["订单"]},
            })

    monkeypatch.setattr(
        runner_mod,
        "execute_script",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("当前系统没有可用的脚本隔离设施（macOS sandbox-exec 或 Linux bubblewrap），未执行脚本")
        ),
    )
    repairer1 = _CountingRepairer()
    r1 = RecipeRunner(recipe.model_copy(deep=True), FormulaLibrary(), ws, repairer=repairer1, max_repair=2)
    _run(r1, None, tmp_path / "env_err.xlsx")
    assert repairer1.calls == 0
    assert r1.report["status"] == "escalated"
    assert not r1.recipe_changed

    # 2. 即使脚本触发普通代码错误进入修复，也不允许把声明了 output_files 的 Python 步骤降级成 custom_sql
    monkeypatch.undo()
    repairer2 = _CountingRepairer()
    r2 = RecipeRunner(recipe.model_copy(deep=True), FormulaLibrary(), ws, repairer=repairer2, max_repair=1)
    _run(r2, None, tmp_path / "downgrade.xlsx")
    assert repairer2.calls == 1
    assert r2.report["status"] == "escalated"
    assert not r2.recipe_changed
    assert any("不能改为无法产出文件" in str(a.get("error")) for a in r2.report["steps"][0]["attempts"])
