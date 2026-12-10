"""
判断层 — 传统断言引擎（无 AI）

支持以下断言类型：
- element_exists:    检查元素是否存在
- element_visible:   检查元素是否可见
- element_text:      检查元素文本是否符合预期（==/contains/regex 等）
- element_count:     检查匹配元素的数量
- page_path:         检查当前页面路径
- screenshot:        截图保存（供人工查看）
"""

from __future__ import annotations

import re
import time
from typing import Optional

from loguru import logger

from config import config
from engine.automator_engine import AutomatorEngine
from models.schemas import AssertionType, AssertOperator, TestStep, StepStatus


class Asserter:
    """传统断言引擎"""

    def __init__(self, engine: AutomatorEngine) -> None:
        self.engine = engine

    def run_assertion(self, step: TestStep) -> tuple[bool, str, Optional[str]]:
        """执行断言步骤

        Returns:
            (是否通过, 错误信息, 实际值)
        """
        atype = step.assertion
        if not atype:
            return False, "断言类型未指定", None

        if atype == AssertionType.ELEMENT_EXISTS:
            return self._assert_element_exists(step)
        elif atype == AssertionType.ELEMENT_VISIBLE:
            return self._assert_element_visible(step)
        elif atype == AssertionType.ELEMENT_TEXT:
            return self._assert_element_text(step)
        elif atype == AssertionType.ELEMENT_COUNT:
            return self._assert_element_count(step)
        elif atype == AssertionType.ELEMENT_BY_TEXT:
            return self._assert_element_by_text(step)
        elif atype == AssertionType.PAGE_PATH:
            return self._assert_page_path(step)
        elif atype == AssertionType.SCREENSHOT:
            return self._assert_screenshot(step)
        else:
            return False, f"不支持的断言类型: {atype}", None

    # ============================================
    # 元素断言
    # ============================================

    def _wait_for_element(self, selector: str, timeout: Optional[float] = None) -> bool:
        """在桥接层的统一截止时间内等待元素出现。"""
        timeout = config.execution.element_timeout if timeout is None else timeout
        return self.engine.try_element(selector, timeout)

    def _assert_element_exists(self, step: TestStep) -> tuple[bool, str, Optional[str]]:
        selector = step.selector or ""
        if not selector:
            return False, "element_exists 断言缺少 selector", None

        state = self.engine.query_elements(selector, config.execution.element_timeout)
        actual = "存在" if state["exists"] else "不存在"
        if state["exists"]:
            return True, "", actual
        return False, f"元素未找到: {selector}，当前页面: {state['path']}", actual

    def _assert_element_visible(self, step: TestStep) -> tuple[bool, str, Optional[str]]:
        selector = step.selector or ""
        if not selector:
            return False, "element_visible 断言缺少 selector", None

        state = self.engine.query_elements(selector, config.execution.element_timeout, visible=True)
        actual = "可见" if state["visible"] else "不可见"
        if state["visible"]:
            return True, "", actual
        return False, f"元素不存在或不可见: {selector}，当前页面: {state['path']}", actual

    def _assert_element_text(self, step: TestStep) -> tuple[bool, str, Optional[str]]:
        selector = step.selector or ""
        expected = step.expected or ""
        operator = step.operator or AssertOperator.EQ

        if not selector:
            return False, "element_text 断言缺少 selector", None

        # 通过 evaluate 获取元素文本
        try:
            actual_text = self.engine.evaluate(
                f"document.querySelector({repr(selector)})?.textContent?.trim() || ''"
            )
        except Exception as e:
            return False, f"获取元素文本失败: {e}", None

        actual_text = str(actual_text or "").strip()
        passed, error = self._compare_text(actual_text, expected, operator)

        if passed:
            return True, "", actual_text
        return False, error, actual_text

    def _assert_element_count(self, step: TestStep) -> tuple[bool, str, Optional[str]]:
        selector = step.selector or ""
        expected = step.expected or "0"
        operator = step.operator or AssertOperator.EQ

        if not selector:
            return False, "element_count 断言缺少 selector", None

        try:
            count = self.engine.element_count(selector)
        except Exception as e:
            return False, f"获取元素数量失败: {e}", None

        actual_count = int(count or 0)
        expected_count = int(expected)

        passed, error = self._compare_count(actual_count, expected_count, operator)
        actual = str(actual_count)

        if passed:
            return True, "", actual
        return False, error, actual

    def _assert_element_by_text(self, step: TestStep) -> tuple[bool, str, Optional[str]]:
        """检查是否存在包含指定文本的元素"""
        text = step.expected or step.value or ""
        if not text:
            return False, "element_by_text 断言缺少 expected（要查找的文本）", None

        found = self.engine.element_by_text(text)
        actual = "存在" if found else "不存在"
        if found:
            return True, "", actual
        return False, f"未找到包含文本 '{text}' 的元素", actual

    # ============================================
    # 页面断言
    # ============================================

    def _assert_page_path(self, step: TestStep) -> tuple[bool, str, Optional[str]]:
        expected = step.expected or ""
        operator = step.operator or AssertOperator.CONTAINS

        try:
            actual_path = self.engine.current_page_path()
        except Exception as e:
            return False, f"获取页面路径失败: {e}", None

        actual = actual_path
        passed, error = self._compare_text(actual_path, expected, operator)

        if passed:
            return True, "", actual
        return False, error, actual

    # ============================================
    # 截图断言
    # ============================================

    def _assert_screenshot(self, step: TestStep) -> tuple[bool, str, Optional[str]]:
        """截图断言 — 仅保存截图供人工查看，始终返回通过"""
        filename = step.value or f"screenshot_{int(time.time())}.png"
        try:
            path = self.engine.screenshot(filename)
            return True, "", path
        except Exception as e:
            return False, f"截图失败: {e}", None

    # ============================================
    # 比较逻辑
    # ============================================

    def _compare_text(
        self, actual: str, expected: str, op: AssertOperator
    ) -> tuple[bool, str]:
        """文本比较"""
        if op == AssertOperator.EQ:
            if actual == expected:
                return True, ""
            return False, f"文本不匹配: 期望='{expected}', 实际='{actual}'"
        elif op == AssertOperator.NE:
            if actual != expected:
                return True, ""
            return False, f"文本不应等于: '{actual}'"
        elif op == AssertOperator.CONTAINS:
            if expected in actual:
                return True, ""
            return False, f"文本不包含: 期望包含='{expected}', 实际='{actual}'"
        elif op == AssertOperator.NOT_CONTAINS:
            if expected not in actual:
                return True, ""
            return False, f"文本不应包含: '{expected}', 实际='{actual}'"
        elif op == AssertOperator.REGEX:
            if re.search(expected, actual):
                return True, ""
            return False, f"正则不匹配: pattern='{expected}', 实际='{actual}'"
        else:
            return False, f"文本断言不支持操作符: {op}"

    def _compare_count(
        self, actual: int, expected: int, op: AssertOperator
    ) -> tuple[bool, str]:
        """数量比较"""
        ops = {
            AssertOperator.EQ: lambda a, e: a == e,
            AssertOperator.NE: lambda a, e: a != e,
            AssertOperator.GT: lambda a, e: a > e,
            AssertOperator.GTE: lambda a, e: a >= e,
            AssertOperator.LT: lambda a, e: a < e,
            AssertOperator.LTE: lambda a, e: a <= e,
        }
        if op not in ops:
            return False, f"数量断言不支持操作符: {op}"
        if ops[op](actual, expected):
            return True, ""
        return False, f"数量不匹配: 期望 {op} {expected}, 实际={actual}"
