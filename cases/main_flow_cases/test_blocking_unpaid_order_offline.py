"""遗留未支付订单完成及新单继续回归；仅 mock，不下单或付款。"""

from types import SimpleNamespace
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.main_flow.order import AndroidOrderBase
from passenger_android_core.main_flow import order_flow
from passenger_android_core.JRYG_android_ui import normalized_tree
from passenger_android_core.JRYG_run_main_android import has_verified_completed_order
from cases.main_flow_cases.home_tab_fixture import home_normalized

ORDER = "26C6S4LWECQ2"
OTHER = "26C6S49WECQ2"
PROOF = {"order_no": ORDER, "order_status": 8, "pay_status": 1}
POPUP = ["提醒", "您還有未完成的訂單，請處理後再下單。", "稍後再說", "去完成"]
PREFIX = E.PASSENGER_BUNDLE_ID + ":id/"


def payment_tree(order_no=ORDER, *, amount="5", status="打錶的士行程結束"):
    root = ET.Element("hierarchy")
    for resource, label in (("tv_status_name", status), ("tv_order_no", "訂單編號 " + order_no),
                            ("tv_fee", amount + " HKD"), ("tv_pay", "確認支付 " + amount + " HKD")):
        ET.SubElement(root, "android.widget.TextView", {
            "class": "android.widget.TextView", "resource-id": PREFIX + resource, "text": label,
            "package": E.PASSENGER_BUNDLE_ID, "bounds": "[0,0][400,100]", "displayed": "true", "enabled": "true",
        })
    return normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID)


@pytest.fixture
def subject(monkeypatch):
    monkeypatch.setattr(order_flow.time, "sleep", lambda seconds: None)
    monkeypatch.delenv("HK_DRIVER_UI_STOP_AFTER", raising=False)
    instance = AndroidOrderBase()
    instance.CAR_TYPE, instance.PAYMENT, instance.FINAL_PAYMENT = "meter", "epayment", "alipay"
    instance.android_settings = {"driver": {"use_ui": False}, "packages": {"passenger_hk": E.PASSENGER_BUNDLE_ID}}
    state = {"root": payment_tree()}
    instance._passenger_root = lambda: state["root"]
    instance._android_get_all_texts = lambda client: [node.get("label", "") for node in state["root"].iter()]
    instance.client = Mock()
    instance.client.driver.current_package = E.PASSENGER_BUNDLE_ID
    instance.driver_api = Mock(token="offline", order_no="")
    instance.driver_api.get_trip_detail.return_value = dict(PROOF, pay_status=0)
    instance.driver_api.wait_completed.return_value = PROOF.copy()
    instance._android_wait_current_payment = Mock()
    instance._driver_api_grab_and_flow = Mock()
    instance._android_screenshot = Mock()
    instance.completed_order_no = None
    instance._api_completion_evidence = None

    def pay(tag):
        assert instance.current_order_no == instance._api_bound_order_no == instance.driver_api.order_no == ORDER
        assert instance.final_payment == "alipay"
        instance._postpaid_submission_started = True
        instance._alipay_pay_now_submitted = True
        instance._postpaid_navigation_started = {"history"}
        state["root"] = home_normalized()
        return True

    instance._android_complete_payment = Mock(side_effect=pay)
    instance._android_return_terminal_home = Mock(side_effect=lambda reason: state.update(root=home_normalized()))
    instance._wait = lambda predicate, message, **kwargs: predicate() or (_ for _ in ()).throw(TimeoutError(message))
    instance.fixture_state = state
    return instance


def test_finished_unpaid_order_is_detected_without_replaying_driver(subject):
    assert subject._clear_waiting_order("cleanup") == "ongoing_order"
    subject._android_complete_payment.assert_not_called()
    subject._driver_api_grab_and_flow.assert_not_called()
    subject.client.driver.back.assert_not_called()


def test_old_order_paid_then_excluded_with_fresh_new_scene_scope(subject):
    subject._android_finish_blocking_order("cleanup")
    subject._android_wait_current_payment.assert_called_once()
    subject._android_complete_payment.assert_called_once()
    subject.driver_api.wait_completed.assert_called_once_with(ORDER, timeout=90)
    subject._driver_api_grab_and_flow.assert_not_called()
    subject.driver_api.submit_bill.assert_not_called()
    assert subject.current_order_no is None and subject._api_bound_order_no is None
    assert subject.driver_api.order_no == ""
    assert subject._completed_orders_before_run == {ORDER}
    assert subject._blocking_order_completion_evidence == [PROOF]
    assert not getattr(subject, "_postpaid_submission_started", False)
    assert not getattr(subject, "_alipay_pay_now_submitted", False)
    assert subject.completed_order_no is None and subject._api_completion_evidence is None
    assert has_verified_completed_order(subject) is False
    assert (subject.CAR_TYPE, subject.PAYMENT, subject.FINAL_PAYMENT) == ("meter", "epayment", "alipay")


