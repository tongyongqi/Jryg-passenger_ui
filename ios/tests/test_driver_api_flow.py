from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from runners import JRYG_run_main_ios as runner
from ui_framework import JRYG_driver_api as module
from ui_framework.JRYG_driver_runtime import driver_api_enabled
from ui_framework.JRYG_driver_ui import DriverDispatchTimeout, DriverUIFlow, parser
from ui_framework.JRYG_order_flow import TestOrderBase


ORDER = "ABC123456789"


@pytest.fixture(autouse=True)
def no_external_actions(monkeypatch):
    monkeypatch.setattr(requests.sessions.Session, "request", Mock(side_effect=AssertionError("禁止真实网络请求")))
    monkeypatch.setattr(module, "_JRYGSocketClient", Mock(side_effect=AssertionError("禁止真实 Socket")))
    monkeypatch.setattr(module.time, "sleep", Mock())
    monkeypatch.setattr("ui_framework.JRYG_ios_ui_base.ensure_unlocked", Mock(return_value=False))
    monkeypatch.delenv("HK_DRIVER_API_ENABLED", raising=False)


@pytest.fixture
def flow():
    api = Mock()
    api.get_serving_order.return_value = {"code": 10000, "data": {"order_no": ""}}
    api._get.return_value = {"code": 10000, "data": {}}
    api.wait_for_dispatch.return_value = ORDER
    api._socket.confirm_location.return_value = True
    api.FLOW_INTERVAL_NORMAL = 3
    api.FLOW_INTERVAL_ONBOARD = 30
    args = parser(wda_url="").parse_args(["--stop-after", "submitted", "--fare", "5", "--surcharge", "0"])
    result = module.DriverAPIFlow(args, api=api)
    result.ensure_online()
    api.reset_mock()
    return result


def service_order():
    return {"code": 10000, "data": {"order": {
        "order_no": ORDER, "start_lat": 22.28, "start_lng": 114.20,
        "end_lat": 22.29, "end_lng": 114.19,
    }}}


def trip_order(status=8, paid=1, order_no=ORDER):
    return {"code": 10000, "data": {"order": {
        "order_no": order_no, "order_status": status, "pay_status": paid,
    }}}


@pytest.mark.parametrize("enabled", [True, False])
def test_factory_switches_driver_only(monkeypatch, enabled):
    from ui_framework import JRYG_order_flow as orders
    monkeypatch.setitem(orders.SETTINGS, "driver_api", {"enabled": enabled})
    api_factory = Mock()
    ui_factory = Mock()
    monkeypatch.setattr(module, "DriverAPIFlow", api_factory)
    monkeypatch.setattr(orders, "DriverUIFlow", ui_factory)
    instance = TestOrderBase()
    args = parser(wda_url="").parse_args([])
    instance._create_driver_flow(args)
    (api_factory if enabled else ui_factory).assert_called_once_with(args)
    (ui_factory if enabled else api_factory).assert_not_called()


def test_api_preparation_never_resolves_driver_wda(monkeypatch):
    from ui_framework import JRYG_order_flow as orders
    monkeypatch.setitem(orders.SETTINGS, "driver_api", {"enabled": True})
    monkeypatch.setenv("HK_DRIVER_DEVICE_MODE", "dual")
    monkeypatch.setenv("HK_DRIVER_WDA_URL", "invalid-url")
    api = Mock()
    api.get_serving_order.return_value = {"data": {}}
    api._get.return_value = {"data": {}}
    api._socket.confirm_location.return_value = True
    monkeypatch.setattr(module, "DriverAPI", Mock(return_value=api))
    monkeypatch.setattr(orders, "DriverUIFlow", Mock(side_effect=AssertionError("禁止司机 UI")))
    instance = TestOrderBase()
    instance._resolve_driver_runtime = Mock(side_effect=AssertionError("禁止司机 WDA"))
    instance._driver_ui_go_online("offline")
    assert isinstance(instance.driver_ui, module.DriverAPIFlow)
    assert instance.resuming_order is False
    assert instance.driver_ui.last_phase == "online"
    instance._resolve_driver_runtime.assert_not_called()


@pytest.mark.parametrize("source", ["serving", "polling"])
def test_existing_order_blocks_online_without_cancellation(flow, source):
    flow.api.get_serving_order.return_value = {"data": {"order_no": ORDER if source == "serving" else ""}}
    flow.api._get.return_value = {"data": {"order_no": ORDER if source == "polling" else ""}}
    with pytest.raises(RuntimeError, match="遗留"):
        flow.ensure_online()
    flow.api.go_online.assert_not_called()
    flow.api._post.assert_not_called()


