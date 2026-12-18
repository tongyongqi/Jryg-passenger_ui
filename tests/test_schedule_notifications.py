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
                "HK_IOS_DINGTALK_SOURCE", "HK_IOS_SCHEDULE_NOTIFICATION_MARKER", "HK_IOS_SCHEDULE_SCOPE"):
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


def final_summary(path, status="failed", exit_code=1, cases=None):
    cases = list(report.CASE_LABELS) if cases is None else cases
    rows = [{"case": case, "status": status, "exit_code": exit_code, "order_no": f"offline-{i}"}
            for i, case in enumerate(cases)]
    value = {"exit_code": exit_code, "cases": rows}
    path.write_text(json.dumps(value))
    return path


@pytest.mark.parametrize("scheduled_run", [False, True])
@pytest.mark.parametrize("status,exit_code", [("passed", 0), ("failed", 1), ("interrupted", 143)])
def test_authorized_manual_and_scheduled_final_outcomes_notify_once(tmp_path, monkeypatch, scheduled_run, status, exit_code):
    path = final_summary(tmp_path / "batch_result.json", status, exit_code)
    marker = tmp_path / "dingtalk_result.json"
    monkeypatch.setenv("HK_IOS_DINGTALK_SOURCE", "JRYG_run_six_scenarios_ios.py")
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", "1")
    if scheduled_run:
        marker = tmp_path / "notification.json"
        monkeypatch.setenv("HK_IOS_DINGTALK_SOURCE", "JRYG_run_scheduled_ios.py")
        monkeypatch.setenv("HK_IOS_SCHEDULE_NOTIFICATION_MARKER", str(marker))
    assert report.notify_batch(path)["status"] == "sent"
    assert report.notify_batch(path) == {"status": "skipped", "reason": "already_processed"}
    report.send_report.assert_called_once_with(path)
    assert json.loads(marker.read_text())["status"] == "sent"


@pytest.mark.parametrize("result", [{"status": "unconfirmed"}, {"status": "rejected", "errcode": 310000}])
def test_unconfirmed_send_is_not_repeated_by_parent(sandbox, result, monkeypatch):
    path = final_summary(sandbox / "batch_result.json")
    monkeypatch.setenv("HK_IOS_SCHEDULE_NOTIFICATION_MARKER", str(scheduled.notification_marker()))
    monkeypatch.setenv("HK_IOS_DINGTALK_SOURCE", "JRYG_run_scheduled_ios.py")
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", "1")
    report.send_report.return_value = result
    assert report.notify_batch(path) == result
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
        for key, value in scheduled.schedule_notification_environment(notification_marker).items():
            monkeypatch.setenv(key, value)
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


@pytest.mark.parametrize("reason_code,expected_text", [
    ("unlock_timeout", "自动解锁超时"),
    ("unlock_permission", "辅助功能权限未授权"),
    ("unlock_still_locked", "仍处于锁定状态"),
    ("unlock_unknown", "退出码异常"),
    ("entry_failed", "未预期异常"),
])
def test_unlock_reason_codes_produce_specific_notification_text(sandbox, reason_code, expected_text):
    scheduled.notify_schedule_failure(reason_code)
    path = scheduled.notification_marker().with_name("batch_result.json")
    text = json.dumps(report.report_payload(path), ensure_ascii=False)
    assert expected_text in text
    assert "定时入口异常" not in text


@pytest.mark.parametrize("exit_code,status", [(0, "passed"), (1, "failed"), (78, "failed")])
def test_locked_mac_uses_child_result_and_never_unlocks_or_repeats(sandbox, monkeypatch, exit_code, status):
    scheduled.mac_state.return_value["locked"] = True

    def child(notification_marker):
        for key, value in scheduled.schedule_notification_environment(notification_marker).items():
            monkeypatch.setenv(key, value)
        report.notify_batch(final_summary(sandbox / "child_result.json", status, exit_code))
        return exit_code

    scheduled.execute_batch.side_effect = child
    assert scheduled.run_scheduled() == exit_code
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_called_once()
    scheduled.subprocess.run.assert_not_called()
    report.send_report.assert_called_once_with(sandbox / "child_result.json")
    assert not scheduled.notification_marker().with_name("batch_result.json").exists()
    assert json.loads((sandbox / "ios_schedule_result.json").read_text())["mac_locked"] is True


