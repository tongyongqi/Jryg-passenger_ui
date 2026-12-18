from contextlib import nullcontext
from datetime import datetime
import fcntl
import json
from pathlib import Path
import plistlib
import signal
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from runners import JRYG_run_scheduled_ios as scheduled


@pytest.fixture(autouse=True)
def no_real_execution(monkeypatch):
    monkeypatch.setattr(scheduled, "subprocess", SimpleNamespace(
        Popen=Mock(side_effect=AssertionError("禁止真实任务启动")),
        run=Mock(side_effect=AssertionError("禁止改变Mac电源状态")),
        TimeoutExpired=subprocess.TimeoutExpired,
    ))
    monkeypatch.setattr(scheduled, "notify_schedule_failure", Mock())
    monkeypatch.setattr(scheduled, "_dingtalk_enabled", lambda: True)
    for key in ("HK_IOS_DINGTALK_ENABLED", "HK_IOS_SCHEDULE_NOTIFICATION_MARKER", "HK_IOS_UNATTENDED"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    python = tmp_path / "python"
    python.write_text("test-only")
    python.chmod(0o700)
    entry = tmp_path / "entry.py"
    entry.write_text("test-only")
    monkeypatch.setattr(scheduled, "PYTHON", python)
    monkeypatch.setattr(scheduled, "ENTRY", entry)
    monkeypatch.setattr(scheduled, "REPORT_DIR", tmp_path / "report")
    clock = SimpleNamespace(now=datetime(2026, 11, 5, 6, 0))

    class TestClock(datetime):
        @staticmethod
        def now():
            return clock.now

    monkeypatch.setattr(scheduled, "datetime", TestClock)
    monkeypatch.setattr(scheduled, "mac_state", Mock(return_value={
        "logged_in": True, "locked": True, "ac_power": True,
    }))
    monkeypatch.setattr(scheduled, "awake_for_run", Mock(side_effect=lambda: nullcontext()))
    monkeypatch.setattr(scheduled, "execute_batch", Mock(return_value=0))
    return clock


@pytest.mark.parametrize("hour,minute,second,expected", [
    (5, 55, 0, False), (5, 59, 59, False), (6, 0, 0, True),
    (6, 9, 59, True), (6, 10, 0, False), (9, 50, 0, False),
    (10, 0, 0, False), (15, 0, 0, False), (0, 0, 0, False),
    (14, 28, 0, False), (14, 10, 0, False), (10, 50, 0, False),
])
def test_schedule_window_no_late_payments(hour, minute, second, expected):
    # 调度窗口无延迟支付
    assert scheduled.in_schedule_window(datetime(2026, 11, 5, hour, minute, second)) is expected


@pytest.mark.parametrize("locked", [True, False, None])
def test_locked_mac_continues_without_unlocking(sandbox, locked):
    scheduled.mac_state.return_value["locked"] = locked
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_called_once()
    saved = json.loads((scheduled.REPORT_DIR / "ios_schedule_result.json").read_text())
    assert saved["status"] == "completed"
    assert saved["mac_locked"] is locked
    scheduled.awake_for_run.assert_called_once()
    scheduled.subprocess.run.assert_not_called()
    scheduled.subprocess.Popen.assert_not_called()
    scheduled.notify_schedule_failure.assert_called_once_with("runner_failed", None)


@pytest.mark.parametrize("field", ["logged_in", "ac_power"])
def test_not_logged_in_or_battery_blocks_business(sandbox, field):
    # 未登录或电池低阻断业务
    scheduled.mac_state.return_value[field] = False
    assert scheduled.run_scheduled() == 2
    scheduled.execute_batch.assert_not_called()
    scheduled.awake_for_run.assert_not_called()
    assert not (scheduled.REPORT_DIR / "ios_schedule_result.json").exists()


def test_afternoon_wake_does_not_make_up_orders(sandbox):
    # 下午唤醒只记录跳过，不补单。
    sandbox.now = datetime(2026, 11, 5, 15, 0)
    assert scheduled.run_scheduled() == 2
    scheduled.mac_state.assert_not_called()
    scheduled.execute_batch.assert_not_called()
    saved = json.loads((scheduled.REPORT_DIR / "ios_schedule_result.json").read_text())
    assert saved["status"] == "skipped" and saved["reason_code"] == "window_missed"
    scheduled.notify_schedule_failure.assert_called_once_with("window_missed", None)


def test_prepare_past_window_does_not_start(sandbox):
    # 过窗口prepare不启动
    def prepare():
        sandbox.now = datetime(2026, 11, 5, 11, 0)
        return nullcontext()

    scheduled.awake_for_run.side_effect = prepare
    assert scheduled.run_scheduled() == 2
    scheduled.execute_batch.assert_not_called()
    saved = json.loads((scheduled.REPORT_DIR / "ios_schedule_result.json").read_text())
    assert saved["status"] == "skipped"
    scheduled.notify_schedule_failure.assert_called_once_with("window_missed", None)


@pytest.mark.parametrize("field", ["logged_in", "ac_power"])
def test_session_or_power_changed_during_wake_blocks_business(sandbox, field):
    # 唤醒中会话或电源变化阻断业务
    initial = {"logged_in": True, "locked": True, "ac_power": True}
    changed = {**initial, field: False}
    scheduled.mac_state.side_effect = [initial, changed]
    assert scheduled.run_scheduled() == 2
    scheduled.execute_batch.assert_not_called()
    assert not (scheduled.REPORT_DIR / "ios_schedule_result.json").exists()


@pytest.mark.parametrize("code", [0, 1, 2, 130, 143])
def test_one_attempt_per_day_even_after_failure(sandbox, code):
    # 每天一次尝试即使失败后
    scheduled.execute_batch.return_value = code
    assert scheduled.run_scheduled() == code
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_called_once()
    record = json.loads((scheduled.REPORT_DIR / "ios_schedule_result.json").read_text())
    assert record["exit_code"] == code
    assert record["status"] == ("completed" if code == 0 else "failed")


def test_marker_saved_before_any_real_order(sandbox):
    # 标记在任何真实订单前保存
    def execute(**_kwargs):
        record = json.loads((scheduled.REPORT_DIR / "ios_schedule_result.json").read_text())
        assert record["status"] == "started"
        assert record["date"] == "2026-11-05"
        return 1

    scheduled.execute_batch.side_effect = execute
    assert scheduled.run_scheduled() == 1


def test_crashed_previous_batch_not_repeated(sandbox):
    # 崩溃的上一批次不重复
    scheduled.REPORT_DIR.mkdir()
    (scheduled.REPORT_DIR / "ios_schedule_result.json").write_text(
        json.dumps({"date": "2026-11-05", "status": "started"}))
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_not_called()


def test_following_day_runs_new_batch_once(sandbox):
    # 次日运行新批次一次
    assert scheduled.run_scheduled() == 0
    sandbox.now = datetime(2026, 11, 6, 6, 0)
    assert scheduled.run_scheduled() == 0
    assert scheduled.execute_batch.call_count == 2


def test_simultaneous_schedule_refused(sandbox):
    # 同时调度被拒绝
    scheduled.REPORT_DIR.mkdir()
    with (scheduled.REPORT_DIR / ".ios-scheduled.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_not_called()


def test_start_exception_keeps_attempt_marker(sandbox):
    # 启动异常保留尝试标记
    scheduled.execute_batch.side_effect = OSError("private-error-detail")
    assert scheduled.run_scheduled() == 2
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_called_once()


def test_missing_interpreter_no_orders(sandbox):
    # 缺少解释器不下单
    scheduled.PYTHON.unlink()
    assert scheduled.run_scheduled() == 2
    scheduled.execute_batch.assert_not_called()


def test_default_cli_only_reads_mac_state(sandbox, monkeypatch):
    # 默认CLI仅读Mac状态
    monkeypatch.setattr(scheduled.sys, "platform", "darwin")
    monkeypatch.setattr(scheduled.os, "getuid", lambda: 501)
    assert scheduled.main([]) == 0
    scheduled.execute_batch.assert_not_called()
    scheduled.awake_for_run.assert_not_called()
    assert not scheduled.REPORT_DIR.exists()


@pytest.mark.parametrize("now,expected", [
    (datetime(2026, 12, 4, 10, 29, 59), False),
    (datetime(2026, 12, 4, 10, 30), True),
    (datetime(2026, 12, 4, 10, 39, 59), True),
    (datetime(2026, 12, 4, 10, 40), False),
    (datetime(2026, 12, 5, 10, 30), False),
    (datetime(2027, 12, 4, 10, 30), False),
])
def test_once_window_rejects_early_late_and_future_dates(now, expected):
    assert scheduled.in_schedule_window(now, datetime(2026, 12, 4, 10, 30)) is expected


@pytest.mark.parametrize("value", ["bad", "2026-12-04", "2026-12-04T10:30:00",
                                 "2026-12-04T10:30+08:00"])
def test_once_cli_rejects_invalid_time_without_business(sandbox, monkeypatch, value):
    monkeypatch.setattr(scheduled.sys, "platform", "darwin")
    monkeypatch.setattr(scheduled.os, "getuid", lambda: 501)
    with pytest.raises(SystemExit) as error:
        scheduled.main(["--run", "--scheduled-at", value])
    assert error.value.code == 2
    scheduled.execute_batch.assert_not_called()
    scheduled.mac_state.assert_not_called()


def test_once_cli_only_runs_today_once_and_daily_remains_six(sandbox, monkeypatch):
    monkeypatch.setattr(scheduled.sys, "platform", "darwin")
    monkeypatch.setattr(scheduled.os, "getuid", lambda: 501)
    sandbox.now = datetime(2026, 12, 4, 10, 30)
    args = ["--run", "--scheduled-at", "2026-12-04T10:30"]
    assert scheduled.main(args) == 0
    assert scheduled.main(args) == 0
    scheduled.execute_batch.assert_called_once()
    sandbox.now = datetime(2026, 12, 5, 6, 0)
    assert scheduled.main(args) == 0
    assert scheduled.execute_batch.call_count == 1
    assert scheduled.main(["--run"]) == 0
    assert scheduled.execute_batch.call_count == 2


def test_daily_manifest_uses_daily_dedup_today_and_tomorrow(sandbox, monkeypatch):
    job = plistlib.loads(Path(scheduled.__file__).with_name("com.jryg.hk-ios.daily.plist").read_bytes())
    for k, v in job["EnvironmentVariables"].items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("HK_IOS_DAILY_AT", raising=False)
    monkeypatch.setattr(scheduled.sys, "platform", "darwin")
    assert "HK_IOS_SCHEDULE_SCOPE" not in job["EnvironmentVariables"]
    assert "HK_IOS_DAILY_AT" not in job["EnvironmentVariables"]
    assert job["EnvironmentVariables"]["HK_IOS_DINGTALK_ENABLED"] == "1"
    for day in (16, 17):
        sandbox.now = datetime(2026, 12, day, 5, 59, 59)
        assert scheduled.main(["--run"]) == 0
        assert scheduled.execute_batch.call_count == day - 16
        sandbox.now = datetime(2026, 12, day, 6, 0)
        assert scheduled.main(["--run"]) == scheduled.main(["--run"]) == 0
        assert scheduled.execute_batch.call_count == day - 15
        assert scheduled.execute_batch.call_args.kwargs["notification_marker"] == scheduled.notification_marker()
        record = json.loads((scheduled.REPORT_DIR / "ios_schedule_result.json").read_text())
        assert "scheduled_at" not in record


def test_once_preparation_past_window_does_not_start(sandbox):
    sandbox.now = datetime(2026, 12, 4, 10, 30)

    def prepare():
        sandbox.now = datetime(2026, 12, 4, 10, 40)
        return nullcontext()

    scheduled.awake_for_run.side_effect = prepare
    at = datetime(2026, 12, 4, 10, 30)
    assert scheduled.run_scheduled(at) == 2
    scheduled.execute_batch.assert_not_called()
    assert not (scheduled.REPORT_DIR / "ios_schedule_result.json").exists()
    saved = json.loads(scheduled.notification_marker(at).with_name("schedule_result.json").read_text())
    assert saved["status"] == "skipped"
    scheduled.notify_schedule_failure.assert_called_once_with("window_missed", at)


def test_once_cli_without_run_only_inspects(sandbox, monkeypatch):
    monkeypatch.setattr(scheduled.sys, "platform", "darwin")
    monkeypatch.setattr(scheduled.os, "getuid", lambda: 501)
    assert scheduled.main(["--scheduled-at", "2026-12-04T10:30"]) == 0
    scheduled.execute_batch.assert_not_called()
    scheduled.awake_for_run.assert_not_called()


def test_once_manifest_does_not_replace_daily_or_run_on_load():
    path = Path(scheduled.__file__).with_name("com.jryg.hk-ios.once-20261204-1030.plist")
    job = plistlib.loads(path.read_bytes())
    assert job["Label"] != scheduled.LABEL
    assert job["StartCalendarInterval"] == {"Month": 12, "Day": 4, "Hour": 10, "Minute": 30}
    assert job["LaunchOnlyOnce"] is True
    assert job["RunAtLoad"] is False and job["KeepAlive"] is False
    assert job["ProgramArguments"][-3:] == ["--run", "--scheduled-at", "2026-12-04T10:30"]


def test_corrupt_attempt_record_does_not_erase_or_run(sandbox, monkeypatch):
    # 损坏尝试记录不擦除不运行
    monkeypatch.setattr(scheduled.sys, "platform", "darwin")
    monkeypatch.setattr(scheduled.os, "getuid", lambda: 501)
    scheduled.REPORT_DIR.mkdir()
    state = scheduled.REPORT_DIR / "ios_schedule_result.json"
    state.write_text("broken")
    assert scheduled.main(["--run"]) == 2
    scheduled.execute_batch.assert_not_called()
    assert state.read_text() == "broken"


@pytest.mark.parametrize("array,locked,login,console_uid", [
    (False, True, True, 501), (True, False, True, 501),
    (False, True, False, 501), (False, True, True, 502),
])
def test_mac_system_fields_match_actual_contract(monkeypatch, array, locked, login, console_uid):
    # Mac系统字段匹配实际契约
    payload = {"IOConsoleLocked": locked, "IOConsoleUsers": [{
        "kCGSSessionUserIDKey": 501, "kCGSSessionOnConsoleKey": True,
        "kCGSessionLoginDoneKey": login,
    }]}
    monkeypatch.setattr(scheduled.os, "getuid", lambda: 501)
    monkeypatch.setattr(scheduled, "Path", lambda _path: SimpleNamespace(stat=lambda: SimpleNamespace(st_uid=console_uid)))
    monkeypatch.setattr(scheduled.subprocess, "run", Mock(side_effect=[
        SimpleNamespace(stdout=plistlib.dumps([payload] if array else payload)),
        SimpleNamespace(stdout="Now drawing from 'AC Power'"),
    ]))
    result = scheduled.mac_state()
    assert result == {"locked": locked, "logged_in": login and console_uid == 501, "ac_power": True}


def test_hold_awake_released_after_batch_failure(monkeypatch):
    # 批次失败后释放保持唤醒
    hold = Mock()
    hold.poll.return_value = None
    monkeypatch.setattr(scheduled.subprocess, "Popen", Mock(return_value=hold))
    pulse = Mock()
    monkeypatch.setattr(scheduled.subprocess, "run", pulse)
    with pytest.raises(ValueError):
        with scheduled.awake_for_run():
            raise ValueError("test failure")
    assert scheduled.subprocess.Popen.call_args.args[0][1:4] == ["-i", "-s", "-w"]
    pulse.assert_called_once_with(["/usr/bin/caffeinate", "-u", "-t", "5"], check=True, timeout=8)
    hold.terminate.assert_called_once()
    hold.wait.assert_called_once_with(timeout=5)


def test_caffeinate_failure_blocks_task_body(monkeypatch):
    # caffeinate失败阻断任务体
    hold = Mock()
    hold.poll.return_value = 1
    monkeypatch.setattr(scheduled.subprocess, "Popen", Mock(return_value=hold))
    monkeypatch.setattr(scheduled.subprocess, "run", Mock())
    body = Mock()
    with pytest.raises(RuntimeError):
        with scheduled.awake_for_run():
            body()
    body.assert_not_called()
    hold.wait.assert_called_once()


def test_signal_forwarded_to_existing_batch_no_restart(monkeypatch):
    # 信号转发到已有批次不重启
    child = Mock(pid=9999)
    child.poll.return_value = None
    handlers = {}

    def set_signal(sig, handler):
        handlers[sig] = handler
        return "previous"

    def wait():
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        child.poll.return_value = 143
        return 143

    child.wait.side_effect = wait
    monkeypatch.setattr(scheduled.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(scheduled.signal, "signal", set_signal)
    monkeypatch.setattr(scheduled.os, "killpg", Mock())
    assert scheduled.execute_batch() == 143
    scheduled.os.killpg.assert_called_once_with(9999, signal.SIGTERM)
    scheduled.subprocess.Popen.assert_called_once()
    command = scheduled.subprocess.Popen.call_args.args[0]
    assert command == [str(scheduled.PYTHON), str(scheduled.ENTRY)]
    assert scheduled.subprocess.Popen.call_args.kwargs["cwd"] == str(scheduled.PROJECT)
    assert handlers[signal.SIGTERM] == "previous"


@pytest.mark.parametrize("notify", ["0", "1"])
def test_scheduled_child_is_unattended_even_with_notifications_disabled(monkeypatch, notify):
    child = Mock()
    child.wait.return_value = 0
    child.poll.return_value = 0
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", notify)
    monkeypatch.setenv("HK_IOS_UNATTENDED", "0")
    monkeypatch.setattr(scheduled.subprocess, "Popen", Mock(return_value=child))
    assert scheduled.execute_batch() == 0
    environment = scheduled.subprocess.Popen.call_args.kwargs["env"]
    assert environment["HK_IOS_UNATTENDED"] == "1"
    assert environment["HK_IOS_DINGTALK_ENABLED"] == notify
    assert scheduled.os.environ["HK_IOS_UNATTENDED"] == "0"


def test_launchd_manifest_no_immediate_run_or_failure_restart():
    # launchd清单无立即运行或失败重启
    path = Path(scheduled.__file__).with_name("com.jryg.hk-ios.daily.plist")
    job = plistlib.loads(path.read_bytes())
    assert job["Label"] == scheduled.LABEL
    assert job["StartCalendarInterval"] == {"Hour": 6, "Minute": 0}
    assert job["RunAtLoad"] is False
    assert job["KeepAlive"] is False
    assert job["LimitLoadToSessionType"] == "Aqua"
    assert job["ProgramArguments"] == [str(scheduled.PYTHON), str(Path(scheduled.__file__)), "--run"]
    assert job["StandardOutPath"] == str(scheduled.LOG_DIR / "daily.log")
    assert job["StandardErrorPath"] == str(scheduled.LOG_DIR / "daily-error.log")
    assert job["WorkingDirectory"] == str(scheduled.PROJECT)
    assert scheduled.PYTHON == scheduled.PROJECT / ".venv" / "bin" / "python"


def test_installer_update_guards_and_backup_precede_reload():
    # 安装更新保护和备份先于reload
    path = Path(scheduled.__file__).with_name("JRYG_install_daily_ios.sh")
    source = path.read_text()
    assert 'PYTHON="$PROJECT/.venv/bin/python"' in source
    assert '"$MODE" != "--update"' in source
    assert 'for CONFIG in "$DESTINATION" "$SOURCE"' in source
    assert 'plutil -extract StartCalendarInterval.Hour raw' in source
    assert 'plutil -extract StartCalendarInterval.Minute raw' in source
    assert 'CURRENT >= START && CURRENT < START + 10' in source
    assert source.count('outside_start_windows || exit 2') == 2
    assert 'WAKE_TIME="05:55"' in source
    assert '/usr/bin/sudo -n "$WAKE_HELPER" "$WAKE_TIME"' in source
    assert '/usr/bin/sudo /usr/bin/pmset' not in source
    assert 'osascript' not in source
    assert '-L "$DESTINATION"' in source
    assert 'plutil -extract Label raw' in source
    assert source.count("pid =|state = running") == 2
    backup = source.index('/bin/cp -p "$DESTINATION" "$BACKUP"')
    recheck = source.index('JOB=$(/bin/launchctl print "$DOMAIN/$LABEL")')
    bootout = source.index('/bin/launchctl bootout "$DOMAIN/$LABEL"')
    replace = source.index('/bin/cp "$SOURCE" "$DESTINATION"')
    bootstrap = source.index('/bin/launchctl bootstrap "$DOMAIN" "$DESTINATION"')
    assert backup < recheck < bootout < replace < bootstrap
    assert "kickstart" not in source
    assert '"$PROJECT/runners/JRYG_run_scheduled_ios.py" --run' not in source


@pytest.mark.parametrize("arguments", [
    [], ["24:00"], ["12:60"], ["9:00"], ["00:00;id"], ["$(id)"], ["10:35", "extra"],
])
def test_restricted_wake_rejects_bad_arguments_before_privileged_actions(arguments):
    # 受限唤醒在特权操作前拒绝错误参数
    path = Path(scheduled.__file__).with_name("JRYG_set_daily_wake.sh")
    result = subprocess.run(["/bin/bash", str(path), *arguments], capture_output=True, text=True, timeout=3)
    assert result.returncode == 2
    assert "仅接受一个HH:MM时间参数" in result.stdout
    assert "已设置" not in result.stdout


def test_persistent_wake_authorization_is_single_command_and_root_owned():
    # 持久唤醒授权单命令且root拥有
    path = Path(scheduled.__file__).with_name("JRYG_authorize_daily_wake.sh")
    source = path.read_text()
    assert 'HELPER="/Library/PrivilegedHelperTools/com.jryg.hk-ios.set-wake"' in source
    assert 'RULE="/private/etc/sudoers.d/jryg_hk_ios_wake"' in source
    assert 'NOPASSWD: NOSETENV: %s' in source
    assert 'NOPASSWD: ALL' not in source
    assert '/usr/bin/install -o root -g wheel -m 755 "$SOURCE" "$HELPER"' in source
    assert '/usr/bin/install -o root -g wheel -m 440 "$CANDIDATE" "$RULE"' in source
    assert '8#$PERMISSIONS & 8#022' in source
    assert '/usr/sbin/visudo -c -f "$CANDIDATE"' in source
    assert '/usr/bin/sudo -n -l "$HELPER" 05:55' in source
    helper = path.with_name("JRYG_set_daily_wake.sh").read_text()
    assert '/usr/bin/pmset repeat wake MTWRFSU "$1:00"' in helper
    assert '不覆盖休眠、关机或其他唤醒设置' in helper
    assert 'eval ' not in helper


def test_wake_guard_manifest_covers_prelaunch_gap_without_business():
    path = Path(scheduled.__file__).with_name("com.jryg.hk-ios.wake-guard.plist")
    job = plistlib.loads(path.read_bytes())
    assert job["Label"] == "com.jryg.hk-ios.wake-guard"
    assert job["StartCalendarInterval"] == {"Hour": 5, "Minute": 55}
    assert job["ProgramArguments"] == ["/usr/bin/caffeinate", "-i", "-s", "-u", "-t", "900"]
    assert job["RunAtLoad"] is False and job["KeepAlive"] is False
    assert job["LimitLoadToSessionType"] == "Aqua"
    assert job["StandardOutPath"] == str(scheduled.LOG_DIR / "wake-guard.log")
    assert job["StandardErrorPath"] == str(scheduled.LOG_DIR / "wake-guard-error.log")
    assert "--run" not in job["ProgramArguments"]
    daily = plistlib.loads(path.with_name("com.jryg.hk-ios.daily.plist").read_bytes())
    assert daily["StartCalendarInterval"] == {"Hour": 6, "Minute": 0}


def test_wake_guard_installer_is_integrated_and_never_starts_business():
    path = Path(scheduled.__file__).with_name("JRYG_install_daily_ios.sh")
    source = path.read_text()
    assert '/bin/bash "$PROJECT/runners/JRYG_install_wake_guard_ios.sh" --check' in source
    assert '/bin/bash "$PROJECT/runners/JRYG_install_wake_guard_ios.sh" "$MODE"' in source
    guard = path.with_name("JRYG_install_wake_guard_ios.sh").read_text()
    assert 'CURRENT >= START && CURRENT < START + 15' in guard
    assert 'outside_guard_window || exit 2' in guard
    assert '-L "$DESTINATION"' in guard
    assert '/bin/cp -p "$DESTINATION" "$BACKUP"' in guard
    assert 'pid =|state = running' in guard
    assert '/bin/launchctl bootstrap "$DOMAIN" "$DESTINATION"' in guard
    assert "kickstart" not in guard and "--run" not in guard
    assert "sudo" not in guard.split('exit 2\nfi\n', 2)[-1]


@pytest.mark.parametrize("hour,minute,second", [(6, 10, 0), (6, 26, 36), (23, 59, 59)])
def test_late_daily_trigger_records_once_without_wake_or_orders(sandbox, hour, minute, second):
    sandbox.now = datetime(2026, 12, 5, hour, minute, second)
    assert scheduled.run_scheduled() == 2
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_not_called()
    scheduled.awake_for_run.assert_not_called()
    scheduled.mac_state.assert_not_called()
    scheduled.notify_schedule_failure.assert_called_once_with("window_missed", None)
    record = json.loads((scheduled.REPORT_DIR / "ios_schedule_result.json").read_text())
    history = json.loads(scheduled.notification_marker().with_name("schedule_result.json").read_text())
    assert record == history
    assert record["status"] == "skipped" and record["exit_code"] == 2
    assert record["detected_at"] == sandbox.now.isoformat(timespec="seconds")
    sandbox.now = datetime(2026, 12, 6, 6, 0)
    assert scheduled.run_scheduled() == 0
    scheduled.execute_batch.assert_called_once()


@pytest.mark.parametrize("status", ["started", "completed", "failed"])
def test_late_trigger_preserves_existing_attempt_and_never_notifies_again(sandbox, status):
    scheduled.REPORT_DIR.mkdir()
    state_file = scheduled.REPORT_DIR / "ios_schedule_result.json"
    state_file.write_text(json.dumps({"date": "2026-11-05", "status": status}))
    before = state_file.read_bytes()
    sandbox.now = datetime(2026, 11, 5, 6, 26)
    assert scheduled.run_scheduled() == 0
    assert state_file.read_bytes() == before
    scheduled.execute_batch.assert_not_called()
    scheduled.notify_schedule_failure.assert_not_called()


def test_late_trigger_does_not_overwrite_live_batch(sandbox):
    scheduled.REPORT_DIR.mkdir()
    sandbox.now = datetime(2026, 11, 5, 6, 26)
    with (scheduled.REPORT_DIR / ".ios-scheduled.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert scheduled.run_scheduled() == 0
    assert not (scheduled.REPORT_DIR / "ios_schedule_result.json").exists()
    scheduled.notify_schedule_failure.assert_not_called()
