"""
test_doc/pytest_generator.py

實作 BaseGenerator：把 TargetInfo.test_cases（結構化的測試案例）轉成可以用 pytest 執行的 .py 檔案。

輸出是一個資料夾（不是單一檔案）：
  conftest.py                      讓 pytest 找得到被測試的程式碼（把 import 根目錄加進 sys.path）
  test_generated_<模組名稱>.py      每個被測試的模組一個測試檔

設計原則：
1. 每個案例要嘛轉成「真的能跑」的測試，要嘛轉成「標記 skip 並寫明原因」的測試。
   不會產生「必定失敗」或「假裝通過」的測試。會 skip 的情況包括：
   運算式不安全或有語法錯誤、參數名稱不存在、缺必填參數、用到無法解析的名稱、
   預期結果標示「需人工確認」。
2. LLM 寫的運算式不會原樣貼進測試檔（見 safe_expressions.py），
   而是通過白名單檢查後，用 ast.unparse 重新產生程式碼。
3. 測試檔本身不會因為某一個案例有問題而整個壞掉（匯入失敗、語法錯誤）：
   有問題的案例只會變成一個 skip 的測試。
"""

import ast
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from core.base import BaseGenerator, NothingToGenerate
from core.models import AnalysisResult
from test_doc.models import GENERATED_MARKER, TEST_DOC_EXTRA_KEY, CaseSpec, TargetInfo
from test_doc.safe_expressions import (
    SAFE_BUILTIN_NAMES,
    SAFE_MODULES,
    ParsedExpression,
    UnsafeExpression,
    parse_safe_expression,
)

TEST_FILE_PREFIX = "test_generated_"
UNKNOWN_EXPECTED_MESSAGE = "預期結果需人工確認，請補上斷言"


class PytestGenerator(BaseGenerator):
    def generate(self, analysis_result: AnalysisResult, output_path: str) -> str:
        data = analysis_result.extra.get(TEST_DOC_EXTRA_KEY)
        if data is None:
            raise ValueError(
                "分析結果裡找不到測試文件資料，請確認這個 Generator 搭配的是 TargetAnalyzer"
            )

        by_module: Dict[str, List[TargetInfo]] = defaultdict(list)
        unimportable_files: Set[str] = set()
        for target in data.targets:
            if not target.test_cases:
                continue
            if target.module_name is None:
                unimportable_files.add(target.file_path)
                continue
            by_module[target.module_name].append(target)
        for file_path in sorted(unimportable_files):
            print(f"[略過] {file_path}：檔名不是合法的 Python 模組名稱，無法 import，不產生測試")

        if not by_module:
            raise NothingToGenerate("沒有任何測試案例可以轉成程式碼（請先啟用 LLM 產生測試案例）")

        os.makedirs(output_path, exist_ok=True)
        _remove_previous_outputs(output_path)

        import_roots: List[str] = []
        total = skipped = 0
        for module_name in sorted(by_module):
            targets = sorted(by_module[module_name], key=lambda t: t.key)
            builder = _TestModuleBuilder(module_name, data.symbols)
            for target in targets:
                builder.add_target(target)
            file_name = TEST_FILE_PREFIX + module_name.replace(".", "_") + ".py"
            _write(os.path.join(output_path, file_name), builder.render())
            if targets[0].import_root not in import_roots:
                import_roots.append(targets[0].import_root)
            total += builder.total
            skipped += builder.skipped

        _write(os.path.join(output_path, "conftest.py"), _render_conftest(import_roots))
        print(
            f"[資訊] pytest 測試共 {total} 個：可直接執行 {total - skipped} 個，"
            f"標記為 skip {skipped} 個（原因寫在各測試的 skip reason，用 pytest -rs 可以看到）"
        )
        return output_path


# =====================================================================
# 輸出檔案的處理
# =====================================================================


