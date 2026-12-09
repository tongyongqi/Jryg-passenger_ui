"""每日通知入口及钥匙串回退离线回归，不连接钉钉、设备或业务API。"""

import json
import logging
import plistlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import hk_passenger_android_scheduled as scheduled
from passenger_android_core import JRYG_dingtalk_notify as notify


WEBHOOK = "https://oapi.dingtalk.com/robot/send?access_token=offline-token"
SECRET = "SECoffline-secret"


@pytest.fixture(autouse=True)
def no_real_io(monkeypatch):
    monkeypatch.setenv("HK_ANDROID_DINGTALK_ENABLED", "1")
    for name in ("DINGTALK_WEBHOOK", "DINGTALK_SECRET", "DINGTALK_AT_MOBILES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(notify.subprocess, "run", Mock(side_effect=AssertionError("真实子进程被禁止")))
    monkeypatch.setattr(notify.urllib.request, "urlopen", Mock(side_effect=AssertionError("真实发送被禁止")))
    monkeypatch.setattr(scheduled.subprocess, "call", Mock(side_effect=AssertionError("真实下单被禁止")))


def test_keychain_pair_is_loaded_without_logging_secrets(monkeypatch, caplog):
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps({"webhook": WEBHOOK, "secret": SECRET})))
    monkeypatch.setattr(notify.subprocess, "run", run)
    assert notify._robot_credentials() == (WEBHOOK, SECRET)
    assert run.call_args.args[0] == ["/usr/bin/security", "find-generic-password", "-a", "robot", "-s", "jryg-hk-ios:dingtalk", "-w"]
    assert run.call_args.kwargs["timeout"] == 15
    assert WEBHOOK not in caplog.text and SECRET not in caplog.text


def test_environment_pair_does_not_access_keychain(monkeypatch):
    monkeypatch.setenv("DINGTALK_WEBHOOK", WEBHOOK)
    monkeypatch.setenv("DINGTALK_SECRET", SECRET)
    assert notify._robot_credentials() == (WEBHOOK, SECRET)
    notify.subprocess.run.assert_not_called()


def test_unsigned_environment_robot_remains_supported(monkeypatch):
    monkeypatch.setenv("DINGTALK_WEBHOOK", WEBHOOK)
    assert notify._robot_credentials() == (WEBHOOK, "")
    notify.subprocess.run.assert_not_called()


def test_secret_without_webhook_does_not_mix_keychain(monkeypatch):
    monkeypatch.setenv("DINGTALK_SECRET", SECRET)
    with pytest.raises(ValueError):
        notify._robot_credentials()
    notify.subprocess.run.assert_not_called()


@pytest.mark.parametrize("value", ["not-json", "[]", "{}", json.dumps({"webhook": WEBHOOK}),
                                   json.dumps({"webhook": WEBHOOK, "secret": 42})])
def test_invalid_keychain_never_sends(monkeypatch, value):
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    monkeypatch.setattr(notify.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0, stdout=value)))
    assert notify.send_text("offline") is False
    notify.urllib.request.urlopen.assert_not_called()


def test_keychain_denial_is_failure_without_dumping_output(monkeypatch, caplog):
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    monkeypatch.setattr(notify.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=1, stdout=SECRET)))
    assert notify.send_text("offline") is False
    assert SECRET not in caplog.text


@pytest.mark.parametrize("url", ["http://oapi.dingtalk.com/robot/send?access_token=x",
                                  "https://evil.example/robot/send?access_token=x",
                                  "https://oapi.dingtalk.com/robot/send",
                                  "https://oapi.dingtalk.com/robot/send?access_token=x#secret"])
def test_invalid_webhook_is_rejected(monkeypatch, url):
    monkeypatch.setenv("DINGTALK_WEBHOOK", url)
    with pytest.raises(ValueError):
        notify._robot_credentials()


def test_request_error_does_not_log_signed_url(monkeypatch, caplog):
    monkeypatch.setattr(notify.urllib.request, "urlopen", Mock(side_effect=RuntimeError(WEBHOOK + SECRET)))
    with caplog.at_level(logging.ERROR):
        assert notify._send_message(WEBHOOK, {"msgtype": "text"}, secret=SECRET) is False
    assert WEBHOOK not in caplog.text and SECRET not in caplog.text
    notify.urllib.request.urlopen.assert_called_once()


