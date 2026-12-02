import ast
import inspect
from types import SimpleNamespace
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest

from runners import JRYG_run_main_ios as runner
from ui_framework import JRYG_order_flow as orders
from ui_framework.JRYG_ios_ui_base import iOSBase
from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID
from ui_framework.JRYG_order_flow import TestOrderBase
from ui_framework.JRYG_page_monitor import IOSPage


def page(*labels, hidden=False):
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID)
    for label in labels:
        ET.SubElement(root, "XCUIElementTypeStaticText", label=label,
                      visible="false" if hidden else "true")
    return IOSPage(ET.tostring(root, encoding="unicode"))


@pytest.fixture
def flow(monkeypatch):
    monkeypatch.setattr("ui_framework.JRYG_ios_ui_base.ensure_unlocked", Mock(return_value=False))
    monkeypatch.setattr("ui_framework.JRYG_order_flow.time.sleep", Mock())
    monkeypatch.delenv("HK_PASSENGER_MOBILE", raising=False)
    instance = TestOrderBase()
    instance.setup_method()
    instance.LOGIN_PHONE = "23456789"
    instance.LOGIN_CODE = "654321"
    instance.client = Mock()
    instance.client.http.get.return_value = SimpleNamespace(value={"bundleId": PASSENGER_BUNDLE_ID})
    instance.monitor = Mock()
    instance._ios_screenshot = Mock()
    return instance


@pytest.mark.parametrize("status", [
    "司機已到達", "司机已到达", "司機已到達上車點", "司机已到达上车点",
    "行程中", "行程進行中", "行程进行中",
])
@pytest.mark.parametrize("contact", ["聯繫司機", "聯絡司機", "联系司机"])
def test_arrived_and_in_trip_pages_are_active_orders(status, contact):
    assert page(status, contact, "取消訂單").state == "order_active"


def test_arrived_label_without_trip_controls_is_not_login_evidence():
    assert page("司機已到達").state == "unknown"
    assert page("司機已到達", "聯繫司機", hidden=True).state == "unknown"
    assert page("司機已到達", "聯繫司機", "請輸入手機號").state == "login_phone_input"


@pytest.mark.parametrize("method", ["_ios_ensure_logged_in", "_ios_ui_login", "_ios_ensure_passenger_logged_in"])
@pytest.mark.parametrize("status", ["司機已到達", "行程中", "行程結束"])
def test_existing_trip_keeps_real_login_and_page_without_credential_input(flow, method, status):
    flow.monitor.inspect.return_value = page(status, "聯繫司機", "取消訂單")
    result = getattr(flow, method)(tag="offline")
    assert result is True if method != "_ios_ensure_passenger_logged_in" else result is None
    assert flow._passenger_verified_phone == flow.LOGIN_PHONE
    flow.client.send_keys.assert_not_called()
    flow.client.click.assert_not_called()
    flow.client.session.assert_not_called()
    flow.client.home.assert_not_called()
    flow.monitor.click_text.assert_not_called()


@pytest.mark.parametrize("method", ["_ios_ensure_logged_in", "_ios_ui_login", "_ios_ensure_passenger_logged_in"])
def test_unknown_page_never_means_unlogged_and_does_not_navigate(flow, method):
    flow.retry_safe = True
    flow.monitor.inspect.return_value = page("無法識別的页面")
    if method == "_ios_ensure_passenger_logged_in":
        with pytest.raises(RuntimeError, match="无法确认乘客真机登录状态"):
            getattr(flow, method)(tag="offline")
    else:
        assert getattr(flow, method)(tag="offline") is False
    flow.client.send_keys.assert_not_called()
    flow.client.click.assert_not_called()
    flow.client.session.assert_not_called()
    flow.client.home.assert_not_called()
    flow.monitor.click_text.assert_not_called()
    flow.monitor.inspect.assert_called_once()
    assert flow.retry_safe is False
    flow.monitor.capture.assert_called_once_with("passenger_login_state_unconfirmed")
    assert flow.monitor.last_page.state == "unknown"


def test_resume_unknown_never_calls_login_method(flow):
    flow.monitor.inspect.return_value = page("未知页面")
    flow._ios_ui_login = Mock(side_effect=AssertionError("unknown must not trigger login"))
    with pytest.raises(RuntimeError, match="无法确认"):
        flow._ios_ensure_passenger_logged_in("offline")
    flow._ios_ui_login.assert_not_called()


def test_resume_read_failure_is_not_converted_to_login(flow):
    flow.monitor.inspect.side_effect = OSError("page unavailable")
    flow._ios_ui_login = Mock()
    with pytest.raises(OSError):
        flow._ios_ensure_passenger_logged_in("offline")
    flow._ios_ui_login.assert_not_called()
    flow.client.send_keys.assert_not_called()


