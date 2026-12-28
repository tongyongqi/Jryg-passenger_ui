# 编写时间：2026-10-10
# 本期功能：Android UI 失败留存现场；不重复下单、支付或取消订单
"""Android UI 失败留存现场；不重复下单、支付或取消订单。"""

import base64
import os
from pathlib import Path
import subprocess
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
    if report.when == "call":
        try:
            _attach_bankcard_wait_evidence(instance, report)
        except Exception as exc:
            report.sections.append(("银行卡重试证据附件异常", type(exc).__name__))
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
    try:
        _capture_failure_evidence(item, report)
    except Exception as exc:
        report.sections.append(("失败取证异常", type(exc).__name__))


def _png_bytes(path):
    content = path.read_bytes()
    if not content.startswith(b"\x89PNG\r\n\x1a\n") or len(content) <= 8:
        raise ValueError("失败截图不是有效的PNG数据")
    return content


def _attach_bankcard_wait_evidence(instance, report):
    """重试成功或最终失败均保留每次重启前的失败截图。"""
    for record in getattr(instance, "_bankcard_wait_failures", ()):
        name = f"银行卡表单第{record['attempt']}次等待失败"
        report.sections.append((name, record["error"]))
        path = record.get("screenshot")
        if not path:
            report.sections.append((f"{name} 截图不可用", record.get("screenshot_error", "未保存截图")))
            continue
        report.sections.append((f"{name} 截图路径", path))
        try:
            from pytest_html import extras
            content = base64.b64encode(_png_bytes(Path(path))).decode("ascii")
            report.extras = [*getattr(report, "extras", []), extras.png(content, name=name)]
        except Exception as exc:
            report.sections.append((f"{name} 截图附件失败", type(exc).__name__))


def _failure_devices(item, report):
    owner = getattr(item, "instance", None)
    if owner is None:
        owner = getattr(item, "cls", None)
    if owner is None:
        report.sections.append(("失败截图不可用", "无Android测试实例或类，无法确定目标设备"))
        return {}
    clients = dict(getattr(owner, "clients", {}) or {})
    if clients:
        return clients
    settings = getattr(owner, "android_settings", None)
    if settings is None:
        if not hasattr(owner, "DRIVER_REQUIRED"):
            report.sections.append(("失败截图不可用", "无Android设备配置，无法确定目标设备"))
            return {}
        from passenger_android_core.JRYG_shared import shared_settings
        settings = shared_settings()
    udids = [settings.get("device", {}).get("udid", "")]
    if getattr(owner, "DRIVER_REQUIRED", False):
        udids.append(settings.get("driver", {}).get("udid", ""))
    devices = {udid: None for udid in udids if isinstance(udid, str) and udid.strip()}
    if not devices:
        report.sections.append(("失败截图不可用", "无可用会话且未配置明确的设备UDID，禁止截取任意设备"))
    return devices


def _capture_failure_evidence(item, report):
    """仅采集失败后设备现场；不启动会话、不切换App、不重放业务。"""
    devices = _failure_devices(item, report)
    if not devices:
        return
    directory = Path(__file__).resolve().parents[1] / "report/diagnostics"
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        report.sections.append(("证据目录创建失败", type(exc).__name__))
        report.sections.append(("失败截图不可用", "无法创建证据目录"))
        return
    for index, (udid, client) in enumerate(devices.items()):
        prefix = directory / f"{time.time_ns()}_{index}"
        image_path = prefix.with_suffix(".png")
        content = None
        if client is not None:
            try:
                client.screenshot(str(image_path))
                content = _png_bytes(image_path)
            except Exception as exc:
                report.sections.append((f"设备{index} 截图取证失败", type(exc).__name__))
        if content is None:
            try:
                if not isinstance(udid, str) or not udid.strip():
                    raise ValueError("未配置明确的设备UDID")
                result = subprocess.run(
                    ["adb", "-s", udid, "exec-out", "screencap", "-p"],
                    capture_output=True, timeout=10, check=True,
                )
                if not result.stdout.startswith(b"\x89PNG\r\n\x1a\n") or len(result.stdout) <= 8:
                    raise ValueError("ADB未返回PNG截图")
                image_path.write_bytes(result.stdout)
                content = result.stdout
                report.sections.append((f"设备{index} 截图来源", "ADB只读截屏（失败后采集）"))
            except Exception as exc:
                report.sections.append((f"设备{index} 截图不可用", f"ADB后备取证失败：{type(exc).__name__}"))
        if content is not None:
            report.sections.append((f"设备{index} 失败截图", str(image_path)))
            try:
                from pytest_html import extras
                image = extras.png(base64.b64encode(content).decode("ascii"),
                                   name=f"设备{index} {report.when}失败现场")
                report.extras = [*getattr(report, "extras", []), image]
            except Exception as exc:
                report.sections.append((f"设备{index} 截图报告附件失败", type(exc).__name__))
        if client is not None:
            try:
                prefix.with_suffix(".xml").write_text(client.driver.page_source, encoding="utf-8")
            except Exception as exc:
                report.sections.append((f"设备{index} XML取证失败", type(exc).__name__))
        else:
            report.sections.append((f"设备{index} XML不可用", "无可用Appium会话，未重建会话取证"))
        report.sections.append((f"设备{index} 证据前缀", str(prefix)))
