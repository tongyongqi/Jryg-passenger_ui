"""香港iOS批次结束后的脱敏钉钉摘要；通知失败不改变订单测试结果。"""

import base64
from datetime import datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlparse

import requests


KEYCHAIN_SERVICE = "jryg-hk-ios:dingtalk"
CASE_LABELS = {
    "JRYG_test_ios_settings.py": "设置｜邮箱·隐私·协议",
    "JRYG_test_ios_charter_alipay_order.py": "包車的士｜Alipay HK",
    "JRYG_test_ios_charter_bankcard_order.py": "包車的士｜信用卡/扣帳卡",
    "JRYG_test_ios_meter_cash_order.py": "打錶的士｜現金",
    "JRYG_test_ios_meter_epayment_bankcard_order.py": "打錶的士｜電子支付-信用卡/扣帳卡",
    "JRYG_test_ios_meter_epayment_alipay_order.py": "打錶的士｜電子支付-Alipay HK",
    "JRYG_test_ios_online_alipay_order.py": "網約車經濟型｜Alipay HK",
    "JRYG_test_ios_online_bankcard_order.py": "網約車經濟型｜信用卡/扣帳卡",
}
STATUS_LABELS = {"passed": "通过", "failed": "失败", "interrupted": "中断", "not_run": "未运行"}
STATUS_ICONS = {"passed": "PASS", "failed": "FAIL", "interrupted": "STOP", "not_run": "--"}


def robot_credentials():
    """从 keychain 或环境变量加载钉钉机器人凭证。"""
    webhook = os.environ.get("HK_IOS_DINGTALK_WEBHOOK")
    secret = os.environ.get("HK_IOS_DINGTALK_SECRET")
    if webhook or secret:
        if not webhook or not secret:
            raise ValueError("钉钉环境变量必须同时配置Webhook和Secret")
    elif sys.platform == "darwin":
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-a", "robot",
             "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if result.returncode != 0:
            raise RuntimeError("钉钉钥匙串凭据缺失或未获访问授权")
        value = json.loads(result.stdout)
        webhook, secret = value.get("webhook"), value.get("secret")
    else:
        raise RuntimeError("请配置钉钉Webhook和Secret环境变量")
    if not isinstance(webhook, str) or not isinstance(secret, str) or not secret.startswith("SEC"):
        raise ValueError("钉钉加签机器人配置无效")
    url = urlparse(webhook)
    if (url.scheme != "https" or url.netloc != "oapi.dingtalk.com"
            or url.path != "/robot/send" or url.fragment
            or not parse_qs(url.query).get("access_token")):
        raise ValueError("钉钉Webhook地址无效")
    return webhook, secret


def _failure_reason(row):
    """提取失败场景的可读原因，失败或中断时返回文本。"""
    if row.get("status") not in ("failed", "interrupted"):
        return ""
    reason = row.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        reason = ""
    standard = _reason_text(row.get("reason_code"))
    if standard and standard not in reason:
        reason = "；".join(part for part in (reason, standard) if part)
    if not reason:
        reason = "用例执行失败，未记录具体原因"
    note = row.get("retry_note")
    if isinstance(note, str) and note.strip() and note.strip() not in reason:
        reason = "；".join((reason, note.strip()))
    return reason


def _reason_text(reason_code):
    """从运行器的失败原因表取文案，避免两处维护不一致。"""
    if not isinstance(reason_code, str) or not reason_code:
        return ""
    try:
        from runners.JRYG_run_main_ios import FAILURE_REASONS
    except Exception:
        return ""
    text = FAILURE_REASONS.get(reason_code)
    return text if isinstance(text, str) else ""


