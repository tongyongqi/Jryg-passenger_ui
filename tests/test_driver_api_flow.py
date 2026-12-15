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
    monkeypatch.setitem(module.SETTINGS, "driver_api", {
        "enabled": True, "start_location": {"name": "test-only", "latitude": 22.31, "longitude": 114.22}})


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
    if enabled:
        # API 模式：传入 args 和预创建的 DriverAPI 实例
        api_factory.assert_called_once()
        call_args, call_kwargs = api_factory.call_args
        assert call_args == (args,)
        assert "api" in call_kwargs
        assert call_kwargs["api"].biz_type == 1
        ui_factory.assert_not_called()
    else:
        ui_factory.assert_called_once_with(args)
        api_factory.assert_not_called()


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
    assert instance.driver_ui.last_phase == "prepared"
    api.go_online.assert_not_called()
    api._socket.confirm_location.assert_not_called()
    instance._resolve_driver_runtime.assert_not_called()


@pytest.mark.parametrize("source", ["serving", "polling"])
def test_existing_order_blocks_online_without_cancellation(flow, source):
    flow.api.get_serving_order.return_value = {"data": {"order_no": ORDER if source == "serving" else ""}}
    flow.api._get.return_value = {"data": {"order_no": ORDER if source == "polling" else ""}}
    with pytest.raises(RuntimeError, match="遗留"):
        flow.prepare()
    flow.api.go_online.assert_not_called()
    flow.api._post.assert_not_called()


def test_missing_location_blocks_dispatch(flow):
    flow.api._socket.confirm_location.return_value = False
    with pytest.raises(RuntimeError, match="定位"):
        flow.run()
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


@pytest.fixture
def completion_clock(monkeypatch):
    clock = SimpleNamespace(value=0.0)

    def advance(seconds):
        clock.value += seconds

    monkeypatch.setattr(module.time, "monotonic", lambda: clock.value)
    monkeypatch.setattr(module.time, "sleep", Mock(side_effect=advance))
    return clock


@pytest.fixture
def payment_flow(flow):
    flow.order_no = flow.bound_order_no = ORDER
    flow.awaiting_new_order = False
    flow.last_phase = "unpaid"
    return flow


def test_completion_timeout_does_not_pay_or_resubmit(payment_flow, completion_clock):
    payment_flow.api._get.return_value = trip_order(paid=0)
    payment_flow.args.payment_timeout = 1
    with pytest.raises(TimeoutError):
        payment_flow.wait_completed()
    payment_flow.api._get.assert_called_once()
    assert payment_flow.api._get.call_args.kwargs["timeout"] == (0.5, 0.5)
    assert completion_clock.value == 1
    payment_flow.api._post.assert_not_called()
    payment_flow.api.confirm_bill.assert_not_called()


@pytest.mark.parametrize("error_type", [requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout,
                                      requests.exceptions.Timeout, requests.exceptions.ConnectionError])
def test_completion_transport_error_retries_same_order_only(payment_flow, completion_clock, error_type, caplog):
    error = error_type("private-token private-URL private-card")
    payment_flow.api._get.side_effect = [error, trip_order()]
    receipt = payment_flow.wait_completed()
    assert receipt == {"order_no": ORDER, "order_status": 8, "pay_status": 1, "source": module.PATH_TRIP_DETAIL}
    assert payment_flow.last_phase == "complete"
    assert completion_clock.value == module.POLLING_INTERVAL
    assert len(payment_flow.api._get.call_args_list) == 2
    for call in payment_flow.api._get.call_args_list:
        assert call.args == (module.PATH_TRIP_DETAIL, {"order_no": ORDER})
        assert call.kwargs["refresh_token"] is False
    payment_flow.api._post.assert_not_called()
    payment_flow.api.confirm_bill.assert_not_called()
    payment_flow.api.login.assert_not_called()
    assert "准备重试GET 1/2" in caplog.text
    assert "private-token" not in caplog.text and "private-card" not in caplog.text
    gate = runner.CompletedOrderGate()
    hook = gate.pytest_runtest_call(SimpleNamespace(
        instance=SimpleNamespace(driver_ui=payment_flow, completed_order_no=ORDER), nodeid="offline-recovered"))
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(Mock(excinfo=None))
    assert [row["order_no"] for row in gate.completed_orders] == [ORDER]


def test_completion_connection_error_from_real_get_is_retryable(payment_flow, completion_clock):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    original_session = api.session
    assert original_session.get_adapter(api.base_url).max_retries.total == 0
    original_session.close()
    api.session = Mock()
    api.token = "offline-token"
    api.login = Mock(side_effect=AssertionError("只读核验不得重新登录"))
    response = Mock(status_code=200, json=Mock(return_value=trip_order()))
    api.session.get.side_effect = [requests.exceptions.ConnectionError("offline-connection"), response]
    payment_flow.api = api
    assert payment_flow.wait_completed()["order_no"] == ORDER
    assert api.session.get.call_count == 2
    assert all(call.kwargs["params"]["order_no"] == ORDER for call in api.session.get.call_args_list)
    api.session.post.assert_not_called()
    api.login.assert_not_called()


def test_completion_network_retry_budget_does_not_reset_on_unpaid_response(payment_flow, completion_clock):
    errors = [requests.exceptions.ReadTimeout("offline-only") for _ in range(3)]
    payment_flow.api._get.side_effect = [errors[0], trip_order(paid=0), errors[1], trip_order(paid=0),
                                       errors[2], trip_order()]
    with pytest.raises(requests.exceptions.ReadTimeout) as failure:
        payment_flow.wait_completed()
    assert failure.value is errors[2]
    assert payment_flow.api._get.call_count == 5
    assert payment_flow.completion_verification is None
    assert payment_flow.last_phase == "unpaid"
    payment_flow.api.confirm_bill.assert_not_called()
    payment_flow.api._post.assert_not_called()


