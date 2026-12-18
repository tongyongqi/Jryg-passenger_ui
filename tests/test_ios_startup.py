import json
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

import JRYG_run_six_scenarios_ios as entry
from runners import JRYG_run_main_ios as runner
from ui_framework import JRYG_dingtalk_report as report


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setenv("HK_DRIVER_UI_STOP_AFTER", "submitted")
    sleep = Mock()
    monkeypatch.setattr(runner.time, "sleep", sleep)
    monkeypatch.setattr(report, "notify_batch", Mock())
    return sleep


@pytest.mark.parametrize("prior_completed", [False, True])
def test_signing_failure_stops_shared_batch_without_retry(tmp_path, offline, prior_completed, capsys):
    calls = []

    def run_case(case, args):
        calls.append(case)
        if prior_completed and len(calls) == 1:
            path = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--batch-result=")))
            path.write_text(json.dumps({"exit_code": 0, "completed_orders": [{"order_no": "test-completed"}]}))
            return 0
        return 78

    assert runner.run_batch(["a.py", "b.py", "c.py"], [], run_case=run_case, report_dir=tmp_path) == 78
    rows = json.loads(next(tmp_path.glob("batches/*/batch_result.json")).read_text())["cases"]
    failed_index = int(prior_completed)
    assert calls == (["a.py", "b.py"] if prior_completed else ["a.py"])
    failed = rows[failed_index]
    assert failed["status"] == "failed"
    assert failed["reason_code"] == "wda_signing"
    assert failed["failures"][0]["phase"] == "setup"
    assert failed["retry_safe"] is False
    assert failed["retry_count"] == 0
    assert len(failed["attempts"]) == 1
    assert all(row["status"] == "not_run" and row["reason_code"] == "wda_signing"
               for row in rows[failed_index + 1:])
    if prior_completed:
        assert rows[0]["status"] == "passed"
        offline.assert_called_once_with(10)
    else:
        offline.assert_not_called()
    assert "停止批次" in capsys.readouterr().out
    report.notify_batch.assert_called_once()


@pytest.mark.parametrize("platform,write_result", [("android", False), ("ios", True)])
def test_exit_78_without_ios_preparation_contract_does_not_classify_signing(tmp_path, offline, platform, write_result):
    calls = []

    def run_case(case, args):
        calls.append(case)
        if write_result:
            path = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--batch-result=")))
            path.write_text(json.dumps({"exit_code": 78, "completed_orders": []}))
        return 78

    assert runner.run_batch(["a.py", "b.py"], [], run_case=run_case,
                            report_dir=tmp_path, platform=platform) == 78
    rows = json.loads(next(tmp_path.glob("batches/*/batch_result.json")).read_text())["cases"]
    assert all(row["reason_code"] != "wda_signing" for row in rows)
    assert rows[0]["retry_safe"] is False
    if write_result:
        assert calls == ["a.py", "b.py"]
        assert all(row["status"] == "failed" and row["retry_safe"] is False for row in rows)
        offline.assert_called_once_with(10)
    else:
        assert calls == ["a.py"] and rows[0]["reason_code"] == "result_missing"
        assert rows[0]["blocks_new_orders"] is True
        assert rows[0]["order_resolution"] == runner.unknown_order_resolution()
        assert rows[1]["status"] == "not_run" and rows[1]["reason_code"] == "unresolved_bound_order"
        assert rows[1]["source_case"] == "a.py"
        offline.assert_not_called()


