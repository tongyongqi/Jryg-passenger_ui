"""Appium 自动启动及资源归属离线回归，不连接手机、业务或钉钉。"""

import json
from types import SimpleNamespace
from unittest.mock import Mock
import urllib.error

import pytest

from passenger_android_core import JRYG_appium_server as server
from passenger_android_core import JRYG_android_base as base


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    ready = Mock(return_value=False)
    service = Mock(is_running=True)
    factory = Mock(return_value=service)
    connection = Mock(side_effect=ConnectionRefusedError("offline"))
    monkeypatch.setattr(server, "_server_ready", ready)
    monkeypatch.setattr(server, "AppiumService", factory)
    monkeypatch.setattr(server.socket, "create_connection", connection)
    return SimpleNamespace(ready=ready, service=service, factory=factory,
                           connection=connection, directory=tmp_path)


def test_missing_local_server_starts_and_closes_once(runtime):
    runtime.ready.side_effect = [False, True]
    lease = server.AppiumServerLease().acquire({}, report_dir=runtime.directory)
    runtime.service.start.assert_called_once()
    options = runtime.service.start.call_args.kwargs
    assert options["args"][:4] == ["--address", "127.0.0.1", "--port", "4723"]
    assert options["timeout_ms"] == 30000
    assert options["stderr"] == server.subprocess.STDOUT
    assert options["stdout"] is lease.log
    log = lease.log
    assert log.name.endswith(".log")
    assert server.Path(log.name).stat().st_mode & 0o777 == 0o600
    lease.close()
    lease.close()
    runtime.service.stop.assert_called_once()
    assert log.closed and lease.lock is None


def test_ready_external_server_is_never_stopped(runtime):
    runtime.ready.return_value = True
    lease = server.AppiumServerLease().acquire({}, report_dir=runtime.directory)
    lease.close()
    runtime.factory.assert_not_called()
    runtime.connection.assert_not_called()
    runtime.service.stop.assert_not_called()


@pytest.mark.parametrize("ready", [True, False])
def test_remote_server_is_never_auto_started(runtime, ready):
    runtime.ready.return_value = ready
    lease = server.AppiumServerLease()
    if ready:
        lease.acquire({"appium_host": "192.0.2.10"}, report_dir=runtime.directory)
        lease.close()
    else:
        with pytest.raises(RuntimeError, match="远程 Appium"):
            lease.acquire({"appium_host": "192.0.2.10"}, report_dir=runtime.directory)
    runtime.factory.assert_not_called()
    runtime.connection.assert_not_called()
    assert not list(runtime.directory.iterdir())


def test_occupied_unhealthy_port_is_not_overwritten(runtime):
    connection = Mock()
    runtime.connection.side_effect = None
    runtime.connection.return_value = connection
    with pytest.raises(RuntimeError, match="端口已占用"):
        server.AppiumServerLease().acquire({}, report_dir=runtime.directory)
    connection.close.assert_called_once()
    runtime.factory.assert_not_called()


@pytest.mark.parametrize("failure", [RuntimeError("offline startup"), KeyboardInterrupt()])
def test_startup_failure_releases_owned_process_log_and_lock(runtime, failure):
    runtime.service.start.side_effect = failure
    lease = server.AppiumServerLease()
    expected = KeyboardInterrupt if isinstance(failure, KeyboardInterrupt) else RuntimeError
    with pytest.raises(expected):
        lease.acquire({}, report_dir=runtime.directory)
    runtime.service.start.assert_called_once()
    runtime.service.stop.assert_called_once()
    assert lease.service is None and lease.log is None and lease.lock is None
    assert runtime.service.start.call_args.kwargs["stdout"].closed


def test_started_but_not_ready_service_is_stopped(runtime):
    with pytest.raises(RuntimeError, match="启动失败"):
        server.AppiumServerLease().acquire({}, report_dir=runtime.directory)
    runtime.service.stop.assert_called_once()


def test_custom_port_and_timeout_are_forwarded(runtime):
    runtime.ready.side_effect = [False, True]
    lease = server.AppiumServerLease().acquire(
        {"appium_host": "localhost", "appium_port": 4725, "appium_start_timeout": 12},
        report_dir=runtime.directory)
    assert runtime.service.start.call_args.kwargs["timeout_ms"] == 12000
    assert runtime.service.start.call_args.kwargs["args"][:4] == ["--address", "localhost", "--port", "4725"]
    lease.close()


