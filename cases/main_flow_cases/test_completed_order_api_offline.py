"""旧完单清理、同单真实阶段、API支付终态与批量门禁回归，不重放真实订单。"""

import os
from types import SimpleNamespace
from unittest.mock import Mock, call
import xml.etree.ElementTree as ET

import pytest

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import normalized_tree
from passenger_android_core.JRYG_run_main_android import CompletedOrderGate, has_verified_completed_order
from passenger_android_core.driver_api.JRYG_driver_api_flow import (
    DriverApiFlow, PATH_SERVICE_DETAIL, PATH_TRIP_DETAIL,
)
from passenger_android_core.main_flow import order_flow
from passenger_android_core.main_flow.order import AndroidOrderBase
from cases.main_flow_cases.home_tab_fixture import home_normalized


ORDER = "26C4L41WECQ2"
OTHER = "26C4L3TWECQ2"
PROOF = {"order_no": ORDER, "order_status": 8, "pay_status": 1}
PREFIX = E.PASSENGER_BUNDLE_ID + ":id/"


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(order_flow.time, "sleep", lambda seconds: None)
    monkeypatch.delenv("HK_DRIVER_UI_STOP_AFTER", raising=False)


def api_detail(order_status=3, service_status=1, pay_status=1, *, order_no=ORDER):
    return {"code": 10000, "data": {
        "order_no": order_no, "order_id": 213985, "order_type": 5,
        "order": {"order_status": order_status, "pay_status": pay_status},
        "service": {"service_status": service_status}, "fee_info": {"driver_order_fee": "18.81"},
    }}


@pytest.mark.parametrize("order_status, service_status, expected", [
    (3, 1, "accepted"), (4, 2, "arrived"), (5, 3, "in_trip"), (7, 4, "bill_pending"),
])
def test_real_service_status_mapping_never_uses_new_detail(order_status, service_status, expected):
    api = DriverApiFlow()
    api._get = Mock(return_value=api_detail(order_status, service_status))
    assert api.get_order_status(ORDER)["status"] == expected
    api._get.assert_called_once_with(PATH_SERVICE_DETAIL, query_params={"order_no": ORDER})


@pytest.mark.parametrize("pay_status, expected", [(0, "unpaid"), (1, "completed")])
def test_completed_service_requires_same_order_trip_payment_status(pay_status, expected):
    api = DriverApiFlow()
    api._get = Mock(side_effect=[api_detail(8, 4), api_detail(8, 4, pay_status)])
    status = api.get_order_status(ORDER)
    assert status["order_no"] == ORDER
    assert status["status"] == expected
    assert status["pay_status"] == pay_status
    assert api._get.call_args_list == [
        call(PATH_SERVICE_DETAIL, query_params={"order_no": ORDER}),
        call(PATH_TRIP_DETAIL, query_params={"order_no": ORDER}),
    ]


@pytest.mark.parametrize("payload", [
    {"code": 10520, "data": {}}, {"code": 10000, "data": {}},
    api_detail(order_no=OTHER), api_detail(3, True), api_detail("3", 1), api_detail(99, 1),
    api_detail(3, 2), api_detail(3, 3),
])
def test_bad_detail_never_becomes_success(payload):
    api = DriverApiFlow()
    api._get = Mock(return_value=payload)
    with pytest.raises(RuntimeError):
        api.get_order_status(ORDER)
    api._get.assert_called_once()


@pytest.mark.parametrize("payload", [api_detail(8, 4, None), api_detail(8, 4, True), api_detail(7, 4, 1), api_detail(order_no=OTHER)])
def test_bad_trip_cannot_confirm_completed(payload):
    api = DriverApiFlow()
    api._get = Mock(side_effect=[api_detail(8, 4), payload])
    with pytest.raises(RuntimeError):
        api.get_order_status(ORDER)


def test_wait_completed_only_reads_same_order():
    api = DriverApiFlow()
    api._get = Mock(side_effect=[api_detail(8, 4, 0), api_detail(8, 4, 1)])
    assert api.wait_completed(ORDER) == PROOF
    assert api._get.call_args_list == [call(PATH_TRIP_DETAIL, query_params={"order_no": ORDER})] * 2


def test_unpaid_timeout_is_not_completed(monkeypatch):
    api = DriverApiFlow()
    api._get = Mock(return_value=api_detail(8, 4, 0))
    monkeypatch.setattr(order_flow.time, "monotonic", Mock(side_effect=[0, 0, 91]))
    with pytest.raises(TimeoutError, match="不重放"):
        api.wait_completed(ORDER)
    api._get.assert_called_once()


