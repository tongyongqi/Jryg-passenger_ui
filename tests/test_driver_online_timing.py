from unittest.mock import Mock

import pytest
import requests

from ui_framework import JRYG_driver_api as drivers
from ui_framework import JRYG_order_flow as orders
from ui_framework.JRYG_driver_ui import parser


ORDER = "TIMING123456"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(requests.sessions.Session, "request", Mock(side_effect=AssertionError("禁止真实请求")))
    monkeypatch.setattr(drivers, "_JRYGSocketClient", Mock(side_effect=AssertionError("禁止真实Socket")))
    monkeypatch.setattr(drivers.time, "sleep", Mock())
    monkeypatch.setitem(orders.SETTINGS, "driver_api", {"enabled": True})
    for key in ("HK_DRIVER_API_ENABLED", "HK_DRIVER_UI_STOP_AFTER", "HK_DRIVER_PASSENGER_TAIL"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def scenario():
    events = []
    api = Mock()
    api.initial_location.return_value = (22.205219, 114.265569)
    api.login.side_effect = lambda: events.append("login")
    api.get_serving_order.return_value = {"code": 10000, "data": {}}
    detail = {"start_lat": 22.205219, "start_lng": 114.265569,
              "end_lat": 22.26, "end_lng": 114.21, "order_no": ORDER}
    api._get.side_effect = lambda uri, *args, **kwargs: (
        {"code": 10000, "data": {"order": detail}} if uri == drivers.PATH_SERVICE_DETAIL
        else {"code": 10000, "data": {"order": {"order_no": ORDER, "order_status": 8, "pay_status": 1}}}
        if uri == drivers.PATH_TRIP_DETAIL else {"code": 10000, "message": ""})
    api._socket.confirm_location.return_value = True
    api.wait_for_dispatch.side_effect = lambda **kwargs: events.append("dispatch") or ORDER
    api.accept_order.side_effect = lambda *args: events.append("accept")
    api.confirm_bill.side_effect = lambda **kwargs: events.append("bill")
    api.FLOW_INTERVAL_NORMAL, api.FLOW_INTERVAL_ONBOARD = 3, 30
    flow = drivers.DriverAPIFlow(parser(wda_url="").parse_args([]), api=api)
    instance = orders.TestOrderBase()
    instance.CAR_TYPE, instance.PAYMENT, instance.FINAL_PAYMENT = "charter", "alipay", ""
    instance.client = Mock()
    instance._create_driver_flow = Mock(return_value=flow)
    for name in ("_ui_cleanup_ongoing_order", "_ios_configure_addresses", "_ios_select_car_type",
                 "_ios_select_payment", "_ios_screenshot", "_ios_back_to_home", "_ios_wait_current_payment",
                 "_ios_complete_payment"):
        setattr(instance, name, Mock())
    instance._ios_view_driver_info = Mock(side_effect=lambda *args: events.append("view_driver"))

    def ordered(*args):
        assert flow.last_phase == "prepared"
        assert instance._passenger_order_ready is False
        api.go_online.assert_not_called()
        api._socket.confirm_location.assert_not_called()
        events.append("ui_order_success")
        return True

    def online():
        assert instance._passenger_order_ready is True
        assert events[-1] == "ui_order_success"
        assert api.login.call_count == 1
        events.append("online")

    instance._click_call_and_check_login_then_retry = Mock(side_effect=ordered)
    instance._charter_click_call_and_select_payment = Mock(side_effect=ordered)
    api.go_online.side_effect = online
    return instance, flow, api, events


@pytest.mark.parametrize("car,payment,channel", [("charter", "alipay", ""), ("charter", "bankcard", ""),
                                                ("meter", "epayment", "alipay"),
                                                ("meter", "epayment", "bankcard"), ("meter", "cash", "")])
def test_all_five_scenarios_only_online_after_ui_order_success(scenario, car, payment, channel):
    instance, flow, api, events = scenario
    instance.CAR_TYPE, instance.PAYMENT, instance.FINAL_PAYMENT = car, payment, channel
    instance.test_order_flow()
    assert events[:6] == ["login", "ui_order_success", "online", "dispatch", "accept", "view_driver"]
    api.go_online.assert_called_once()
    api.login.assert_called_once()
    assert flow.last_phase == "complete" and instance.completed_order_no == ORDER
    assert instance.retry_safe is False
    api.confirm_bill.assert_called_once()
    api._stop_socket_location.assert_called_once()


@pytest.mark.parametrize("car", ["charter", "meter"])
def test_ui_order_failure_never_online_or_dispatch(scenario, car):
    instance, flow, api, events = scenario
    instance.CAR_TYPE = car
    instance._charter_click_call_and_select_payment.side_effect = None
    instance._charter_click_call_and_select_payment.return_value = False
    instance._click_call_and_check_login_then_retry.side_effect = None
    instance._click_call_and_check_login_then_retry.return_value = False
    with pytest.raises(AssertionError, match="UI 下单失败"):
        instance.test_order_flow()
    api.go_online.assert_not_called()
    api.wait_for_dispatch.assert_not_called()
    api.confirm_bill.assert_not_called()
    assert instance._passenger_order_ready is False
    assert instance.retry_safe is False


def test_online_23101_keeps_order_and_payment_without_retry(scenario):
    instance, flow, api, events = scenario
    api.go_online.side_effect = RuntimeError("司机接口业务失败: code=23101")
    with pytest.raises(RuntimeError, match="23101"):
        instance.test_order_flow()
    assert events == ["login", "ui_order_success"]
    assert instance.retry_safe is False
    assert flow.last_phase == "prepared"
    api.wait_for_dispatch.assert_not_called()
    api.confirm_bill.assert_not_called()
    api.go_offline.assert_not_called()
    api._post.assert_not_called()
    with pytest.raises(RuntimeError, match="禁止重复出车"):
        flow.ensure_online()
    api.go_online.assert_called_once()
    assert instance._charter_click_call_and_select_payment.call_count == 1


def test_online_transport_outcome_unknown_preserves_paid_order_without_retry(scenario):
    instance, flow, api, events = scenario
    api.go_online.side_effect = drivers.DriverRequestOutcomeUnknown("司机出车执行结果未知")
    with pytest.raises(drivers.DriverRequestOutcomeUnknown, match="执行结果未知"):
        instance.test_order_flow()
    assert events == ["login", "ui_order_success"]
    assert instance._passenger_order_ready is True and instance.retry_safe is False
    assert flow.last_phase == "prepared" and flow.awaiting_new_order is False
    api.wait_for_dispatch.assert_not_called()
    api.accept_order.assert_not_called()
    api.confirm_bill.assert_not_called()
    api.go_offline.assert_not_called()
    instance._ios_complete_payment.assert_not_called()
    instance._charter_click_call_and_select_payment.assert_called_once()
    with pytest.raises(RuntimeError, match="禁止重复出车"):
        flow.ensure_online()
    api.go_online.assert_called_once()


def test_existing_order_blocks_before_passenger_order_and_online(scenario):
    instance, flow, api, events = scenario
    api.get_serving_order.return_value = {"code": 10000, "data": {"order_no": "OLDORDER"}}
    with pytest.raises(RuntimeError, match="遗留"):
        instance.test_order_flow()
    instance._charter_click_call_and_select_payment.assert_not_called()
    api.go_online.assert_not_called()
    api.wait_for_dispatch.assert_not_called()


def test_online_failure_is_not_ignored_when_only_accepted(scenario, monkeypatch):
    instance, flow, api, events = scenario
    monkeypatch.setenv("HK_DRIVER_UI_STOP_AFTER", "accepted")
    instance.test_order_flow()
    assert flow.last_phase == "departure"
    assert events == ["login", "ui_order_success", "online", "dispatch", "accept", "view_driver"]
    api.confirm_bill.assert_not_called()
    assert instance.completed_order_no is None


def test_direct_dispatch_without_ui_success_never_online(scenario):
    instance, flow, api, events = scenario
    instance.driver_ui = flow
    instance._driver_ui_go_online("offline")
    with pytest.raises(RuntimeError, match="尚未确认下单成功"):
        instance._driver_ui_grab_and_flow("offline")
    api.go_online.assert_not_called()
    api.wait_for_dispatch.assert_not_called()


def test_unconfirmed_location_after_online_blocks_dispatch(scenario):
    instance, flow, api, events = scenario
    api._socket.confirm_location.return_value = False
    with pytest.raises(RuntimeError, match="定位"):
        instance.test_order_flow()
    assert events == ["login", "ui_order_success", "online"]
    api.wait_for_dispatch.assert_not_called()
    assert instance.retry_safe is False


def test_prepare_never_opens_socket_or_goes_online(scenario):
    instance, flow, api, events = scenario
    assert flow.prepare() is False
    assert flow.last_phase == "prepared"
    assert flow.awaiting_new_order is False
    api.go_online.assert_not_called()
    api._start_socket_location.assert_not_called()
    api._socket.confirm_location.assert_not_called()