@pytest.mark.parametrize("device", [
    {"appium_host": "http://localhost"}, {"appium_host": None},
    {"appium_port": True}, {"appium_port": 0}, {"appium_port": "4723"},
    {"appium_start_timeout": 0}, {"appium_start_timeout": True},
    {"appium_start_timeout": float("inf")},
])
def test_invalid_configuration_does_not_start(runtime, device):
    with pytest.raises(ValueError):
        server.AppiumServerLease().acquire(device, report_dir=runtime.directory)
    runtime.factory.assert_not_called()
    runtime.ready.assert_not_called()


def test_overlapping_local_runs_are_rejected(runtime):
    runtime.ready.return_value = True
    first = server.AppiumServerLease().acquire({}, report_dir=runtime.directory)
    try:
        with pytest.raises(RuntimeError, match="其他用例"):
            server.AppiumServerLease().acquire({}, report_dir=runtime.directory)
        runtime.factory.assert_not_called()
    finally:
        first.close()


@pytest.mark.parametrize("value, expected", [
    ({"value": {"ready": True, "build": {"version": "3.3.0"}}}, True),
    ({"value": {"ready": False, "build": {"version": "3.3.0"}}}, False),
    ({"value": {"ready": True}}, False),
    ({"value": {"ready": 1, "build": {"version": "3.3.0"}}}, False),
    ([], False),
])
def test_status_requires_appium_ready_response(monkeypatch, value, expected):
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = json.dumps(value).encode()
    opener = Mock()
    opener.open.return_value = response
    monkeypatch.setattr(server.urllib.request, "build_opener", Mock(return_value=opener))
    assert server._server_ready("http://127.0.0.1:4723") is expected
    opener.open.assert_called_once_with("http://127.0.0.1:4723/status", timeout=2)


def test_status_connection_refused_is_not_ready(monkeypatch):
    opener = Mock()
    opener.open.side_effect = urllib.error.URLError("offline")
    monkeypatch.setattr(server.urllib.request, "build_opener", Mock(return_value=opener))
    assert server._server_ready("http://127.0.0.1:4723") is False


@pytest.fixture
def lifecycle(monkeypatch):
    settings = {"device": {"udid": "offline-device"}, "packages": {"passenger_hk": "offline.package"}}
    lease = Mock()
    client = Mock()
    factory = Mock(return_value=lease)
    connect = Mock(return_value=client)
    stop_awake = Mock()
    monkeypatch.setattr(base, "shared_settings", Mock(return_value=settings))
    monkeypatch.setattr(base, "ensure_mac_awake", Mock())
    monkeypatch.setattr(base, "_ensure_android_unlocked", Mock())
    monkeypatch.setattr(base, "mac_stop_prevent_sleep", stop_awake)
    monkeypatch.setattr(base, "AppiumServerLease", factory)
    monkeypatch.setattr(base.AndroidClient, "connect", connect)
    case = type("OfflineCase", (base.AndroidUIBase,), {})
    return SimpleNamespace(case=case, settings=settings, lease=lease,
                           client=client, factory=factory, connect=connect, stop_awake=stop_awake)


def test_setup_waits_for_server_before_connecting(lifecycle):
    def connect(*args, **kwargs):
        lifecycle.lease.acquire.assert_called_once_with(lifecycle.settings["device"])
        return lifecycle.client

    lifecycle.connect.side_effect = connect
    lifecycle.case.setup_class()
    lifecycle.case.teardown_class()
    lifecycle.connect.assert_called_once()
    lifecycle.client.quit.assert_called_once()
    lifecycle.lease.close.assert_called_once()
    lifecycle.stop_awake.assert_called_once()


def test_setup_server_failure_does_not_create_session(lifecycle):
    lifecycle.lease.acquire.side_effect = RuntimeError("Appium 启动失败")
    with pytest.raises(RuntimeError, match="Appium 启动失败"):
        lifecycle.case.setup_class()
    lifecycle.connect.assert_not_called()
    lifecycle.lease.close.assert_called_once()
    lifecycle.stop_awake.assert_called_once()


def test_setup_session_failure_releases_owned_server(lifecycle):
    lifecycle.connect.side_effect = RuntimeError("offline session failure")
    with pytest.raises(RuntimeError, match="offline session failure"):
        lifecycle.case.setup_class()
    lifecycle.lease.close.assert_called_once()
    lifecycle.stop_awake.assert_called_once()
    assert lifecycle.case.clients == {}


def test_cleanup_error_does_not_hide_setup_failure(lifecycle):
    lifecycle.connect.side_effect = RuntimeError("offline session failure")
    lifecycle.lease.close.side_effect = RuntimeError("offline cleanup failure")
    with pytest.raises(RuntimeError, match="offline session failure"):
        lifecycle.case.setup_class()
    lifecycle.stop_awake.assert_called_once()


def test_import_does_not_start_appium(lifecycle):
    lifecycle.factory.assert_not_called()
    lifecycle.connect.assert_not_called()
