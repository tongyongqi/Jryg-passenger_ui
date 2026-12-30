"""离线回归：派单关联、旧单门禁和司机业务写请求不重放。"""

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import xml.etree.ElementTree as ET
from unittest.mock import Mock

import pytest
import requests

from passenger_android_core import JRYG_alipay_visual as visual
from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.driver_api import JRYG_driver_api_flow as driver
from passenger_android_core.main_flow.order import AndroidOrderBase


ORDER = "26A1B23C4D56"
OTHER = "26A1B23C4D57"
BUNDLE = E.PASSENGER_BUNDLE_ID


@pytest.fixture(autouse=True)
def _no_live_io(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("离线用例不得访问 HTTP、ADB 或启动其他进程")

    monkeypatch.setattr(requests.Session, "request", blocked)
    monkeypatch.setattr(subprocess, "run", blocked)


@pytest.fixture
def api():
    flow = driver.DriverApiFlow(base_url="https://driver.example.invalid", car_id=17)
    flow.driver_id = "42"
    # 原生 Socket 与 HTTP 都只用替身；不启动设备或连接网关。
    flow._socket = Mock()
    flow._socket.wait_until_ready.return_value = True
    flow._socket.readiness_status.return_value = _socket_state()
    yield flow
    flow.close()


@pytest.fixture
def flow():
    result = AndroidOrderBase()
    result.android_settings = {"order_validation": {"dispatch_timeout": 2, "state_timeout": 2}}
    result.CAR_TYPE = "meter"
    result.PAYMENT = "cash"
    result.client = Mock()
    result._driver_use_ui = Mock(return_value=False)
    return result


def test_vivo_current_page_ignores_payment_history(flow):
    from passenger_android_core.JRYG_alipay_result import read_page_result

    package = "com.vivo.browser"
    base = "https://psp.ac.alipay.com/page/simulation-wallet/acwallet/"
    current = base + "alipayconnectcode.html?code=current&pspName=ALIPAY_HK&loadMode=2"
    history = base + "paymentResult.html?code=other&pspName=ALIPAY_HK&type=SUCCESS"
    header = ET.Element("node", {"package": package, "resource-id": package + ":id/search_header_flutter"})
    card = ET.SubElement(header, "node", {"package": package, "content-desc": "simulation-wallet\n" + current})
    ET.SubElement(header, "node", {"package": package, "content-desc": history})
    driver = flow.client.driver
    driver.current_package = package
    driver.page_source = ET.tostring(header, encoding="unicode")
    flow.client.return_value.find_elements.return_value = [Mock()]
    flow._wait = lambda probe, *args, **kwargs: probe()
    assert flow._read_alipay_sandbox_url(package) == current
    assert read_page_result(flow.client, ["loading..."], deadline=0) == ("unknown", "none")
    header.remove(card)
    ET.SubElement(header, "node", {"package": package, "content-desc": current})
    driver.page_source = ET.tostring(header, encoding="unicode")
    assert flow._read_alipay_sandbox_url(package) is None


@pytest.mark.parametrize("payment", ["alipay", "bankcard"])
def test_prepaid_retries_only_explicit_message_three_times(flow, payment):
    flow.CAR_TYPE, flow.PAYMENT = "online", payment
    flow.android_settings["driver_api"] = {"base_url": "http://driver-test.sunlightmobility.hk"}
    flow.client.driver.current_package = BUNDLE
    for action in ("_android_dismiss_network_error", "_android_click_confirm_call", "_android_select_payment",
                   "_android_click_confirm_pay", "_android_screenshot", "_android_restart_passenger_for_payment",
                   "_android_launch_setup_and_addresses", "_android_select_car_type", "_passenger_root"):
        setattr(flow, action, Mock())
    flow._wait = lambda probe, *args, **kwargs: probe()
    flow._passenger_home_without_order = Mock(return_value=True)
    flow._android_is_login_page = Mock(return_value=False)
    flow._android_wait_order_result = Mock(return_value="cashier")
    flow._android_get_all_texts = Mock(return_value=["我們仍然無法確認您的付款"])
    flow._android_alipay_same_order_paid = Mock(return_value=False)
    with pytest.raises(RuntimeError, match="已重试3次"):
        flow._prepaid_click_call_and_select_payment("offline")
    assert flow._android_restart_passenger_for_payment.call_count == 3
    assert flow._android_click_confirm_pay.call_count == 4
    assert flow._prepayment_submission_started
    for text in ("退款中", "银行卡表单未出现", "loading..."):
        flow._android_get_all_texts.return_value = [text]
        assert not flow._can_retry_unconfirmed_prepayment()
    flow._android_get_all_texts.return_value = ["我們仍然無法確認您的付款"]
    flow.CAR_TYPE = "meter"
    assert not flow._can_retry_unconfirmed_prepayment()
    flow.CAR_TYPE = "online"
    flow.android_settings["driver_api"] = {}
    assert not flow._can_retry_unconfirmed_prepayment()


def _socket_state(**overrides):
    state = dict(connected=True, logged_in=True, running=True, workers_alive=True,
                 location_ack_count=2, location_ack_sequence=7, location_age=1,
                 heart_ack_sequence=6, heart_age=3, last_error="TEST_PRIVATE_PAYLOAD")
    return dict(state, **overrides)


def _poll(order_no=ORDER, *, assigned=False):
    return {"code": 10000, "data": {"order_no": order_no, "order_id": 101, "order_type": 1,
                                    "order_status": 3 if assigned else 0,
                                    "order_service_status": 1 if assigned else 0}}


def _response(status=200, payload=None, *, invalid=False):
    response = Mock(status_code=status)
    if invalid:
        response.json.side_effect = ValueError("响应不是 JSON")
    else:
        response.json.return_value = payload
    return response


def _root(*nodes):
    root = ET.Element("app", bundleId=BUNDLE, visible="true")
    for field, text in nodes:
        ET.SubElement(root, "node", {"resource-id": BUNDLE + ":id/" + field,
                                    "visible": "true", "label": text})
    return root


@pytest.mark.parametrize("uri,body", [
    (driver.PATH_HANDLE_WORK_STATUS, {"status": "1"}),
    (driver.PATH_HANDLE_WORK_STATUS, {"status": "0"}),
    (driver.PATH_ORDER_GRAB, {"order_no": ORDER}),
    (driver.PATH_SERVICE_CHANGE, {"order_no": ORDER, "service_status": "3"}),
    (driver.PATH_CONFIRM_BILL, {"order_no": ORDER}),
])
@pytest.mark.parametrize("exception", [requests.ReadTimeout, requests.ConnectionError])
def test_write_lost_reply_does_not_retry_or_repeat(api, uri, body, exception):
    api.session.post = Mock(side_effect=exception("响应丢失"))
    api.login = Mock()
    for _ in range(2):
        with pytest.raises(driver.DriverWriteUnconfirmed, match="不重发"):
            api._post(uri, body)
    api.session.post.assert_called_once()
    assert api.session.post.call_args.kwargs["allow_redirects"] is False
    api.login.assert_not_called()


@pytest.mark.parametrize("response", [
    _response(status=307), _response(status=503), _response(invalid=True), _response(payload={}),
])
def test_unconfirmed_http_or_payload_is_not_success(api, response):
    api.session.post = Mock(return_value=response)
    with pytest.raises(driver.DriverWriteUnconfirmed, match="结果未确认"):
        api.arrive_pickup(ORDER)
    api.session.post.assert_called_once()


def test_write_token_error_never_logs_in_or_resubmits(api):
    api.session.post = Mock(return_value=_response(payload={"code": 10301}))
    api.login = Mock()
    with pytest.raises(RuntimeError, match="10301"):
        api.submit_bill(ORDER)
    api.session.post.assert_called_once()
    api.login.assert_not_called()


def test_read_only_get_can_retry_transport_error(api, monkeypatch):
    monkeypatch.setattr(driver.time, "sleep", Mock())
    response = _response(payload={"code": 10000, "data": {}})
    response.text = "{}"
    api.session.get = Mock(side_effect=[requests.ReadTimeout(), response])
    assert api.get_serving_order() == {"code": 10000, "data": {}}
    assert api.session.get.call_count == 2


def test_dispatch_reports_matching_order_without_binding_before_accept(api):
    api._get = Mock(return_value=_poll())
    assert api.wait_for_dispatch(expected_order_no=ORDER) == ORDER
    assert api.order_no == ""
    assert api.last_dispatch_diagnostic["outcome"] == "matched"
    assert api.last_dispatch_diagnostic["driver_id"] == "42"
    assert api.last_dispatch_diagnostic["car_id"] == 17
    assert api.last_dispatch_diagnostic["location_ack_count"] == 2
    assert "TEST_PRIVATE_PAYLOAD" not in str(api.last_dispatch_diagnostic)
    assert api._get.call_args.kwargs["retry"] is False


@pytest.mark.parametrize("expected,excluded", [(OTHER, set()), (None, {ORDER})])
def test_wrong_or_old_dispatch_never_calls_accept(api, flow, expected, excluded):
    flow.driver_api = api
    flow._completed_orders_before_run = excluded
    api._get = Mock(return_value=_poll())
    api.accept_order = Mock()
    with pytest.raises(RuntimeError, match="其他订单或旧单"):
        flow._wait_and_accept_driver_dispatch("offline", expected)
    api.accept_order.assert_not_called()
    assert api.order_no == ""
    assert api.last_dispatch_diagnostic["outcome"] == "order_mismatch"


def test_socket_login_without_location_ack_blocks_polling(api):
    api._socket.wait_until_ready.return_value = False
    api._socket.readiness_status.return_value = _socket_state(location_ack_count=0, location_age=None)
    api._get = Mock()
    with pytest.raises(RuntimeError, match="回执未确认"):
        api.wait_for_dispatch(expected_order_no=ORDER)
    api._get.assert_not_called()
    assert api.last_dispatch_diagnostic["outcome"] == "socket_ack_not_ready"


def test_disconnect_during_poll_never_accepts_returned_order(api, flow):
    def disconnect(*args, **kwargs):
        api._socket.wait_until_ready.return_value = False
        api._socket.readiness_status.return_value = _socket_state(connected=False)
        return _poll()

    flow.driver_api = api
    api._get = Mock(side_effect=disconnect)
    api.accept_order = Mock()
    with pytest.raises(RuntimeError, match="已断开"):
        flow._wait_and_accept_driver_dispatch("offline", ORDER)
    api.accept_order.assert_not_called()
    assert api.last_dispatch_diagnostic["outcome"] == "socket_disconnected"
    assert api.last_dispatch_diagnostic["polls"] == 1


@pytest.mark.parametrize("payload,reason", [
    ({"code": 10000, "data": {}}, "no_dispatch_before_deadline"),
    (RuntimeError("无法连接司机服务：ReadTimeout"), "no_valid_poll_before_deadline"),
])
def test_timeout_distinguishes_empty_poll_from_transport_failure(api, monkeypatch, payload, reason):
    now = [0]
    monkeypatch.setattr(driver.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(driver.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    api._get = Mock(side_effect=[payload])
    assert api.wait_for_dispatch(max_wait=2, expected_order_no=ORDER) is None
    assert api.last_dispatch_diagnostic["outcome"] == reason
    assert api.last_dispatch_diagnostic["polls"] == 1


def test_candidate_without_passenger_id_is_not_grabbed(api, flow):
    flow.driver_api = api
    api._get = Mock(return_value=_poll())
    api._post = Mock()
    with pytest.raises(RuntimeError, match="禁止主动抢单"):
        flow._wait_and_accept_driver_dispatch("offline", None)
    api._post.assert_not_called()
    assert api.order_no == ""


def test_auto_assigned_candidate_does_not_send_grab(api, flow):
    flow.driver_api = api
    api._get = Mock(return_value=_poll(assigned=True))
    api._post = Mock()
    assert flow._wait_and_accept_driver_dispatch("offline", None) == ORDER
    api._post.assert_not_called()
    assert getattr(flow, "_api_bound_order_no", None) is None
    with pytest.raises(RuntimeError, match="双端同单绑定"):
        flow._driver_api_grab_and_flow("offline", ORDER)


@pytest.fixture
def auto_pickup(api, flow):
    flow.driver_api = api
    api._get = Mock(return_value=_poll(assigned=True))
    api._post = Mock()
    flow.current_order_no = flow._wait_and_accept_driver_dispatch("offline", None)
    flow._expected_driver_assignment = Mock(return_value=("test", "JK3652", "A師傅"))
    flow._passenger_root = Mock(return_value=_root(
        ("tv_status_name", "包車價的士司機正在趕來接您"), ("tv_driver_name", "A師傅"),
        ("tv_car_area", "J"), ("tv_car_number", "K3652")))
    api.get_order_status = Mock(return_value={"order_no": ORDER, "status": "accepted"})
    return flow


def test_auto_pickup_without_visible_number_binds_read_only(auto_pickup):
    flow = auto_pickup
    flow._bind_passenger_driver_order(None)
    assert flow._api_bound_order_no == ORDER
    flow.driver_api.get_order_status.assert_called_once_with(ORDER)
    flow.driver_api._post.assert_not_called()


@pytest.mark.parametrize("field,value", [("tv_driver_name", "B師傅"), ("tv_driver_name", ""),
                                          ("tv_car_number", "K3653"), ("tv_status_name", "服務中")])
def test_auto_pickup_rejects_changed_passenger_page(auto_pickup, field, value):
    flow = auto_pickup
    root = flow._passenger_root.return_value
    root.find(f".//*[@resource-id='{BUNDLE}:id/{field}']").set("label", value)
    with pytest.raises(RuntimeError, match="同一新订单"):
        flow._bind_passenger_driver_order(None)
    assert getattr(flow, "_api_bound_order_no", None) is None
    flow.driver_api._post.assert_not_called()


@pytest.mark.parametrize("blocker", ["old", "grab", "conflict", "invalid", "cancelled"])
def test_matching_driver_never_overrides_blockers(auto_pickup, blocker):
    flow = auto_pickup
    root = flow._passenger_root.return_value
    if blocker == "old":
        flow._completed_orders_before_run = {ORDER}
    elif blocker == "grab":
        flow.driver_api._grab_submissions.add(ORDER)
    elif blocker == "cancelled":
        root.append(_root(("notice", "訂單已取消"))[0])
    else:
        root.append(_root(("tv_order_no", OTHER if blocker == "conflict" else "--"))[0])
    with pytest.raises(RuntimeError):
        flow._bind_passenger_driver_order(None)
    assert getattr(flow, "_api_bound_order_no", None) is None
    flow.driver_api.get_order_status.assert_not_called()
    flow.driver_api._post.assert_not_called()


@pytest.mark.parametrize("number,stage", [(OTHER, "accepted"), (ORDER, "arrived")])
def test_auto_pickup_rejects_changed_driver_order(auto_pickup, number, stage):
    flow = auto_pickup
    flow.driver_api.get_order_status.return_value = {"order_no": number, "status": stage}
    with pytest.raises(RuntimeError):
        flow._bind_passenger_driver_order(None)
    assert getattr(flow, "_api_bound_order_no", None) is None
    flow.driver_api._post.assert_not_called()


@pytest.mark.parametrize("native,prepaid,ok", [(ORDER, None, True), (None, ORDER, True),
                                                (None, None, False), (OTHER, ORDER, False),
                                                (ORDER, OTHER, False)])
def test_dual_binding_requires_passenger_order_evidence(api, flow, native, prepaid, ok):
    flow.driver_api = api
    api.order_no = flow.current_order_no = ORDER
    flow._passenger_root = Mock(return_value=_root(*([("tv_order_no", native)] if native else [])))
    if ok:
        flow._bind_passenger_driver_order(prepaid)
        assert flow._api_bound_order_no == ORDER
    else:
        with pytest.raises(RuntimeError, match="同一新订单"):
            flow._bind_passenger_driver_order(prepaid)
        assert getattr(flow, "_api_bound_order_no", None) is None


def test_poll_candidate_changes_before_accept(api, flow):
    flow.driver_api = api
    api._get = Mock(side_effect=[_poll(), _poll(OTHER)])
    api._post = Mock()
    with pytest.raises(RuntimeError, match="不一致或已消失"):
        flow._wait_and_accept_driver_dispatch("offline", ORDER)
    api._post.assert_not_called()


def test_lost_grab_reply_uses_same_order_readback(api, flow):
    flow.driver_api = api
    api._get = Mock(side_effect=[_poll(), _poll(), _poll(assigned=True)])
    api.session.post = Mock(side_effect=requests.ReadTimeout())
    api.get_order_status = Mock(return_value={"order_no": ORDER, "status": "accepted"})
    assert flow._wait_and_accept_driver_dispatch("offline", ORDER) == ORDER
    api.session.post.assert_called_once()
    api.get_order_status.assert_called_once_with(ORDER)


@pytest.mark.parametrize("texts,reason", [
    (["訂單已取消"], "退款到账"),
    (["我們仍然無法確認您的付款，請聯絡商家。"], "待核对"),
])
def test_cancelled_or_uncertain_payment_preserves_page(flow, texts, reason):
    flow._android_get_all_texts = Mock(return_value=texts)
    with pytest.raises(RuntimeError, match=reason):
        flow._clear_waiting_order("offline")
    flow.client.assert_not_called()
    assert not flow.client.method_calls


@pytest.mark.parametrize("serving,reason", [
    ({"code": 10000, "data": {"has_serving_order": False}}, "明确没有服务单"),
    ({"code": 10000, "data": None}, "查询结果未知"),
    ({"code": 10000, "data": {"order_no": OTHER}}, "未唯一对上"),
])
def test_old_order_without_matching_service_never_creates_new_order(flow, serving, reason):
    flow._ui_cleanup_ongoing_order = Mock(return_value="ongoing_order")
    flow._read_visible_order_no = Mock(return_value=None)
    old_api = Mock()
    old_api.get_serving_order.return_value = serving
    flow._driver_api_login = Mock(return_value=old_api)
    flow._android_finish_blocking_order = Mock()
    flow._place_order_with_expected_driver = Mock()
    with pytest.raises(RuntimeError, match=reason):
        flow.test_order_flow()
    old_api.get_order_status.assert_not_called()
    old_api.submit_bill.assert_not_called()
    flow._android_finish_blocking_order.assert_not_called()
    flow._place_order_with_expected_driver.assert_not_called()
    assert not flow.client.method_calls


def test_browser_left_open_keeps_old_payment_evidence(flow):
    flow.client.driver.current_package = "com.vivo.browser"
    flow._login_activate_app = Mock()
    with pytest.raises(RuntimeError, match="旧订单付款状态待核对"):
        flow._ui_cleanup_ongoing_order("offline")
    flow._login_activate_app.assert_not_called()
    assert not flow.client.method_calls


def test_order_card_blocks_even_when_home_tabs_are_visible(flow):
    flow._ui_cleanup_ongoing_order = Mock(return_value=None)
    flow._is_passenger_home = Mock(return_value=True)
    flow._passenger_root = Mock(return_value=_root(("rl_order_layout", "您有1筆訂單進行中")))
    flow._place_order_with_expected_driver = Mock()
    flow._driver_api_login = Mock()
    with pytest.raises(RuntimeError, match="无阻断首页"):
        flow.test_order_flow()
    flow._place_order_with_expected_driver.assert_not_called()


def test_positive_old_paid_order_does_not_count_as_current_completion(flow):
    flow._ui_cleanup_ongoing_order = lambda tag: flow._clear_waiting_order(tag)
    flow._android_get_all_texts = Mock(return_value=[E.ORDER_FINISHED_LABELS[0]])
    terminal = _root(("tv_status_name", E.ORDER_FINISHED_LABELS[0]), ("tv_order_no", ORDER))
    home = _root()
    flow._passenger_root = Mock(side_effect=[terminal, home, home])
    flow._is_passenger_home = Mock(side_effect=lambda root: root is home)
    flow._assert_passenger_foreground = Mock()
    old_api = Mock()
    old_api.get_trip_detail.return_value = {"order_no": ORDER, "order_status": 8, "pay_status": 1}
    flow._driver_api_login = Mock(return_value=old_api)
    flow._require_order_preflight("offline")
    flow.client.driver.back.assert_called_once()
    old_api.submit_bill.assert_not_called()
    assert flow._completed_orders_before_run == {ORDER}
    assert getattr(flow, "completed_order_no", None) is None


def test_old_bill_response_lost_and_stage_stale_blocks_new_order(flow):
    flow._ui_cleanup_ongoing_order = Mock(return_value="ongoing_order")
    flow._read_visible_order_no = Mock(return_value=ORDER)
    old_api = Mock(order_no="")
    old_api.get_serving_order.return_value = {"code": 10000, "data": {"order_no": ORDER}}
    old_api.get_order_status.return_value = {"order_no": ORDER, "status": "bill_pending"}
    old_api.submit_bill.side_effect = driver.DriverWriteUnconfirmed("未确认")
    flow._driver_api_login = Mock(return_value=old_api)
    flow._android_finish_blocking_order = Mock()
    flow._place_order_with_expected_driver = Mock()

    def poll(predicate, message, timeout):
        assert predicate() is False
        raise TimeoutError(message)

    flow._wait = poll
    with pytest.raises(TimeoutError, match="同单状态始终未确认"):
        flow.test_order_flow()
    old_api.submit_bill.assert_called_once_with(ORDER, fare=None, surcharge=None)
    assert old_api.get_order_status.call_count == 2
    flow._android_finish_blocking_order.assert_not_called()
    flow._place_order_with_expected_driver.assert_not_called()
    assert not flow.client.method_calls


def test_lost_stage_reply_confirmed_only_from_same_order(flow):
    old_api = Mock()
    old_api.get_order_status.side_effect = [
        {"order_no": ORDER, "status": "accepted"}, {"order_no": ORDER, "status": "arrived"}]
    action = Mock(side_effect=driver.DriverWriteUnconfirmed("未确认"))

    def poll(predicate, message, timeout):
        assert predicate() is False
        return predicate()

    flow._wait = poll
    assert flow._submit_driver_stage_once(old_api, ORDER, action, {"arrived"}, "到达")["status"] == "arrived"
    action.assert_called_once_with(ORDER)


def test_prepay_visual_links_expected_order_but_does_not_bind_driver(monkeypatch):
    subject = Mock(CAR_TYPE="charter", _prepayment_submission_started=True, _alipay_expected_amount=5,
                   current_order_no=None, _prepaid_expected_order_no=None)
    subject._android_alipay_bound_order.return_value = None
    subject.client.driver.current_package = "com.vivo.browser"
    subject.client.window_size.return_value = (300, 600)
    monkeypatch.setattr(visual, "_native_guard", lambda *args: True)
    monkeypatch.setattr(visual, "read_snapshot", lambda *args: {"observations": []})
    monkeypatch.setattr(visual, "_page_only_order_no", lambda *args: ORDER)
    monkeypatch.setattr(visual, "wallet_page", lambda *args: {"size": (300, 600), "overlay": False,
                                                            "bounds": (0.1, 0.2, 0.5, 0.1)})
    assert visual.click_bound_pay_now(subject, "offline", float("inf")) is True
    assert subject._prepaid_expected_order_no == ORDER
    assert subject.current_order_no is None
    subject.client.click.assert_called_once()


@pytest.mark.parametrize("phases,passed", [
    (("setup", "call", "teardown"), True), (("setup", "teardown"), False),
    (("setup", "call"), False), ((), False),
])
def test_batch_requires_complete_pytest_execution(phases, passed):
    from passenger_android_core.JRYG_run_main_android import CompletedOrderGate
    from passenger_android_core.JRYG_scenarios import CASE_DIR

    gate = CompletedOrderGate(CASE_DIR / "JRYG_test_android_new.py::TestNew::test_feature")
    for phase in phases:
        gate.pytest_runtest_logreport(SimpleNamespace(nodeid=gate.nodeid, when=phase, passed=True))
    assert gate.passed is passed


@pytest.mark.parametrize("issue,statuses", [
    (None, ["passed", "passed", "passed"]),
    ("missing_order", ["failed", "not_run", "not_run"]),
    ("duplicate_order", ["passed", "failed", "not_run"]),
    ("wrong_ui_node", ["passed", "passed", "failed"]),
])
def test_mixed_batch_requires_only_orders_to_have_payment_evidence(tmp_path, monkeypatch, issue, statuses):
    from passenger_android_core import JRYG_run_main_android as runner
    from passenger_android_core import JRYG_scenarios as scenarios
    from passenger_android_core.JRYG_dingtalk_notify import _format_markdown

    monkeypatch.setattr(runner.time, "sleep", Mock())
    monkeypatch.delenv("HK_DRIVER_UI_STOP_AFTER", raising=False)
    ui = "cases/main_flow_cases/JRYG_test_android_new.py::TestNew::test_feature"
    orders = [f"cases/main_flow_cases/JRYG_test_android_{kind}_order.py::TestRide::test_order_flow"
              for kind in ("charter", "meter")]
    monkeypatch.setattr(scenarios, "_collect", lambda: [(node, None) for node in [ui, *orders]])
    assert scenarios.scenario_nodes(case="test_feature") == [str(scenarios.BASE_DIR / ui)]
    with pytest.raises(RuntimeError, match="多个场景"):
        scenarios.scenario_nodes(case="test_order_flow")

    def run_case(case, args):
        node = str(Path(case).relative_to(scenarios.BASE_DIR))
        result = {"exit_code": 0, "passed_nodeid": node, "completed_orders": []}
        if node in orders and issue != "missing_order":
            number = ORDER if node == orders[0] or issue == "duplicate_order" else OTHER
            result["completed_orders"].append({"nodeid": node, "order_no": number})
        if node == ui and issue == "wrong_ui_node":
            result["passed_nodeid"] = orders[0]
        Path(args[0].split("=", 1)[1]).write_text(json.dumps(result))
        return 0

    reports = []
    nodes = runner.batch_order(scenarios.scenario_nodes())
    assert nodes == [str(scenarios.BASE_DIR / node) for node in [*orders, ui]]
    code = runner.run_batch(nodes, [], run_case=run_case, report_dir=tmp_path, result_callback=reports.append)
    assert code == (1 if issue else 0)
    summary = json.loads(reports[0].read_text())
    assert [row["status"] for row in summary["cases"]] == statuses
    assert "order_no" not in summary["cases"][-1]
    assert "test_feature" in _format_markdown(summary)
