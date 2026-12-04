import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from runners import JRYG_run_main_ios as runner
from ui_framework import JRYG_dingtalk_report as notifications


ORDER = "OFFLINE_ORDER_123"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("HK_DRIVER_UI_STOP_AFTER", "submitted")
    monkeypatch.setattr(requests.sessions.Session, "request", Mock(side_effect=AssertionError("禁止真实请求")))
    monkeypatch.setattr(notifications, "notify_batch", Mock())
    sleep = Mock()
    monkeypatch.setattr(runner.time, "sleep", sleep)
    return sleep


def snapshot(resolution="unresolved", order_no=ORDER):
    if resolution == "unknown":
        return runner.unknown_order_resolution(order_no)
    return {"order_no": order_no, "resolution": resolution, "source": "/driverApi/order/tripDetail",
            "order_status": 8, "pay_status": 1 if resolution == "completed_paid" else 0}


def failed_result(resolution=None, *, code="TimeoutError", blocks=False):
    return {"exit_code": 1, "completed_orders": [], "retry_safe": True,
            "failures": [runner.failure_detail("call", "TimeoutError", reason_code=code, driver_phase="online")],
            "order_resolution": resolution, "blocks_new_orders": blocks}


def write_child_result(args, result):
    path = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--batch-result=")))
    path.write_text(json.dumps(result), encoding="utf-8")


def read_summary(root):
    return json.loads(next(root.glob("batches/*/batch_result.json")).read_text(encoding="utf-8"))


def emit_failure(gate, instance, error_type="AssertionError", *, phase="call"):
    report = SimpleNamespace(when=phase, failed=True, skipped=False)
    call = SimpleNamespace(excinfo=SimpleNamespace(typename=error_type, value=RuntimeError("private external token")))
    hook = gate.pytest_runtest_makereport(SimpleNamespace(instance=instance), call)
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(get_result=lambda: report))


def instance_for(resolution=None, *, order_no=ORDER, attempted=True, phase="online"):
    driver = SimpleNamespace(bound_order_no=order_no, order_no=order_no,
                             last_phase=phase, awaiting_new_order=True)
    return SimpleNamespace(driver_ui=driver, order_resolution=resolution, new_order_attempted=attempted,
                           retry_safe=True, completed_order_no=None, resuming_order=False, _app_crashes=[])


@pytest.mark.parametrize("resolution", [snapshot(), snapshot("unknown"), None])
def test_unpaid_or_unknown_order_stops_batch_without_retry_or_next_case(tmp_path, offline, resolution, capsys):
    calls = []

    def run_case(case, args):
        calls.append(case)
        write_child_result(args, failed_result(resolution, blocks=resolution is None))
        return 1

    assert runner.run_batch(["a.py", "b.py", "c.py"], [], run_case=run_case, report_dir=tmp_path) == 1
    summary = read_summary(tmp_path)
    first, *pending = summary["cases"]
    assert calls == ["a.py"]
    assert first["status"] == "failed" and first["reason_code"] == "TimeoutError"
    assert first["blocks_new_orders"] is True and first["retry_safe"] is False
    assert first["retry_count"] == 0 and len(first["attempts"]) == 1
    assert all(row["status"] == "not_run" and row["reason_code"] == "unresolved_bound_order"
               and row["source_case"] == "a.py" for row in pending)
    if resolution is not None:
        assert all(row["blocked_order_no"] == ORDER for row in pending)
    else:
        assert all("blocked_order_no" not in row for row in pending)
    assert summary["max_retries"] == 2
    offline.assert_not_called()
    output = capsys.readouterr().out
    assert "停止批次" in output and "继续后续用例" not in output