@pytest.mark.parametrize("errcode, expected", [(0, True), (310000, False), (False, False), ("0", False)])
def test_robot_response_checks_errcode_without_retry(monkeypatch, errcode, expected):
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = json.dumps({"errcode": errcode}).encode()
    send = Mock(return_value=response)
    monkeypatch.setattr(notify.urllib.request, "urlopen", send)
    assert notify._send_message(WEBHOOK, {"msgtype": "text"}, secret=SECRET) is expected
    send.assert_called_once()
    url = send.call_args.args[0].full_url
    assert "timestamp=" in url and "sign=" in url


def test_batch_uses_same_loaded_pair_and_actual_case_count(monkeypatch, tmp_path):
    report = tmp_path / "batch_result.json"
    report.write_text(json.dumps({"exit_code": 0, "cases": [
        {"case": f"case{index}", "status": "passed", "exit_code": 0} for index in range(5)]}), encoding="utf-8")
    credentials = Mock(return_value=(WEBHOOK, SECRET))
    send = Mock(return_value=True)
    monkeypatch.setattr(notify, "_robot_credentials", credentials)
    monkeypatch.setattr(notify, "_send_message", send)
    assert notify.send_batch_result(str(report)) is True
    credentials.assert_called_once()
    assert "5场景" in send.call_args.args[1]["markdown"]["text"]
    assert send.call_args.kwargs["secret"] == SECRET


@pytest.fixture
def wrapper(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduled, "__file__", str(tmp_path / "hk_passenger_android_scheduled.py"))
    python = tmp_path / ".venv/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text("offline", encoding="utf-8")
    python.chmod(0o755)
    (tmp_path / "hk_passenger_android_main_flow.py").write_text("", encoding="utf-8")
    batches = tmp_path / "report/batches"
    batches.mkdir(parents=True)
    old = batches / "old_batch"
    old.mkdir()
    (old / "batch_result.json").write_text("{}", encoding="utf-8")
    batch_send = Mock(return_value=True)
    text_send = Mock(return_value=True)
    monkeypatch.setattr(notify, "send_batch_result", batch_send)
    monkeypatch.setattr(notify, "send_text", text_send)

    def create_result(*args, **kwargs):
        batch = batches / "new_batch"
        batch.mkdir()
        (batch / "batch_result.json").write_text("{}", encoding="utf-8")
        return 0

    launch = Mock(side_effect=create_result)
    monkeypatch.setattr(scheduled.subprocess, "call", launch)
    return SimpleNamespace(project=tmp_path, batches=batches, python=python,
                           launch=launch, batch=batch_send, text=text_send)


def test_daily_wrapper_runs_once_and_sends_only_new_batch(wrapper):
    assert scheduled.main([]) == 0
    wrapper.launch.assert_called_once()
    assert Path(wrapper.launch.call_args.args[0][1]).name == "hk_passenger_android_main_flow.py"
    wrapper.batch.assert_called_once_with(str(wrapper.batches / "new_batch/batch_result.json"))
    wrapper.text.assert_not_called()


def test_failed_business_sends_status_and_preserves_exit(wrapper):
    wrapper.launch.side_effect = None
    wrapper.launch.return_value = 1
    assert scheduled.main([]) == 1
    wrapper.text.assert_called_once()
    assert "退出码：1" in wrapper.text.call_args.args[0]
    wrapper.batch.assert_not_called()
    wrapper.launch.assert_called_once()


def test_notification_failure_does_not_repeat_successful_business(wrapper, capsys):
    wrapper.batch.return_value = False
    assert scheduled.main([]) == 3
    wrapper.launch.assert_called_once()
    wrapper.batch.assert_called_once()
    assert "业务退出码=0" in capsys.readouterr().err


def test_startup_exception_sends_failure_notification(wrapper):
    wrapper.launch.side_effect = OSError("offline failure")
    assert scheduled.main([]) == 2
    wrapper.text.assert_called_once()
    wrapper.batch.assert_not_called()


def test_missing_environment_sends_notification_without_running(wrapper):
    wrapper.python.unlink()
    assert scheduled.main([]) == 2
    wrapper.launch.assert_not_called()
    wrapper.text.assert_called_once()


@pytest.mark.parametrize("argument", ["--collect-only", "--co", "--help", "-h", "--collect-only=quiet"])
def test_read_only_mode_never_sends_notification(wrapper, argument):
    assert scheduled.main([argument]) == 0
    assert wrapper.launch.call_args.args[0][-1] == argument
    wrapper.batch.assert_not_called()
    wrapper.text.assert_not_called()