def test_missing_location_blocks_preparation(flow):
    flow.api._socket.confirm_location.return_value = False
    with pytest.raises(RuntimeError, match="定位"):
        flow.ensure_online()
    flow.api.wait_for_dispatch.assert_not_called()


@pytest.mark.parametrize("car_type,payment", [("meter", "online"), ("charter", "online"), ("meter", "cash")])
def test_api_flow_bill_once_cash_confirmation_only_for_cash(flow, car_type, payment):
    flow.args.car_type = car_type
    flow.args.payment = payment
    flow.args.cash_collected = payment == "cash"
    flow.api._get.return_value = service_order()
    flow.run()
    assert flow.last_phase == "unpaid"
    assert flow.bound_order_no == ORDER
    assert not flow.awaiting_new_order
    flow.api.accept_order.assert_called_once_with(ORDER)
    flow.api.confirm_bill.assert_called_once_with(fare=flow.args.fare if car_type == "meter" else None,
                                                  surcharge=flow.args.surcharge if car_type == "meter" else None)
    calls = flow.api._post.call_args_list
    assert [call.args[1]["service_status"] for call in calls] == (["2", "3", "4", "5"] if payment == "cash" else ["2", "3", "4"])
    assert all(call.args[1]["order_no"] == ORDER for call in calls)
    assert calls[-1].args[1]["latitude"] == 22.29
    with pytest.raises(RuntimeError, match="不重复"):
        flow.run()
    assert flow.api.confirm_bill.call_count == 1


def test_dispatch_timeout_never_submits_bill(flow):
    flow.api.wait_for_dispatch.side_effect = RuntimeError("等待派单超时（90秒）")
    with pytest.raises(DriverDispatchTimeout):
        flow.run()
    flow.api.accept_order.assert_not_called()
    flow.api.confirm_bill.assert_not_called()


def test_old_dispatch_is_not_new_order(flow):
    flow.completed_before_run.add(ORDER)
    with pytest.raises(RuntimeError, match="旧订单"):
        flow.run()
    flow.api.accept_order.assert_not_called()


@pytest.mark.parametrize("detail", [{"data": {}}, {"data": {"order": {"order_no": "OTHER"}}}])
def test_bad_service_detail_stops_without_bill(flow, detail):
    flow.api._get.return_value = detail
    with pytest.raises(RuntimeError):
        flow.run()
    flow.api.confirm_bill.assert_not_called()


def test_bill_uncertain_is_not_repeated(flow):
    flow.api._get.return_value = service_order()
    flow.api.confirm_bill.side_effect = requests.Timeout("响应未知")
    with pytest.raises(requests.Timeout):
        flow.run()
    with pytest.raises(RuntimeError):
        flow.run()
    assert flow.api.confirm_bill.call_count == 1


def test_completion_is_read_only_and_waits_for_payment(flow):
    flow.order_no = flow.bound_order_no = ORDER
    flow.awaiting_new_order = False
    flow.last_phase = "unpaid"
    flow.api._get.side_effect = [trip_order(paid=0), trip_order()]
    receipt = flow.wait_completed()
    assert receipt == {"order_no": ORDER, "order_status": 8, "pay_status": 1, "source": module.PATH_TRIP_DETAIL}
    assert flow.last_phase == "complete"
    assert all(call.args[1] == {"order_no": ORDER} for call in flow.api._get.call_args_list)
    flow.api._post.assert_not_called()
    flow.api.confirm_bill.assert_not_called()


@pytest.mark.parametrize("detail", [trip_order(order_no="OTHER"), {"data": {}}, {"data": {"order": {"order_status": 8}}}])
def test_wrong_or_incomplete_payment_evidence_fails(flow, detail):
    flow.order_no = flow.bound_order_no = ORDER
    flow.awaiting_new_order = False
    flow.api._get.return_value = detail
    with pytest.raises(RuntimeError):
        flow.wait_completed()
    assert flow.completion_verification is None
    assert flow.last_phase != "complete"


