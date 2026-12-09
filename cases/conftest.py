# 编写时间：2026-10-10
# 本期功能：Android UI 失败留存现场；不重复下单、支付或取消订单
"""Android UI 失败留存现场；不重复下单、支付或取消订单。"""

import os
from pathlib import Path
import time

import pytest


def pytest_configure(config):
    if (os.environ.get("HK_ANDROID_DINGTALK_OWNER")
            or config.getoption("collectonly", default=False)
            or config.getoption("help", default=False)):
        return
    from passenger_android_core.JRYG_dingtalk_notify import ScenarioNotification

    config.pluginmanager.register(ScenarioNotification(), "hk_android_dingtalk")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """失败阶段保存现有设备XML和截图；取证异常不覆盖原始失败报告。"""
    outcome = yield
    report = outcome.get_result()
    instance = getattr(item, "instance", None)
    receipt_recorder = getattr(instance, "_receipt_report_phase", None)
    if callable(receipt_recorder):
        try:
            record = receipt_recorder(report)
            if record is not None:
                from pytest_html import extras
                report.extras = [*getattr(report, "extras", []),
                                 extras.json(record, name="需求对照与缺陷证据")]
        except Exception as exc:
            report.sections.append(("收据结果记录异常", f"{type(exc).__name__}: {exc}"))
    if not report.failed:
        return
    clients = getattr(instance, "clients", {}) if instance is not None else {}
    if not clients:
        return
    directory = Path(__file__).resolve().parents[1] / "report/diagnostics"
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        report.sections.append(("证据目录创建失败", type(exc).__name__))
        return
    for index, client in enumerate(clients.values()):
        prefix = directory / f"{time.time_ns()}_{index}"
        try:
            prefix.with_suffix(".xml").write_text(client.driver.page_source, encoding="utf-8")
        except Exception as exc:
            report.sections.append((f"设备{index} XML取证失败", type(exc).__name__))
        try:
            client.screenshot(str(prefix.with_suffix(".png")))
        except Exception as exc:
            report.sections.append((f"设备{index} 截图取证失败", type(exc).__name__))
        report.sections.append((f"设备{index} 证据前缀", str(prefix)))