def test_historical_unlock_failure_marker_is_not_erased_or_retried(sandbox):
    scheduled.notify_schedule_failure("unlock_timeout")
    scheduled.mac_state.return_value["locked"] = True
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_not_called()
    scheduled.subprocess.run.assert_not_called()
    report.send_report.assert_called_once()
    path = scheduled.notification_marker().with_name("batch_result.json")
    assert json.loads(path.read_text())["reason_code"] == "unlock_timeout"


@pytest.mark.parametrize("exit_code", [0, 1])
def test_running_retry_never_notifies_as_final(tmp_path, monkeypatch, exit_code):
    monkeypatch.setenv("HK_IOS_DINGTALK_SOURCE", "JRYG_run_six_scenarios_ios.py")
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", "1")
    path = final_summary(tmp_path / "batch_result.json", "passed" if exit_code == 0 else "failed", exit_code)
    value = json.loads(path.read_text())
    value["cases"][0]["attempts"] = [{"status": "running"}]
    path.write_text(json.dumps(value))
    assert report.notify_batch(path) == {"status": "skipped", "reason": "batch_not_final"}
    report.send_report.assert_not_called()


@pytest.mark.parametrize("scheduled_run", [False, True])
@pytest.mark.parametrize("status,exit_code", [("passed", 0), ("failed", 1), ("interrupted", 143)])
@pytest.mark.parametrize("cases", [list(report.CASE_LABELS)[:1], list(report.CASE_LABELS)[:3],
                                   [next(iter(report.CASE_LABELS))] * 5, list(report.CASE_LABELS)[:-1] + ["other.py"]])
def test_partial_or_wrong_suite_never_sends(tmp_path, monkeypatch, capsys, scheduled_run, status, exit_code, cases):
    marker = tmp_path / "notification.json"
    monkeypatch.setenv("HK_IOS_DINGTALK_SOURCE", "JRYG_run_six_scenarios_ios.py")
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", "1")
    if scheduled_run:
        monkeypatch.setenv("HK_IOS_DINGTALK_SOURCE", "JRYG_run_scheduled_ios.py")
        monkeypatch.setenv("HK_IOS_SCHEDULE_NOTIFICATION_MARKER", str(marker))
    path = final_summary(tmp_path / "batch_result.json", status, exit_code, cases=cases)
    expected = {"status": "skipped", "reason": "not_full_suite"}
    assert report.notify_batch(path) == expected
    assert json.loads(path.with_name("dingtalk_result.json").read_text()) == expected
    report.send_report.assert_not_called()
    report.robot_credentials.assert_not_called()
    report.requests.Session.assert_not_called()
    assert "非完整七例" in capsys.readouterr().out
    if scheduled_run:
        assert json.loads(marker.read_text()) == expected


def test_manual_parent_batch_does_not_send_success_report(tmp_path, monkeypatch):
    from runners import JRYG_run_main_ios as runner
    monkeypatch.setitem(runner.SETTINGS, "dingtalk", {"enabled": True})
    monkeypatch.setenv("HK_DRIVER_UI_STOP_AFTER", "submitted")
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", "1")

    def run_case(_case, args):
        result_path = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--batch-result=")))
        result_path.write_text(json.dumps({"exit_code": 0, "completed_orders": [{"order_no": "offline-order"}]}))
        return 0

    assert runner.run_batch(["case.py"], [], run_case=run_case, report_dir=tmp_path) == 0
    saved = next(tmp_path.glob("batches/*/dingtalk_result.json"))
    assert json.loads(saved.read_text()) == {"status": "disabled"}
    assert runner.os.environ["HK_IOS_DINGTALK_ENABLED"] == "1"
    assert "HK_IOS_SCHEDULE_NOTIFICATION_MARKER" not in runner.os.environ
    report.send_report.assert_not_called()
    report.robot_credentials.assert_not_called()


