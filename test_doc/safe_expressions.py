"""
test_doc/safe_expressions.py

檢查「LLM 寫的 Python 運算式」是否安全，再交給 pytest 產生器寫進測試檔。

為什麼需要：測試案例的輸入與預期結果，是 LLM 寫的 Python 運算式字串，
產生的測試檔會被 pytest 「執行」。如果被分析的程式碼裡被人埋了誘導 LLM 的內容
（prompt injection），LLM 可能吐出 `__import__('os').system('...')` 這種東西，
照單全收寫進測試檔，一跑 pytest 就等於執行了惡意程式。

所以做法是「白名單」：運算式必須能被 ast 解析，而且只能由下列元素組成 ——
  - 字面值（數字、字串、None、True/False）與 list / tuple / set / dict
  - 運算（+ - * / ** 比較、and/or、三元運算）、索引與切片、f-string
  - 呼叫與屬性存取，但名稱與屬性不能以底線開頭（擋掉 __import__、__class__、__builtins__ 這類）
通過檢查後，產生器不是把原字串貼進去，而是用 ast.unparse 從解析結果「重新產生」程式碼。

這裡只做「結構」檢查；運算式裡用到的名稱（能不能 import、從哪裡 import），由產生器判斷。
"""

import ast
import builtins
from dataclasses import dataclass
from typing import Set

MAX_EXPRESSION_LENGTH = 500

_EXCEPTION_NAMES = {
    name
    for name, value in vars(builtins).items()
    if isinstance(value, type) and issubclass(value, BaseException)
}

# 允許直接使用、不需要 import 的內建名稱。刻意不含 open、eval、exec、compile、getattr、
# type、vars、globals、__import__ 這類可以用來讀寫檔案或繞過檢查的東西
SAFE_BUILTIN_NAMES = {
    "int", "float", "str", "bool", "bytes", "bytearray", "list", "dict", "set", "frozenset",
    "tuple", "complex", "range", "len", "abs", "min", "max", "sum", "round", "sorted",
    "reversed", "enumerate", "zip", "repr", "ord", "chr", "divmod",
} | _EXCEPTION_NAMES

# 允許使用的標準庫模組：只收「純計算、不碰檔案/網路/系統」的。
# 刻意不含 os、sys、subprocess、shutil、pathlib（可以寫刪檔案）、socket、importlib。
# 如果你的專案需要別的（例如 pathlib），在這裡加，但請先確認它不會被拿來做壞事
SAFE_MODULES = {
    "math", "decimal", "fractions", "datetime", "collections", "string",
    "json", "statistics", "itertools",
}

_ALLOWED_NODES = (
    ast.Expression, ast.Constant, ast.Name, ast.List, ast.Tuple, ast.Set, ast.Dict,
    ast.UnaryOp, ast.BinOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Call, ast.keyword,
    ast.Attribute, ast.Subscript, ast.Slice, ast.JoinedStr, ast.FormattedValue,
    ast.operator, ast.unaryop, ast.boolop, ast.cmpop, ast.expr_context,
)


class UnsafeExpression(ValueError):
    """運算式不合法或不安全；訊息就是原因，會被寫進 skip 的說明裡"""


@dataclass
class ParsedExpression:
    tree: ast.expr       # 解析後的運算式
    source: str          # 用 ast.unparse 重新產生的程式碼，可以安全地寫進測試檔
    names: Set[str]     # 運算式裡用到的所有名稱（變數、函式、類別、模組）


def parse_safe_expression(text: str) -> ParsedExpression:
    text = (text or "").strip()
    if not text:
        raise UnsafeExpression("空的運算式")
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise UnsafeExpression(f"運算式太長（超過 {MAX_EXPRESSION_LENGTH} 個字元）")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as e:
        raise UnsafeExpression(f"語法錯誤：{e.msg}") from None
    except (ValueError, RecursionError, MemoryError):
        raise UnsafeExpression("無法解析的運算式") from None

    names: Set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise UnsafeExpression(f"不允許的語法：{type(node).__name__}")
        if isinstance(node, ast.Name):
            if node.id.startswith("_"):
                raise UnsafeExpression(f"不允許使用底線開頭的名稱：{node.id}")
            names.add(node.id)
        elif isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise UnsafeExpression(f"不允許存取底線開頭的屬性：{node.attr}")
        elif isinstance(node, ast.Call) and not isinstance(node.func, (ast.Name, ast.Attribute)):
            raise UnsafeExpression("不允許呼叫運算結果（只能呼叫名稱或屬性）")
        elif isinstance(node, ast.BinOp):
            _check_binary_operation(node)
    return ParsedExpression(tree=tree.body, source=ast.unparse(tree.body), names=names)


def _check_binary_operation(node: ast.BinOp) -> None:
    """擋掉 `9 ** 9 ** 9` 這種會讓測試卡死或耗盡記憶體的運算"""
    if isinstance(node.op, (ast.Pow, ast.LShift)):
        right = node.right
        is_small_int = (
            isinstance(right, ast.Constant)
            and isinstance(right.value, int)
            and not isinstance(right.value, bool)
            and 0 <= right.value <= 64
        )
        if not is_small_int:
            raise UnsafeExpression("次方與位移的指數必須是 0 到 64 之間的整數常數（避免耗盡資源）")
    if isinstance(node.op, ast.Mult):
        for operand in (node.left, node.right):
            if (
                isinstance(operand, ast.Constant)
                and isinstance(operand.value, int)
                and operand.value > 10_000_000
            ):
                raise UnsafeExpression("乘數過大（避免耗盡記憶體）")