def page_tree(status="包車價的士行程結束", order_no=ORDER):
    root = ET.Element("hierarchy")
    for resource, text in (("tv_status_name", status), ("tv_order_no", "訂單編號 " + order_no)):
        ET.SubElement(root, "android.widget.TextView", {
            "class": "android.widget.TextView", "resource-id": PREFIX + resource, "text": text,
            "displayed": "true", "enabled": "true", "bounds": "[0,0][400,100]",
        })
    return normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID)


def home_tree():
    return home_normalized()


def order_subject():
    subject = AndroidOrderBase()
    subject.CAR_TYPE = "charter"
    subject.PAYMENT = "alipay"
    subject.android_settings = {"packages": {"passenger_hk": E.PASSENGER_BUNDLE_ID}, "driver": {"use_ui": False}}
    subject.client = Mock()
    subject.client.driver.current_package = E.PASSENGER_BUNDLE_ID
    subject.driver_api = Mock(token="test-token", order_no="")
    subject._driver_api_login = Mock(return_value=subject.driver_api)
    return subject


def test_completed_old_order_only_returns_home_and_cannot_count_as_new_success():
    subject = order_subject()
    state = {"root": page_tree()}
    subject._passenger_root = lambda: state["root"]
    subject._android_get_all_texts = Mock(return_value=["包車價的士行程結束", "訂單編號 " + ORDER])
    subject.driver_api.get_trip_detail.return_value = PROOF
    subject.client.driver.back.side_effect = lambda: state.update(root=home_tree())
    assert subject._clear_waiting_order("cleanup") is None
    subject.driver_api.get_trip_detail.assert_called_once_with(ORDER)
    assert subject._completed_orders_before_run == {ORDER}
    assert getattr(subject, "current_order_no", None) is None
    assert getattr(subject, "completed_order_no", None) is None
    subject.client.driver.back.assert_called_once()
    subject.driver_api.accept_order.assert_not_called()
    subject.driver_api.submit_bill.assert_not_called()


@pytest.mark.parametrize("proof", [dict(PROOF, order_no=OTHER), dict(PROOF, pay_status=True), {}])
def test_old_finished_label_without_valid_paid_proof_is_not_cleared(proof):
    subject = order_subject()
    subject._passenger_root = Mock(return_value=page_tree())
    subject._android_get_all_texts = Mock(return_value=["包車價的士行程結束", "訂單編號 " + ORDER])
    subject.driver_api.get_trip_detail.return_value = proof
    with pytest.raises(RuntimeError, match="尚未确认"):
        subject._clear_waiting_order("cleanup")
    subject.client.driver.back.assert_not_called()
    subject.driver_api.submit_bill.assert_not_called()


def state_data(status, *, order_no=ORDER):
    return {"order_no": order_no, "status": status}


@pytest.mark.parametrize("start, calls_expected", [
    ("accepted", ["arrive_pickup", "start_trip", "arrive_destination", "submit_bill"]),
    ("arrived", ["start_trip", "arrive_destination", "submit_bill"]),
    ("in_trip", ["arrive_destination", "submit_bill"]),
    ("bill_pending", ["submit_bill"]), ("completed", []), ("unpaid", []),
])
def test_resume_only_remaining_stages_and_never_reaccepts(start, calls_expected):
    subject = order_subject()
    subject.current_order_no = ORDER
    subject.driver_api.order_no = ORDER
    stages = ["accepted", "arrived", "in_trip", "bill_pending", "completed"]
    statuses = stages[stages.index(start):] if start in stages else [start]
    subject.driver_api.get_order_status.side_effect = [state_data(status) for status in statuses]
    for method in ("arrive_pickup", "start_trip", "arrive_destination", "submit_bill"):
        getattr(subject.driver_api, method).return_value = {"code": 10000}
    assert subject._driver_api_grab_and_flow("resume", ORDER) is True
    subject.driver_api.accept_order.assert_not_called()
    actual = [entry[0] for entry in subject.driver_api.method_calls if entry[0] != "get_order_status"]
    assert actual == calls_expected
    if "submit_bill" in calls_expected:
        subject.driver_api.submit_bill.assert_called_once_with(ORDER, fare=None, surcharge=None)


def test_failed_stage_is_not_retried_or_followed_by_bill():
    subject = order_subject()
    subject.driver_api.get_order_status.return_value = state_data("accepted")
    subject.driver_api.arrive_pickup.return_value = {"code": 20150}
    assert subject._driver_api_grab_and_flow("resume", ORDER) is False
    subject.driver_api.arrive_pickup.assert_called_once_with(ORDER)
    subject.driver_api.start_trip.assert_not_called()
    subject.driver_api.submit_bill.assert_not_called()