def test_single_bankcard_scheduled_command_and_silent_fallback(tmp_path, monkeypatch):
    import JRYG_run_six_scenarios_ios as entry
    from runners import JRYG_run_main_ios as runner
    from ui_framework import JRYG_api_catalog as catalog
    from ui_framework import JRYG_config as config

    monkeypatch.setenv("HK_IOS_SCHEDULE_SCOPE", "charter-bankcard-only")
    child = Mock()
    child.wait.return_value = child.poll.return_value = 0
    popen = Mock(return_value=child)
    monkeypatch.setattr(scheduled.subprocess, "Popen", popen)
    marker = tmp_path / "once-1240" / "notification.json"
    assert scheduled.execute_batch(marker) == 0
    command = popen.call_args.args[0]
    assert command == [str(scheduled.PYTHON), str(scheduled.ENTRY), "--charter-bankcard-only"]
    assert popen.call_args.kwargs["env"]["HK_IOS_SCHEDULE_NOTIFICATION_MARKER"] == str(marker)
    assert popen.call_args.kwargs["env"]["HK_IOS_DINGTALK_ENABLED"] == "0"
    assert popen.call_args.kwargs["env"]["HK_IOS_DINGTALK_SOURCE"] == ""
    run = Mock(return_value=0)
    monkeypatch.setattr(runner, "run_batch", run)
    monkeypatch.setattr(catalog, "load_config", lambda ns: {"namespace": ns})
    monkeypatch.setitem(config.SETTINGS, "driver_api", {"base_url": "http://driver-test.sunlightmobility.hk"})
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    assert entry.main(command[2:]) == 0
    case = "JRYG_test_ios_charter_bankcard_order.py"
    run.assert_called_once_with([str(scheduled.PROJECT / "cases" / case)], [], platform="ios", api_config={"namespace": "test"})
    assert entry.main(command[2:] + ["--batch"]) == 2
    assert run.call_count == 1
    monkeypatch.setattr(scheduled, "REPORT_DIR", tmp_path)
    when = datetime(2026, 12, 10, 12, 40)
    scheduled.notify_schedule_failure("entry_missing", when)
    summary = json.loads(scheduled.notification_marker(when).with_name("batch_result.json").read_text())
    assert summary["cases"] == [{"case": case, "status": "not_run"}]
    assert json.loads(scheduled.notification_marker(when).read_text()) == {"status": "disabled"}
    report.send_report.assert_not_called()