@pytest.mark.parametrize("status", ["請輸入手機號", "請輸入驗證碼", "登錄/註冊"])
def test_resume_only_explicit_login_ui_delegates_app_login(flow, status):
    flow.monitor.inspect.return_value = page(status)
    flow._ios_ui_login = Mock(return_value=True)
    flow._ios_ensure_passenger_logged_in("offline")
    flow._ios_ui_login.assert_called_once_with(tag="offline")


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("car,payment,paid", [("charter", "alipay", True), ("meter", "epayment", False)])
def test_passenger_ui_flow_preserved_with_configured_driver_helper(flow, monkeypatch, resume, car, payment, paid):
    monkeypatch.setenv("HK_DRIVER_API_ENABLED", "1")
    monkeypatch.setitem(orders.SETTINGS, "driver_api", {"enabled": True})
    flow.CAR_TYPE, flow.PAYMENT = car, payment
    flow.resuming_order = resume
    flow.driver_ui = Mock(last_phase="complete" if paid else "unpaid", order_no="offline-order")
    flow._driver_api_go_online = Mock(side_effect=AssertionError("business API forbidden"))
    flow._driver_api_grab_and_flow = Mock(side_effect=AssertionError("business API forbidden"))
    methods = ("_driver_ui_go_online", "_ui_cleanup_ongoing_order", "_ios_configure_addresses",
               "_ios_select_car_type", "_ios_select_payment", "_driver_ui_grab_and_flow",
               "_ios_back_to_home", "_ios_wait_current_payment", "_ios_complete_payment")
    for method in methods:
        setattr(flow, method, Mock())
    flow._click_call_and_check_login_then_retry = Mock(return_value=True)
    flow._charter_click_call_and_select_payment = Mock(return_value=True)
    flow.monitor.inspect.return_value = page("司機已到達", "聯繫司機")
    flow.test_order_flow()
    flow._driver_ui_go_online.assert_called_once()
    flow._driver_ui_grab_and_flow.assert_called_once()
    flow.driver_ui.wait_completed.assert_called_once()
    flow._driver_api_go_online.assert_not_called()
    flow._driver_api_grab_and_flow.assert_not_called()
    flow.client.send_keys.assert_not_called()
    assert flow.completed_order_no == "offline-order"
    if resume:
        flow._ui_cleanup_ongoing_order.assert_not_called()
        flow._ios_configure_addresses.assert_not_called()
        flow._click_call_and_check_login_then_retry.assert_not_called()
        flow._charter_click_call_and_select_payment.assert_not_called()
    if paid:
        flow._ios_complete_payment.assert_not_called()
    else:
        flow._ios_complete_payment.assert_called_once()


def test_passenger_order_actions_still_use_ui_with_driver_api_adapter():
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(TestOrderBase._run_order_flow)))
    methods = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert {"_ios_configure_addresses", "_ios_select_car_type", "_ios_select_payment",
            "_ios_complete_payment", "_click_call_and_check_login_then_retry",
            "_charter_click_call_and_select_payment"}.issubset(methods)
    assert "run_full_flow" not in methods
    assert "login_as_mobile" not in methods


@pytest.mark.parametrize("texts,result", [
    (["正在為您呼叫車輛", "預計很快會有司機為您接單"], "success"),
    (["訂單已取消"], "fail"),
    (["確認取消訂單"], "cancel_confirmation"),
    (["确认取消订单"], "cancel_confirmation"),
    (["是否要取消訂單"], "cancel_confirmation"),
    ([], "timeout"),
])
def test_order_wait_never_accepts_unknown_business_alert(flow, texts, result):
    flow._ios_get_all_texts = Mock(return_value=texts)
    assert flow._ios_wait_order_result("offline", max_checks=1) == result
    flow.client.alert.accept.assert_not_called()
    flow.client.click.assert_not_called()
    flow.client.return_value.click.assert_not_called()


def test_batch_rejects_api_order_without_real_ui_completion():
    gate = runner.CompletedOrderGate()
    instance = SimpleNamespace(driver_api=SimpleNamespace(order_no="offline-order"),
                               completed_order_no="offline-order")
    outcome = Mock(excinfo=None)
    hook = gate.pytest_runtest_call(SimpleNamespace(instance=instance, nodeid="offline"))
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(outcome)
    outcome.force_exception.assert_called_once()
    assert gate.completed_orders == []
    assert gate.failures[0]["reason_code"] == "completion_gate"


@pytest.mark.parametrize("status", ["正在為您叫車", "正在为您叫车", "正在為您呼叫車輛", "附近車輛較少"])
@pytest.mark.parametrize("control", ["取消訂單", "預計很快會有司機為您接單"])
def test_waiting_for_driver_page_is_active_not_unknown(status, control):
    assert page(status, control, "安全中心").state == "order_active"
    assert page(status).state == "unknown"
    assert page(status, control, hidden=True).state == "unknown"


@pytest.mark.parametrize("method", ["_ios_ensure_logged_in", "_ios_ui_login"])
def test_waiting_order_reuses_login_without_entering_mine(flow, method):
    flow.monitor.inspect.return_value = page("正在為您叫車", "附近車輛較少", "取消訂單", "預計很快會有司機為您接單")
    assert getattr(flow, method)(tag="waiting") is True
    flow.monitor.click_text.assert_not_called()
    flow.client.send_keys.assert_not_called()