def test_ambiguous_new_batches_send_status_not_wrong_order_report(wrapper):
    def multiple_results(*args, **kwargs):
        for name in ("batch_a", "batch_b"):
            path = wrapper.batches / name
            path.mkdir()
            (path / "batch_result.json").write_text("{}", encoding="utf-8")
        return 0

    wrapper.launch.side_effect = multiple_results
    assert scheduled.main([]) == 0
    wrapper.batch.assert_not_called()
    wrapper.text.assert_called_once()


def test_daily_template_uses_notification_without_auto_restart():
    project = Path(__file__).resolve().parents[2]
    config = plistlib.loads((project / "com.jryg.hk-android-six-scenarios.plist").read_bytes())
    assert config["StartCalendarInterval"] == {"Hour": 5, "Minute": 0}
    assert len(config["ProgramArguments"]) == 2
    assert config["ProgramArguments"][1].endswith("/hk_passenger_android_scheduled.py")
    assert config["KeepAlive"] is False and config["RunAtLoad"] is False
    assert config["EnvironmentVariables"]["DINGTALK_WEBHOOK"] == ""
    assert config["EnvironmentVariables"]["DINGTALK_SECRET"] == ""


def test_wrapper_claims_notification_ownership(wrapper):
    assert scheduled.main([]) == 0
    assert wrapper.launch.call_args.kwargs["env"]["HK_ANDROID_DINGTALK_OWNER"] == "scheduled"


def test_main_flow_uses_notification_wrapper(monkeypatch):
    import hk_passenger_android_main_flow as main_flow

    monkeypatch.delenv("HK_ANDROID_DINGTALK_OWNER", raising=False)
    launch = Mock(return_value=0)
    monkeypatch.setattr(scheduled, "main", launch)
    assert main_flow.main(["--case", "TestMeterCashAndroid"]) == 0
    launch.assert_called_once_with(["--case", "TestMeterCashAndroid"])


def test_managed_main_flow_does_not_recurse(monkeypatch):
    import hk_passenger_android_main_flow as main_flow

    monkeypatch.setenv("HK_ANDROID_DINGTALK_OWNER", "scheduled")
    launch = Mock(side_effect=RuntimeError("offline exec"))
    monkeypatch.setattr(main_flow.os, "execve", launch)
    wrapper_call = Mock(side_effect=AssertionError("不能递归启动"))
    monkeypatch.setattr(scheduled, "main", wrapper_call)
    with pytest.raises(RuntimeError, match="offline exec"):
        main_flow.main([])
    launch.assert_called_once()
    assert launch.call_args.args[1][-1] == "--batch"
    assert launch.call_args.args[2]["HK_ANDROID_DINGTALK_OWNER"] == "scheduled"
    wrapper_call.assert_not_called()


def scenario_session(count=5):
    from passenger_android_core.JRYG_scenarios import SCENARIOS

    return SimpleNamespace(items=[SimpleNamespace(
        nodeid=f"cases/main_flow_cases/{filename}::{class_name}::test_order_flow")
        for filename, class_name in SCENARIOS[:count]], exitstatus=0)


@pytest.mark.parametrize("count", [1, 5])
def test_pytest_single_or_five_scenarios_send_once(monkeypatch, count):
    send = Mock(return_value=True)
    monkeypatch.setattr(notify, "send_result", send)
    plugin = notify.ScenarioNotification()
    session = scenario_session(count)
    plugin.pytest_collection_finish(session)
    for item in session.items:
        for phase in ("setup", "call", "teardown"):
            plugin.pytest_runtest_logreport(SimpleNamespace(
                nodeid=item.nodeid, when=phase, failed=False, skipped=False))
    plugin.pytest_sessionfinish(session, 0)
    plugin.pytest_sessionfinish(session, 0)
    send.assert_called_once()
    result = send.call_args.args[0]
    assert len(result["cases"]) == count
    assert all(row["status"] == "passed" for row in result["cases"])


@pytest.mark.parametrize("phase", ["setup", "call", "teardown"])
def test_pytest_failure_sends_and_keeps_failed_status(monkeypatch, phase):
    send = Mock(return_value=True)
    monkeypatch.setattr(notify, "send_result", send)
    session = scenario_session(1)
    session.exitstatus = 1
    plugin = notify.ScenarioNotification()
    plugin.pytest_collection_finish(session)
    for current in ("setup", "call", "teardown"):
        plugin.pytest_runtest_logreport(SimpleNamespace(
            nodeid=session.items[0].nodeid, when=current, failed=current == phase, skipped=False))
    plugin.pytest_sessionfinish(session, 1)
    assert send.call_args.args[0]["cases"][0]["status"] == "failed"
    assert session.exitstatus == 1