@pytest.mark.parametrize("status", [{"status": "accepted"}, state_data("pending"), state_data("completed", order_no=OTHER)])
def test_unknown_or_wrong_order_does_not_replay_any_action(status):
    subject = order_subject()
    subject.driver_api.get_order_status.return_value = status
    assert subject._driver_api_grab_and_flow("resume", ORDER) is False
    subject.driver_api.accept_order.assert_not_called()
    subject.driver_api.arrive_pickup.assert_not_called()
    subject.driver_api.submit_bill.assert_not_called()


def proof_subject():
    return SimpleNamespace(
        completed_order_no=ORDER, current_order_no=ORDER, _api_bound_order_no=ORDER,
        _api_completion_evidence=PROOF.copy(), driver_api=SimpleNamespace(order_no=ORDER),
        _driver_use_ui=lambda: False, _completed_orders_before_run=set(),
    )


def test_api_completion_passes_batch_gate_without_driver_ui():
    subject = proof_subject()
    assert has_verified_completed_order(subject) is True
    gate = CompletedOrderGate()
    hook = gate.pytest_runtest_call(SimpleNamespace(instance=subject, nodeid="api-case"))
    next(hook)
    outcome = Mock(excinfo=None)
    with pytest.raises(StopIteration):
        hook.send(outcome)
    outcome.force_exception.assert_not_called()
    assert gate.completed_orders == [{"nodeid": "api-case", "order_no": ORDER}]


@pytest.mark.parametrize("change", ["unpaid", "old", "unbound", "wrong_current", "missing_proof", "bool_status"])
def test_api_gate_rejects_missing_unpaid_or_old_order_proof(change):
    subject = proof_subject()
    if change == "unpaid":
        subject._api_completion_evidence["pay_status"] = 0
    elif change == "old":
        subject._completed_orders_before_run = {ORDER}
    elif change == "unbound":
        subject._api_bound_order_no = None
    elif change == "wrong_current":
        subject.current_order_no = OTHER
    elif change == "missing_proof":
        subject._api_completion_evidence = None
    else:
        subject._api_completion_evidence["pay_status"] = True
    assert has_verified_completed_order(subject) is False
    gate = CompletedOrderGate()
    hook = gate.pytest_runtest_call(SimpleNamespace(instance=subject, nodeid="api-case"))
    next(hook)
    outcome = Mock(excinfo=None)
    with pytest.raises(StopIteration):
        hook.send(outcome)
    outcome.force_exception.assert_called_once()
    assert gate.completed_orders == []


def test_ui_gate_retains_old_order_and_phase_checks():
    subject = SimpleNamespace(completed_order_no=ORDER, _driver_use_ui=lambda: True,
                              driver_ui=SimpleNamespace(order_no=ORDER, last_phase="complete",
                                                        awaiting_new_order=False, completed_before_run=set()))
    assert has_verified_completed_order(subject) is True
    subject.driver_ui.completed_before_run.add(ORDER)
    assert has_verified_completed_order(subject) is False


def ready_main_subject(status="completed"):
    subject = order_subject()
    subject._ui_cleanup_ongoing_order = Mock(return_value=None)

    def placed(*args):
        subject.current_order_no = ORDER
        subject._api_bound_order_no = ORDER
        subject.driver_api.order_no = ORDER

    subject._place_order_with_expected_driver = Mock(side_effect=placed)
    subject._driver_api_grab_and_flow = Mock(return_value=True)
    subject.driver_api.get_order_status.return_value = state_data(status)
    subject.driver_api.wait_completed.return_value = PROOF.copy()
    subject._android_back_to_home = Mock(return_value=True)
    subject._android_wait_current_payment = Mock()
    subject._android_complete_payment = Mock(return_value=True)
    return subject


def test_complete_api_scene_uses_trip_proof_not_driver_ui_or_repayment():
    subject = ready_main_subject()
    subject._run_order_flow()
    assert subject.completed_order_no == ORDER
    assert has_verified_completed_order(subject) is True
    subject._android_complete_payment.assert_not_called()
    subject.driver_api.wait_completed.assert_called_once_with(ORDER, timeout=90)


def test_api_completion_failure_does_not_write_completion_marker():
    subject = ready_main_subject()
    subject.driver_api.wait_completed.side_effect = TimeoutError("not paid")
    with pytest.raises(TimeoutError, match="not paid"):
        subject._run_order_flow()
    assert subject.completed_order_no is None
    assert subject._api_completion_evidence is None
    subject._android_complete_payment.assert_not_called()


