"""取消终态及预付结果待核对回归；只使用 mock 和失败页 XML fixture。"""

from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import normalized_tree
from passenger_android_core.main_flow.order import AndroidOrderBase
from passenger_android_core.main_flow import order_flow


CANCELLED = ["安全中心", "呼叫超時，已自動取消訂單", "附近車輛較少，您可再次嘗試呼叫下單", "重新下單"]
UNCONFIRMED = ["預付車費", "未能查閱到付款記錄", "如你已完成付款，款項將於 3 個工作天內原路退回", "刷新", "重新選擇"]


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(order_flow.time, "sleep", lambda seconds: None)
    monkeypatch.delenv("HK_DRIVER_UI_STOP_AFTER", raising=False)


def subject_for(texts=()):
    subject = AndroidOrderBase()
    subject.CAR_TYPE = "charter"
    subject.PAYMENT = "alipay"
    subject.android_settings = {"packages": {"passenger_hk": E.PASSENGER_BUNDLE_ID}, "login": {}}
    subject.client = Mock()
    subject.client.driver.current_package = E.PASSENGER_BUNDLE_ID
    subject._android_get_all_texts = Mock(return_value=list(texts))
    subject._android_pay = Mock(return_value=True)
    subject._click_text = Mock()
    subject._driver_api_grab_and_flow = Mock(return_value=True)
    subject._android_screenshot = Mock()
    subject._android_select_payment = Mock()
    return subject


def home_tree():
    root = ET.Element("XCUIElementTypeApplication", bundleId=E.PASSENGER_BUNDLE_ID)
    for resource in ("tv_start_address", "tv_destination"):
        ET.SubElement(root, "XCUIElementTypeStaticText", {
            "resource-id": E.PASSENGER_BUNDLE_ID + ":id/" + resource,
            "visible": "true", "label": "地址",
        })
    return root


def immediate_wait(predicate, message, **kwargs):
    if not predicate():
        raise TimeoutError(message)
    return True


@pytest.mark.parametrize("texts, expected", [
    (CANCELLED, "cancelled_order"),
    (["呼叫超时，已自动取消订单", "附近車輛較少"], "cancelled_order"),
    (UNCONFIRMED, "payment_unconfirmed"),
    (["未能查阅到付款记录", "確認支付並呼叫"], "payment_unconfirmed"),
    (["支付失敗"], "fail"),
    (["正在為您叫車", "取消訂單"], "success"),
    (["預付車費", "確認支付並呼叫"], "cashier"),
])
def test_order_result_priority_never_clicks_payment(texts, expected):
    subject = subject_for(texts)
    assert subject._android_wait_order_result("result", max_checks=1) == expected
    subject.client.assert_not_called()
    subject._android_pay.assert_not_called()


def test_cancelled_cleanup_only_returns_once_and_verifies_home():
    subject = subject_for(CANCELLED)
    subject._passenger_root = Mock(return_value=home_tree())
    subject._wait = immediate_wait
    assert subject._clear_waiting_order("cleanup") is None
    subject.client.driver.back.assert_called_once()
    subject._driver_api_grab_and_flow.assert_not_called()
    subject._android_pay.assert_not_called()
    subject._click_text.assert_not_called()


def test_cancelled_cleanup_does_not_claim_success_without_home():
    subject = subject_for(CANCELLED)
    subject._passenger_root = Mock(return_value=ET.Element("XCUIElementTypeApplication"))
    subject._wait = immediate_wait
    with pytest.raises(TimeoutError, match="未确认首页"):
        subject._clear_waiting_order("cleanup")
    subject.client.driver.back.assert_called_once()
    subject._android_pay.assert_not_called()


@pytest.mark.parametrize("texts", [CANCELLED, UNCONFIRMED])
def test_after_prepayment_cleanup_never_closes_or_pays(texts):
    subject = subject_for(texts)
    subject._prepayment_submission_started = True
    with pytest.raises(RuntimeError):
        subject._clear_waiting_order("cleanup")
    subject.client.driver.back.assert_not_called()
    subject._android_pay.assert_not_called()
    assert subject._prepayment_submission_started is True


@pytest.mark.parametrize("texts", [CANCELLED, UNCONFIRMED])
def test_residual_payment_stops_immediately_on_terminal_or_unknown_result(texts):
    subject = subject_for(texts)
    with pytest.raises(RuntimeError):
        subject._android_finish_residual_payment("residual")
    subject._android_get_all_texts.assert_called_once()
    subject._click_text.assert_not_called()
    subject._android_pay.assert_not_called()


@pytest.mark.parametrize("result", ["payment_unconfirmed", "fail", "timeout", "cancel_limit_reached", "ongoing_order", "cancelled_order"])
def test_prepayment_result_error_keeps_both_submission_flags(result):
    subject = subject_for()
    subject._android_click_confirm_call = Mock()
    subject._android_click_confirm_pay = Mock()
    subject._android_is_login_page = Mock(return_value=False)
    subject._android_wait_order_result = Mock(side_effect=["cashier", result])
    with pytest.raises(RuntimeError, match="禁止重下单|禁止重下单、"):
        subject._charter_click_call_and_select_payment("prepaid")
    assert subject._call_submission_started is True
    assert subject._prepayment_submission_started is True
    subject._android_click_confirm_call.assert_called_once()
    subject._android_click_confirm_pay.assert_called_once()
    subject._android_pay.assert_called_once()