@pytest.mark.parametrize("log,started,ready,expected", [
    ("error: No Accounts: Add a new account in Accounts settings.", True, False, 78),
    ("error: No profiles for 'com.tyq.WebDriverAgentRunner.xctrunner' were found", True, False, 78),
    ("error: No signing certificate 'Apple Development' found", True, False, 78),
    ("codesign: User interaction is not allowed.", True, False, 78),
    ("codesign: errSecInteractionNotAllowed", True, False, 78),
    ("codesign: errSecAuthFailed", True, False, 78),
    ("codesign: errSecInternalComponent", True, False, 78),
    ("codesign: User interaction is not allowed.", False, False, 1),
    ("codesign: User interaction is not allowed.", True, True, 0),
    ("Developer Mode is disabled", True, False, 1),
    ("error: No Accounts: Add a new account", False, False, 1),
    ("error: compilation failed", True, False, 1),
    ("Developer App Certificate is not trusted", True, False, 1),
    ("error: No Accounts: Add a new account", True, True, 0),
])
def test_shell_reports_signing_only_for_current_failed_build(tmp_path, log, started, ready, expected):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "wda-ios.log").write_text(log)
    source = (Path(runner.BASE_DIR) / "runners/JRYG_run_hk_ios.sh").read_text()
    block = source.split("# 最终确认 WDA 已就绪\n", 1)[1].split(
        '"$PYTHON" -m ui_framework.JRYG_device_guard --wda-url "$WDA_URL" &', 1)[0]
    env = {**os.environ, "BASE_DIR": str(tmp_path), "XCODE_PID": "test-build" if started else ""}
    result = subprocess.run(["/bin/bash", "-uc", "wda_ready() { " + ("true" if ready else "false") + "; };\n" + block],
                            env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == expected
    if expected == 78:
        assert "Signing & Capabilities" in result.stdout
        assert "未启动该用例的下单或付款" in result.stdout
        assert "签名钥匙串" in result.stdout
        assert "--prepare-only" in result.stdout
    else:
        assert "WDA签名配置不可用" not in result.stdout


@pytest.mark.parametrize("unattended", [None, "0", "1"])
def test_wda_build_only_updates_provisioning_in_attended_mode(tmp_path, unattended):
    source = (Path(runner.BASE_DIR) / "runners/JRYG_run_hk_ios.sh").read_text()
    block = source[source.index("        SIGNING_ARGS="):source.index("        XCODE_PID=$!")]
    (tmp_path / "logs").mkdir()
    env = {**os.environ, "BASE_DIR": str(tmp_path), "DEVICE_UDID": "offline-device"}
    env.pop("HK_IOS_UNATTENDED", None)
    if unattended is not None:
        env["HK_IOS_UNATTENDED"] = unattended
    command = 'xcodebuild() { printf "%s\\n" "$@" > "$BASE_DIR/build-args"; };\n' + block + '\nwait $!'
    result = subprocess.run(["/bin/bash", "-uc", command], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    args = (tmp_path / "build-args").read_text().splitlines()
    assert args[0] == "test"
    assert "CODE_SIGN_STYLE=Automatic" in args
    assert ("-allowProvisioningUpdates" in args) is (unattended != "1")
    assert "id=offline-device" in args


@pytest.mark.parametrize("connected", [False, True])
def test_device_connection_check_blocks_before_wda(connected):
    source = (Path(runner.BASE_DIR) / "runners/JRYG_run_hk_ios.sh").read_text()
    block = source.split("# 验证设备已连接\n", 1)[1].split("# 创建日志目录", 1)[0]
    command = 'DEVICE_UDID=offline-device; xcrun() { return ' + ("0" if connected else "1") + '; };\n'
    result = subprocess.run(["/bin/bash", "-uc", command + block + '\necho WDA_ALLOWED'],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == (0 if connected else 1)
    assert ("WDA_ALLOWED" in result.stdout) is connected
    if not connected:
        assert "信任此电脑" in result.stdout
        assert "不启动订单用例" in result.stdout


@pytest.mark.parametrize("phone_ready,prepare_only", [(False, 0), (False, 1), (True, 0), (True, 1)])
def test_phone_and_prepare_only_gates_precede_all_business(phone_ready, prepare_only):
    source = (Path(runner.BASE_DIR) / "runners/JRYG_run_hk_ios.sh").read_text()
    start = source.index('"$PYTHON" -m ui_framework.JRYG_device_guard --wda-url "$WDA_URL" &')
    end = source.index("# 每次任务运行前重置 App 状态")
    command = 'fake_guard() { return ' + ("0" if phone_ready else "1") + '; };\n'
    command += f'PYTHON=fake_guard; WDA_URL=http://offline.invalid; PREPARE_ONLY={prepare_only};\n'
    result = subprocess.run(["/bin/bash", "-uc", command + source[start:end] + '\necho BUSINESS_ALLOWED'],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == (0 if phone_ready else 1)
    assert ("BUSINESS_ALLOWED" in result.stdout) is (phone_ready and not prepare_only)
    if phone_ready and prepare_only:
        assert "未执行订单用例" in result.stdout
    if not phone_ready:
        assert "iPhone未确认解锁" in result.stdout
    assert source.index("# 验证设备已连接") < source.index("# 最终确认 WDA 已就绪") < start < end


def test_batch_entry_and_order_labels_match_current_five_cases(monkeypatch, capsys):
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    monkeypatch.setattr(entry.os, "execve", Mock())
    assert entry.main(["--collect-only"]) == 0
    assert "共七例" in capsys.readouterr().out
    monkeypatch.setattr(runner, "init_all_dirs", Mock())
    monkeypatch.setattr(runner.pytest, "main", Mock(return_value=0))
    assert runner.run_tests(["--batch", "--collect-only"]) == 0
    args = runner.pytest.main.call_args.args[0]
    files = [arg for arg in args if Path(arg).name.startswith("JRYG_test_ios_")]
    assert len(files) == 7
    assert "打表直接Alipay" not in capsys.readouterr().out


@pytest.mark.parametrize("manual,args,initial,expected", [
    (True, [], {}, "1"),
    (False, [], {"HK_IOS_DINGTALK_SOURCE": "JRYG_run_six_scenarios_ios.py", "HK_IOS_DINGTALK_ENABLED": "1"}, "0"),
    (True, ["--no-dingtalk"], {"HK_IOS_DINGTALK_ENABLED": "1"}, "0"),
    (True, [], {"HK_IOS_DINGTALK_ENABLED": "0"}, "0"),
    (True, [], {"HK_IOS_DINGTALK_ENABLED": "off"}, "off"),
    (True, ["--collect-only"], {}, "0"),
    (True, ["--help"], {}, "0"),
    (True, ["--retry-failed"], {}, "0"),
    (True, [], {"HK_IOS_SCHEDULE_NOTIFICATION_MARKER": "/offline/notification.json"}, "0"),
    (True, [], {"HK_IOS_SCHEDULE_SCOPE": "charter-bankcard-only"}, "0"),
])
def test_entry_notification_environment_is_explicit_and_debug_stays_silent(monkeypatch, manual, args, initial, expected):
    keys = ("HK_IOS_DINGTALK_SOURCE", "HK_IOS_DINGTALK_ENABLED",
            "HK_IOS_SCHEDULE_NOTIFICATION_MARKER", "HK_IOS_SCHEDULE_SCOPE")
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    for key, value in initial.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    launch = Mock()
    monkeypatch.setattr(entry.os, "execve", launch)
    before = {key: os.environ.get(key) for key in keys}
    assert entry.main(args, manual_run=manual) == 0
    environment = launch.call_args.args[2]
    assert environment["HK_IOS_DINGTALK_ENABLED"] == expected
    if expected == "1":
        assert environment["HK_IOS_DINGTALK_SOURCE"] == "JRYG_run_six_scenarios_ios.py"
    assert "--no-dingtalk" not in launch.call_args.args[1]
    assert {key: os.environ.get(key) for key in keys} == before


@pytest.mark.parametrize("args,enabled", [([], "1"), (["--no-dingtalk"], "0"),
                                        (["--collect-only"], "0"), (["--retry-failed"], "0")])
def test_launchd_notification_authorization_survives_entry_without_real_execution(monkeypatch, args, enabled):
    for key in ("HK_IOS_DINGTALK_SOURCE", "HK_IOS_DINGTALK_ENABLED",
                "HK_IOS_SCHEDULE_NOTIFICATION_MARKER", "HK_IOS_SCHEDULE_SCOPE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HK_IOS_DINGTALK_SOURCE", "JRYG_run_scheduled_ios.py")
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", "1")
    monkeypatch.setenv("HK_IOS_SCHEDULE_NOTIFICATION_MARKER", "/offline/notification.json")
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    launch = Mock()
    monkeypatch.setattr(entry.os, "execve", launch)
    assert entry.main(args) == 0
    environment = launch.call_args.args[2]
    assert environment["HK_IOS_DINGTALK_ENABLED"] == enabled
    assert environment["HK_IOS_DINGTALK_SOURCE"] == ("JRYG_run_scheduled_ios.py" if enabled == "1" else "")
    assert environment["HK_IOS_SCHEDULE_NOTIFICATION_MARKER"] == "/offline/notification.json"


def test_direct_script_run_authorizes_manual_notification_without_real_execution(monkeypatch):
    import runpy

    for key in ("HK_IOS_DINGTALK_SOURCE", "HK_IOS_DINGTALK_ENABLED",
                "HK_IOS_SCHEDULE_NOTIFICATION_MARKER", "HK_IOS_SCHEDULE_SCOPE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    monkeypatch.setattr(entry.sys, "argv", [entry.__file__])
    launch = Mock()
    monkeypatch.setattr(entry.os, "execve", launch)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(entry.__file__, run_name="__main__")
    assert exc.value.code == 0
    assert launch.call_args.args[2]["HK_IOS_DINGTALK_ENABLED"] == "1"
    assert launch.call_args.args[2]["HK_IOS_DINGTALK_SOURCE"] == "JRYG_run_six_scenarios_ios.py"