def test_completion_timeout_does_not_pay_or_resubmit(flow, monkeypatch):
    flow.order_no = flow.bound_order_no = ORDER
    flow.awaiting_new_order = False
    flow.api._get.return_value = trip_order(paid=0)
    flow.args.payment_timeout = 1
    monkeypatch.setattr(module.time, "monotonic", Mock(side_effect=[0, 0, 0, 0.5, 2]))
    with pytest.raises(TimeoutError):
        flow.wait_completed()
    flow.api._post.assert_not_called()
    flow.api.confirm_bill.assert_not_called()


@pytest.mark.parametrize("receipt,accepted", [
    (None, False),
    ({"order_no": "OTHER", "order_status": 8, "pay_status": 1, "source": module.PATH_TRIP_DETAIL}, False),
    ({"order_no": ORDER, "order_status": 8, "pay_status": 0, "source": module.PATH_TRIP_DETAIL}, False),
    ({"order_no": ORDER, "order_status": 8, "pay_status": 1, "source": module.PATH_TRIP_DETAIL}, True),
])
def test_batch_gate_requires_api_completion_receipt(flow, receipt, accepted):
    flow.order_no = flow.bound_order_no = ORDER
    flow.awaiting_new_order = False
    flow.last_phase = "complete"
    flow.completion_verification = receipt
    gate = runner.CompletedOrderGate()
    item = SimpleNamespace(instance=SimpleNamespace(driver_ui=flow, completed_order_no=ORDER), nodeid="offline")
    outcome = Mock(excinfo=None)
    hook = gate.pytest_runtest_call(item)
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(outcome)
    assert bool(gate.completed_orders) is accepted
    assert outcome.force_exception.called is not accepted


@pytest.mark.parametrize("body", [{}, {"code": 20150}, {"code": 20156}, {"code": 23000}, []])
def test_missing_or_failed_business_response_is_not_success(body):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    response = Mock(status_code=200)
    response.json.return_value = body
    with pytest.raises(RuntimeError):
        api._parse_response(response)
    api.session.close()


def test_close_only_releases_resources(flow):
    flow.close()
    flow.api._stop_socket_location.assert_called_once()
    flow.api.session.close.assert_called_once()
    flow.api.go_offline.assert_not_called()
    flow.api._post.assert_not_called()


@pytest.mark.parametrize("override,enabled", [("1", True), ("0", False), ("true", True), ("false", False)])
def test_environment_selects_driver_backend(monkeypatch, override, enabled):
    monkeypatch.setenv("HK_DRIVER_API_ENABLED", override)
    assert driver_api_enabled({"driver_api": {"enabled": not enabled}}) is enabled


@pytest.mark.parametrize("car,payment,channel", [("charter", "alipay", ""), ("charter", "bankcard", ""),
                                                ("meter", "epayment", "alipay"), ("meter", "epayment", "bankcard"),
                                                ("meter", "cash", "")])
def test_five_passenger_ui_scenarios_use_api_without_driver_pages(flow, monkeypatch, car, payment, channel):
    from ui_framework import JRYG_order_flow as orders
    monkeypatch.setitem(orders.SETTINGS, "driver_api", {"enabled": True})
    monkeypatch.setattr(module, "DriverAPI", Mock(return_value=flow.api))
    monkeypatch.setattr(orders, "DriverUIFlow", Mock(side_effect=AssertionError("禁止司机 UI")))
    flow.api.get_serving_order.return_value = {"data": {}}
    flow.api._get.side_effect = lambda uri, *args, **kwargs: (service_order() if uri == module.PATH_SERVICE_DETAIL
                                                           else trip_order() if uri == module.PATH_TRIP_DETAIL
                                                           else {"data": {}})
    instance = TestOrderBase()
    instance.CAR_TYPE, instance.PAYMENT, instance.FINAL_PAYMENT = car, payment, channel
    instance.client = Mock()
    for name in ("_ui_cleanup_ongoing_order", "_ios_configure_addresses", "_ios_select_car_type",
                 "_ios_select_payment", "_ios_back_to_home", "_ios_wait_current_payment",
                 "_ios_complete_payment", "_ios_screenshot"):
        setattr(instance, name, Mock())
    instance._click_call_and_check_login_then_retry = Mock(return_value=True)
    instance._charter_click_call_and_select_payment = Mock(return_value=True)
    instance.test_order_flow()
    assert isinstance(instance.driver_ui, module.DriverAPIFlow)
    assert instance.completed_order_no == ORDER
    assert instance.driver_ui.last_phase == "complete"
    instance._ios_configure_addresses.assert_called_once()
    instance._ios_select_car_type.assert_called_once()
    if car == "meter" and payment == "epayment":
        instance._ios_complete_payment.assert_called_once()
        assert instance.final_payment == channel
    else:
        instance._ios_complete_payment.assert_not_called()
    flow.api.confirm_bill.assert_called_once()
    flow.api._stop_socket_location.assert_called_once()
    flow.api.session.close.assert_called_once()