def test_completion_continuous_network_failures_stop_after_two_retries(payment_flow, completion_clock):
    error = requests.exceptions.ReadTimeout("offline-only")
    payment_flow.api._get.side_effect = error
    with pytest.raises(requests.exceptions.ReadTimeout) as failure:
        payment_flow.wait_completed()
    assert failure.value is error
    assert payment_flow.api._get.call_count == 3
    assert completion_clock.value == 2 * module.POLLING_INTERVAL
    assert payment_flow.completion_verification is None and payment_flow.last_phase == "unpaid"
    payment_flow.api.login.assert_not_called()
    payment_flow.api._post.assert_not_called()


@pytest.mark.parametrize("error", [module.DriverBusinessError(10301, "offline-invalid-token"),
                                 RuntimeError("offline-business"), requests.exceptions.ProxyError("offline-proxy"),
                                 requests.exceptions.SSLError("offline-certificate"), requests.exceptions.HTTPError("offline-HTTP"),
                                 requests.exceptions.ChunkedEncodingError("offline-response"), ValueError("offline-JSON")])
def test_completion_non_retryable_errors_fail_immediately(payment_flow, completion_clock, error):
    payment_flow.api._get.side_effect = [error, trip_order()]
    with pytest.raises(type(error)) as failure:
        payment_flow.wait_completed()
    assert failure.value is error
    assert payment_flow.api._get.call_count == 1
    assert payment_flow.completion_verification is None
    assert completion_clock.value == 0
    payment_flow.api.login.assert_not_called()
    payment_flow.api._post.assert_not_called()


@pytest.mark.parametrize("error_type", [requests.exceptions.SSLError, requests.exceptions.ProxyError])
def test_completion_wrapped_tls_or_proxy_error_is_not_retryable(payment_flow, completion_clock, error_type):
    error = RuntimeError("offline-wrapper")
    error.__cause__ = error_type("offline-transport")
    payment_flow.api._get.side_effect = [error, trip_order()]
    with pytest.raises(RuntimeError) as failure:
        payment_flow.wait_completed()
    assert failure.value is error and payment_flow.api._get.call_count == 1
    assert payment_flow.completion_verification is None


def test_completion_unrelated_exception_context_is_not_retryable(payment_flow, completion_clock):
    error = RuntimeError("offline-business")
    error.__context__ = requests.exceptions.ConnectionError("unrelated-prior-error")
    payment_flow.api._get.side_effect = [error, trip_order()]
    with pytest.raises(RuntimeError) as failure:
        payment_flow.wait_completed()
    assert failure.value is error and payment_flow.api._get.call_count == 1


@pytest.mark.parametrize("detail", [trip_order(order_no="OTHER"), {"data": {}},
                                  {"data": {"order": {"order_status": 8}}}])
def test_completion_retry_does_not_bypass_wrong_or_incomplete_evidence(payment_flow, completion_clock, detail):
    payment_flow.api._get.side_effect = [requests.exceptions.ReadTimeout("offline-only"), detail, trip_order()]
    with pytest.raises(RuntimeError):
        payment_flow.wait_completed()
    assert payment_flow.api._get.call_count == 2
    assert payment_flow.completion_verification is None and payment_flow.last_phase == "unpaid"


@pytest.mark.parametrize("returns_paid", [False, True])
def test_completion_total_deadline_does_not_extend_for_slow_query(payment_flow, completion_clock, returns_paid):
    payment_flow.args.payment_timeout = 1

    def read(*args, **kwargs):
        assert kwargs["timeout"] == (0.5, 0.5)
        completion_clock.value = 1
        if returns_paid:
            return trip_order()
        raise requests.exceptions.ReadTimeout("offline-only")

    payment_flow.api._get.side_effect = read
    with pytest.raises(TimeoutError):
        payment_flow.wait_completed()
    assert payment_flow.api._get.call_count == 1
    assert payment_flow.completion_verification is None and payment_flow.last_phase == "unpaid"
    payment_flow.api._post.assert_not_called()