@pytest.mark.parametrize("payment", ["bankcard", "alipay"])
def test_meter_unpaid_calls_same_order_payment_path_before_terminal_check(payment):
    subject = ready_main_subject("unpaid")
    subject.CAR_TYPE = "meter"
    subject.PAYMENT = payment
    subject._run_order_flow()
    subject._android_wait_current_payment.assert_called_once()
    subject._android_complete_payment.assert_called_once()
    assert subject.completed_order_no == ORDER


def test_stage_zero_confirmed_old_order_is_excluded_and_binding_cleared_before_new_order():
    subject = order_subject()
    subject.current_order_no = ORDER
    subject.driver_api.order_no = ORDER
    subject._ui_cleanup_ongoing_order = Mock(return_value="ongoing_order")
    subject._clear_waiting_order = Mock(return_value="ongoing_order")
    subject._driver_api_grab_and_flow = Mock(return_value=True)
    subject.driver_api.get_trip_detail.return_value = PROOF.copy()
    subject.driver_api.wait_completed.return_value = PROOF.copy()
    state = {"root": page_tree()}
    subject._passenger_root = lambda: state["root"]
    subject._android_return_terminal_home = Mock(side_effect=lambda reason: state.update(root=home_tree()))

    def before_new(*args):
        assert subject._completed_orders_before_run == {ORDER}
        assert subject.current_order_no is None
        assert subject.driver_api.order_no == ""
        raise RuntimeError("stop before new order")

    subject._place_order_with_expected_driver = Mock(side_effect=before_new)
    with pytest.raises(RuntimeError, match="stop before new order"):
        subject.test_order_flow()
    subject.driver_api.wait_completed.assert_called_once_with(ORDER, timeout=90)
    subject._driver_api_grab_and_flow.assert_not_called()
    assert subject.completed_order_no is None


@pytest.mark.parametrize("fee, order_no, should_pass", [
    ("18.81", ORDER, True), ("18.82", ORDER, False),
    ("18.81", OTHER, False), (None, ORDER, False), ("NaN", ORDER, False),
    ("invalid", ORDER, False), ({"amount": "18.81"}, ORDER, False),
])
def test_api_postpaid_amount_and_order_must_match_real_bill(fee, order_no, should_pass):
    subject = order_subject()
    subject.current_order_no = ORDER
    subject.driver_api.order_no = ORDER
    subject.driver_api.get_order_status.return_value = {
        "order_no": ORDER, "status": "unpaid", "data": {"fee_info": {"driver_order_fee": fee}},
    }
    subject._android_get_all_texts = Mock(return_value=["確認支付 18.81 HKD", "訂單編號 " + order_no])
    subject._android_open_current_unpaid_order = Mock()
    subject._android_screenshot = Mock()
    if should_pass:
        subject._android_wait_current_payment("postpaid")
    else:
        with pytest.raises((RuntimeError, AssertionError)):
            subject._android_wait_current_payment("postpaid")
    subject.client.assert_not_called()


def test_postpaid_uses_configured_channel_once_without_fallback():
    subject = order_subject()
    subject.PAYMENT = "bankcard"
    subject._android_get_all_texts = Mock(return_value=["確認支付 18.81 HKD"])
    subject._android_pay = Mock(return_value=True)
    assert subject._android_complete_payment("postpaid") is True
    subject._android_pay.assert_called_once_with("postpaid", payment="bankcard")
    with pytest.raises(RuntimeError, match="禁止重复付款"):
        subject._android_complete_payment("again")
    subject._android_pay.assert_called_once()


@pytest.mark.skipif(os.environ.get("HK_COMPLETED_CLEANUP_SMOKE") != "1", reason="仅显式开启时核验并返回真机旧完单")
def test_real_completed_old_order_cleanup_without_new_order_or_payment():
    class OldOrderSubject(AndroidOrderBase):
        CAR_TYPE = "charter"
        PAYMENT = "alipay"
        DRIVER_REQUIRED = False

    OldOrderSubject.setup_class()
    subject = OldOrderSubject()
    api = None
    try:
        texts = subject._android_get_all_texts(subject.client)
        assert any(text.strip() in E.ORDER_FINISHED_LABELS for text in texts), "当前不是旧完单页，未点击或流转"
        assert subject._clear_waiting_order("completed_old_order_smoke") is None
        api = getattr(subject, "driver_api", None)
        assert ORDER in subject._completed_orders_before_run
        assert getattr(subject, "completed_order_no", None) is None
        assert getattr(subject, "current_order_no", None) is None
    finally:
        api = api or getattr(subject, "driver_api", None)
        if api is not None:
            api.close()
        OldOrderSubject.teardown_class()
