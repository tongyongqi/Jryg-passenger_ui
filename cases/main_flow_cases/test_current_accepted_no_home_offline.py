"""当前API已接单原页核验姓名车牌，不影响其他首页恢复和完单收尾。"""

from unittest.mock import Mock

import pytest

from cases.main_flow_cases.test_charter_order_notice_offline import ORDER_NO, subject_with_notice
from passenger_android_core.main_flow import order_flow


IDENTITY = {"status": "包車價的士司機正在趕來接您", "car_number": "JK3652", "driver_name": "A師傅"}


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(order_flow.time, "sleep", lambda seconds: None)
    monkeypatch.delenv("HK_DRIVER_UI_MOBILE", raising=False)
    monkeypatch.delenv("HK_DRIVER_UI_STOP_AFTER", raising=False)


def block_home_navigation(subject):
    subject._android_open_home_order_card = Mock(side_effect=AssertionError("当前已接单不应重开首页卡片"))
    subject._android_back_to_home = Mock(side_effect=AssertionError("当前已接单不应返回首页"))
    subject._android_click_dialog_button = Mock(side_effect=AssertionError("当前已接单不应打开其他订单入口"))


def assert_no_home_navigation(subject):
    subject.client.back.assert_not_called()
    subject.client.driver.back.assert_not_called()
    subject.client.app_activate.assert_not_called()
    subject._android_open_home_order_card.assert_not_called()
    subject._android_back_to_home.assert_not_called()
    subject._android_click_dialog_button.assert_not_called()


def test_current_notice_then_real_name_plate_without_returning_home():
    subject, _, button = subject_with_notice()
    block_home_navigation(subject)
    subject._wait_passenger_order_detail("accepted", allow_home_recovery=False)
    assert subject._assigned_driver_matches("accepted") is True
    assert subject.assigned_driver_identity["car_number"] == "JK3652"
    assert subject.assigned_driver_identity["driver_name"] == "A師傅"
    button.click.assert_called_once()
    assert_no_home_navigation(subject)


@pytest.mark.parametrize("texts", [["確認呼叫", "测试车型"], ["未完成訂單", "去完成"]])
def test_current_identity_timeout_preserves_page_without_home_fallback(texts, monkeypatch):
    subject, _, _ = subject_with_notice()
    block_home_navigation(subject)
    subject._android_dismiss_charter_order_notice = Mock(return_value=False)
    subject._passenger_assigned_driver = Mock(return_value=None)
    subject._android_get_all_texts = Mock(return_value=texts)
    monkeypatch.setattr(order_flow.time, "monotonic", Mock(side_effect=[0, 0, 61]))
    with pytest.raises(TimeoutError, match="不推进司机状态或重复付款"):
        subject._wait_passenger_order_detail("accepted", allow_home_recovery=False)
    subject._passenger_assigned_driver.assert_called_once_with(allow_cached=False)
    assert_no_home_navigation(subject)


@pytest.mark.parametrize("texts", [["訂單已取消"], ["未能查閱到付款記錄"]])
def test_cancelled_or_payment_unconfirmed_still_stops_without_navigation(texts):
    subject, _, _ = subject_with_notice()
    block_home_navigation(subject)
    subject._android_dismiss_charter_order_notice = Mock(return_value=False)
    subject._passenger_assigned_driver = Mock(return_value=None)
    subject._android_get_all_texts = Mock(return_value=texts)
    with pytest.raises(RuntimeError, match="停止司机流转"):
        subject._wait_passenger_order_detail("accepted", allow_home_recovery=False)
    assert_no_home_navigation(subject)


@pytest.mark.parametrize("car,name,matched", [
    ("JK3652", "A師傅", True), ("JK3653", "A師傅", False), ("JK3652", "B師傅", False),
])
def test_api_acceptance_only_checks_current_identity_and_preserves_binding(car, name, matched):
    subject, _, _ = subject_with_notice()
    block_home_navigation(subject)
    subject.current_order_no = ORDER_NO
    subject.driver_api = Mock(order_no=ORDER_NO)
    subject._android_launch_setup_and_addresses = Mock()
    subject._android_screenshot = Mock()
    subject._android_select_car_type = Mock()
    subject._charter_click_call_and_select_payment = Mock(return_value=True)
    subject._wait_passenger_calling_before_driver_online = Mock()
    subject._driver_api_go_online = Mock()
    subject._driver_api_grab_and_flow = Mock(return_value=True)
    subject._android_dismiss_charter_order_notice = Mock(return_value=False)
    subject._android_get_all_texts = Mock(return_value=["確認呼叫", "测试车型"])
    identity = dict(IDENTITY, car_number=car, driver_name=name)
    subject._passenger_assigned_driver = Mock(side_effect=[None, None, identity, identity])
    if matched:
        subject._place_order_with_expected_driver("accepted", "Alipay HK")
        assert subject._api_bound_order_no == ORDER_NO
    else:
        with pytest.raises(RuntimeError, match="接单司机与目标配置不一致"):
            subject._place_order_with_expected_driver("accepted", "Alipay HK")
        assert getattr(subject, "_api_bound_order_no", None) is None
    subject._driver_api_grab_and_flow.assert_called_once_with("accepted")
    subject._passenger_assigned_driver.assert_any_call(allow_cached=False)
    assert_no_home_navigation(subject)