def test_pytest_interruption_reports_unfinished_and_not_run(monkeypatch):
    send = Mock(return_value=True)
    monkeypatch.setattr(notify, "send_result", send)
    session = scenario_session()
    plugin = notify.ScenarioNotification()
    plugin.pytest_collection_finish(session)
    plugin.pytest_runtest_logreport(SimpleNamespace(
        nodeid=session.items[0].nodeid, when="setup", failed=False, skipped=False))
    plugin.pytest_sessionfinish(session, 2)
    assert [row["status"] for row in send.call_args.args[0]["cases"]] == ["interrupted", *["not_run"] * 4]


@pytest.mark.parametrize("exit_code, expected", [(0, 3), (1, 1)])
def test_pytest_notification_failure_never_changes_business_failure(monkeypatch, exit_code, expected):
    send = Mock(return_value=False)
    monkeypatch.setattr(notify, "send_result", send)
    session = scenario_session(1)
    session.exitstatus = exit_code
    plugin = notify.ScenarioNotification()
    plugin.pytest_collection_finish(session)
    plugin.pytest_sessionfinish(session, exit_code)
    assert session.exitstatus == expected
    send.assert_called_once()


def test_unrelated_offline_tests_do_not_notify(monkeypatch):
    send = Mock(return_value=True)
    monkeypatch.setattr(notify, "send_result", send)
    session = SimpleNamespace(items=[SimpleNamespace(nodeid="test_offline.py::test_example")])
    plugin = notify.ScenarioNotification()
    plugin.pytest_collection_finish(session)
    plugin.pytest_sessionfinish(session, 0)
    send.assert_not_called()


@pytest.mark.parametrize("owner, read_only, enabled", [
    (None, False, True), ("batch", False, False), ("scheduled", False, False), (None, True, False),
])
def test_conftest_registers_only_unmanaged_real_runs(monkeypatch, owner, read_only, enabled):
    from cases import conftest

    if owner:
        monkeypatch.setenv("HK_ANDROID_DINGTALK_OWNER", owner)
    else:
        monkeypatch.delenv("HK_ANDROID_DINGTALK_OWNER", raising=False)
    config = SimpleNamespace(pluginmanager=SimpleNamespace(register=Mock()),
                             getoption=lambda name, default=False: read_only if name == "collectonly" else False)
    conftest.pytest_configure(config)
    assert config.pluginmanager.register.call_count == int(enabled)


@pytest.mark.parametrize("exit_code, sent, expected", [(0, True, 0), (1, True, 1), (0, False, 3), (1, False, 1)])
def test_direct_batch_sends_exact_report_once(monkeypatch, tmp_path, exit_code, sent, expected):
    import JRYG_run_main as runner

    monkeypatch.delenv("HK_ANDROID_DINGTALK_OWNER", raising=False)
    report = tmp_path / "batch_result.json"
    report.write_text("{}", encoding="utf-8")
    batch_send = Mock(return_value=sent)
    text_send = Mock(return_value=True)
    monkeypatch.setattr(notify, "send_batch_result", batch_send)
    monkeypatch.setattr(notify, "send_text", text_send)

    def run_batch(*args, **kwargs):
        assert runner.os.environ["HK_ANDROID_DINGTALK_OWNER"] == "batch"
        kwargs["result_callback"](report)
        return exit_code

    launch = Mock(side_effect=run_batch)
    monkeypatch.setattr(runner, "run_batch", launch)
    assert runner.run_tests(["--batch"]) == expected
    launch.assert_called_once()
    batch_send.assert_called_once_with(str(report))
    text_send.assert_not_called()
    assert "HK_ANDROID_DINGTALK_OWNER" not in runner.os.environ


def test_managed_batch_leaves_sending_to_wrapper(monkeypatch):
    import JRYG_run_main as runner

    monkeypatch.setenv("HK_ANDROID_DINGTALK_OWNER", "scheduled")
    launch = Mock(return_value=0)
    send = Mock(return_value=True)
    monkeypatch.setattr(runner, "run_batch", launch)
    monkeypatch.setattr(notify, "send_batch_result", send)
    assert runner.run_tests(["--batch"]) == 0
    launch.assert_called_once()
    send.assert_not_called()


