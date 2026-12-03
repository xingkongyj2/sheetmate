"""流程输出文件规则（固定文件名/个数 vs 随每月数据变化的动态规则）。

同一套规则同时服务于：
1. 脚本编译自动推断（字面固定文件保留 fixed，循环/模板动态生成的文件自动归纳为 dynamic 规则）；
2. Recipe 静态检查、流程图展示与节点编辑；
3. RecipeRunner 执行校验（固定规则核对精确文件名，动态规则按通配符、扩展名和数量范围放宽校验）。
"""

from __future__ import annotations

import ast
import fnmatch
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

_FORBIDDEN_NAME_CHARS = frozenset("/\\")
_TABLE_OR_ARCHIVE_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xls", ".csv", ".zip"})
_LOOP_FILE_CALLS = frozenset({"append", "extend", "save", "to_excel", "to_csv", "writestr", "write"})
_LOOP_FILE_NAMES = frozenset({"deliver_files", "ExcelWriter", "ZipFile", "OUTPUT_DIR"})
_MAX_SAMPLE_NAMES = 8


class OutputFileRule(BaseModel):
    """单条输出文件交付规则：支持固定文件名/个数，也支持动态个数与文件名规则。"""

    model_config = {"extra": "ignore"}

    mode: Literal["fixed", "dynamic"] = "fixed"
    name: str = ""
    ref: str = ""
    pattern: str = ""
    extensions: list[str] = Field(default_factory=list)
    min_count: int = Field(default=1, ge=0)
    max_count: int | None = Field(default=None, ge=0)
    description: str = ""
    sample_names: list[str] = Field(default_factory=list)
    sample_count: int | None = Field(default=None, ge=0)

    @field_validator("name", "pattern", "description", "ref", mode="before")
    @classmethod
    def _clean_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("extensions", mode="before")
    @classmethod
    def _clean_extensions(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            raw_items = [item for item in re.split(r"[\s,，;；/]+", value.strip()) if item]
        elif isinstance(value, (list, tuple, set)):
            raw_items = [str(item).strip() for item in value if str(item).strip()]
        else:
            raise ValueError("extensions 必须是扩展名列表")
        cleaned: list[str] = []
        for item in raw_items:
            ext = item.lower()
            if ext.startswith("*."):
                ext = ext[1:]
            if not ext.startswith("."):
                ext = f".{ext}"
            if len(ext) <= 1 or any(ch in _FORBIDDEN_NAME_CHARS for ch in ext):
                raise ValueError(f"扩展名「{item}」无效")
            if ext not in cleaned:
                cleaned.append(ext)
        return cleaned

    @field_validator("sample_names", mode="before")
    @classmethod
    def _clean_samples(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        result: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if not text or text in {".", ".."} or any(ch in _FORBIDDEN_NAME_CHARS for ch in text):
                continue
            if text not in result:
                result.append(text)
            if len(result) >= _MAX_SAMPLE_NAMES:
                break
        return result

    @model_validator(mode="after")
    def _validate_rule(self) -> "OutputFileRule":
        if self.name and (self.name in {".", ".."} or any(ch in _FORBIDDEN_NAME_CHARS for ch in self.name)):
            raise ValueError(f"输出规则名称「{self.name}」不能包含路径分隔符")
        if self.pattern and (self.pattern in {".", ".."} or any(ch in _FORBIDDEN_NAME_CHARS for ch in self.pattern)):
            raise ValueError(f"输出文件名规则「{self.pattern}」不能包含路径分隔符")
        if self.max_count is not None and self.max_count < self.min_count:
            raise ValueError(f"输出文件数量上限（{self.max_count}）不能小于下限（{self.min_count}）")
        if self.mode == "fixed":
            if not self.name:
                raise ValueError("固定输出文件规则必须指定 name（文件名）")
            if self.max_count is None:
                self.max_count = max(1, self.min_count)
            self.pattern = ""
        else:
            if not self.pattern:
                if len(self.extensions) == 1:
                    self.pattern = f"*{self.extensions[0]}"
                else:
                    self.pattern = "*"
        return self


def normalize_output_file_rules(raw: Any, *, step_output: str = "") -> list[OutputFileRule]:
    """把参数中的 output_file_rules 列表规范化为 OutputFileRule 列表。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("output_file_rules 必须是规则列表")
    rules: list[OutputFileRule] = []
    for item in raw:
        if isinstance(item, OutputFileRule):
            rule = item.model_copy(deep=True)
        elif isinstance(item, dict):
            data = dict(item)
            if data.get("mode") == "fixed" and step_output and data.get("name") and not data.get("ref"):
                data["ref"] = f"{step_output}/{data['name']}"
            rule = OutputFileRule.model_validate(data)
        else:
            raise ValueError("output_file_rules 的每一项都必须是对象")
        rules.append(rule)
    return rules


def step_output_file_rules(
    step_output: str,
    params: dict[str, Any],
    *,
    consumed_refs: set[str] | None = None,
    include_legacy_fixed: bool = True,
) -> list[OutputFileRule]:
    """提取某一步的有效输出文件规则（合并显式 output_file_rules 与兼容旧版的 output_files）。"""
    consumed = consumed_refs or set()
    rules: list[OutputFileRule] = []
    seen_fixed: set[str] = set()

    raw_rules = params.get("output_file_rules")
    if isinstance(raw_rules, list):
        for item in raw_rules:
            try:
                rule = OutputFileRule.model_validate(item)
            except ValueError:
                continue
            if rule.mode == "fixed":
                ref = rule.ref or (f"{step_output}/{rule.name}" if step_output and rule.name else "")
                if ref and ref in consumed:
                    continue
                if ref:
                    rule.ref = ref
                seen_fixed.add(rule.name)
            rules.append(rule)

    if include_legacy_fixed:
        declared = params.get("output_files")
        if isinstance(declared, list):
            for item in declared:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                ref = str(item.get("ref") or "").strip()
                if not name or (ref and ref in consumed) or name in seen_fixed:
                    continue
                seen_fixed.add(name)
                rules.append(OutputFileRule(mode="fixed", name=name, ref=ref or (f"{step_output}/{name}" if step_output else ""),
                                            min_count=1, max_count=1))
    return rules


def has_explicit_output_rules(params: dict[str, Any]) -> bool:
    raw = params.get("output_file_rules")
    return isinstance(raw, list) and bool(raw)


def has_dynamic_output_rules(params: dict[str, Any]) -> bool:
    raw = params.get("output_file_rules")
    if not isinstance(raw, list):
        return False
    return any(isinstance(item, dict) and item.get("mode") == "dynamic" for item in raw)


def rule_display_name(rule: OutputFileRule) -> str:
    if rule.mode == "fixed":
        return rule.name or "固定输出文件"
    if rule.name:
        return rule.name
    if rule.pattern and rule.pattern != "*":
        return f"动态文件（{rule.pattern}）"
    if rule.extensions:
        return f"动态文件（{' / '.join(rule.extensions)}）"
    return "动态输出文件"


def rule_count_text(rule: OutputFileRule) -> str:
    if rule.mode == "fixed":
        return "固定文件"
    lo, hi = rule.min_count, rule.max_count
    if hi is None:
        return "数量不限（允许 0 个）" if lo == 0 else f"至少 {lo} 个，数量随数据变化"
    if lo == hi:
        return f"固定 {lo} 个，文件名动态"
    return f"{lo}~{hi} 个文件"


def rule_summary_text(rule: OutputFileRule) -> str:
    parts = [rule_count_text(rule)]
    if rule.mode == "dynamic":
        if rule.pattern and rule.pattern != "*":
            parts.append(f"命名规则 {rule.pattern}")
        elif rule.extensions:
            parts.append("格式 " + "/".join(rule.extensions))
        else:
            parts.append("文件名不限")
        if rule.sample_names:
            head = rule.sample_names[0]
            if rule.sample_count and rule.sample_count > 1:
                parts.append(f"参考：{head} 等 {rule.sample_count} 个")
            else:
                parts.append(f"参考：{head}")
    return " · ".join(parts)


def matches_output_rule(filename: str, rule: OutputFileRule) -> bool:
    name = Path(str(filename or "")).name
    if not name:
        return False
    if rule.mode == "fixed":
        return name == rule.name
    if rule.extensions:
        if Path(name).suffix.lower() not in rule.extensions:
            return False
    pattern = rule.pattern.strip()
    if pattern and pattern != "*":
        return fnmatch.fnmatchcase(name.lower(), pattern.lower())
    return True


def _extract_code_signals(code: str) -> tuple[set[str], bool, list[str]]:
    """分析脚本 AST，返回：(字面量文件名集合, 是否在循环/推导式里动态生成文件, f-string 构造的文件名模板)。"""
    literals: set[str] = set()
    has_file_loop = False
    fstring_patterns: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return literals, False, fstring_patterns

    def walk(node: ast.AST, in_loop: bool) -> None:
        nonlocal has_file_loop
        now_loop = in_loop or isinstance(node, (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.GeneratorExp))
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.strip()
            if text:
                literals.add(text)
                base = Path(text).name
                if base:
                    literals.add(base)
        elif isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                else:
                    parts.append("*")
            candidate = Path("".join(parts)).name
            if Path(candidate).suffix.lower() in _TABLE_OR_ARCHIVE_SUFFIXES and "*" in candidate:
                collapsed = re.sub(r"\*+", "*", candidate)
                if not any(ch in _FORBIDDEN_NAME_CHARS for ch in collapsed):
                    fstring_patterns.append(collapsed)
        if now_loop:
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr in _LOOP_FILE_CALLS:
                    if isinstance(func.value, ast.Name) and func.value.id in _LOOP_FILE_NAMES:
                        has_file_loop = True
                    elif func.attr in {"save", "to_excel", "to_csv", "writestr"}:
                        has_file_loop = True
                elif isinstance(func, ast.Name) and func.id in _LOOP_FILE_NAMES:
                    has_file_loop = True
            elif isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == "deliver_files" for t in node.targets):
                    if isinstance(node.value, (ast.ListComp, ast.Call)):
                        has_file_loop = True
        for child in ast.iter_child_nodes(node):
            walk(child, now_loop)

    walk(tree, False)
    return literals, has_file_loop, fstring_patterns


def infer_filename_pattern(names: list[str], *, single_dynamic: bool = False,
                           fstring_patterns: list[str] | None = None) -> tuple[str, list[str]]:
    """保守推断跨月稳定的文件名通配规则与允许扩展名，避免把当月实体的名字写死导致下月误报。"""
    clean = [Path(name).name for name in names if name]
    extensions = sorted({Path(name).suffix.lower() for name in clean if Path(name).suffix})
    if single_dynamic and len(clean) == 1:
        sample = clean[0]
        for candidate in fstring_patterns or []:
            if fnmatch.fnmatchcase(sample.lower(), candidate.lower()):
                return candidate, extensions
        suffix = Path(sample).suffix
        stem = sample[:-len(suffix)] if suffix else sample
        # 把日期/数字段落替换为通配符，保留业务固定后缀（如 2026年03月_对账单.xlsx → *_对账单.xlsx）
        wildcarded = re.sub(r"\d+(?:[-_./年月日]\d+)*[年月日]?", "*", stem)
        wildcarded = re.sub(r"\*+", "*", wildcarded).strip()
        if wildcarded and wildcarded != "*" and any(ch not in "*_- .()（）" for ch in wildcarded):
            return f"{wildcarded}{suffix}", extensions
    if len(extensions) == 1:
        return f"*{extensions[0]}", extensions
    return "*", extensions


def infer_script_output_declaration(
    code: str,
    output_files: list[dict[str, str]],
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """根据脚本代码和本次实际交付文件，自动区分「固定输出文件」与「动态输出文件规则」。

    规则：
    - 脚本中以字面量写死的少量文件保留在 fixed output_files，兼容原有固定流程与改名能力；
    - 脚本在循环中动态生成、f-string 拼接文件名、或单次拆分出大量文件（>5）的非字面量产物，
      收敛为 dynamic 规则（含扩展名、通配符、最少数量和样例文件名），避免锁死当月个数和文件名。
    """
    valid = [
        {"name": str(item["name"]), "ref": str(item["ref"])}
        for item in output_files
        if isinstance(item, dict) and item.get("name") and item.get("ref")
    ]
    if not valid:
        return [], []

    literals, has_file_loop, fstring_patterns = _extract_code_signals(code)
    fixed: list[dict[str, str]] = []
    dynamic: list[dict[str, str]] = []

    for item in valid:
        name = item["name"]
        ref_tail = item["ref"].split("/", 1)[1] if "/" in item["ref"] else name
        if name in literals or ref_tail in literals:
            fixed.append(item)
        else:
            dynamic.append(item)

    # 若脚本没有解析出字面量（或把很多动态文件拼进列表），按数量与循环信号兜底归类（>3 个即视为多文件动态输出）
    if not dynamic and len(fixed) > 3 and has_file_loop:
        dynamic, fixed = fixed, []

    rules: list[dict[str, Any]] = []
    if dynamic:
        names = [item["name"] for item in dynamic]
        single_dynamic = len(names) == 1 and not has_file_loop
        pattern, extensions = infer_filename_pattern(names, single_dynamic=single_dynamic, fstring_patterns=fstring_patterns)
        max_count = 1 if single_dynamic else None
        if single_dynamic:
            label = f"动态命名文件（{pattern}）"
            desc = f"每次运行生成 1 个动态命名的结果文件（参考样例：{names[0]}）"
        else:
            label = f"动态多文件（{pattern}）"
            desc = f"随输入数据动态生成数量和文件名不固定的结果文件（参考样例：{names[0]} 等 {len(names)} 个）"
        rule = OutputFileRule(
            mode="dynamic",
            name=label,
            pattern=pattern,
            extensions=extensions,
            min_count=1,
            max_count=max_count,
            description=desc,
            sample_names=names[:5],
            sample_count=len(names),
        )
        rules.append(rule.model_dump(mode="json"))

    return fixed, rules


def evaluate_output_file_rules(
    steps: list[Any],
    deliveries: list[dict[str, Any]],
    *,
    consumed_refs: set[str] | None = None,
    step_id: int | None = None,
) -> list[dict[str, Any]]:
    """按步骤的 output_file_rules 校验实际交付文件（固定规则核对精确名，动态规则按模式/格式/数量范围核对）。"""
    checks: list[dict[str, Any]] = []
    consumed = consumed_refs or set()
    by_step: dict[int, list[dict[str, Any]]] = {}
    for item in deliveries:
        sid = item.get("step_id")
        if isinstance(sid, int):
            by_step.setdefault(sid, []).append(item)

    for step in steps:
        if step_id is not None and step.id != step_id:
            continue
        if step.kind not in {"python", "logic"}:
            continue
        if not has_explicit_output_rules(step.params):
            continue
        rules = step_output_file_rules(step.output, step.params, consumed_refs=consumed, include_legacy_fixed=True)
        if not rules:
            continue

        pool = list(by_step.get(step.id, []))
        fixed_rules = [rule for rule in rules if rule.mode == "fixed"]
        dynamic_rules = [rule for rule in rules if rule.mode == "dynamic"]

        for index, rule in enumerate(fixed_rules):
            matched = [item for item in pool if matches_output_rule(item.get("name", ""), rule)]
            pool = [item for item in pool if item not in matched]
            count = len(matched)
            ok = count >= rule.min_count and (rule.max_count is None or count <= rule.max_count)
            checks.append({
                "rule_id": f"output_rule_{step.id}_fixed_{index}",
                "rule_type": "output_file_rule",
                "description": f"固定输出文件「{rule.name}」",
                "status": "pass" if ok else "fail",
                "severity": "error",
                "expected": rule.name,
                "actual": [item.get("name") for item in matched] if matched else "未生成",
                "message": "" if ok else f"第 {step.id} 步未按规则生成固定输出文件「{rule.name}」",
            })

        for index, rule in enumerate(dynamic_rules):
            matched = [item for item in pool if matches_output_rule(item.get("name", ""), rule)]
            pool = [item for item in pool if item not in matched]
            count = len(matched)
            too_few = count < rule.min_count
            too_many = rule.max_count is not None and count > rule.max_count
            ok = not too_few and not too_many
            label = rule_display_name(rule)
            if ok:
                msg = ""
            elif too_few:
                actual_names = [item.get("name") for item in by_step.get(step.id, [])][:5]
                hint = f"（实际产出：{', '.join(actual_names)}）" if actual_names else "（未生成任何文件）"
                msg = (f"第 {step.id} 步符合规则「{label}」的输出文件数量为 {count}，少于要求的最少 {rule.min_count} 个"
                       f"{hint}")
            else:
                msg = f"第 {step.id} 步符合规则「{label}」的输出文件数量为 {count}，超过上限 {rule.max_count} 个"
            checks.append({
                "rule_id": f"output_rule_{step.id}_dyn_{index}",
                "rule_type": "output_file_rule",
                "description": f"输出文件规则「{label}」",
                "status": "pass" if ok else "fail",
                "severity": "error",
                "expected": rule_summary_text(rule),
                "actual": f"{count} 个文件" + (f"（如 {matched[0]['name']}）" if matched else ""),
                "message": msg,
            })

        if pool and (fixed_rules or dynamic_rules):
            unmatched_names = [str(item.get("name") or "") for item in pool if item.get("name")]
            if unmatched_names:
                preview = "、".join(unmatched_names[:5]) + (f" 等 {len(unmatched_names)} 个" if len(unmatched_names) > 5 else "")
                checks.append({
                    "rule_id": f"output_rule_{step.id}_extra",
                    "rule_type": "output_file_rule",
                    "description": f"第 {step.id} 步规则外输出文件提示",
                    "status": "warn",
                    "severity": "warning",
                    "expected": "符合已配置的输出文件规则",
                    "actual": preview,
                    "message": f"本次额外生成了 {len(unmatched_names)} 个未命中已设规则的文件：{preview}（均已正常保留交付）",
                })
    return checks