@pytest.mark.parametrize("raw,code", [
    (None, "result_missing"),
    ("private external token", "result_invalid"),
    ("{", "result_invalid"),
    ("[]", "result_invalid"),
    ("null", "result_invalid"),
    (json.dumps({"exit_code": True, "completed_orders": []}), "result_invalid"),
    (json.dumps({"exit_code": "1", "completed_orders": []}), "result_invalid"),
    (json.dumps({"exit_code": 1, "completed_orders": {}}), "result_invalid"),
    (json.dumps({"exit_code": 1, "completed_orders": [], "failures": ["private external token"]}), "result_invalid"),
    (json.dumps({"exit_code": True, "completed_orders": [],
                 "order_resolution": snapshot("completed_paid")}), "result_invalid"),
])
def test_missing_or_invalid_child_result_stops_batch_as_unknown(tmp_path, offline, raw, code):
    calls = []

    def run_case(case, args):
        calls.append(case)
        if raw is not None:
            path = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--batch-result=")))
            path.write_text(raw, encoding="utf-8")
        return 0

    assert runner.run_batch(["a.py", "b.py"], [], run_case=run_case, report_dir=tmp_path) == 1
    first, pending = read_summary(tmp_path)["cases"]
    assert calls == ["a.py"] and len(first["attempts"]) == 1
    assert first["status"] == "failed" and first["reason_code"] == code
    assert first["blocks_new_orders"] is True and first["retry_safe"] is False
    assert first["order_resolution"] == snapshot("unknown", None)
    assert pending["status"] == "not_run" and pending["reason_code"] == "unresolved_bound_order"
    assert pending["source_case"] == "a.py" and "blocked_order_no" not in pending
    assert "private external token" not in json.dumps(read_summary(tmp_path))
    offline.assert_not_called()


@pytest.mark.parametrize("result_written", [False, True])
def test_run_case_exception_preserves_runner_error_and_blocks_unknown_order(tmp_path, offline, result_written):
    calls = []

    def run_case(case, args):
        calls.append(case)
        if result_written:
            write_child_result(args, failed_result(snapshot("completed_paid")))
        raise RuntimeError("private external token")

    assert runner.run_batch(["a.py", "b.py"], [], run_case=run_case, report_dir=tmp_path) == 1
    first, pending = read_summary(tmp_path)["cases"]
    assert calls == ["a.py"] and len(first["attempts"]) == 1
    assert first["reason_code"] == "runner_error" and first["blocks_new_orders"] is True
    assert first["order_resolution"] == snapshot("unknown", None) and first["retry_safe"] is False
    assert pending["status"] == "not_run" and pending["reason_code"] == "unresolved_bound_order"
    assert pending["source_case"] == "a.py" and "blocked_order_no" not in pending
    assert "private external token" not in json.dumps(read_summary(tmp_path))
    offline.assert_not_called()


def test_missing_result_with_signing_exit_preserves_dedicated_stop_reason(tmp_path, offline):
    calls = []

    def run_case(case, args):
        calls.append(case)
        return 78

    assert runner.run_batch(["a.py", "b.py"], [], run_case=run_case, report_dir=tmp_path) == 78
    first, pending = read_summary(tmp_path)["cases"]
    assert calls == ["a.py"] and first["reason_code"] == pending["reason_code"] == "wda_signing"
    assert first["blocks_new_orders"] is False and first["order_resolution"] is None
    assert pending["status"] == "not_run"
    offline.assert_not_called()


def test_completion_gate_forced_failure_is_captured_by_makereport():
    gate = runner.CompletedOrderGate()
    instance = instance_for(None)
    instance.driver_ui.last_phase = "unpaid"
    item = SimpleNamespace(instance=instance, nodeid="offline")
    outcome = Mock(excinfo=None)
    hook = gate.pytest_runtest_call(item)
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(outcome)
    outcome.force_exception.assert_called_once()
    emit_failure(gate, instance)
    assert gate.failures[0]["reason_code"] == "completion_gate" and len(gate.failures) == 1
    assert gate.blocks_new_orders is True and gate.retry_safe is False
    assert gate.order_resolution == snapshot("unknown")


def test_paid_snapshot_preserves_ui_failure_without_retry_and_allows_next_case(tmp_path, offline):
    calls = []

    def run_case(case, args):
        calls.append(case)
        if case == "a.py":
            result = failed_result(snapshot("completed_paid"), code="payment_sdk_transition_timeout")
        else:
            result = {"exit_code": 0, "completed_orders": [{"order_no": "NEXT_PAID_ORDER"}], "failures": []}
        write_child_result(args, result)
        return result["exit_code"]

    assert runner.run_batch(["a.py", "b.py"], [], run_case=run_case, report_dir=tmp_path) == 1
    first, second = read_summary(tmp_path)["cases"]
    assert calls == ["a.py", "b.py"]
    assert first["status"] == "failed" and first["reason_code"] == "payment_sdk_transition_timeout"
    assert first["blocks_new_orders"] is False and first["retry_safe"] is False
    assert first["order_resolution"] == snapshot("completed_paid")
    assert len(first["attempts"]) == 1 and second["status"] == "passed"
    offline.assert_called_once_with(10)