def report_payload(summary_file):
    """构建钉钉消息 payload，脱敏敏感字段。"""
    path = Path(summary_file)
    summary = json.loads(path.read_text(encoding="utf-8"))
    rows = summary["cases"]
    counts = {status: sum(row.get("status") == status for row in rows) for status in STATUS_LABELS}
    if any(row.get("status") not in STATUS_LABELS for row in rows):
        raise ValueError("批次包含未结束状态，不能发送最终报告")
    total = len(rows)
    exit_code = int(summary["exit_code"])
    overall = "pass" if exit_code == 0 else "FAIL"
    status_text = "全部通过" if exit_code == 0 else "存在失败"
    title = "香港乘客端iOS自动化（%s场景）%s" % (total, status_text)
    lines = ["### 香港乘客端iOS自动化（%s场景） %s" % (total, status_text),
             "",
             "> **总览**：%s | 通过 %s/%s | 失败 %s | 未运行 %s" % (
                 overall, counts["passed"], total,
                 counts["failed"] + counts["interrupted"], counts["not_run"]),
             "",
             "| # | 场景 | 状态 | 订单号 | 开始 | 完成 | 失败原因 |",
             "|:---:|:---|:---:|:---:|:---:|:---:|:---|"]
    for index, row in enumerate(rows, 1):
        label = CASE_LABELS.get(row.get("case"), Path(str(row.get("case", ""))).stem or "场景%s" % index)
        icon = STATUS_ICONS.get(row.get("status"), row.get("status", ""))
        order_no = row.get("order_no") or "-"
        started = row.get("started_at") or "-"
        finished = row.get("finished_at") or "-"
        reason = _failure_reason(row).replace("|", "｜") or "-"
        lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            row.get("sequence", index), label, icon, order_no, started, finished, reason))
    lines.append("")
    lines.append("> 时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    if summary.get("startup_failure") is True:
        reasons = {"entry_missing": "项目解释器或测试入口缺失", "session_unavailable": "用户会话或供电不满足启动条件",
                   "runner_failed": "批次未生成最终通知，可能启动失败或异常退出",
                   "window_missed": "触发或准备完成时已超过启动窗口，未执行订单或付款",
                   "entry_failed": "定时入口发生未预期异常，未能启动批次",
                   "unlock_timeout": "自动解锁超时（90秒），可能钥匙串授权或辅助功能弹窗被阻塞",
                   "unlock_permission": "自动解锁失败，辅助功能权限未授权（System Events 被阻止）",
                   "unlock_still_locked": "自动解锁脚本已执行但屏幕仍处于锁定状态",
                   "unlock_unknown": "自动解锁失败，退出码异常"}
        reason = reasons.get(summary.get("reason_code"), "定时入口异常，未能生成最终批次结果")
        prefix = "定时任务已跳过：" if summary.get("reason_code") == "window_missed" else "定时任务启动失败："
        lines.extend(["", "> " + prefix + reason,
                      "> 本次没有可确认的最终批次结果，未自动补跑或重新付款；请查看运行电脑logs/scheduled。"])
    elif counts["failed"] or counts["interrupted"]:
        lines.append("")
        lines.append("> 未运行的场景不计为失败。支付状态请核对原报告和当前交易，勿直接重付。")
    lines.append("")
    lines.append("> 完整HTML报告保存在运行电脑的report/batches目录；账号、卡号、验证码及原始异常不发送到群内。")
    return {"msgtype": "markdown", "markdown": {"title": title, "text": "\n".join(lines)},
            "at": {"isAtAll": False}}


def batch_succeeded(summary_file):
    """检查整批通过及每例唯一完成订单凭据，不用于拦截失败通知。"""
    try:
        summary = json.loads(Path(summary_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if (not isinstance(summary, dict) or type(summary.get("exit_code")) is not int
            or summary["exit_code"] != 0 or not isinstance(summary.get("cases"), list)
            or not summary["cases"]):
        return False
    seen = set()
    for row in summary["cases"]:
        if (not isinstance(row, dict) or row.get("status") != "passed"
                or type(row.get("exit_code")) is not int or row["exit_code"] != 0
                or row.get("failures")):
            return False
        order_no = row.get("order_no")
        if not isinstance(order_no, str) or not order_no.strip() or order_no.strip() in seen:
            return False
        seen.add(order_no.strip())
    return True


def _notification_skip_reason(summary_file):
    """按计划场景（含 not_run）判断范围，再检查最终结果；返回 None 才能发群。"""
    try:
        summary = json.loads(Path(summary_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "batch_not_final"
    if not isinstance(summary, dict) or type(summary.get("exit_code")) is not int:
        return "batch_not_final"
    rows = summary.get("cases")
    if summary["exit_code"] < 0 or not isinstance(rows, list) or not rows:
        return "batch_not_final"
    if not all(isinstance(row, dict) and isinstance(row.get("case"), str) for row in rows):
        return "batch_not_final"
    if len(rows) != len(CASE_LABELS) or {row["case"] for row in rows} != CASE_LABELS.keys():
        return "not_full_suite"
    if summary["exit_code"] != 0 and all(row.get("status") == "passed" for row in rows):
        return "batch_not_final"
    for row in rows:
        if row.get("status") not in STATUS_LABELS:
            return "batch_not_final"
        attempts = row.get("attempts", [])
        if not isinstance(attempts, list) or any(
                not isinstance(attempt, dict) or attempt.get("status") not in STATUS_LABELS
                for attempt in attempts):
            return "batch_not_final"
    if summary["exit_code"] == 0 and not batch_succeeded(summary_file):
        return "batch_not_final"
    return None


def batch_reportable(summary_file):
    return _notification_skip_reason(summary_file) is None


def notification_enabled():
    """指定手动入口或带去重标记的调度入口可通知；调试及未知来源静默。"""
    source = os.environ.get("HK_IOS_DINGTALK_SOURCE")
    marker = os.environ.get("HK_IOS_SCHEDULE_NOTIFICATION_MARKER", "").strip()
    authorized = ((source == "JRYG_run_six_scenarios_ios.py" and not marker)
                  or (source == "JRYG_run_scheduled_ios.py" and bool(marker)))
    return (authorized
            and os.environ.get("HK_IOS_DINGTALK_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
            and not os.environ.get("HK_IOS_SCHEDULE_SCOPE"))


def send_report(summary_file):
    """已授权手动或定时批次的最终摘要签名发送一次，不自动重发。"""
    if not notification_enabled():
        return {"status": "disabled"}
    reason = _notification_skip_reason(summary_file)
    if reason:
        return {"status": "skipped", "reason": reason}
    payload = report_payload(summary_file)
    webhook, secret = robot_credentials()
    timestamp = str(int(time.time() * 1000))
    signature = base64.b64encode(hmac.new(
        secret.encode("utf-8"), (timestamp + "\n" + secret).encode("utf-8"), hashlib.sha256,
    ).digest()).decode("ascii")
    with requests.Session() as session:
        session.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))
        response = session.post(webhook, params={"timestamp": timestamp, "sign": signature},
                                json=payload, timeout=(5, 15), allow_redirects=False)
        if response.status_code != 200:
            return {"status": "unconfirmed", "http_status": int(response.status_code)}
        code = response.json().get("errcode")
        if not isinstance(code, int):
            return {"status": "unconfirmed"}
        return {"status": "sent" if code == 0 else "rejected", "errcode": code}


def notify_batch(summary_file):
    """已授权的完整七例通知一次；定时父子进程共用标记防止重复发送。"""
    result_path = Path(summary_file).with_name("dingtalk_result.json")
    marker_value = os.environ.get("HK_IOS_SCHEDULE_NOTIFICATION_MARKER", "").strip()
    marker = Path(marker_value) if marker_value else result_path
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        with marker.open("x", encoding="utf-8") as handle:
            json.dump({"status": "attempted"}, handle)
    except FileExistsError:
        return {"status": "skipped", "reason": "already_processed"}
    except OSError:
        print("[钉钉报告] 无法保存通知去重标记，停止发送，不影响订单结果。", flush=True)
        return {"status": "unconfirmed", "error_type": "OSError"}
    result = {"status": "unconfirmed", "error_type": "InterruptedBeforeSend"}
    if not notification_enabled():
        result = {"status": "disabled"}
    else:
        try:
            reason = _notification_skip_reason(summary_file)
            result = {"status": "skipped", "reason": reason} if reason else send_report(summary_file)
        except KeyboardInterrupt:
            result = {"status": "unconfirmed", "error_type": "KeyboardInterrupt"}
        except Exception as exc:
            result = {"status": "unconfirmed", "error_type": type(exc).__name__}
    if result["status"] == "sent":
        print("[钉钉报告] 已发送本次批次摘要。", flush=True)
    elif result["status"] == "disabled":
        print("[钉钉报告] 已关闭本次通知。", flush=True)
    elif result.get("reason") == "not_full_suite":
        print("[钉钉报告] 非完整七例，本次不发送群消息。", flush=True)
    elif result["status"] == "skipped":
        print("[钉钉报告] 摘要未结束或格式不正确，不发送群消息。", flush=True)
    else:
        print("[钉钉报告] 发送未确认成功；不自动重发，不影响测试退出码。", flush=True)
    try:
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        print("[钉钉报告] 通知状态文件保存失败，不影响测试报告。", flush=True)
    if marker != result_path:
        try:
            marker.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            print("[钉钉报告] 保留原单次处理标记，不自动重发。", flush=True)
    return result