def test_api_cleanup_runs_after_passenger_failure(flow, monkeypatch):
    from ui_framework import JRYG_order_flow as orders
    monkeypatch.setitem(orders.SETTINGS, "driver_api", {"enabled": True})
    instance = TestOrderBase()
    instance.CAR_TYPE, instance.PAYMENT = "meter", "cash"
    instance.driver_ui = flow
    instance._ios_screenshot = Mock()
    instance._run_order_flow = Mock(side_effect=RuntimeError("乘客 UI 失败"))
    with pytest.raises(RuntimeError, match="乘客 UI 失败"):
        instance.test_order_flow()
    flow.api._stop_socket_location.assert_called_once()
    flow.api.session.close.assert_called_once()


@pytest.mark.parametrize("status", [3, "3"])
def test_auto_dispatched_order_does_not_grab_again(status):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api._dispatched_order_status = status
    api._post = Mock(side_effect=AssertionError("禁止重复接单"))
    api.accept_order(ORDER)
    assert api.order_no == ORDER
    api._post.assert_not_called()
    api.session.close()


@pytest.mark.parametrize("status", [8, "8", None, "bad"])
def test_old_or_invalid_dispatch_status_does_not_accept(status):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api._dispatched_order_status = status
    api._post = Mock()
    with pytest.raises(RuntimeError):
        api.accept_order(ORDER)
    api._post.assert_not_called()
    api.session.close()


def test_completed_status_without_order_number_is_not_evidence(flow):
    flow.order_no = flow.bound_order_no = ORDER
    flow.awaiting_new_order = False
    flow.api._get.return_value = {"data": {"order": {"order_status": 8, "pay_status": 1}}}
    with pytest.raises(RuntimeError, match="订单号缺失"):
        flow.wait_completed()
    assert flow.completion_verification is None


def test_uncertain_http_write_is_sent_only_once():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api.session.close()
    api.session = Mock()
    api.session.post.side_effect = requests.Timeout("响应未知")
    api.token = "offline-test-token"
    with pytest.raises(requests.Timeout):
        api._post(module.PATH_CONFIRM_BILL, {"order_no": ORDER})
    assert api.session.post.call_count == 1


@pytest.mark.parametrize("container", ["top", "order", "list", "data_list"])
@pytest.mark.parametrize("field", ["order_no", "orderNo", "orderCode"])
def test_polling_parses_known_dispatch_containers(container, field):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    order = {field: ORDER, "order_status": "3", "order_service_status": 1}
    data = {"top": order, "order": {"order": order}, "list": {"list": [order]}, "data_list": [order]}[container]
    api._get = Mock(return_value={"data": data})
    assert api.wait_for_dispatch(max_wait=2) == ORDER
    assert api._dispatched_order_status == "3"
    assert api._dispatched_service_status == 1
    api.session.close()


@pytest.mark.parametrize("data", [
    {"list": [{"order_no": ORDER}, {"order_no": "OTHER"}]},
    {"order_no": ORDER, "orderNo": "OTHER"},
    {"order_no": ORDER, "order_status": 3, "order": {"order_no": ORDER, "order_status": 8}},
    {"list": "bad"},
    None,
])
def test_polling_rejects_ambiguous_or_invalid_dispatch(data):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api._get = Mock(return_value={"data": data})
    with pytest.raises(RuntimeError):
        api.wait_for_dispatch(max_wait=2)
    assert api.order_no is None
    api.session.close()


def test_polling_waits_after_empty_response_without_accepting_other_order():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api._get = Mock(side_effect=[{"data": {"list": []}}, {"data": {"order": {"order_no": ORDER}}}])
    assert api.wait_for_dispatch(max_wait=2) == ORDER
    assert api._get.call_count == 2
    api.session.close()


def test_preparation_rejects_existing_order_in_list(flow):
    flow.api.get_serving_order.return_value = {"data": {"list": [{"order_no": ORDER}]}}
    flow.api._get.return_value = {"data": {}}
    with pytest.raises(RuntimeError, match="遗留"):
        flow.ensure_online()
    flow.api.go_online.assert_not_called()
