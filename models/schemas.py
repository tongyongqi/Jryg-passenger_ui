"""
数据模型 — Pydantic 定义测试步骤、用例、套件、报告

断言类型（纯传统，无 AI）：
- element_exists:    元素是否存在
- element_visible:   元素是否可见
- element_text:      元素文本是否匹配（支持 ==/contains/regex）
- page_path:         当前页面路径是否匹配
- screenshot:        截图保存（人工查看）
- element_count:     元素数量是否匹配
"""

from __future__ import annotations

import time
from datetime import datetime
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class StepType(str, Enum):
    """步骤类型"""
    ACTION = "action"        # UI 操作
    ASSERTION = "assertion"  # 断言验证


class StepStatus(str, Enum):
    """步骤状态"""
    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    ERROR = "error"


class AssertionType(str, Enum):
    """传统断言类型"""
    ELEMENT_EXISTS = "element_exists"
    ELEMENT_VISIBLE = "element_visible"
    ELEMENT_TEXT = "element_text"
    ELEMENT_COUNT = "element_count"
    ELEMENT_BY_TEXT = "element_by_text"  # 检查是否存在包含指定文本的元素
    PAGE_PATH = "page_path"
    SCREENSHOT = "screenshot"


class AssertOperator(str, Enum):
    """断言操作符（用于 element_text / element_count）"""
    EQ = "=="          # 等于
    NE = "!="          # 不等于
    CONTAINS = "contains"  # 包含
    NOT_CONTAINS = "not_contains"  # 不包含
    REGEX = "regex"    # 正则匹配
    GT = ">"           # 大于（数量）
    GTE = ">="         # 大于等于（数量）
    LT = "<"           # 小于（数量）
    LTE = "<="         # 小于等于（数量）


class TestStep(BaseModel):
    """测试步骤"""
    # 基本信息
    step_id: str = Field(default_factory=lambda: f"step-{int(time.time()*1000)}")
    title: str = ""
    type: StepType = StepType.ACTION
    status: StepStatus = StepStatus.PENDING

    # ACTION 字段
    action: Optional[str] = None        # tap/input/scroll/back/navigate/wait/long_press
    selector: Optional[str] = None      # CSS 选择器
    value: Optional[str] = None         # 输入文本 / 导航 URL / 等待秒数 / 滚动方向

    # ASSERTION 字段
    assertion: Optional[AssertionType] = None
    operator: Optional[AssertOperator] = None
    expected: Optional[str] = None      # 期望值
    actual: Optional[str] = None        # 实际值（执行后填充）

    # 执行信息
    screenshot_path: Optional[str] = None
    error_message: Optional[str] = None
    duration_ms: float = 0

    def mark_passed(self, actual: Optional[str] = None) -> None:
        self.status = StepStatus.PASSED
        self.actual = actual
        self.duration_ms = 0

    def mark_failed(self, error: str, actual: Optional[str] = None) -> None:
        self.status = StepStatus.FAILED
        self.error_message = error
        self.actual = actual

    def mark_error(self, error: str) -> None:
        self.status = StepStatus.ERROR
        self.error_message = error


class TestCase(BaseModel):
    """测试用例"""
    case_id: str = ""
    title: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    priority: str = "P2"  # P0/P1/P2/P3

    steps: list[TestStep] = Field(default_factory=list)

    # 执行结果
    status: StepStatus = StepStatus.PENDING
    duration_ms: float = 0
    screenshot_paths: list[str] = Field(default_factory=list)

    @property
    def passed_count(self) -> int:
        return sum(1 for s in self.steps if s.status == StepStatus.PASSED)

    @property
    def failed_count(self) -> int:
        return sum(1 for s in self.steps if s.status in (StepStatus.FAILED, StepStatus.ERROR))

    @property
    def total_count(self) -> int:
        return len(self.steps)

    @property
    def is_passed(self) -> bool:
        return all(s.status == StepStatus.PASSED for s in self.steps) if self.steps else False


class TestSuite(BaseModel):
    """测试套件"""
    name: str = ""
    description: str = ""
    ensure_privacy_consent: bool = False
    start_page: Optional[str] = None
    cases: list[TestCase] = Field(default_factory=list)

    # 执行结果
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    duration_ms: float = 0

    @property
    def total_count(self) -> int:
        return len(self.cases)

    @property
    def passed_count(self) -> int:
        return sum(1 for c in self.cases if c.is_passed)

    @property
    def failed_count(self) -> int:
        return sum(1 for c in self.cases if not c.is_passed and c.status != StepStatus.SKIPPED)

    @property
    def pass_rate(self) -> float:
        return (self.passed_count / self.total_count * 100) if self.total_count else 0


class ExecutionReport(BaseModel):
    """执行报告"""
    suite_name: str = ""
    timestamp: str = Field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    total_cases: int = 0
    passed_cases: int = 0
    failed_cases: int = 0
    duration_ms: float = 0
    cases: list[TestCase] = Field(default_factory=list)

    @property
    def pass_rate(self) -> float:
        return (self.passed_cases / self.total_cases * 100) if self.total_cases else 0