@pytest.mark.parametrize("result", [False, "cancel_limit_reached", "ongoing_order", "payment_unconfirmed"])
def test_failed_order_never_prepares_second_route_or_resets_flags(result):
    subject = subject_for()
    subject._driver_assignment_attempt_limit = Mock(return_value=5)
    subject._android_launch_setup_and_addresses = Mock()
    subject._android_select_car_type = Mock()
    subject._passenger_switch_account = Mock()

    def submitted(*args):
        subject._call_submission_started = True
        subject._prepayment_submission_started = True
        return result

    subject._charter_click_call_and_select_payment = Mock(side_effect=submitted)
    with pytest.raises(RuntimeError, match="下单结果未确认"):
        subject._place_order_with_expected_driver("order", "alipay")
    subject._android_launch_setup_and_addresses.assert_called_once()
    subject._charter_click_call_and_select_payment.assert_called_once()
    subject._passenger_switch_account.assert_not_called()
    subject._driver_api_grab_and_flow.assert_not_called()
    assert subject._call_submission_started is True
    assert subject._prepayment_submission_started is True
    with pytest.raises(RuntimeError, match="禁止重新准备"):
        subject._place_order_with_expected_driver("again", "alipay")
    subject._android_launch_setup_and_addresses.assert_called_once()


@pytest.mark.parametrize("flow_ok, payment_ok", [(False, False), (True, False)])
def test_stage_zero_failure_never_continues_to_new_order(flow_ok, payment_ok):
    subject = subject_for()
    subject._driver_use_ui = Mock(return_value=False)
    subject._driver_api_login = Mock()
    subject._ui_cleanup_ongoing_order = Mock(return_value="ongoing_order")
    subject._clear_waiting_order = Mock(return_value="ongoing_order")
    subject._driver_api_grab_and_flow.return_value = flow_ok
    subject.current_order_no = "26C4L41WECQ2"
    subject.driver_api = Mock()
    subject.driver_api.wait_completed.side_effect = TimeoutError("not paid")
    subject._android_finish_residual_payment = Mock(return_value=payment_ok)
    subject._android_back_to_home = Mock()
    subject._place_order_with_expected_driver = Mock()
    with pytest.raises(RuntimeError, match="遗留订单"):
        subject.test_order_flow()
    subject._place_order_with_expected_driver.assert_not_called()
    subject._android_back_to_home.assert_not_called()
    subject._android_finish_residual_payment.assert_not_called()
    if flow_ok:
        subject.driver_api.wait_completed.assert_called_once_with("26C4L41WECQ2")
    else:
        subject.driver_api.wait_completed.assert_not_called()


def test_stage_zero_rechecks_cancelled_before_driver_operation():
    subject = subject_for(CANCELLED)
    subject._driver_use_ui = Mock(return_value=False)
    subject._driver_api_login = Mock()
    subject._ui_cleanup_ongoing_order = Mock(return_value="ongoing_order")
    subject._passenger_root = Mock(return_value=home_tree())
    subject._wait = immediate_wait
    subject._android_finish_residual_payment = Mock()
    subject._place_order_with_expected_driver = Mock(side_effect=RuntimeError("stop before new order"))
    with pytest.raises(RuntimeError, match="stop before new order"):
        subject.test_order_flow()
    subject._driver_api_grab_and_flow.assert_not_called()
    subject._android_finish_residual_payment.assert_not_called()
    subject.client.driver.back.assert_called_once()


def test_failure_page_xml_blocks_login_preparation_and_payment_guard():
    root = ET.Element("hierarchy")
    for text, resource in zip(UNCONFIRMED, ("tvTitle", "pay_result_tip", "pay_result_sub_tip", "btnRefresh", "btnReselect")):
        ET.SubElement(root, "android.widget.TextView", {
            "package": E.PASSENGER_BUNDLE_ID, "class": "android.widget.TextView", "text": text,
            "resource-id": E.PASSENGER_BUNDLE_ID + ":id/" + resource,
            "bounds": "[0,0][400,100]", "displayed": "true", "enabled": "true",
        })
    source = ET.tostring(root, encoding="unicode")
    subject = subject_for()
    assert subject._login_classify(root, E.PASSENGER_BUNDLE_ID) == "payment_unconfirmed"
    subject._login_snapshot = Mock(return_value=("payment_unconfirmed", root))
    subject._prepayment_submission_started = True
    with pytest.raises(RuntimeError, match="付款记录或退款结果待核对"):
        subject.login_passenger(launch=False)
    subject._login_snapshot.assert_called_once()
    subject.client.driver.back.assert_not_called()
    subject.client.driver.page_source = source
    with pytest.raises(RuntimeError, match="付款记录或退款结果待核对"):
        subject._android_payment_guard()
    subject._android_pay.assert_not_called()
    assert subject._prepayment_submission_started is True
