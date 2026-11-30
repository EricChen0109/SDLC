"""
test_doc/__init__.py

這個功能模組對外只暴露一個東西：get_feature()（跟其他功能是同一個模式）。

一個功能可以有多種輸出：
  - 主要輸出（generator）：docx 測試文件
  - 額外輸出（extra_outputs）：pytest 測試程式
分析與 LLM 只做一次，兩種輸出共用同一份結果，所以不會多花 token。
"""

from core.base import ExtraOutput, Feature
from test_doc.analyzer import TargetAnalyzer
from test_doc.generator import PlanDocxGenerator
from test_doc.llm_enhancer import enhance_with_test_cases
from test_doc.pytest_generator import PytestGenerator


def get_feature() -> Feature:
    return Feature(
        key="test_doc",
        display_name="測試文件",
        analyzer=TargetAnalyzer(),
        generator=PlanDocxGenerator(),
        llm_enhancer=enhance_with_test_cases,
        extra_outputs=[
            ExtraOutput(name="test_doc_pytest", label="pytest 測試程式", generator=PytestGenerator()),
        ],
    )