def test_batch_callback_returns_current_summary(monkeypatch, tmp_path):
    from passenger_android_core import JRYG_run_main_android as batch_runner

    monkeypatch.setenv("HK_DRIVER_UI_STOP_AFTER", "submitted")
    callback = Mock()
    launch = Mock(return_value=1)
    assert batch_runner.run_batch(["offline_case"], [], run_case=launch, report_dir=tmp_path,
                                  result_callback=callback) == 1
    callback.assert_called_once()
    report = callback.call_args.args[0]
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["exit_code"] == 1
    assert result["cases"][0]["status"] == "failed"
    launch.assert_called_once()


@pytest.mark.parametrize("value, enabled", [(None, False), ("0", False), ("false", False),
                                             ("invalid", False), ("1", True), ("TRUE", True)])
def test_debug_notification_switch_is_disabled_by_default(monkeypatch, value, enabled):
    if value is None:
        monkeypatch.delenv(notify.DINGTALK_ENABLED_ENV, raising=False)
    else:
        monkeypatch.setenv(notify.DINGTALK_ENABLED_ENV, value)
    assert notify.notifications_enabled() is enabled


@pytest.mark.parametrize("entry", ["batch", "result", "text", "http"])
def test_paused_notifications_never_read_credentials_or_send(monkeypatch, entry, caplog):
    monkeypatch.delenv(notify.DINGTALK_ENABLED_ENV, raising=False)
    credentials = Mock(side_effect=AssertionError("暂停时禁止读凭据"))
    monkeypatch.setattr(notify, "_robot_credentials", credentials)
    with caplog.at_level(logging.INFO):
        if entry == "batch":
            assert notify.send_batch_result("missing_report.json") is True
        elif entry == "result":
            assert notify.send_result({}) is True
        elif entry == "text":
            assert notify.send_text("offline debug") is True
        else:
            assert notify._send_message(WEBHOOK, {}, secret=SECRET) is True
    credentials.assert_not_called()
    notify.subprocess.run.assert_not_called()
    notify.urllib.request.urlopen.assert_not_called()
    assert "暂停发送" in caplog.text


@pytest.mark.parametrize("exit_code", [0, 1, 2])
def test_paused_wrapper_preserves_business_exit_and_local_reports(monkeypatch, wrapper, capsys, exit_code):
    monkeypatch.delenv(notify.DINGTALK_ENABLED_ENV, raising=False)
    create = wrapper.launch.side_effect

    def run(*args, **kwargs):
        create(*args, **kwargs)
        return exit_code

    wrapper.launch.side_effect = run
    assert scheduled.main([]) == exit_code
    wrapper.launch.assert_called_once()
    wrapper.batch.assert_not_called()
    wrapper.text.assert_not_called()
    assert (wrapper.batches / "new_batch/batch_result.json").is_file()
    output = capsys.readouterr().out
    assert "暂停发送" in output and "通知发送成功" not in output


@pytest.mark.parametrize("exit_code", [0, 1])
def test_paused_direct_batch_keeps_report_and_never_sends(monkeypatch, capsys, exit_code):
    import JRYG_run_main as runner

    monkeypatch.delenv(notify.DINGTALK_ENABLED_ENV, raising=False)
    monkeypatch.delenv("HK_ANDROID_DINGTALK_OWNER", raising=False)
    launch = Mock(return_value=exit_code)
    send = Mock(side_effect=AssertionError("暂停时禁止通知"))
    monkeypatch.setattr(runner, "run_batch", launch)
    monkeypatch.setattr(notify, "send_batch_result", send)
    monkeypatch.setattr(notify, "send_text", send)
    assert runner.run_tests(["--batch"]) == exit_code
    launch.assert_called_once()
    assert launch.call_args.kwargs["report_dir"] == runner.REPORT_DIR
    assert callable(launch.call_args.kwargs["result_callback"])
    send.assert_not_called()
    assert "暂停发送" in capsys.readouterr().out
    assert "HK_ANDROID_DINGTALK_OWNER" not in runner.os.environ


@pytest.mark.parametrize("exit_code", [0, 1, 2])
def test_paused_pytest_single_scenario_keeps_result(monkeypatch, exit_code):
    monkeypatch.delenv(notify.DINGTALK_ENABLED_ENV, raising=False)
    send = Mock(side_effect=AssertionError("暂停时禁止通知"))
    monkeypatch.setattr(notify, "send_result", send)
    session = scenario_session(1)
    session.exitstatus = exit_code
    plugin = notify.ScenarioNotification()
    plugin.pytest_collection_finish(session)
    plugin.pytest_sessionfinish(session, exit_code)
    assert session.exitstatus == exit_code
    send.assert_not_called()