def test_new_charter_case_can_cleanup_old_meter_without_losing_own_parameters(subject):
    subject.CAR_TYPE, subject.PAYMENT, subject.FINAL_PAYMENT = "charter", "alipay", ""
    subject._android_finish_blocking_order("charter cleanup")
    assert (subject.CAR_TYPE, subject.PAYMENT, subject.FINAL_PAYMENT) == ("charter", "alipay", "")
    subject._android_complete_payment.assert_called_once()


def test_already_paid_old_order_never_submits_payment(subject):
    subject.driver_api.get_trip_detail.return_value = PROOF.copy()
    subject._android_finish_blocking_order("paid")
    subject._android_complete_payment.assert_not_called()
    subject._android_wait_current_payment.assert_not_called()
    subject._android_return_terminal_home.assert_called_once()
    assert subject._completed_orders_before_run == {ORDER}


@pytest.mark.parametrize("failure", ["channel", "amount", "proof", "home"])
def test_failure_never_releases_old_payment_scope_or_allows_new_order(subject, failure):
    if failure == "channel":
        def uncertain(tag):
            subject._postpaid_submission_started = True
            subject._alipay_pay_now_submitted = True
            raise RuntimeError("response lost")
        subject._android_complete_payment.side_effect = uncertain
    elif failure == "amount":
        subject._android_wait_current_payment.side_effect = RuntimeError("amount mismatch")
    elif failure == "proof":
        subject.driver_api.wait_completed.side_effect = TimeoutError("not paid")
    else:
        subject._android_complete_payment.side_effect = lambda tag: True
        subject._android_return_terminal_home.side_effect = TimeoutError("not home")
    with pytest.raises(RuntimeError, match="遗留订单支付或到账未确认"):
        subject._android_finish_blocking_order("failure")
    assert subject.current_order_no == subject._api_bound_order_no == subject.driver_api.order_no == ORDER
    assert ORDER not in getattr(subject, "_completed_orders_before_run", set())
    if failure == "channel":
        assert subject._postpaid_submission_started and subject._alipay_pay_now_submitted
        with pytest.raises(RuntimeError):
            subject._android_finish_blocking_order("again")
        subject._android_complete_payment.assert_called_once()
    if failure == "amount":
        subject._android_complete_payment.assert_not_called()
    subject._driver_api_grab_and_flow.assert_not_called()
    assert subject.completed_order_no is None


@pytest.mark.parametrize("proof", [dict(PROOF, order_no=OTHER), dict(PROOF, pay_status=True),
                                   dict(PROOF, order_status=7), {}, dict(PROOF, pay_status="0")])
def test_wrong_order_or_invalid_trip_proof_never_pays(subject, proof):
    subject.driver_api.get_trip_detail.return_value = proof
    with pytest.raises(RuntimeError, match="状态未确认"):
        subject._android_finish_blocking_order("bad trip")
    subject._android_complete_payment.assert_not_called()


@pytest.mark.parametrize("change", ["multiple", "missing", "fee", "unavailable", "binding", "prepay", "call", "ui"])
def test_untrusted_old_order_is_not_paid(subject, change):
    if change == "multiple":
        root = subject.fixture_state["root"]
        root.append(next(node for node in payment_tree(OTHER).iter() if node.get("resource-id") == PREFIX + "tv_order_no"))
    elif change == "missing":
        subject.fixture_state["root"] = home_normalized()
    elif change == "fee":
        for node in subject.fixture_state["root"].iter():
            if node.get("resource-id") == PREFIX + "tv_pay":
                node.set("label", "確認支付 6 HKD")
    elif change == "unavailable":
        for node in subject.fixture_state["root"].iter():
            if node.get("resource-id") == PREFIX + "tv_pay":
                node.set("enabled", "false")
    elif change == "binding":
        subject.driver_api.order_no = OTHER
    elif change == "prepay":
        subject._prepayment_submission_started = True
    elif change == "call":
        subject._call_submission_started = True
    else:
        subject.android_settings["driver"]["use_ui"] = True
    with pytest.raises(RuntimeError):
        subject._android_finish_blocking_order("guard")
    subject._android_complete_payment.assert_not_called()
    subject._driver_api_grab_and_flow.assert_not_called()


def open_popup(subject):
    original = subject._android_get_all_texts
    pending = [True]
    subject._android_get_all_texts = lambda client: POPUP if pending else original(client)
    subject._android_click_dialog_button = Mock(side_effect=lambda *args, **kwargs: pending.clear() or True)