def _write(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _remove_previous_outputs(directory: str) -> None:
    """重新產生前，清掉上一次自己產生的檔案（靠第一行的標記辨認），不會動到其他人放進來的檔案"""
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        if not (name.endswith(".py") and os.path.isfile(path)):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                if f.readline().strip() == GENERATED_MARKER:
                    os.remove(path)
        except (OSError, UnicodeDecodeError):
            continue


def _render_conftest(import_roots: List[str]) -> str:
    roots = ",\n    ".join(repr(root) for root in import_roots)
    return f'''{GENERATED_MARKER}
"""由 paper 的 test_doc 功能自動產生。

讓 pytest 找得到被測試的程式碼：把「被測試程式碼的 import 根目錄」加進 sys.path。
- 預設路徑是產生測試當下的路徑。程式碼搬了位置、或在別台電腦上執行時，
  可以用環境變數 PAPER_SOURCE_ROOTS 覆蓋（多個路徑用 "{os.pathsep}" 分隔）。
- 如果把這些測試檔搬進專案自己的 tests/ 資料夾，通常就不需要這個檔案了。
"""
import os
import sys

_DEFAULT_ROOTS = [
    {roots}
]

_override = os.environ.get("PAPER_SOURCE_ROOTS")
for _root in _override.split(os.pathsep) if _override else _DEFAULT_ROOTS:
    if _root and _root not in sys.path:
        sys.path.insert(0, _root)
'''


# =====================================================================
# 一個測試檔（對應一個被測試的模組）
# =====================================================================


class _CannotGenerate(Exception):
    """這個案例沒辦法轉成可執行的測試；訊息是原因，會寫進 skip 的說明"""


@dataclass
class _Needs:
    """一個測試需要的 import。先收集起來，確定這個測試能產生之後，才加進整個檔案的 import"""
    from_module: Set[str] = field(default_factory=set)               # 從被測試的模組 import 的名稱
    from_others: Dict[str, Set[str]] = field(default_factory=lambda: defaultdict(set))
    stdlib: Set[str] = field(default_factory=set)
    asyncio: bool = False

def _require_owner(target: TargetInfo) -> str:
    """
    建構子、實例方法、類別方法、property 一定有所屬類別（call_style 就是由「有沒有 owner」推出來的）。
    這個函式把 Optional[str] 收窄成 str，讓型別檢查器（Pylance / mypy）放心；
    萬一資料不一致，也會變成一個 skip 的測試，而不是產生出 `None(...)` 這種壞掉的程式碼。
    """
    if target.owner is None:
        raise _CannotGenerate("這個對象沒有所屬類別，無法產生呼叫程式碼")
    return target.owner

class _TestModuleBuilder:
    def __init__(self, module_name: str, symbols: Dict[str, List[str]]) -> None:
        self.module_name = module_name
        self.symbols = symbols
        self.total = 0
        self.skipped = 0
        self._blocks: List[str] = []
        self._used_test_names: Set[str] = set()
        self._needs = _Needs()

    def add_target(self, target: TargetInfo) -> None:
        self._blocks.append(f"# ---- {target.qualified_name} ----")
        for index, case in enumerate(target.test_cases, 1):
            test_name = self._unique_test_name(target, index, case)
            self.total += 1
            needs = _Needs()
            try:
                body, will_skip = self._build_body(target, case, needs)
            except _CannotGenerate as e:
                self.skipped += 1
                self._blocks.append(self._render_skipped(case, test_name, str(e)))
                continue
            self._merge_needs(needs)
            if will_skip:
                self.skipped += 1
            lines = [f"def {test_name}():", f"    {self._doc(case)!r}"]
            lines += [f"    {line}" for line in body]
            self._blocks.append("\n".join(lines))

    def render(self) -> str:
        needs = self._needs
        header = [
            GENERATED_MARKER,
            '"""由 paper 的 test_doc 功能自動產生的測試：' + self.module_name,
            "",
            "這些測試案例是 LLM 依程式碼「現在的行為」反推出來的，執行前請先人工檢閱：",
            "- 標示 skip 的測試：案例無法自動轉成可執行的程式碼，或預期結果需要人工確認，原因寫在 skip reason。",
            "- 通過的測試只代表「程式目前的行為符合這個案例」，不代表這個行為本身是對的。",
            '"""',
        ]
        imports = []
        stdlib = sorted(needs.stdlib | ({"asyncio"} if needs.asyncio else set()))
        imports += [f"import {name}" for name in stdlib]
        imports += ["import pytest", ""]
        if needs.from_module:
            imports.append(f"from {self.module_name} import {', '.join(sorted(needs.from_module))}")
        for module in sorted(needs.from_others):
            imports.append(f"from {module} import {', '.join(sorted(needs.from_others[module]))}")
        return "\n".join(header + [""] + imports + ["", ""] + ["\n\n\n".join(self._blocks)]) + "\n"

    # ---------- 組出一個測試的內容 ----------

    def _build_body(
        self, target: TargetInfo, case: CaseSpec, needs: _Needs
    ) -> Tuple[List[str], bool]:
        """回傳 (測試函式的內容, 這個測試最後會不會 skip)。沒辦法產生就丟 _CannotGenerate"""
        style = target.call_style
        if style == "unsupported":
            raise _CannotGenerate("setter / deleter 沒辦法單獨呼叫")

        inputs: Dict[str, ParsedExpression] = {}
        if style != "property":
            allowed = {p.name for p in target.parameters if not p.name.startswith("*")}
            unknown = [name for name in case.inputs if name not in allowed]
            if unknown:
                raise _CannotGenerate(f"輸入含有不存在的參數：{', '.join(unknown)}")
            missing = [
                p.name
                for p in target.parameters
                if p.default_value is None and not p.name.startswith("*") and p.name not in case.inputs
            ]
            if missing:
                raise _CannotGenerate(f"缺少必填參數：{', '.join(missing)}")
            for name, text in case.inputs.items():
                inputs[name] = self._expression(text, f"參數 {name}", needs)
        arguments = ", ".join(f"{name}={expr.source}" for name, expr in inputs.items())

        lines: List[str] = []
        if style in ("instance", "property"):
            lines.append(f"obj = {self._build_setup(target, case, needs)}")

        if style == "function":
            needs.from_module.add(target.name)
            call = f"{target.name}({arguments})"
        elif style == "constructor":
            owner = _require_owner(target)
            needs.from_module.add(owner)
            call = f"{owner}({arguments})"
        elif style == "class":
            owner = _require_owner(target)
            needs.from_module.add(owner)
            call = f"{owner}.{target.name}({arguments})"
        elif style == "instance":
            call = f"obj.{target.name}({arguments})"
        else:  # property：讀取屬性，不是呼叫
            call = f"obj.{target.name}"
        if target.is_async and style in ("function", "class", "instance"):
            needs.asyncio = True
            call = f"asyncio.run({call})"

        if case.expected_exception:
            exception = self._expression(case.expected_exception, "預期例外", needs)
            if not isinstance(exception.tree, (ast.Name, ast.Attribute)):
                raise _CannotGenerate("預期例外必須是例外類別的名稱")
            lines += [f"with pytest.raises({exception.source}):", f"    {call}"]
            return lines, False
        if case.expected is None:
            lines += [call, f"pytest.skip({UNKNOWN_EXPECTED_MESSAGE!r})"]
            return lines, True
        expected = self._expression(case.expected, "預期結果", needs)
        lines += [f"result = {call}", _assertion(expected)]
        return lines, False

    def _build_setup(self, target: TargetInfo, case: CaseSpec, needs: _Needs) -> str:
        """測試「方法」需要先有物件：用 LLM 給的 setup，沒給就嘗試用無參數的建構子"""
        if case.setup:
            return self._expression(case.setup, "setup", needs).source
        required = [
            p.name
            for p in (target.owner_init_parameters or [])
            if p.default_value is None and not p.name.startswith("*")
        ]
        if required:
            raise _CannotGenerate(
                f"沒有 setup，而類別 {target.owner} 的建構子需要必填參數：{', '.join(required)}"
            )
        owner = _require_owner(target)
        needs.from_module.add(owner)
        return f"{owner}()"

    def _expression(self, text: str, label: str, needs: _Needs) -> ParsedExpression:
        try:
            parsed = parse_safe_expression(text)
        except UnsafeExpression as e:
            raise _CannotGenerate(f"{label}：{e}") from None
        for name in sorted(parsed.names):
            self._resolve_name(name, label, needs)
        return parsed

    def _resolve_name(self, name: str, label: str, needs: _Needs) -> None:
        """運算式裡的每個名稱，必須能判斷出來源：安全的內建、安全的標準庫、或專案裡定義的"""
        if name in SAFE_BUILTIN_NAMES:
            return
        if name in SAFE_MODULES:
            needs.stdlib.add(name)
            return
        modules = self.symbols.get(name, [])
        if self.module_name in modules:
            needs.from_module.add(name)
        elif len(modules) == 1:
            needs.from_others[modules[0]].add(name)
        elif len(modules) > 1:
            raise _CannotGenerate(f"{label}：名稱 {name} 在專案裡有多個定義，無法確定是哪一個")
        else:
            raise _CannotGenerate(f"{label}：未知或不允許使用的名稱 {name}")

    # ---------- 小工具 ----------

    def _merge_needs(self, needs: _Needs) -> None:
        self._needs.from_module |= needs.from_module
        for module, names in needs.from_others.items():
            self._needs.from_others[module] |= names
        self._needs.stdlib |= needs.stdlib
        self._needs.asyncio = self._needs.asyncio or needs.asyncio

    def _unique_test_name(self, target: TargetInfo, index: int, case: CaseSpec) -> str:
        base = re.sub(r"[^0-9A-Za-z_]", "_", target.qualified_name)
        name = f"test_{base}_{index}_{case.category}"
        while name in self._used_test_names:
            name += "_"
        self._used_test_names.add(name)
        return name

    def _doc(self, case: CaseSpec) -> str:
        return case.title + (f"（{case.description}）" if case.description else "")

    def _render_skipped(self, case: CaseSpec, test_name: str, reason: str) -> str:
        spec = (
            f"輸入={json.dumps(case.inputs, ensure_ascii=False)}；setup={case.setup}；"
            f"預期={case.expected}；預期例外={case.expected_exception}"
        )
        doc = f"{self._doc(case)}｜原始規格：{spec}"
        return "\n".join(
            [
                f"@pytest.mark.skip(reason={('無法自動轉成可執行的測試：' + reason)!r})",
                f"def {test_name}():",
                f"    {doc!r}",
            ]
        )


def _assertion(expected: ParsedExpression) -> str:
    """依預期值的樣子選斷言：None/布林用 is（嚴格），浮點數用 pytest.approx（避免浮點誤差），其他用 =="""
    tree = expected.tree
    if isinstance(tree, ast.UnaryOp) and isinstance(tree.op, (ast.USub, ast.UAdd)):
        tree_value = tree.operand
    else:
        tree_value = tree
    if isinstance(tree_value, ast.Constant):
        if tree_value.value is None:
            return "assert result is None"
        if isinstance(tree_value.value, bool):
            return f"assert result is {tree_value.value}"
        if isinstance(tree_value.value, float):
            return f"assert result == pytest.approx({expected.source})"
    return f"assert result == {expected.source}"