@pytest.mark.parametrize("explicit_marker", [False, True])
def test_schedule_child_always_receives_notification_marker(tmp_path, monkeypatch, explicit_marker):
    monkeypatch.setenv("HK_IOS_DINGTALK_SOURCE", "JRYG_run_six_scenarios_ios.py")
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", "1")
    monkeypatch.setattr(scheduled, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(scheduled, "datetime", SimpleNamespace(now=lambda: datetime(2026, 12, 3, 6, 0)))
    child = Mock()
    child.wait.return_value = 0
    child.poll.return_value = 0
    monkeypatch.setattr(scheduled.subprocess, "Popen", Mock(return_value=child))
    marker = tmp_path / "explicit-notification.json" if explicit_marker else None
    assert scheduled.execute_batch(notification_marker=marker) == 0
    environment = scheduled.subprocess.Popen.call_args.kwargs["env"]
    assert environment["HK_IOS_SCHEDULE_NOTIFICATION_MARKER"] == str(marker or scheduled.notification_marker())
    assert environment["HK_IOS_DINGTALK_ENABLED"] == "1"
    assert environment["HK_IOS_DINGTALK_SOURCE"] == "JRYG_run_scheduled_ios.py"
    report.send_report.assert_not_called()
    report.robot_credentials.assert_not_called()


@pytest.mark.parametrize("exit_code", [0, 1, 2])
def test_explicit_once_runs_after_daily_record_without_overwriting_it(sandbox, monkeypatch, exit_code):
    at = datetime(2026, 12, 4, 16, 44)
    monkeypatch.setattr(scheduled, "datetime", SimpleNamespace(now=lambda: at))
    old_state = sandbox / "ios_schedule_result.json"
    old_state.write_text(json.dumps({"date": "2026-12-04", "status": "failed", "started_at": "10:30"}))
    old_marker = scheduled.notification_marker()
    old_marker.parent.mkdir(parents=True)
    old_marker.write_text('{"status":"sent"}')
    before = (old_state.read_bytes(), old_marker.read_bytes())
    scheduled.execute_batch.return_value = exit_code
    assert scheduled.run_scheduled(at) == exit_code
    assert scheduled.run_scheduled(at) == 0
    marker = scheduled.notification_marker(at)
    scheduled.execute_batch.assert_called_once_with(notification_marker=marker)
    assert marker == sandbox / "scheduled" / "20261204" / "once-1644" / "notification.json"
    record = json.loads(marker.with_name("schedule_result.json").read_text())
    assert record["scheduled_at"] == "2026-12-04T16:44" and record["exit_code"] == exit_code
    assert (old_state.read_bytes(), old_marker.read_bytes()) == before
    report.send_report.assert_called_once()


@pytest.mark.parametrize("minute", [43, 54])
def test_explicit_once_never_runs_before_or_after_window(sandbox, monkeypatch, minute):
    at = datetime(2026, 12, 4, 16, 44)
    monkeypatch.setattr(scheduled, "datetime", SimpleNamespace(now=lambda: at.replace(minute=minute)))
    assert scheduled.run_scheduled(at) == (0 if minute == 43 else 2)
    scheduled.execute_batch.assert_not_called()
    if minute == 43:
        report.send_report.assert_not_called()
    else:
        report.send_report.assert_called_once()
        saved = json.loads(scheduled.notification_marker(at).with_name("schedule_result.json").read_text())
        assert saved["status"] == "skipped"


def test_once_failure_notification_does_not_block_daily_or_other_slot(sandbox, monkeypatch):
    at = datetime(2026, 12, 4, 16, 44)
    monkeypatch.setattr(scheduled, "datetime", SimpleNamespace(now=lambda: at))
    scheduled.mac_state.return_value["ac_power"] = False
    assert scheduled.run_scheduled(at) == 2
    assert scheduled.run_scheduled(at) == 0
    assert scheduled.notification_marker(at).exists()
    assert not scheduled.notification_marker().exists()
    assert not scheduled.notification_marker(at.replace(minute=45)).exists()
    scheduled.execute_batch.assert_not_called()
    report.send_report.assert_called_once()


def test_once_child_notification_prevents_parent_duplicate(sandbox, monkeypatch):
    at = datetime(2026, 12, 4, 16, 44)
    monkeypatch.setattr(scheduled, "datetime", SimpleNamespace(now=lambda: at))

    def child(notification_marker):
        for key, value in scheduled.schedule_notification_environment(notification_marker).items():
            monkeypatch.setenv(key, value)
        report.notify_batch(final_summary(sandbox / "child_result.json", "passed", 0))
        return 0

    scheduled.execute_batch.side_effect = child
    assert scheduled.run_scheduled(at) == 0
    assert scheduled.run_scheduled(at) == 0
    report.send_report.assert_called_once_with(sandbox / "child_result.json")
    assert not scheduled.notification_marker(at).with_name("batch_result.json").exists()


@pytest.mark.parametrize("send_result", [{"status": "sent", "errcode": 0}, {"status": "unconfirmed"}])
def test_late_daily_trigger_notifies_once_and_persists_skip(sandbox, monkeypatch, send_result):
    at = datetime(2026, 12, 5, 6, 26, 36)
    monkeypatch.setattr(scheduled, "datetime", SimpleNamespace(now=lambda: at))
    report.send_report.return_value = send_result
    assert scheduled.run_scheduled() == 2
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_not_called()
    scheduled.mac_state.assert_not_called()
    report.send_report.assert_called_once()
    assert json.loads(scheduled.notification_marker().read_text()) == send_result
    record = json.loads((sandbox / "ios_schedule_result.json").read_text())
    assert record["status"] == "skipped" and record["reason_code"] == "window_missed"
    path = scheduled.notification_marker().with_name("batch_result.json")
    payload = report.report_payload(path)
    text = payload["markdown"]["text"]
    assert "定时任务已跳过" in text
    assert "超过启动窗口，未执行订单或付款" in text
    assert all(row["status"] == "not_run" for row in json.loads(path.read_text())["cases"])
    report.robot_credentials.assert_not_called()
    report.requests.Session.assert_not_called()


def test_disabled_late_notification_still_records_skip(sandbox, monkeypatch):
    at = datetime(2026, 12, 5, 6, 26)
    monkeypatch.setattr(scheduled, "datetime", SimpleNamespace(now=lambda: at))
    monkeypatch.setattr(scheduled, "_dingtalk_enabled", lambda: False)
    assert scheduled.run_scheduled() == 2
    assert scheduled.run_scheduled() == 0
    report.send_report.assert_not_called()
    scheduled.execute_batch.assert_not_called()
    assert json.loads(scheduled.notification_marker().read_text())["status"] == "disabled"
    assert json.loads((sandbox / "ios_schedule_result.json").read_text())["status"] == "skipped"