def test_rejected_call_finishes_old_order_before_releasing_call_flag(subject):
    open_popup(subject)
    subject._call_submission_started = True
    assert subject._android_handle_unfinished_order_popup("blocked") == "blocking_order_completed"
    assert subject._blocking_order_recovered_for_call is True
    assert subject._call_submission_started is False
    assert subject._blocked_call_has_no_new_order is False
    assert subject._completed_orders_before_run == {ORDER}
    subject._android_complete_payment.assert_called_once()
    subject._android_click_dialog_button.assert_called_once()


def test_preflight_popup_finishes_old_order_without_fake_new_order_result(subject):
    open_popup(subject)
    assert subject._android_handle_unfinished_order_popup("preflight") is None
    subject._android_complete_payment.assert_called_once()
    assert not getattr(subject, "_blocking_order_recovered_for_call", False)


def test_failed_old_payment_keeps_rejected_call_blocked(subject):
    open_popup(subject)
    subject._call_submission_started = True
    subject._android_complete_payment.side_effect = RuntimeError("not paid")
    with pytest.raises(RuntimeError):
        subject._android_handle_unfinished_order_popup("failed")
    assert subject._call_submission_started is True
    assert subject._blocked_call_has_no_new_order is True
    assert not getattr(subject, "_blocking_order_recovered_for_call", False)


@pytest.mark.parametrize("car_type", ["meter", "charter"])
def test_blocking_popup_recovery_is_used_by_both_call_entries(subject, car_type):
    subject.CAR_TYPE, subject.PAYMENT = car_type, "alipay"
    subject._android_click_confirm_call = Mock()
    subject._android_is_login_page = Mock(return_value=False)
    subject._android_wait_order_result = Mock(return_value="ongoing_order")
    subject._android_handle_unfinished_order_popup = Mock(return_value="blocking_order_completed")
    method = subject._prepaid_click_call_and_select_payment if car_type == "charter" else subject._click_call_and_check_login_then_retry
    assert method("entry") == "blocking_order_completed"
    subject._android_handle_unfinished_order_popup.assert_called_once()
    subject._android_complete_payment.assert_not_called()


def test_recovered_old_order_allows_only_one_new_route_and_never_counts_as_new_success(subject):
    open_popup(subject)
    subject._driver_assignment_attempt_limit = Mock(return_value=5)
    subject._android_launch_setup_and_addresses = Mock()
    subject._android_select_car_type = Mock()
    subject._android_select_payment = Mock()
    subject._android_is_login_page = Mock(return_value=False)
    subject._android_wait_order_result = Mock(side_effect=["ongoing_order", "success"])
    subject._android_click_confirm_call = Mock()
    subject._passenger_assigned_driver = Mock(return_value=None)
    subject._wait_passenger_calling_before_driver_online = Mock(side_effect=RuntimeError("stop before new dispatch"))
    with pytest.raises(RuntimeError, match="stop before new dispatch"):
        subject._place_order_with_expected_driver("retry", "電子支付")
    assert subject._android_launch_setup_and_addresses.call_count == 2
    assert subject._android_click_confirm_call.call_count == 2
    subject._android_complete_payment.assert_called_once()
    assert subject._completed_orders_before_run == {ORDER}
    assert subject.completed_order_no is None
    assert subject._call_submission_started is True
    subject._driver_api_grab_and_flow.assert_not_called()


def test_second_old_order_block_does_not_loop_or_pay_twice(subject):
    subject._call_submission_started = True
    subject._blocking_order_recovered_for_call = True
    open_popup(subject)
    with pytest.raises(RuntimeError, match="已处理一次"):
        subject._android_handle_unfinished_order_popup("second")
    subject._android_click_dialog_button.assert_not_called()
    subject._android_complete_payment.assert_not_called()


def test_popup_navigation_without_completion_proof_does_not_release_call(subject):
    open_popup(subject)
    subject._call_submission_started = True
    subject._clear_waiting_order = Mock(return_value=None)
    with pytest.raises(RuntimeError, match="尚无新增完成"):
        subject._android_handle_unfinished_order_popup("no proof")
    assert subject._call_submission_started is True
    assert not getattr(subject, "_blocking_order_recovered_for_call", False)
    subject._android_complete_payment.assert_not_called()


@pytest.mark.parametrize("proof", [dict(PROOF, order_no=OTHER), dict(PROOF, pay_status=0),
                                   dict(PROOF, order_status=True), {}])
def test_invalid_final_proof_keeps_bound_old_order_and_prevents_continuation(subject, proof):
    subject.driver_api.wait_completed.return_value = proof
    with pytest.raises(RuntimeError, match="到账未确认"):
        subject._android_finish_blocking_order("final proof")
    assert subject.current_order_no == subject._api_bound_order_no == subject.driver_api.order_no == ORDER
    assert subject._postpaid_submission_started is True
    assert subject.completed_order_no is None
    assert ORDER not in getattr(subject, "_completed_orders_before_run", set())
    subject._android_complete_payment.assert_called_once()
