from contextlib import nullcontext
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from runners import JRYG_run_scheduled_ios as scheduled
from ui_framework import JRYG_dingtalk_report as report


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for key in ("HK_IOS_DINGTALK_ENABLED", "HK_IOS_DINGTALK_WEBHOOK", "HK_IOS_DINGTALK_SECRET",
                "HK_IOS_SCHEDULE_NOTIFICATION_MARKER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(report.requests, "Session", Mock(side_effect=AssertionError("禁止真实群消息")))
    monkeypatch.setattr(report, "robot_credentials", Mock(side_effect=AssertionError("禁止读取真实凭据")))
    monkeypatch.setattr(report, "send_report", Mock(return_value={"status": "sent", "errcode": 0}))
    monkeypatch.setattr(scheduled, "_dingtalk_enabled", lambda: True)
    monkeypatch.setattr(scheduled, "subprocess", SimpleNamespace(
        Popen=Mock(side_effect=AssertionError("禁止真实订单")),
        run=Mock(side_effect=AssertionError("禁止真实系统操作")),
    ))


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduled, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(scheduled, "datetime", SimpleNamespace(now=lambda: datetime(2026, 12, 3, 6, 0)))
    python = tmp_path / "python"
    python.write_text("test-only")
    python.chmod(0o700)
    entry = tmp_path / "entry.py"
    entry.write_text("test-only")
    monkeypatch.setattr(scheduled, "PYTHON", python)
    monkeypatch.setattr(scheduled, "ENTRY", entry)
    monkeypatch.setattr(scheduled, "mac_state", Mock(return_value={
        "logged_in": True, "locked": False, "ac_power": True,
    }))
    monkeypatch.setattr(scheduled, "awake_for_run", lambda: nullcontext())
    monkeypatch.setattr(scheduled, "execute_batch", Mock(return_value=1))
    return tmp_path


def final_summary(path, status="failed", exit_code=1):
    value = {"exit_code": exit_code, "cases": [{"case": next(iter(report.CASE_LABELS)),
             "status": status, "exit_code": exit_code, "order_no": "offline-order"}]}
    path.write_text(json.dumps(value))
    return path


@pytest.mark.parametrize("status,exit_code", [("passed", 0), ("failed", 1), ("interrupted", 143)])
def test_final_outcomes_each_notify_once(tmp_path, monkeypatch, status, exit_code):
    path = final_summary(tmp_path / "batch_result.json", status, exit_code)
    marker = tmp_path / "notification.json"
    monkeypatch.setenv("HK_IOS_SCHEDULE_NOTIFICATION_MARKER", str(marker))
    assert report.notify_batch(path)["status"] == "sent"
    assert report.notify_batch(path) == {"status": "skipped", "reason": "already_processed"}
    report.send_report.assert_called_once_with(path)
    assert json.loads(marker.read_text())["status"] == "sent"


@pytest.mark.parametrize("result", [{"status": "unconfirmed"}, {"status": "rejected", "errcode": 310000}])
def test_unconfirmed_send_is_not_repeated_by_parent(sandbox, result, monkeypatch):
    path = final_summary(sandbox / "batch_result.json")
    monkeypatch.setenv("HK_IOS_SCHEDULE_NOTIFICATION_MARKER", str(scheduled.notification_marker()))
    report.send_report.return_value = result
    report.notify_batch(path)
    scheduled.notify_schedule_failure("runner_failed")
    report.send_report.assert_called_once_with(path)


def test_start_failure_sends_fixed_redacted_reason_once(sandbox):
    scheduled.notify_schedule_failure("entry_missing")
    scheduled.notify_schedule_failure("entry_missing")
    report.send_report.assert_called_once()
    path = scheduled.notification_marker().with_name("batch_result.json")
    text = json.dumps(report.report_payload(path), ensure_ascii=False)
    assert "定时任务启动失败" in text
    assert "项目解释器或测试入口缺失" in text
    assert "private" not in text


@pytest.mark.parametrize("field", ["logged_in", "ac_power"])
def test_preflight_failure_notifies_and_blocks_same_day_retry(sandbox, field):
    scheduled.mac_state.return_value[field] = False
    assert scheduled.run_scheduled() == 2
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_not_called()
    report.send_report.assert_called_once()


def test_missing_entry_notifies_without_running_orders(sandbox):
    scheduled.ENTRY.unlink()
    assert scheduled.run_scheduled() == 2
    scheduled.execute_batch.assert_not_called()
    report.send_report.assert_called_once()


def test_child_start_exception_notifies_once_and_keeps_exit(sandbox):
    scheduled.execute_batch.side_effect = OSError("private-error-token")
    assert scheduled.run_scheduled() == 2
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_called_once()
    report.send_report.assert_called_once()
    path = scheduled.notification_marker().with_name("batch_result.json")
    assert "private-error-token" not in json.dumps(report.report_payload(path))


@pytest.mark.parametrize("exit_code,status", [(0, "passed"), (1, "failed"), (143, "interrupted")])
def test_child_final_notification_prevents_parent_fallback(sandbox, exit_code, status, monkeypatch):
    def child(notification_marker):
        monkeypatch.setenv("HK_IOS_SCHEDULE_NOTIFICATION_MARKER", str(notification_marker))
        report.notify_batch(final_summary(sandbox / "child_result.json", status, exit_code))
        return exit_code

    scheduled.execute_batch.side_effect = child
    assert scheduled.run_scheduled() == exit_code
    report.send_report.assert_called_once_with(sandbox / "child_result.json")
    assert not scheduled.notification_marker().with_name("batch_result.json").exists()


def test_disabled_start_failure_never_sends_and_restores_environment(sandbox, monkeypatch):
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", "0")
    scheduled.notify_schedule_failure("runner_failed")
    report.send_report.assert_not_called()
    assert scheduled.os.environ["HK_IOS_DINGTALK_ENABLED"] == "0"
    assert "HK_IOS_SCHEDULE_NOTIFICATION_MARKER" not in scheduled.os.environ
    assert json.loads(scheduled.notification_marker().read_text())["status"] == "disabled"


@pytest.mark.parametrize("exit_code", [0, 1])
def test_running_retry_never_notifies_as_final(tmp_path, exit_code):
    path = final_summary(tmp_path / "batch_result.json", "passed" if exit_code == 0 else "failed", exit_code)
    value = json.loads(path.read_text())
    value["cases"][0]["attempts"] = [{"status": "running"}]
    path.write_text(json.dumps(value))
    assert report.notify_batch(path) == {"status": "skipped", "reason": "batch_not_final"}
    report.send_report.assert_not_called()