@pytest.mark.parametrize("error_type", ["PassengerExistingOrderError", "DriverExistingOrderError"])
def test_existing_order_without_snapshot_stops_before_any_new_case(tmp_path, error_type):
    gate = runner.CompletedOrderGate()
    emit_failure(gate, instance_for(None, order_no=None, attempted=False, phase="prepared"), error_type)
    calls = []

    def run_case(case, args):
        calls.append(case)
        write_child_result(args, {"exit_code": 1, "completed_orders": [], "retry_safe": True,
                                  "failures": gate.failures})
        return 1

    assert runner.run_batch(["a.py", "b.py"], [], run_case=run_case, report_dir=tmp_path) == 1
    first, pending = read_summary(tmp_path)["cases"]
    assert calls == ["a.py"] and first["reason_code"] == "existing_order"
    assert first["blocks_new_orders"] is True and first["retry_safe"] is False
    assert pending["status"] == "not_run" and pending["reason_code"] == "unresolved_bound_order"
    assert gate.blocks_new_orders is True and gate.order_resolution == snapshot("unknown", None)


@pytest.mark.parametrize("error_type", ["PassengerExistingOrderError", "DriverExistingOrderError"])
@pytest.mark.parametrize("paid_order", [ORDER, "OTHER_PAID_ORDER"])
def test_existing_order_error_cannot_be_cleared_by_a_paid_snapshot(tmp_path, offline, error_type, paid_order):
    paid = snapshot("completed_paid", paid_order)
    gate = runner.CompletedOrderGate()
    emit_failure(gate, instance_for(paid, attempted=False), error_type)
    assert gate.blocks_new_orders is True and gate.retry_safe is False
    assert gate.order_resolution == snapshot("unknown", None)
    calls = []

    def run_case(case, args):
        calls.append(case)
        result = failed_result(paid, code="existing_order", blocks=False)
        result["failures"] = gate.failures
        write_child_result(args, result)
        return 1

    assert runner.run_batch(["a.py", "b.py"], [], run_case=run_case, report_dir=tmp_path) == 1
    first, pending = read_summary(tmp_path)["cases"]
    assert calls == ["a.py"] and len(first["attempts"]) == 1
    assert first["reason_code"] == "existing_order" and first["blocks_new_orders"] is True
    assert first["order_resolution"] == snapshot("unknown", None) and first["retry_safe"] is False
    assert pending["status"] == "not_run" and pending["reason_code"] == "unresolved_bound_order"
    assert pending["source_case"] == "a.py" and "blocked_order_no" not in pending
    offline.assert_not_called()


@pytest.mark.parametrize("error_type,code,error_class", [
    ("DriverLoginTransportError", "driver_login_transport", "RuntimeError"),
    ("DriverLoginError", "driver_login", "RuntimeError"),
    ("PaymentSDKTransitionTimeout", "payment_sdk_transition_timeout", "TimeoutError"),
    ("PaymentResultTimeout", "payment_result_unknown", "TimeoutError"),
    ("DriverExistingOrderError", "existing_order", "RuntimeError"),
    ("PassengerExistingOrderError", "existing_order", "RuntimeError"),
])
def test_plugin_precise_classification_never_expands_whole_case_retries(error_type, code, error_class):
    gate = runner.CompletedOrderGate()
    emit_failure(gate, instance_for(None, order_no=None, attempted=False, phase="prepared"), error_type)
    detail = gate.failures[0]
    assert detail["reason_code"] == code and detail["error_type"] == error_class
    assert detail["driver_phase"] == "prepared" and gate.retry_safe is False
    assert "private external token" not in json.dumps(gate.failures)
    assert gate.blocks_new_orders is (code == "existing_order")


@pytest.mark.parametrize("phase", ["login", "prepared", "online", Mock()])
def test_driver_business_errors_are_login_failures_only_in_literal_login_phase(phase):
    gate = runner.CompletedOrderGate()
    emit_failure(gate, instance_for(None, order_no=None, attempted=False, phase=phase), "DriverBusinessError")
    is_login = type(phase) is str and phase == "login"
    assert gate.failures[0]["reason_code"] == ("driver_login" if is_login else "Exception")
    assert gate.blocks_new_orders is False
    if is_login:
        assert gate.retry_safe is False and gate.failures[0]["driver_phase"] == "login"
    assert "private external token" not in json.dumps(gate.failures)