@pytest.mark.parametrize("labels", [
    ("打錶的士", "本次已選擇電子支付，請行程結束後支付", "確認呼叫"),
    ("請選擇本單支付方式", "現金支付", "電子支付", "確認選擇"),
    ("信用卡", "請行程结束后支付", "确认呼叫"),
    ("行程結束後支付",),
    ("現金",),
])
def test_payment_instructions_or_options_are_not_completed_orders(labels):
    current = page(*labels)
    assert current.state != "order_complete"
    if "確認呼叫" in labels or "确认呼叫" in labels or "確認選擇" in labels:
        assert current.state == "route_selected"


@pytest.mark.parametrize("labels", [("行程結束",), ("行程结束",), ("已完成", "訂單編號")])
def test_real_completed_order_keeps_completed_state(labels):
    assert page(*labels).state == "order_complete"


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("labels", [
    ("正在為您呼叫車輛", "預計很快會有司機為您接單"),
    ("附近車輛較少", "取消訂單", "預計很快會有司機為您接單"),
    ("您有1筆訂單進行中",),
])
def test_new_batch_and_retry_preserve_existing_order_before_any_action(flow, retry, labels):
    flow.batch_new_order_only = True
    flow.batch_retry = retry
    flow.retry_safe = True
    flow._ios_prepare_passenger_app = Mock()
    flow._ios_ensure_logged_in = Mock(return_value=True)
    flow._ios_get_all_texts = Mock(return_value=list(labels))
    flow._ios_click_dialog_button = Mock()
    flow._ios_pay = Mock()
    with pytest.raises(orders.PassengerExistingOrderError):
        flow._ui_cleanup_ongoing_order("existing")
    assert flow.retry_safe is False
    flow._ios_click_dialog_button.assert_not_called()
    flow._ios_pay.assert_not_called()
    flow.client.home.assert_not_called()
    flow.client.session.assert_not_called()


def test_cleanup_unknown_is_unconfirmed_not_automatic_login_failure(flow):
    flow.retry_safe = True
    flow._ios_prepare_passenger_app = Mock()
    flow.monitor.inspect.return_value = page("未知订单页面")
    flow._ios_ui_login = Mock()
    flow._ios_click_dialog_button = Mock()
    with pytest.raises(orders.PassengerPageStateError, match="登录或页面状态未确认"):
        flow._ui_cleanup_ongoing_order("unknown")
    assert flow.retry_safe is False
    flow._ios_ui_login.assert_not_called()
    flow._ios_click_dialog_button.assert_not_called()
    flow.client.send_keys.assert_not_called()


@pytest.mark.parametrize("error_type,code", [("PassengerPageStateError", "passenger_state"),
                                            ("PassengerExistingOrderError", "existing_order")])
def test_unconfirmed_or_existing_page_report_never_allows_whole_case_retry(error_type, code):
    driver = SimpleNamespace(last_phase="online", awaiting_new_order=True)
    instance = SimpleNamespace(driver_ui=driver, retry_safe=True, resuming_order=False,
                               completed_order_no=None, _app_crashes=[])
    gate = runner.CompletedOrderGate()
    report = SimpleNamespace(when="call", failed=True, skipped=False)
    call = SimpleNamespace(excinfo=SimpleNamespace(typename=error_type, value=RuntimeError("private external value")))
    hook = gate.pytest_runtest_makereport(SimpleNamespace(instance=instance), call)
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(get_result=lambda: report))
    assert gate.retry_safe is False
    assert gate.failures[0]["reason_code"] == code
    assert gate.failures[0]["error_type"] == "RuntimeError"
    assert "private external value" not in str(gate.failures)


@pytest.mark.parametrize("bundle", ["com.sunlightmobility.client", "com.sunlightmobility.driver"])
@pytest.mark.parametrize("labels", [
    ("正在為您叫車", "附近車輛較少", "取消訂單"),
    ("未知订单页面",),
    (),
])
def test_startup_check_never_returns_from_active_or_unknown_business_page(monkeypatch, bundle, labels):
    from ui_framework import JRYG_app_reset as reset
    monkeypatch.delenv("HK_IOS_SKIP_APP_RESET", raising=False)
    client = Mock()
    monkeypatch.setattr(reset.wda, "Client", Mock(return_value=client))
    monkeypatch.setattr(reset, "get_active_app", Mock(return_value=bundle))
    monkeypatch.setattr(reset, "get_visible_texts", Mock(return_value=list(labels)))
    go_home = Mock()
    monkeypatch.setattr(reset, "go_home_in_app", go_home)
    assert reset.reset_app_state("http://offline:8100") == 0
    go_home.assert_not_called()
    client.home.assert_not_called()
    client.app_activate.assert_not_called()
    client.assert_not_called()
