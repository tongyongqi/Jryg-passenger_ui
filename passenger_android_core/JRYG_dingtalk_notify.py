"""钉钉群通知模块：读取批量运行结果，发送 Markdown 消息到钉钉群。

使用钉钉自定义机器人 Webhook（Outgoing），支持 @ 指定手机号。
Webhook URL 和密钥从环境变量或配置文件读取，不硬编码。
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
import hashlib
import hmac
import base64
import subprocess
import sys
import time
import urllib.parse
import urllib.request

LOG = logging.getLogger("JRYG_HK_android")

# 钉钉机器人 Webhook（从环境变量读取，不硬编码）
DINGTALK_WEBHOOK_ENV = "DINGTALK_WEBHOOK"
DINGTALK_SECRET_ENV = "DINGTALK_SECRET"
DINGTALK_AT_MOBILES_ENV = "DINGTALK_AT_MOBILES"
DINGTALK_ENABLED_ENV = "HK_ANDROID_DINGTALK_ENABLED"


def notifications_enabled() -> bool:
    """批量运行时始终启用钉钉通知。"""
    return True


def _notification_paused() -> bool:
    return False


def _robot_credentials():
    """环境变量优先；为空时使用现有香港自动化机器人的钥匙串条目。"""
    webhook = os.environ.get(DINGTALK_WEBHOOK_ENV, "").strip()
    secret = os.environ.get(DINGTALK_SECRET_ENV, "").strip()
    from_keychain = not webhook and not secret
    if secret and not webhook:
        raise ValueError("钉钉环境变量缺少Webhook，禁止混用钥匙串凭据")
    if from_keychain:
        if sys.platform != "darwin":
            raise RuntimeError("未配置钉钉机器人凭据")
        try:
            result = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-a", "robot",
                 "-s", "jryg-hk-ios:dingtalk", "-w"],
                capture_output=True, text=True, timeout=15, check=False,
            )
            if result.returncode != 0:
                raise RuntimeError("钥匙串不可访问")
            value = json.loads(result.stdout)
            webhook, secret = value.get("webhook"), value.get("secret")
        except Exception:
            raise RuntimeError("钉钉钥匙串凭据缺失、格式无效或未获访问授权") from None
    if (not isinstance(webhook, str) or not isinstance(secret, str)
            or (from_keychain and not secret) or (secret and not secret.startswith("SEC"))):
        raise ValueError("钉钉机器人配置无效")
    url = urllib.parse.urlsplit(webhook)
    if (url.scheme != "https" or url.netloc != "oapi.dingtalk.com"
            or url.path != "/robot/send" or url.fragment
            or not urllib.parse.parse_qs(url.query).get("access_token")):
        raise ValueError("钉钉Webhook地址无效")
    return webhook, secret


def _get_webhook_url() -> str:
    """返回安全加载的Webhook，不将凭据输出到日志。"""
    return _robot_credentials()[0]


def _get_secret() -> str:
    """返回与Webhook同一来源的加签密钥。"""
    return _robot_credentials()[1]


def _get_at_mobiles() -> List[str]:
    """从环境变量获取需要 @ 的手机号列表。"""
    raw = os.environ.get(DINGTALK_AT_MOBILES_ENV, "").strip()
    if not raw:
        return []
    return [m.strip() for m in raw.split(",") if m.strip()]


def _sign_url(webhook: str, secret: str) -> str:
    """钉钉加签：计算 timestamp + secret 的 HMAC-SHA256 签名，拼接到 Webhook URL。"""
    timestamp = str(round(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
    separator = "&" if "?" in webhook else "?"
    return f"{webhook}{separator}timestamp={timestamp}&sign={sign}"


def _send_message(webhook: str, payload: Dict, *, secret: Optional[str] = None) -> bool:
    """单次发送HTTP请求；暂停时不发请求且不影响业务退出码。"""
    if _notification_paused():
        return True
    url = webhook
    if secret is None:
        secret = _get_secret()
    if secret:
        url = _sign_url(webhook, secret)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8")
            result = json.loads(body)
            errcode = result.get("errcode", -1)
            if type(errcode) is int and errcode == 0:
                LOG.info("[钉钉通知] 发送成功")
                return True
            LOG.error("[钉钉通知] 发送失败：errcode=%s", errcode if type(errcode) is int else "invalid")
            return False
    except Exception as exc:
        LOG.error("[钉钉通知] 发送异常：%s（未自动重试）", type(exc).__name__)
        return False


def _failure_reason(case: Dict) -> str:
    """提取失败场景的可读原因，失败或中断时返回文本。"""
    if case.get("status") not in ("failed", "interrupted"):
        return ""
    reason = case.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        reason = "用例执行失败，未记录具体原因"
    note = case.get("retry_note")
    if isinstance(note, str) and note.strip() and note.strip() not in reason:
        reason = "；".join((reason.strip(), note.strip()))
    return reason.strip()


def _format_markdown(batch_result: Dict) -> str:
    """将 batch_result.json 转换为钉钉 Markdown 消息内容。"""
    exit_code = batch_result.get("exit_code", -1)
    cases: List[Dict] = batch_result.get("cases", [])
    total = len(cases)
    passed = sum(1 for c in cases if c.get("status") == "passed")
    failed = sum(1 for c in cases if c.get("status") in ("failed", "interrupted"))
    not_run = total - passed - failed

    success = exit_code == 0 and total > 0 and total == passed
    status_emoji = "全部通过" if success else "未全部通过"
    overall = "pass" if success else "FAIL"

    lines = [
        f"### 香港乘客端Android自动化（{total}场景） {status_emoji}",
        "",
        f"> **总览**：{overall} | 通过 {passed}/{total} | 失败 {failed} | 未运行 {not_run}",
        "",
        "| # | 场景 | 状态 | 订单号 | 开始 | 完成 | 失败原因 |",
        "|:---:|:---|:---:|:---:|:---:|:---:|:---|",
    ]

    case_display = {
        "JRYG_test_android_charter_alipay_order.py::TestCharterAlipayAndroid::test_order_flow": "包車的士｜Alipay HK",
        "JRYG_test_android_charter_bankcard_order.py::TestCharterBankcardAndroid::test_order_flow": "包車的士｜信用卡/扣帳卡",
        "JRYG_test_android_meter_cash_order.py::TestMeterCashAndroid::test_order_flow": "打錶的士｜現金",
        "JRYG_test_android_meter_epayment_bankcard_order.py::TestMeterEpaymentBankcardAndroid::test_order_flow": "打錶的士｜電子支付-信用卡/扣帳卡",
        "JRYG_test_android_meter_epayment_alipay_order.py::TestMeterEpaymentAlipayAndroid::test_order_flow": "打錶的士｜電子支付-Alipay HK",
        "JRYG_test_android_meter_alipay_order.py::TestMeterAlipayAndroid::test_order_flow": "打錶的士｜Alipay HK",
        "JRYG_test_android_online_alipay_order.py::TestOnlineAlipayAndroid::test_order_flow": "網約車經濟型｜Alipay HK",
        "JRYG_test_android_online_bankcard_order.py::TestOnlineBankcardAndroid::test_order_flow": "網約車經濟型｜信用卡/扣帳卡",
        "JRYG_test_android_passenger_settings.py::TestPassengerSettingsAndroid::test_email_settings_save_and_read_back": "设置｜电子邮箱保存及回读",
        "JRYG_test_android_passenger_settings.py::TestPassengerSettingsAndroid::test_privacy_center_agreements_load_and_return": "设置｜隐私中心协议阅读及返回",
        "JRYG_test_android_passenger_settings.py::TestPassengerSettingsAndroid::test_platform_rules_agreements_load_and_return": "设置｜平台协议及规则阅读与返回",
    }

    for case in cases:
        seq = case.get("sequence", "")
        case_file = case.get("case", "")
        name = case_display.get(case_file, case_file.replace("|", "｜"))
        status = case.get("status", "unknown")
        order_no = case.get("order_no", "-")
        started = case.get("started_at", "-")
        finished = case.get("finished_at", "-")
        status_icon = {"passed": "PASS", "failed": "FAIL", "interrupted": "STOP", "not_run": "--"}.get(status, status)
        reason = _failure_reason(case).replace("|", "｜") or "-"
        lines.append(f"| {seq} | {name} | {status_icon} | {order_no} | {started} | {finished} | {reason} |")

    lines.append("")
    lines.append(f"> 时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    at_mobiles = _get_at_mobiles()
    if at_mobiles and exit_code != 0:
        lines.append("")
        at_text = " ".join(f"@{m}" for m in at_mobiles)
        lines.append(f"> {at_text}")

    return "\n".join(lines)


def send_batch_result(batch_result_path: str) -> bool:
    """读取批量结果 JSON 文件并发送钉钉通知。

    :param batch_result_path: batch_result.json 的路径
    :return: True 表示发送成功或主动暂停，False 表示发送失败
    """
    if _notification_paused():
        return True
    result_file = Path(batch_result_path)
    if not result_file.is_file():
        LOG.warning("[钉钉通知] 批量结果文件不存在：%s", result_file)
        return False

    try:
        batch_result = json.loads(result_file.read_text(encoding="utf-8"))
    except Exception as exc:
        LOG.error("[钉钉通知] 解析批量结果失败：%s", exc)
        return False

    return send_result(batch_result)


def send_result(result: Dict) -> bool:
    """发送本次结果；主动暂停返回 True，不影响业务状态，也不读取凭据。"""
    if _notification_paused():
        return True
    try:
        webhook, secret = _robot_credentials()
    except Exception as exc:
        LOG.error("[钉钉通知] 凭据加载失败：%s（未发送）", type(exc).__name__)
        return False

    markdown_text = _format_markdown(result)
    at_mobiles = _get_at_mobiles()
    payload = {
        "msgtype": "markdown",
        "markdown": {"title": "香港Android自动化结果", "text": markdown_text},
        "at": {
            "atMobiles": at_mobiles,
            "isAtAll": False,
        },
    }

    return _send_message(webhook, payload, secret=secret)


class ScenarioNotification:
    """直接 pytest 执行时只汇总 Android 主流程真机用例，整个会话发送一次通知。"""

    def __init__(self):
        self.rows = {}
        self.sent = False

    def pytest_collection_finish(self, session):
        from .JRYG_scenarios import is_scenario

        for item in session.items:
            node = Path(item.nodeid).name
            if is_scenario(item.nodeid):
                self.rows[item.nodeid] = {
                    "sequence": len(self.rows) + 1, "case": node, "status": "not_run",
                }

    def pytest_runtest_logreport(self, report):
        row = self.rows.get(report.nodeid)
        if row is None:
            return
        timestamp = datetime.now().isoformat(timespec="seconds")
        row.setdefault("started_at", timestamp)
        row["finished_at"] = timestamp
        if report.failed:
            row["status"] = "failed"
        elif report.skipped and row["status"] != "failed":
            row["status"] = "not_run"
        elif report.when == "call" and row["status"] != "failed":
            row["status"] = "passed"
        elif report.when == "setup" and row["status"] == "not_run":
            row["status"] = "running"

    def pytest_runtest_teardown(self, item):
        row = self.rows.get(item.nodeid)
        order_no = getattr(getattr(item, "instance", None), "completed_order_no", None)
        if row is not None and order_no:
            row["order_no"] = order_no

    def pytest_sessionfinish(self, session, exitstatus):
        if not self.rows or self.sent:
            return
        self.sent = True
        if _notification_paused():
            return
        for row in self.rows.values():
            if row["status"] == "running":
                row["status"] = "interrupted" if int(exitstatus) == 2 else "failed"
        try:
            sent = send_result({"exit_code": int(exitstatus), "cases": list(self.rows.values())}) is True
        except Exception as exc:
            LOG.error("[钉钉通知] 发送异常：%s", type(exc).__name__)
            sent = False
        if not sent:
            LOG.error("[钉钉通知] 发送未确认成功，业务退出码=%s；不重跑测试或付款", exitstatus)
            if int(exitstatus) == 0:
                session.exitstatus = 3


def send_text(text: str, *, at_all: bool = False, at_mobiles: Optional[List[str]] = None) -> bool:
    """发送纯文本消息到钉钉群。

    :param text: 文本内容
    :param at_all: 是否 @ 所有人
    :param at_mobiles: 指定 @ 的手机号列表
    :return: True 表示发送成功或主动暂停
    """
    if _notification_paused():
        return True
    try:
        webhook, secret = _robot_credentials()
    except Exception as exc:
        LOG.error("[钉钉通知] 凭据加载失败：%s（未发送）", type(exc).__name__)
        return False

    mobiles = at_mobiles if at_mobiles is not None else _get_at_mobiles()
    payload = {
        "msgtype": "text",
        "text": {"content": text},
        "at": {
            "atMobiles": mobiles,
            "isAtAll": at_all,
        },
    }
    return _send_message(webhook, payload, secret=secret)