def test_parent_driver_login_classification_cannot_enable_whole_case_retry(tmp_path):
    path = tmp_path / "result.json"
    path.write_text(json.dumps(failed_result(code="driver_login")), encoding="utf-8")
    row = {"exit_code": 1}
    runner.check_batch_result(row, path, set())
    assert row["reason_code"] == "driver_login" and row["retry_safe"] is False
    assert row["blocks_new_orders"] is False
    assert "传输" not in row["reason"] and "SDK" not in row["reason"]


@pytest.mark.parametrize("resolution", [snapshot(), snapshot("unknown"), None])
def test_plugin_bound_order_or_attempted_creation_blocks_without_paid_receipt(resolution):
    gate = runner.CompletedOrderGate()
    emit_failure(gate, instance_for(resolution))
    assert gate.blocks_new_orders is True and gate.retry_safe is False
    assert gate.failures[0]["reason_code"] == "AssertionError"
    assert gate.order_resolution == (resolution or snapshot("unknown"))


def test_attempted_order_without_bound_number_still_blocks():
    gate = runner.CompletedOrderGate()
    emit_failure(gate, instance_for(None, order_no=None, attempted=True))
    assert gate.blocks_new_orders is True and gate.order_resolution == snapshot("unknown", None)


@pytest.mark.parametrize("bound,blocked", [(ORDER, False), ("OTHER_ORDER", True)])
def test_plugin_paid_resolution_must_match_the_bound_order(bound, blocked):
    gate = runner.CompletedOrderGate()
    emit_failure(gate, instance_for(snapshot("completed_paid"), order_no=bound), "PaymentSDKTransitionTimeout")
    assert gate.blocks_new_orders is blocked and gate.retry_safe is False
    assert gate.failures[0]["reason_code"] == "payment_sdk_transition_timeout"
    assert gate.completed_orders == []
    assert gate.order_resolution == (snapshot("unknown", bound) if blocked else snapshot("completed_paid"))


def test_mock_dynamic_attributes_do_not_become_order_or_attempt_evidence():
    instance = Mock(driver_ui=Mock(last_phase="online", awaiting_new_order=True), retry_safe=True,
                    completed_order_no=None, resuming_order=False, _app_crashes=[])
    gate = runner.CompletedOrderGate()
    emit_failure(gate, instance)
    assert gate.blocks_new_orders is False and gate.order_resolution is None
    assert gate.retry_safe is True


@pytest.mark.parametrize("safe", [False, True])
def test_failure_report_without_excinfo_value_preserves_retry_evidence(safe):
    instance = instance_for(None, order_no=None, attempted=False)
    instance.retry_safe = safe
    gate = runner.CompletedOrderGate()
    hook = gate.pytest_runtest_makereport(SimpleNamespace(instance=instance),
                                        SimpleNamespace(excinfo=SimpleNamespace(typename="RuntimeError")))
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(get_result=lambda: SimpleNamespace(when="call", failed=True, skipped=False)))
    assert gate.retry_safe is safe and gate.blocks_new_orders is False
    assert gate.failures[0]["reason_code"] == "RuntimeError"


@pytest.mark.parametrize("flag", [False, "true", 1, Mock()])
def test_only_literal_true_marks_a_new_order_attempt(flag):
    gate = runner.CompletedOrderGate()
    emit_failure(gate, instance_for(None, order_no=None, attempted=flag))
    assert gate.blocks_new_orders is False


@pytest.mark.parametrize("resolution", [
    "private external token",
    [],
    {**snapshot("completed_paid"), "token": "private external token"},
    {**snapshot("completed_paid"), "order_no": "private external token"},
    {**snapshot("completed_paid"), "source": "https://private.example/token"},
    {**snapshot("completed_paid"), "pay_status": True},
    {**snapshot("completed_paid"), "order_status": True},
    {**snapshot("completed_paid"), "pay_status": 0},
    {"resolution": "completed_paid"},
    {**snapshot("completed_paid"), "resolution": "private external token"},
])
def test_parent_malformed_resolution_is_unknown_and_blocks_without_leaking(tmp_path, resolution):
    path = tmp_path / "result.json"
    path.write_text(json.dumps(failed_result(resolution)), encoding="utf-8")
    row = {"exit_code": 1}
    runner.check_batch_result(row, path, set())
    assert row["status"] == "failed" and row["reason_code"] == "TimeoutError"
    assert row["order_resolution"] == snapshot("unknown", None)
    assert row["blocks_new_orders"] is True and row["retry_safe"] is False
    assert "private external token" not in json.dumps(row)
    assert "private.example" not in json.dumps(row)


