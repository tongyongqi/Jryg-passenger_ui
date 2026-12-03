"""六轮实测错误修复：Socket有限连接恢复与待支付列表刷新等待。"""

from unittest.mock import Mock, PropertyMock
import xml.etree.ElementTree as ET

import pytest

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.driver_api import JRYG_driver_api_flow as module
from passenger_android_core.JRYG_android_ui import normalized_tree
from cases.main_flow_cases.test_postpaid_history_offline import ORDER, bill, history, subject_for


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)


def socket_subject(monkeypatch, results):
    api = module.DriverApiFlow()
    api.token = "offline-test-token"
    connection = Mock(connected=False, logged_in=False)
    connection.connect.side_effect = results
    monkeypatch.setattr(module, "_JRYGSocketClient", Mock(return_value=connection))
    api._post = Mock(side_effect=AssertionError("Socket连接不应重发HTTP订单"))
    return api, connection


def test_transient_socket_failure_only_reconnects_then_succeeds(monkeypatch):
    api, connection = socket_subject(monkeypatch, [False, True])
    api._start_socket_location()
    assert connection.connect.call_count == 2
    connection.disconnect.assert_called_once()
    api._post.assert_not_called()
    api.close()


def test_socket_failures_are_bounded_and_never_claim_online_readiness(monkeypatch):
    api, connection = socket_subject(monkeypatch, [False, False, False])
    with pytest.raises(RuntimeError, match="三次连接均未确认"):
        api._start_socket_location()
    assert connection.connect.call_count == 3
    assert api._socket is None
    api._post.assert_not_called()
    api.close()


@pytest.mark.parametrize("missing", ["token", "client"])
def test_missing_socket_prerequisite_stops(monkeypatch, missing):
    api = module.DriverApiFlow()
    api.token = "offline-test-token" if missing == "client" else ""
    monkeypatch.setattr(module, "_JRYGSocketClient", None)
    with pytest.raises(RuntimeError, match="停止派单轮询"):
        api._start_socket_location()
    api.close()


def refreshing():
    root = ET.Element("hierarchy")
    prefix = E.PASSENGER_BUNDLE_ID + ":id/"
    for resource, text in (("toolbar_layout", "我的行程"), ("recycler_view", ""),
                           ("srl_classics_title", "正在刷新...")):
        ET.SubElement(root, "android.widget.TextView", {
            "resource-id": prefix + resource, "text": text, "displayed": "true",
            "enabled": "true", "bounds": "[0,0][400,100]",
        })
    return normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID)


def test_only_unpaid_group_is_sufficient_without_completed_orders():
    root = history(completed_group=False)
    subject, _ = subject_for(root)
    assert subject._passenger_unpaid_history_card(root, ["大潭郊野公園"]) is not None


def test_list_container_does_not_mean_loaded_no_click_while_refreshing():
    subject, state = subject_for(refreshing())
    button = Mock(rect={"x": 0, "y": 0, "width": 400, "height": 100})
    subject._login_native = Mock(return_value=button)
    button.click.side_effect = lambda: state.update(root=bill())
    polls = []

    def wait(predicate, message, **kwargs):
        result = predicate()
        if not result:
            polls.append(False)
            button.click.assert_not_called()
            state["root"] = history(completed_group=False)
            result = predicate()
        if not result:
            raise TimeoutError(message)
        return result

    subject._wait = wait
    subject._android_open_current_unpaid_order("postpaid")
    assert polls == [False]
    button.click.assert_called_once()
    assert subject._postpaid_navigation_started == {"unpaid"}


def test_stuck_refresh_timeout_preserves_order_without_navigation_or_payment():
    subject, _ = subject_for(refreshing())
    subject._login_native = Mock()
    with pytest.raises(TimeoutError, match="未加载待支付订单"):
        subject._android_open_current_unpaid_order("postpaid")
    subject._login_native.assert_not_called()
    assert subject.current_order_no == ORDER
    assert not getattr(subject, "_postpaid_navigation_started", None)
    subject.driver_api.submit_bill.assert_not_called()


def test_notice_animation_only_rereads_before_one_click():
    from cases.main_flow_cases.test_charter_order_notice_offline import subject_with_notice

    subject, _, button = subject_with_notice()
    stable = button.bounds
    shifted = Mock(x=0, y=0, width=1, height=1)
    type(button).bounds = PropertyMock(side_effect=[shifted, stable])
    try:
        assert subject._android_dismiss_charter_order_notice("animation") is True
        button.click.assert_called_once()
        assert subject.client.call_count == 2
    finally:
        del type(button).bounds


def test_permanent_notice_position_mismatch_never_clicks():
    from cases.main_flow_cases.test_charter_order_notice_offline import subject_with_notice

    subject, _, button = subject_with_notice()
    button.bounds = Mock(x=0, y=0, width=1, height=1)
    with pytest.raises(RuntimeError, match="三次回读未稳定"):
        subject._android_dismiss_charter_order_notice("animation")
    assert subject.client.call_count == 3
    button.click.assert_not_called()


def test_old_accepted_notice_is_cleared_before_checking_residual_order():
    from cases.main_flow_cases.test_charter_order_notice_offline import subject_with_notice, ready_tree

    subject, state, button = subject_with_notice()
    detail = ready_tree()
    ET.SubElement(detail, "XCUIElementTypeStaticText", {
        "resource-id": E.PASSENGER_BUNDLE_ID + ":id/cancel_order", "label": "取消訂單",
        "visible": "true", "enabled": "true", "bounds": "[0,0][400,100]",
    })
    button.click.side_effect = lambda: state.update(root=detail)
    assert subject._ui_cleanup_ongoing_order("residual") == "ongoing_order"
    assert subject._clear_waiting_order("residual") == "ongoing_order"
    button.click.assert_called_once()
    subject.client.app_activate.assert_not_called()


def test_serving_order_dictionary_is_bound_without_replaying_completed_actions(monkeypatch):
    monkeypatch.setenv("HK_DRIVER_UI_STOP_AFTER", "submitted")
    subject, _ = subject_for(bill())
    subject.current_order_no = None
    subject._android_get_all_texts = Mock(return_value=["打錶的士司機正在趕來接您", "JK3652", "A師傅"])
    subject.driver_api.order_no = ""
    subject.driver_api.get_order_list.return_value = {"code": 10000, "data": {
        "has_serving_order": True, "order_no": ORDER}}
    subject.driver_api.get_order_status.return_value = {"order_no": ORDER, "status": "unpaid"}
    assert subject._driver_api_grab_and_flow("residual") is True
    assert subject.current_order_no == subject.driver_api.order_no == ORDER
    subject.driver_api.accept_order.assert_not_called()
    subject.driver_api.submit_bill.assert_not_called()
