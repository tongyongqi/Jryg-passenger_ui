"""
编排层 — 测试执行流水线

负责：
1. 加载测试套件 JSON
2. 连接微信开发者工具
3. 按顺序执行每个用例的每个步骤
4. ACTION 步骤：tap/input/scroll/back/navigate/wait/long_press
5. ASSERTION 步骤：调用传统断言引擎验证
6. 失败时自动截图
7. 生成 HTML/JSON 报告
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from loguru import logger
from rich.console import Console
from rich.table import Table

from asserter.assertion_engine import Asserter
from config import config
from engine.automator_engine import AutomatorEngine
from models.schemas import (
    AssertionType,
    StepStatus,
    StepType,
    TestCase,
    StepType as ST,
    TestStep,
    TestSuite,
    ExecutionReport,
)

console = Console()


class TestRunner:
    """测试执行调度器"""

    def __init__(self) -> None:
        self.engine = AutomatorEngine()
        self.asserter: Optional[Asserter] = None
        self.report: Optional[ExecutionReport] = None

    # ============================================
    # 用例加载
    # ============================================

    def load_suite(self, suite_path: str) -> TestSuite:
        """从 JSON 文件加载测试套件"""
        path = Path(suite_path)
        if not path.exists():
            raise FileNotFoundError(f"测试套件文件不存在: {suite_path}")

        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        suite = TestSuite(**data)
        logger.info(f"加载测试套件: {suite.name} ({suite.total_count} 个用例)")
        return suite

    # ============================================
    # 执行入口
    # ============================================

    def run_suite(self, suite_path: str) -> ExecutionReport:
        """执行测试套件"""
        suite = self.load_suite(suite_path)

        console.print(f"\n[bold cyan]{'='*60}[/bold cyan]")
        console.print(f"[bold]测试套件:[/bold] {suite.name}")
        console.print(f"[bold]用例数:[/bold]   {suite.total_count}")
        console.print(f"[bold cyan]{'='*60}[/bold cyan]\n")

        # 连接引擎
        self.engine.connect()
        self.asserter = Asserter(self.engine)

        suite.start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        start_ts = time.time()
        try:
            if suite.start_page:
                self.engine.relaunch(suite.start_page)
            if suite.ensure_privacy_consent:
                self.engine.ensure_privacy_consent()
        except Exception:
            self.engine.disconnect()
            raise

        passed = 0
        failed = 0

        for i, case in enumerate(suite.cases, 1):
            console.print(f"\n[bold yellow][{i}/{suite.total_count}][/bold yellow] {case.title}")

            # 确保引擎已连接（上次用例超时可能导致桥接重启）
            if not self.engine._connected:
                try:
                    self.engine.connect()
                except Exception as e:
                    console.print(f"  [red]引擎重连失败: {e}[/red]")
                    case.status = StepStatus.FAILED
                    failed += 1
                    continue

            case_start = time.time()
            self._run_case(case)
            case.duration_ms = (time.time() - case_start) * 1000

            if case.is_passed:
                passed += 1
                console.print(f"  [green]✓ 通过[/green] ({case.duration_ms:.0f}ms)")
            else:
                failed += 1
                console.print(f"  [red]✗ 失败[/red] ({case.duration_ms:.0f}ms)")

        suite.end_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        suite.duration_ms = (time.time() - start_ts) * 1000

        # 断开连接
        self.engine.disconnect()

        # 生成报告
        self.report = ExecutionReport(
            suite_name=suite.name,
            total_cases=suite.total_count,
            passed_cases=passed,
            failed_cases=failed,
            duration_ms=suite.duration_ms,
            cases=suite.cases,
        )

        self._print_summary(self.report)
        self._save_report(self.report)
        return self.report

    # ============================================
    # 用例执行
    # ============================================

    def _run_case(self, case: TestCase) -> None:
        """执行单个测试用例"""
        case.status = StepStatus.RUNNING

        for step in case.steps:
            step.status = StepStatus.RUNNING
            console.print(f"    [{step.type.value}] {step.title or step.action or step.assertion}")

            step_start = time.time()
            try:
                if step.type == StepType.ACTION:
                    self._run_action_step(step)
                elif step.type == StepType.ASSERTION:
                    self._run_assertion_step(step)

                step.duration_ms = (time.time() - step_start) * 1000

            except Exception as e:
                step.mark_error(str(e))
                step.duration_ms = (time.time() - step_start) * 1000
                logger.error(f"步骤执行异常: {step.title} — {e}")
                if config.execution.screenshot_on_fail and step.assertion != AssertionType.SCREENSHOT:
                    self._take_failure_screenshot(step, case)
                break

            # 失败时截图并终止用例
            if step.status == StepStatus.FAILED:
                if config.execution.screenshot_on_fail and step.assertion != AssertionType.SCREENSHOT:
                    self._take_failure_screenshot(step, case)
                break

        # 判定用例状态
        if all(s.status == StepStatus.PASSED for s in case.steps):
            case.status = StepStatus.PASSED
        else:
            case.status = StepStatus.FAILED

    def _run_action_step(self, step: TestStep) -> None:
        """执行 UI 操作步骤"""
        action = step.action or ""
        selector = step.selector or ""

        if action == "tap":
            self.engine.tap(selector)
        elif action == "tap_by_text":
            self.engine.tap_by_text(step.value or "")
        elif action == "input":
            self.engine.input(selector, step.value or "")
        elif action == "scroll":
            direction = step.value or "down"
            self.engine.scroll(direction=direction)
        elif action == "long_press":
            self.engine.long_press(selector)
        elif action == "back":
            self.engine.go_back()
        elif action == "navigate":
            self.engine.navigate_to(step.value or "")
        elif action == "wait":
            wait_time = float(step.value or "1")
            time.sleep(wait_time)
        else:
            logger.warning(f"未知 action 类型: {action}")

        step.mark_passed()

    def _run_assertion_step(self, step: TestStep) -> None:
        """执行断言步骤"""
        if not self.asserter:
            step.mark_error("断言引擎未初始化")
            return

        passed, error, actual = self.asserter.run_assertion(step)

        if passed:
            step.mark_passed(actual=actual)
            console.print(f"    [green]  ✓[/green] {step.assertion} → {actual or 'OK'}")
        else:
            step.mark_failed(error=error, actual=actual)
            console.print(f"    [red]  ✗[/red] {step.assertion} → {error}")

    # ============================================
    # 截图
    # ============================================

    def _take_failure_screenshot(self, step: TestStep, case: TestCase) -> None:
        """失败时自动截图"""
        try:
            filename = f"fail_{case.case_id or case.title}_{int(time.time())}.png"
            path = self.engine.screenshot(filename, timeout=2.5)
            step.screenshot_path = path
            case.screenshot_paths.append(path)
            logger.info(f"失败截图已保存: {path}")
        except Exception as e:
            logger.warning(f"截图失败: {e}")

    # ============================================
    # 报告
    # ============================================

    def _print_summary(self, report: ExecutionReport) -> None:
        """打印执行摘要"""
        console.print(f"\n[bold cyan]{'='*60}[/bold cyan]")
        console.print(f"[bold]执行摘要[/bold]")
        console.print(f"  套件: {report.suite_name}")
        console.print(f"  总数: {report.total_cases}")
        console.print(f"  [green]通过: {report.passed_cases}[/green]")
        console.print(f"  [red]失败: {report.failed_cases}[/red]")
        console.print(f"  通过率: {report.pass_rate:.1f}%")
        console.print(f"  耗时: {report.duration_ms/1000:.1f}s")
        console.print(f"[bold cyan]{'='*60}[/bold cyan]\n")

        # 详细结果表格
        if report.cases:
            table = Table(title="用例结果详情")
            table.add_column("#", style="dim")
            table.add_column("用例", style="bold")
            table.add_column("步骤", justify="center")
            table.add_column("结果", justify="center")
            table.add_column("耗时", justify="right")

            for i, case in enumerate(report.cases, 1):
                status_str = "[green]✓ 通过[/green]" if case.is_passed else "[red]✗ 失败[/red]"
                table.add_row(
                    str(i),
                    case.title,
                    f"{case.passed_count}/{case.total_count}",
                    status_str,
                    f"{case.duration_ms:.0f}ms",
                )
            console.print(table)

    def _save_report(self, report: ExecutionReport) -> None:
        """保存报告到文件"""
        report_dir = Path(config.root_dir) / config.report.dir
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # JSON 报告
        json_path = report_dir / f"report_{timestamp}.json"
        with open(json_path, "w", encoding="utf-8") as f:
            f.write(report.model_dump_json(indent=2))
        console.print(f"\n[dim]JSON 报告已保存: {json_path}[/dim]")

        # HTML 报告
        html_path = report_dir / f"report_{timestamp}.html"
        html = self._generate_html_report(report)
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html)
        console.print(f"[dim]HTML 报告已保存: {html_path}[/dim]")

    def _generate_html_report(self, report: ExecutionReport) -> str:
        """生成 HTML 报告"""
        rows = ""
        for i, case in enumerate(report.cases, 1):
            status_color = "#52c41a" if case.is_passed else "#ff4d4f"
            status_text = "通过" if case.is_passed else "失败"

            step_rows = ""
            for step in case.steps:
                step_status = {
                    StepStatus.PASSED: ("✓", "#52c41a"),
                    StepStatus.FAILED: ("✗", "#ff4d4f"),
                    StepStatus.ERROR: ("✗", "#ff4d4f"),
                    StepStatus.SKIPPED: ("⊘", "#d9d9d9"),
                    StepStatus.PENDING: ("○", "#bfbfbf"),
                    StepStatus.RUNNING: ("→", "#1890ff"),
                }.get(step.status, ("?", "#bfbfbf"))

                step_rows += f"""
                <tr>
                    <td style="color:{step_status[1]};font-weight:bold">{step_status[0]}</td>
                    <td>{step.type.value}</td>
                    <td>{step.title or step.action or step.assertion or ''}</td>
                    <td>{step.selector or ''}</td>
                    <td>{step.expected or ''}</td>
                    <td>{step.actual or ''}</td>
                    <td>{step.error_message or ''}</td>
                </tr>"""

            rows += f"""
            <div class="case">
                <h3 style="color:{status_color}">用例 {i}: {case.title} — {status_text}</h3>
                <p>耗时: {case.duration_ms:.0f}ms | 步骤: {case.passed_count}/{case.total_count} 通过</p>
                <table>
                    <thead>
                        <tr><th>结果</th><th>类型</th><th>标题</th><th>选择器</th><th>期望值</th><th>实际值</th><th>错误</th></tr>
                    </thead>
                    <tbody>{step_rows}</tbody>
                </table>
            </div>"""

        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <title>测试报告 — {report.suite_name}</title>
    <style>
        body {{ font-family: -apple-system, sans-serif; margin: 40px; background: #f5f5f5; }}
        h1 {{ color: #1890ff; }}
        .summary {{ background: #fff; padding: 20px; border-radius: 8px; margin-bottom: 20px; }}
        .summary span {{ display: inline-block; margin-right: 30px; }}
        .case {{ background: #fff; padding: 20px; border-radius: 8px; margin-bottom: 16px; }}
        table {{ width: 100%; border-collapse: collapse; margin-top: 10px; }}
        th, td {{ padding: 8px 12px; text-align: left; border-bottom: 1px solid #f0f0f0; font-size: 13px; }}
        th {{ color: #8c8c8c; font-weight: 600; }}
        .pass {{ color: #52c41a; font-weight: bold; }}
        .fail {{ color: #ff4d4f; font-weight: bold; }}
    </style>
</head>
<body>
    <h1>微信小程序 UI 自动化测试报告</h1>
    <div class="summary">
        <span><strong>套件:</strong> {report.suite_name}</span>
        <span><strong>时间:</strong> {report.timestamp}</span>
        <span><strong>总数:</strong> {report.total_cases}</span>
        <span class="pass">通过: {report.passed_cases}</span>
        <span class="fail">失败: {report.failed_cases}</span>
        <span><strong>通过率:</strong> {report.pass_rate:.1f}%</span>
        <span><strong>耗时:</strong> {report.duration_ms/1000:.1f}s</span>
    </div>
    {rows}
</body>
</html>"""