@pytest.mark.parametrize("flag", ["false", 0, None, []])
def test_parent_requires_an_actual_boolean_block_flag(tmp_path, flag):
    path = tmp_path / "result.json"
    result = failed_result()
    result["blocks_new_orders"] = flag
    path.write_text(json.dumps(result), encoding="utf-8")
    row = {"exit_code": 1}
    runner.check_batch_result(row, path, set())
    assert row["blocks_new_orders"] is True and row["retry_safe"] is False
    assert row["order_resolution"] == snapshot("unknown", None)


def test_unresolved_snapshot_with_unknown_status_fields_preserves_the_contract(tmp_path):
    resolution = {**snapshot("unknown", None), "resolution": "unresolved"}
    path = tmp_path / "result.json"
    path.write_text(json.dumps(failed_result(resolution)), encoding="utf-8")
    row = {"exit_code": 1}
    runner.check_batch_result(row, path, set())
    assert row["order_resolution"] == resolution
    assert row["blocks_new_orders"] is True and row["retry_safe"] is False


def test_inconsistent_success_with_unresolved_snapshot_cannot_pass(tmp_path):
    path = tmp_path / "result.json"
    result = {"exit_code": 0, "completed_orders": [{"order_no": ORDER}], "failures": [],
              "order_resolution": snapshot(), "blocks_new_orders": False}
    path.write_text(json.dumps(result), encoding="utf-8")
    row, completed = {"exit_code": 0}, set()
    runner.check_batch_result(row, path, completed)
    assert row["status"] == "failed" and row["reason_code"] == "completion_gate"
    assert row["blocks_new_orders"] is True and completed == set()


def test_existing_safe_preorder_retry_policy_still_has_exactly_two_retries(tmp_path, offline):
    calls = []

    def run_case(case, args):
        calls.append(case)
        result = failed_result() if case == "a.py" else {
            "exit_code": 0, "completed_orders": [{"order_no": "NEXT_ORDER"}], "failures": []}
        write_child_result(args, result)
        return result["exit_code"]

    assert runner.run_batch(["a.py", "b.py"], [], run_case=run_case, report_dir=tmp_path) == 1
    summary = read_summary(tmp_path)
    assert calls == ["a.py", "a.py", "a.py", "b.py"]
    assert summary["max_retries"] == 2 and summary["cases"][0]["retry_count"] == 2
    assert [call.args[0] for call in offline.call_args_list] == [5, 5, 10]


@pytest.mark.parametrize("resolution", [snapshot(), snapshot("completed_paid"), None])
def test_child_serializes_explicit_resolution_and_boolean_blocking(tmp_path, monkeypatch, resolution):
    monkeypatch.setattr(runner, "init_all_dirs", Mock())
    path = tmp_path / "child.json"
    case = Path(runner.BASE_DIR) / "cases/JRYG_test_ios_charter_alipay_order.py"

    def pytest_main(args, plugins):
        gate = plugins[0]
        emit_failure(gate, instance_for(resolution), "PaymentSDKTransitionTimeout")
        return 1

    monkeypatch.setattr(runner.pytest, "main", pytest_main)
    assert runner.run_tests(["--case", str(case), f"--batch-result={path}", "--no-api-catalog"]) == 1
    result = json.loads(path.read_text(encoding="utf-8"))
    assert result["order_resolution"] == (resolution or snapshot("unknown"))
    assert type(result["blocks_new_orders"]) is bool
    assert result["blocks_new_orders"] is (resolution != snapshot("completed_paid"))
    assert result["retry_safe"] is False and result["completed_orders"] == []
    assert result["failures"][0]["reason_code"] == "payment_sdk_transition_timeout"
    assert "private external token" not in path.read_text(encoding="utf-8")