def test_completion_retry_uses_remaining_timeout_budget(payment_flow, completion_clock):
    payment_flow.args.payment_timeout = 17

    def first_read(*args, **kwargs):
        assert kwargs["timeout"] == (8.5, 8.5)
        completion_clock.value = 13
        raise requests.exceptions.ReadTimeout("offline-only")

    calls = 0

    def read(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return first_read(*args, **kwargs)
        assert kwargs["timeout"] == (1.0, 1.0)  # 首次耗时13秒 + 轮询间隔2秒，剩余2秒。
        return trip_order()

    payment_flow.api._get.side_effect = read
    assert payment_flow.wait_completed()["order_no"] == ORDER
    assert completion_clock.value == 15 and calls == 2


@pytest.mark.parametrize("when", ["retry", "response"])
def test_completion_binding_change_never_queries_or_accepts_other_order(payment_flow, completion_clock, when):
    def change_binding():
        payment_flow.order_no = payment_flow.bound_order_no = "OTHER"

    def read(*args, **kwargs):
        change_binding()
        if when == "retry":
            raise requests.exceptions.ReadTimeout("offline-only")
        return trip_order()

    payment_flow.api._get.side_effect = read
    with pytest.raises(RuntimeError, match="绑定发生变化"):
        payment_flow.wait_completed()
    assert payment_flow.api._get.call_count == 1
    assert payment_flow.api._get.call_args.args[1] == {"order_no": ORDER}
    assert payment_flow.completion_verification is None


def test_completion_real_get_token_expired_never_logs_in_or_retries(payment_flow, completion_clock):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api.session.close()
    api.session = Mock()
    api.session.get.return_value = Mock(status_code=200, json=Mock(return_value={"code": 10301, "message": "offline"}))
    api.login = Mock(side_effect=AssertionError("只读核验不得重新登录"))
    payment_flow.api = api
    with pytest.raises(module.DriverBusinessError):
        payment_flow.wait_completed()
    api.session.get.assert_called_once()
    api.session.post.assert_not_called()
    api.login.assert_not_called()
    assert payment_flow.completion_verification is None


@pytest.mark.parametrize("status,paid", [("8", 1), (8, "1"), (8.0, 1), (8, 1.0), (8, True), (True, 1), (8, None)])
def test_completion_requires_original_integer_statuses(payment_flow, completion_clock, status, paid):
    payment_flow.api._get.return_value = trip_order(status=status, paid=paid)
    with pytest.raises(RuntimeError, match="原始整数"):
        payment_flow.wait_completed()
    assert payment_flow.completion_verification is None
    assert payment_flow.last_phase == "unpaid"
    payment_flow.api._get.assert_called_once()
    payment_flow.api._post.assert_not_called()


@pytest.mark.parametrize("receipt,accepted", [
    (None, False),
    ({"order_no": ORDER, "order_status": 8.0, "pay_status": 1, "source": module.PATH_TRIP_DETAIL}, False),
    ({"order_no": ORDER, "order_status": 8, "pay_status": True, "source": module.PATH_TRIP_DETAIL}, False),
    ({"order_no": ORDER, "order_status": "8", "pay_status": "1", "source": module.PATH_TRIP_DETAIL}, False),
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


@pytest.mark.parametrize("field", ["message", "msg"])
def test_business_failure_preserves_sanitized_message_without_response_secrets(field):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test-mobile", code="test-code")
    api.token = "private-token"
    response = Mock(status_code=200)
    response.json.return_value = {"code": 23101, field: "參數解析失敗 private-token test-mobile test-code",
                                 "data": {"access_token": "private-data-token"}}
    with pytest.raises(RuntimeError, match="code=23101.*參數解析失敗") as failure:
        api._parse_response(response)
    assert failure.value.code == 23101
    assert all(secret not in str(failure.value) for secret in
               ("private-token", "private-data-token", "test-mobile", "test-code"))
    api.session.close()


def test_non_auth_failure_message_containing_auth_code_does_not_retry():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api.token = "offline-token"
    api.login = Mock(side_effect=AssertionError("禁止重新登录"))
    response = Mock(status_code=200)
    response.json.return_value = {"code": 23101, "message": "參數解析失敗，参考编号10301"}
    action = Mock(side_effect=lambda: api._parse_response(response))
    with pytest.raises(RuntimeError, match="code=23101"):
        api._with_token_retry(action)
    action.assert_called_once()
    api.login.assert_not_called()
    api.session.close()


def test_actual_auth_code_retries_once():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api.token = "offline-token"
    api.login = Mock()
    expired = Mock(status_code=200)
    expired.json.return_value = {"code": 10301, "message": "token失效"}
    responses = iter([expired, expired])
    action = Mock(side_effect=lambda: api._parse_response(next(responses)))
    with pytest.raises(RuntimeError, match="code=10301"):
        api._with_token_retry(action)
    assert action.call_count == 2
    api.login.assert_called_once()
    api.session.close()


@pytest.mark.parametrize("driver_id", [0, "0", None, False, -1, "bad", "", 1.5])
def test_invalid_login_driver_blocks_before_passenger_payment_or_online(driver_id):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test-code")
    api._post = Mock(side_effect=[{"code": 10000}, {"code": 10000, "data": {
        "logic_type": 2, "sign_info": {"access_token": "private-login-token"},
        "driver_info": {"driver_id": driver_id, "car_type": "", "driver_validate": ""}}}])
    api._get = Mock(side_effect=AssertionError("无有效司机不得继续查订单"))
    api.go_online = Mock(side_effect=AssertionError("禁止出车"))
    args = parser(wda_url="").parse_args([])
    driver = module.DriverAPIFlow(args, api=api)
    instance = TestOrderBase()
    instance.CAR_TYPE, instance.PAYMENT, instance.FINAL_PAYMENT = "charter", "alipay", ""
    instance._create_driver_flow = Mock(return_value=driver)
    for name in ("_ui_cleanup_ongoing_order", "_ios_configure_addresses", "_ios_select_car_type",
                 "_ios_screenshot", "_charter_click_call_and_select_payment", "_ios_complete_payment"):
        setattr(instance, name, Mock())
    with pytest.raises(RuntimeError, match="未返回有效司机.*支付或下单") as failure:
        instance.test_order_flow()
    assert "private-login-token" not in str(failure.value)
    assert api.token is None and not driver._prepared
    assert instance.retry_safe is False
    api._get.assert_not_called()
    api.go_online.assert_not_called()
    instance._ui_cleanup_ongoing_order.assert_not_called()
    instance._ios_configure_addresses.assert_not_called()
    instance._charter_click_call_and_select_payment.assert_not_called()
    instance._ios_complete_payment.assert_not_called()
    api.session.close()


@pytest.mark.parametrize("driver_id", [1002, "1002"])
def test_valid_login_keeps_token_without_outcar(driver_id):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test-code")
    api._post = Mock(side_effect=[{"code": 10000}, {"code": 10000, "data": {
        "sign_info": {"access_token": "offline-token"}, "driver_info": {"driver_id": driver_id}}}])
    api.go_online = Mock()
    assert api.login() == "offline-token"
    assert api.token == "offline-token" and api.driver_id == 1002
    api.go_online.assert_not_called()
    assert [call.args[0] for call in api._post.call_args_list] == [module.PATH_SEND_CODE, module.PATH_SMS_CODE_LOGIN]
    api.session.close()


def valid_sms_login_response():
    return {"code": 10000, "data": {"sign_info": {"access_token": "offline-new-token"},
                                     "driver_info": {"driver_id": 6684}}}


@pytest.fixture
def login_transport_api():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test-mobile", code="test-code")
    api.token, api.driver_id = "offline-old-token", 6684
    api.session.post = Mock()
    api._refresh_http_connections = Mock()
    api.go_online = Mock()
    yield api
    api.session.close()


def login_transport_error(kind):
    from urllib3.exceptions import MaxRetryError
    secret = "test-mobile test-code private-token http://user:private-password@proxy.invalid"
    new_connection = module.NewConnectionError(None, secret)
    failures = {
        "connect_timeout": requests.exceptions.ConnectTimeout(secret),
        "new_connection": requests.exceptions.ConnectionError(MaxRetryError(None, "/login", new_connection)),
        "reset": requests.exceptions.ConnectionError(module.ProtocolError(
            secret, ConnectionResetError(54, secret))),
        "read_timeout": requests.exceptions.ReadTimeout(secret),
        "ambiguous_connection": requests.exceptions.ConnectionError(secret),
        "proxy": requests.exceptions.ProxyError(new_connection),
        "ssl": requests.exceptions.SSLError(new_connection),
        "truncated": requests.exceptions.ChunkedEncodingError(secret),
    }
    return failures[kind]


def successful_login_transport_responses():
    return [Mock(status_code=200, json=Mock(return_value={"code": 10000})),
            Mock(status_code=200, json=Mock(return_value=valid_sms_login_response()))]


@pytest.mark.parametrize("kind", ["connect_timeout", "new_connection"])
@pytest.mark.parametrize("during_login", [False, True])
def test_login_retries_only_unsent_connection_failures(login_transport_api, kind, during_login):
    api = login_transport_api
    responses = successful_login_transport_responses()
    responses.insert(1 if during_login else 0, login_transport_error(kind))
    api.session.post.side_effect = responses
    assert api.login() == "offline-new-token"
    paths = [call.args[0].replace(api.base_url, "") for call in api.session.post.call_args_list]
    assert paths == ([module.PATH_SEND_CODE, module.PATH_SMS_CODE_LOGIN, module.PATH_SMS_CODE_LOGIN]
                     if during_login else [module.PATH_SEND_CODE, module.PATH_SEND_CODE, module.PATH_SMS_CODE_LOGIN])
    assert all(call.kwargs["headers"]["Connection"] == "close" for call in api.session.post.call_args_list)
    assert all(call.kwargs["allow_redirects"] is False for call in api.session.post.call_args_list)
    assert all("Cookie" not in call.kwargs["headers"] for call in api.session.post.call_args_list)
    assert api._refresh_http_connections.call_count == 2
    module.time.sleep.assert_called_once_with(1)
    api.go_online.assert_not_called()


@pytest.mark.parametrize("kind", ["connect_timeout", "new_connection"])
@pytest.mark.parametrize("during_login", [False, True])
def test_login_connection_retry_stops_after_second_failure(login_transport_api, kind, during_login):
    api = login_transport_api
    errors = [login_transport_error(kind), login_transport_error(kind)]
    api.session.post.side_effect = (successful_login_transport_responses()[:1] if during_login else []) + errors
    with pytest.raises(RuntimeError, match="请求尚未发送.*停止"):
        api.login()
    assert api.session.post.call_count == (3 if during_login else 2)
    assert api.token is None and api.driver_id is None
    api.go_online.assert_not_called()


@pytest.mark.parametrize("kind", ["reset", "read_timeout", "ambiguous_connection", "proxy", "ssl", "truncated"])
@pytest.mark.parametrize("during_login", [False, True])
def test_login_unknown_result_is_not_replayed_and_diagnostics_are_safe(login_transport_api, kind, during_login):
    import traceback
    api = login_transport_api
    api.session.post.side_effect = ((successful_login_transport_responses()[:1] if during_login else [])
                                    + [login_transport_error(kind)])
    with pytest.raises(RuntimeError, match="执行结果未知.*不自动重发.*停止") as failure:
        api.login()
    diagnostic = "".join(traceback.TracebackException.from_exception(failure.value).format())
    assert all(secret not in diagnostic for secret in
               ("test-mobile", "test-code", "private-token", "private-password"))
    if kind == "reset":
        assert "ConnectionResetError(errno=54)" in str(failure.value)
    assert api.session.post.call_count == (2 if during_login else 1)
    api._refresh_http_connections.assert_called_once_with(purpose="登录")
    assert api.token is None and api.driver_id is None
    api.go_online.assert_not_called()


@pytest.mark.parametrize("status,code", [(302, 10000), (307, 10000), (429, 10000), (503, 10000),
                                      (200, 23018), (200, 10301)])
def test_login_server_rejection_is_not_network_retried(login_transport_api, status, code):
    api = login_transport_api
    api.session.post.return_value = Mock(status_code=status, json=Mock(return_value={
        "code": code, "message": "發送過於頻繁"}))
    with pytest.raises(RuntimeError):
        api.login()
    api.session.post.assert_called_once()
    assert api.token is None and api.driver_id is None


@pytest.mark.parametrize("uri", [module.PATH_HANDLE_WORK_STATUS, module.PATH_ORDER_GRAB,
                                 module.PATH_SERVICE_CHANGE, module.PATH_CONFIRM_BILL])
def test_login_network_recovery_cannot_replay_business_requests(login_transport_api, uri):
    with pytest.raises(ValueError, match="仅允许"):
        login_transport_api._login_request(uri, {})
    login_transport_api.session.post.assert_not_called()


@pytest.mark.parametrize("error", [RuntimeError("Connection reset by peer"),
                                 requests.exceptions.ReadTimeout("offline"),
                                 module.DriverBusinessError(23018, "發送過於頻繁"),
                                 module.DriverBusinessError(10301, "未授权")])
def test_failed_sms_send_never_uses_expired_code_or_old_token(error):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test-code")
    api.token, api.driver_id = "offline-old-token", 6684
    api._post = Mock(side_effect=error)
    with pytest.raises((RuntimeError, requests.exceptions.Timeout)):
        api.login()
    api._post.assert_called_once()
    assert api._post.call_args.args[0] == module.PATH_SEND_CODE
    assert api.token is None and api.driver_id is None
    api.session.close()


def test_expired_sms_resends_once_with_no_order_operations():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test-code")
    api._refresh_http_connections = Mock()
    api._post = Mock(side_effect=[{"code": 10000}, module.DriverBusinessError(23017, "驗證碼已過期，重新發送"),
                                 {"code": 10000}, valid_sms_login_response()])
    assert api.login() == "offline-new-token"
    assert [call.args[0] for call in api._post.call_args_list] == [
        module.PATH_SEND_CODE, module.PATH_SMS_CODE_LOGIN, module.PATH_SEND_CODE, module.PATH_SMS_CODE_LOGIN]
    assert api._refresh_http_connections.call_count == 2
    assert api.driver_id == 6684
    api.session.close()


@pytest.mark.parametrize("failure", [module.DriverBusinessError(23017, "驗證碼已過期，重新發送"),
                                   module.DriverBusinessError(23018, "验证码错误")])
def test_sms_login_recovery_is_bounded_and_nonexpiry_never_resends(failure):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test-code")
    api._post = Mock(side_effect=[{"code": 10000}, failure, {"code": 10000}, failure])
    with pytest.raises(module.DriverBusinessError) as caught:
        api.login()
    assert caught.value.code == failure.code
    assert api._post.call_count == (4 if failure.code == 23017 else 2)
    assert api.token is None and api.driver_id is None
    api.session.close()


def test_sms_resend_failure_stops_without_second_login():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test-code")
    api._post = Mock(side_effect=[{"code": 10000}, module.DriverBusinessError(23017, "驗證碼已過期"),
                                 module.DriverBusinessError(23018, "發送過於頻繁")])
    with pytest.raises(module.DriverBusinessError, match="code=23018"):
        api.login()
    assert [call.args[0] for call in api._post.call_args_list] == [
        module.PATH_SEND_CODE, module.PATH_SMS_CODE_LOGIN, module.PATH_SEND_CODE]
    api.session.close()


def test_login_send_failure_blocks_before_passenger_actions():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test-code")
    api._post = Mock(side_effect=RuntimeError("Connection reset by peer"))
    api._get = Mock()
    driver = module.DriverAPIFlow(parser(wda_url="").parse_args([]), api=api)
    instance = TestOrderBase()
    instance.CAR_TYPE, instance.PAYMENT, instance.FINAL_PAYMENT = "charter", "bankcard", ""
    instance._create_driver_flow = Mock(return_value=driver)
    instance._ios_screenshot = Mock()
    instance._ui_cleanup_ongoing_order = Mock()
    instance._charter_click_call_and_select_payment = Mock()
    with pytest.raises(RuntimeError, match="验证码发送未确认成功"):
        instance.test_order_flow()
    instance._ui_cleanup_ongoing_order.assert_not_called()
    instance._charter_click_call_and_select_payment.assert_not_called()
    api._get.assert_not_called()
    api._post.assert_called_once()
    assert instance.retry_safe is False
    api.session.close()


def outcar_response(car_id=5586, biz_type=1):
    return {"code": 10000, "data": {"exception": False, "exception_list": [],
                                  "car_info": {"car_id": car_id, "biz_type": biz_type}}}


def outcar_selection(cars=None):
    return {"code": 10000, "data": {"exception": True, "exception_list": [{
        "type": 100, "title": "請選擇出車車輛", "car_list": [
            {"biz_type": 2, "cars": [{"car_id": 5587, "default_outcar": True}]},
            {"biz_type": 1, "cars": cars if cars is not None else [
                {"car_id": 5586, "default_outcar": True}]}]}], "car_info": {"car_id": 0}}}


@pytest.fixture
def online_api():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api.token = "offline-token"
    api._post = Mock(return_value=outcar_response())
    api._get = Mock(return_value={"code": 10000, "data": {"is_online": 2}})
    api._start_socket_location = Mock()
    yield api
    api.session.close()


@pytest.mark.parametrize("cars,selected", [
    (None, 5586), ([{"car_id": 5586}], 5586),
    ([{"car_id": 7, "default_outcar": False}, {"car_id": 8, "default_outcar": True}], 8),
    ([{"car_id": "5586", "default_outcar": True}], 5586),
])
def test_outcar_vehicle_prompt_selects_only_unique_taxi_once(online_api, cars, selected):
    success = outcar_response(selected)
    online_api._post.side_effect = [outcar_selection(cars), success]
    assert online_api.go_online() == success
    assert online_api._post.call_count == 2
    requests_sent = [call.args[1] for call in online_api._post.call_args_list]
    assert requests_sent[0]["car_id"] == "0"
    assert requests_sent[1] == dict(requests_sent[0], car_id=str(selected))
    assert requests_sent[1]["status"] == module.HANDLE_ONLINE
    assert (requests_sent[1]["lat"], requests_sent[1]["lng"]) == (22.31, 114.22)
    online_api._get.assert_called_once_with(module.PATH_OUT_CAR_STATUS)
    online_api._start_socket_location.assert_called_once()


@pytest.mark.parametrize("preferred_car_id,cars,selected", [
    (5587, [{"car_id": 5587, "default_outcar": True}], 5587),
    (0, [{"car_id": 5587, "default_outcar": True}], 5587),
])
def test_outcar_vehicle_prompt_selects_ride_hailing_car(online_api, preferred_car_id, cars, selected):
    """biz_type=2 时从网约车分组选择车辆，忽略出租车分组。"""
    online_api.biz_type = 2
    online_api.car_id = preferred_car_id
    success = outcar_response(selected, biz_type=2)
    online_api._post.side_effect = [outcar_selection(cars), success]
    assert online_api.go_online() == success
    assert online_api._post.call_count == 2
    requests_sent = [call.args[1] for call in online_api._post.call_args_list]
    assert requests_sent[0]["car_id"] == str(preferred_car_id)
    assert requests_sent[1] == dict(requests_sent[0], car_id=str(selected))
    online_api._get.assert_called_once_with(module.PATH_OUT_CAR_STATUS)
    online_api._start_socket_location.assert_called_once()


def test_outcar_vehicle_prompt_rejects_missing_ride_hailing_group(online_api):
    """biz_type=2 但服务端只返回出租车分组时，拒绝出车。"""
    online_api.biz_type = 2
    online_api.car_id = 5587
    # 构造只有出租车分组的出车响应（没有 biz_type=2 分组）
    taxi_only_response = {
        "code": 10000,
        "data": {"exception": True,
                 "exception_list": [{"type": 100, "car_list": [
                     {"biz_type": 1, "cars": [{"car_id": 5586, "default_outcar": True}]}]}],
                 "car_info": {"car_id": 0}}}
    online_api._post.return_value = taxi_only_response
    with pytest.raises(RuntimeError, match="网约车"):
        online_api.go_online()
    online_api._post.assert_called_once()
    online_api._get.assert_not_called()
    online_api._start_socket_location.assert_not_called()


def test_driver_api_init_rejects_invalid_biz_type():
    with pytest.raises(ValueError, match="biz_type"):
        module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test", biz_type=3)


def test_driver_api_init_defaults_biz_type_to_taxi():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    assert api.biz_type == 1
    assert api.car_id == 0
    api.session.close()


def test_outcar_direct_success_needs_online_readback_before_socket(online_api):
    events = []
    online_api._get.side_effect = lambda *a, **k: events.append("read_status") or {
        "code": 10000, "data": {"is_online": 2}}
    online_api._start_socket_location.side_effect = lambda: events.append("socket")
    online_api.go_online()
    assert events == ["read_status", "socket"]
    online_api._post.assert_called_once()


@pytest.mark.parametrize("cars", [[], [{"car_id": 0}], [{"car_id": True}], [{"car_id": "bad"}],
                                 [{"car_id": 1}, {"car_id": 2}],
                                 [{"car_id": 1, "default_outcar": True}, {"car_id": 2, "default_outcar": True}],
                                 [{"car_id": 1}, {"car_id": 1}]])
def test_invalid_or_ambiguous_taxis_never_confirm_or_start_socket(online_api, cars):
    online_api._post.return_value = outcar_selection(cars)
    with pytest.raises(RuntimeError):
        online_api.go_online()
    online_api._post.assert_called_once()
    online_api._get.assert_not_called()
    online_api._start_socket_location.assert_not_called()


@pytest.mark.parametrize("response", [
    {}, {"code": 10000}, {"code": 10000, "data": {}}, outcar_response(0), outcar_response(5587, 2),
    {"code": 10000, "data": {"exception": "false", "car_info": {"car_id": 5586, "biz_type": 1}}},
    {"code": 10000, "data": {"exception": True, "exception_list": [{"type": 200}]}},
])
def test_unconfirmed_outcar_response_never_starts_socket(online_api, response):
    online_api._post.return_value = response
    with pytest.raises(RuntimeError):
        online_api.go_online()
    online_api._post.assert_called_once()
    online_api._start_socket_location.assert_not_called()


@pytest.mark.parametrize("final", [outcar_selection(), outcar_response(999),
                                 outcar_response(5587, 2), {"code": 23101, "message": "參數解析失敗"}])
def test_second_outcar_response_not_confirmed_never_repeats(online_api, final):
    online_api._post.side_effect = [outcar_selection(), final]
    with pytest.raises(RuntimeError):
        online_api.go_online()
    assert online_api._post.call_count == 2
    online_api._get.assert_not_called()
    online_api._start_socket_location.assert_not_called()


@pytest.mark.parametrize("response", [{}, {"code": 10000, "data": {}},
                                     {"code": 10000, "data": {"is_online": 0}},
                                     {"code": 10000, "data": {"is_online": 1}},
                                     {"code": 10000, "data": {"is_online": True}},
                                     {"code": 10000, "data": {"is_online": "1"}},
                                     {"code": 10000, "data": {"is_online": "2"}},
                                     {"code": 10000, "data": {"is_online": 2.0}},
                                     {"code": 23101, "data": {"is_online": 2}}])
def test_outcar_readback_not_online_never_dispatches_or_repeats(online_api, response):
    online_api._get.return_value = response
    with pytest.raises(RuntimeError):
        online_api.go_online()
    online_api._post.assert_called_once()
    online_api._get.assert_called_once()
    online_api._start_socket_location.assert_not_called()


def test_outcar_confirmation_network_timeout_is_not_replayed(online_api):
    online_api._post.side_effect = [outcar_selection(), requests.exceptions.ReadTimeout("offline")]
    with pytest.raises(requests.exceptions.ReadTimeout):
        online_api.go_online()
    assert online_api._post.call_count == 2
    online_api._get.assert_not_called()
    online_api._start_socket_location.assert_not_called()


@pytest.fixture
def transport_api():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api.token = "offline-token"
    response = Mock(status_code=200)
    response.json.return_value = outcar_response()
    api.session.post = Mock(return_value=response)
    api._get = Mock(return_value={"code": 10000, "data": {"is_online": 2}})
    api._start_socket_location = Mock()
    yield api
    api.session.close()


def test_outcar_clears_idle_pools_but_preserves_login_and_session(transport_api):
    api = transport_api
    session = api.session
    session.cookies.set("offline-cookie", "test")
    session.proxies["http"] = "http://proxy.invalid"
    session.trust_env = False
    adapter = session.get_adapter(api.base_url)
    adapter.poolmanager.connection_from_url(api.base_url)
    proxy = adapter.proxy_manager_for("http://proxy.invalid")
    proxy.connection_from_url(api.base_url)
    assert len(adapter.poolmanager.pools) == len(proxy.pools) == 1
    response = session.post.return_value
    events = []

    def post(url, **kwargs):
        assert len(adapter.poolmanager.pools) == len(proxy.pools) == 0
        assert api.session is session and api.token == "offline-token"
        assert session.cookies.get("offline-cookie") == "test"
        assert session.proxies == {"http": "http://proxy.invalid"}
        assert session.trust_env is False
        assert kwargs["headers"]["Connection"] == "close"
        assert kwargs["headers"]["Cookie"] == "yg_access_token=offline-token"
        assert kwargs["headers"]["Sign"] == module._generate_sign(kwargs["data"])
        assert kwargs["data"]["car_id"] == "0"
        assert kwargs["data"]["status"] == module.HANDLE_ONLINE
        assert url.endswith(module.PATH_HANDLE_WORK_STATUS)
        events.append("post")
        return response

    session.post.side_effect = post
    api._get.side_effect = lambda *a, **k: events.append("online_readback") or {
        "code": 10000, "data": {"is_online": 2}}
    api._start_socket_location.side_effect = lambda: events.append("socket")
    api.go_online()
    assert events == ["post", "online_readback", "socket"]
    session.post.assert_called_once()
    assert adapter.max_retries.total == 0


@pytest.mark.parametrize("error_type", [requests.exceptions.ConnectionError, requests.exceptions.ReadTimeout,
                                      requests.exceptions.ConnectTimeout])
@pytest.mark.parametrize("after_selection", [False, True])
def test_outcar_transport_failure_is_unknown_without_replay_or_secret_trace(
        transport_api, error_type, after_selection):
    api = transport_api
    api.login = Mock(side_effect=AssertionError("网络错误不得重新登录并重发"))
    error = error_type("Connection reset by peer private-token 10301")
    selection = Mock(status_code=200, json=Mock(return_value=outcar_selection()))
    api.session.post.side_effect = [selection, error] if after_selection else error
    with pytest.raises(RuntimeError, match="执行结果未知.*不自动重发") as failure:
        api.go_online()
    assert isinstance(failure.value, module.DriverRequestOutcomeUnknown)
    assert "private-token" not in str(failure.value)
    assert failure.value.__suppress_context__ is True
    assert api.session.post.call_count == (2 if after_selection else 1)
    assert all(call.kwargs["headers"]["Connection"] == "close" for call in api.session.post.call_args_list)
    api.login.assert_not_called()
    api._get.assert_not_called()
    api._start_socket_location.assert_not_called()


def test_service_post_keeps_normal_connection_policy(transport_api):
    transport_api._post(module.PATH_SERVICE_CHANGE, {"order_no": ORDER, "service_status": 2})
    assert "Connection" not in transport_api.session.post.call_args.kwargs["headers"]
    transport_api.session.post.assert_called_once()


@pytest.mark.parametrize("uri", [module.PATH_SEND_CODE, module.PATH_SMS_CODE_LOGIN])
def test_login_requests_do_not_keep_idle_connections(transport_api, uri):
    transport_api._post(uri, {"mobile": "test"})
    assert transport_api.session.post.call_args.kwargs["headers"]["Connection"] == "close"
    transport_api.session.post.assert_called_once()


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
@pytest.mark.parametrize("network_failures", [0, 1, 2, 3])
def test_five_passenger_ui_scenarios_use_api_without_driver_pages(flow, monkeypatch, car, payment, channel,
                                                                 network_failures, completion_clock):
    from ui_framework import JRYG_order_flow as orders
    monkeypatch.setitem(orders.SETTINGS, "driver_api", {"enabled": True})
    monkeypatch.setattr(module, "DriverAPI", Mock(return_value=flow.api))
    monkeypatch.setattr(orders, "DriverUIFlow", Mock(side_effect=AssertionError("禁止司机 UI")))
    flow.api.get_serving_order.return_value = {"data": {}}
    failures_left = network_failures
    read_error = requests.exceptions.ReadTimeout("offline-only private-query-detail")

    def read_order(uri, *args, **kwargs):
        nonlocal failures_left
        if uri == module.PATH_TRIP_DETAIL:
            if failures_left:
                failures_left -= 1
                raise read_error
            return trip_order()
        return service_order() if uri == module.PATH_SERVICE_DETAIL else {"data": {}}

    flow.api._get.side_effect = read_order
    instance = TestOrderBase()
    instance.CAR_TYPE, instance.PAYMENT, instance.FINAL_PAYMENT = car, payment, channel
    instance.client = Mock()
    for name in ("_ui_cleanup_ongoing_order", "_ios_configure_addresses", "_ios_select_car_type",
                 "_ios_select_payment", "_ios_back_to_home", "_ios_wait_current_payment",
                 "_ios_complete_payment", "_ios_screenshot", "_ios_view_driver_info"):
        setattr(instance, name, Mock())
    instance._click_call_and_check_login_then_retry = Mock(return_value=True)
    instance._charter_click_call_and_select_payment = Mock(return_value=True)
    if network_failures <= module.COMPLETION_READ_RETRIES:
        instance.test_order_flow()
        assert instance.completed_order_no == ORDER
        assert instance.driver_ui.last_phase == "complete"
        assert instance.driver_ui.completion_verification["order_no"] == ORDER
    else:
        with pytest.raises(requests.exceptions.ReadTimeout) as failure:
            instance.test_order_flow()
        assert failure.value is read_error
        assert instance.completed_order_no is None
        assert instance.driver_ui.completion_verification is None
        assert instance.driver_ui.last_phase == "unpaid"
        assert instance.order_resolution["resolution"] == "completed_paid"
    assert isinstance(instance.driver_ui, module.DriverAPIFlow)
    queries = [call for call in flow.api._get.call_args_list if call.args[0] == module.PATH_TRIP_DETAIL]
    assert len(queries) == network_failures + 1  # 耗尽后包含一次诊断，但不把诊断当成功。
    assert all(call.args[1] == {"order_no": ORDER} and call.kwargs["refresh_token"] is False for call in queries)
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


def test_completed_status_without_order_number_uses_bound_query(flow):
    flow.order_no = flow.bound_order_no = ORDER
    flow.awaiting_new_order = False
    flow.api._get.return_value = {"data": {"order": {"order_status": 8, "pay_status": 1}}}
    assert flow.wait_completed()["order_no"] == ORDER
    assert flow.last_phase == "complete"
    assert flow.api._get.call_args.args[1] == {"order_no": ORDER}
    flow.api._post.assert_not_called()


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
        flow.prepare()
    flow.api.go_online.assert_not_called()


def test_successful_polling_without_data_is_empty_before_online(flow):
    flow.api._get.return_value = {"code": 10000, "message": ""}
    assert flow.prepare() is False
    flow.api.go_online.assert_not_called()
    assert flow.last_phase == "prepared"
    flow.api.accept_order.assert_not_called()
    flow.api.confirm_bill.assert_not_called()


def test_polling_without_data_continues_until_real_order():
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api._get = Mock(side_effect=[{"code": 10000, "message": ""},
                                {"code": 10000, "data": {"order": {"order_no": ORDER}}}])
    assert api.wait_for_dispatch(max_wait=2) == ORDER
    assert api._get.call_count == 2
    api.session.close()


def test_empty_polling_cannot_override_existing_serving_order(flow):
    flow.api.get_serving_order.return_value = {"code": 10000, "data": {"order_no": ORDER}}
    flow.api._get.return_value = {"code": 10000, "message": ""}
    with pytest.raises(RuntimeError, match="遗留"):
        flow.prepare()
    flow.api.go_online.assert_not_called()


def test_serving_order_missing_data_still_blocks_online(flow):
    flow.api.get_serving_order.return_value = {"code": 10000, "message": ""}
    flow.api._get.return_value = {"code": 10000, "message": ""}
    with pytest.raises(RuntimeError, match="缺少 data"):
        flow.prepare()
    flow.api.go_online.assert_not_called()


@pytest.mark.parametrize("response", [{}, {"message": ""}, {"code": 21302, "message": ""},
                                     {"code": 10000, "message": "", "order_no": ORDER},
                                     {"code": 10000, "message": "unexpected"},
                                     {"code": 10000, "message": "", "data": None}])
def test_unknown_or_failed_empty_polling_cannot_mean_no_order(response):
    with pytest.raises(RuntimeError):
        module._dispatch_orders(response, allow_empty=True)


def test_empty_polling_times_out_without_acceptance(monkeypatch):
    api = module.DriverAPI(base_url="http://example.invalid", mobile="test", code="test")
    api._get = Mock(return_value={"code": 10000, "message": ""})
    monkeypatch.setattr(module.time, "monotonic", Mock(side_effect=[0, 0, 0, 0.5, 2]))
    with pytest.raises(RuntimeError, match="等待派单超时"):
        api.wait_for_dispatch(max_wait=1)
    assert api.order_no is None
    api.session.close()
