"""接单后包车须知关闭、身份核验及司机流转入口回归。"""

import os
from types import SimpleNamespace
from unittest.mock import Mock, call
import xml.etree.ElementTree as ET

import pytest

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import normalized_tree
from passenger_android_core.main_flow.order import AndroidOrderBase
from passenger_android_core.main_flow import order_flow
from cases.main_flow_cases.home_tab_fixture import add_home_tabs


PREFIX = E.PASSENGER_BUNDLE_ID + ":id/"
NOTICE = ("・如本訂單產生隧道費等額外收費，敬請您線下自行繳納。\n"
          "・本訂單須依照指定路線行駛，現階段不支持修改目的地。\n"
          "・行程途中如中途落車，仍須收取全程費用。")

NOTICE_WITHOUT_TUNNEL = ("・本訂單須依照指定路線行駛，現階段不支持修改目的地。\n"
                         "・行程途中如中途落車，仍須收取全程費用。")
ORDER_NO = "26C4L41WECQ2"


def text_node(parent, resource, text, *, enabled=True):
    return ET.SubElement(parent, "android.widget.TextView", {
        "class": "android.widget.TextView", "resource-id": PREFIX + resource,
        "text": text, "displayed": "true", "enabled": str(enabled).lower(),
        "bounds": "[0,0][400,100]",
    })


def normalize(root):
    return normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID)


def notice_tree(content=NOTICE):
    root = ET.Element("hierarchy")
    dialog = ET.SubElement(root, "android.view.ViewGroup", displayed="true")
    text_node(dialog, "title", "溫馨提示")
    text_node(dialog, "content", content)
    text_node(dialog, "positive_btn", "我知道了")
    return root, dialog


def ready_tree():
    root = ET.Element("hierarchy")
    text_node(root, "tv_status_name", "包車價的士司機正在趕來接您")
    row = ET.SubElement(root, "android.view.ViewGroup", displayed="true")
    text_node(row, "tv_car_area", "J")
    text_node(row, "tv_car_number", "K3652")
    text_node(row, "tv_driver_name", "A師傅")
    return normalize(root)


def subject_with_notice():
    subject = AndroidOrderBase()
    subject.CAR_TYPE = "charter"
    subject.PAYMENT = "alipay"
    subject.android_settings = {
        "packages": {"passenger_hk": E.PASSENGER_BUNDLE_ID},
        "driver": {"mobile": "00000000", "use_ui": False},
        "order_validation": {"expected_driver_phone": "00000000", "expected_driver_car_number": "JK3652",
                             "expected_driver_name": "A師傅", "state_timeout": 60},
    }
    subject.client = Mock()
    subject.client.driver.current_package = E.PASSENGER_BUNDLE_ID
    state = {"root": normalize(notice_tree()[0])}
    subject._passenger_root = lambda: state["root"]
    subject.client.source.side_effect = lambda **kwargs: ET.tostring(state["root"], encoding="unicode")
    button = Mock(bounds=SimpleNamespace(x=0, y=0, width=400, height=100))
    button.click.side_effect = lambda: state.update(root=ready_tree())
    subject.client.return_value.find_elements.return_value = [button]
    subject._android_get_all_texts = Mock(side_effect=lambda client: [
        node.get("label", "") for node in state["root"].iter() if node.get("visible") == "true"
    ])
    return subject, state, button


@pytest.fixture(autouse=True)
def avoid_sleep_and_ui_override(monkeypatch):
    monkeypatch.setattr(order_flow.time, "sleep", lambda seconds: None)
    monkeypatch.delenv("HK_DRIVER_UI_MOBILE", raising=False)
    monkeypatch.delenv("HK_DRIVER_UI_STOP_AFTER", raising=False)


def test_known_notice_clicks_once_then_verifies_real_target_driver():
    subject, _, button = subject_with_notice()
    subject._wait_passenger_order_detail("accepted")
    assert subject._assigned_driver_matches("accepted") is True
    assert subject.assigned_driver_identity["car_number"] == "JK3652"
    button.click.assert_called_once()
    subject.client.assert_called_once_with(resourceId=PREFIX + "positive_btn", text="我知道了")
    subject.client.app_activate.assert_not_called()
    assert subject._android_dismiss_charter_order_notice("again") is False
    button.click.assert_called_once()


def test_notice_without_tunnel_fragment_still_clicks_and_verifies():
    subject, state, button = subject_with_notice()
    root, dialog = notice_tree(content=NOTICE_WITHOUT_TUNNEL)
    state["root"] = normalize(root)
    subject._wait_passenger_order_detail("accepted")
    assert subject._assigned_driver_matches("accepted") is True
    button.click.assert_called_once()


@pytest.mark.parametrize("change", ["content", "duplicate_button", "disabled", "different_parent"])
def test_unknown_or_ambiguous_notice_is_not_clicked(change):
    subject, state, button = subject_with_notice()
    root, dialog = notice_tree()
    if change == "content":
        dialog[1].set("text", "付款失败，请重新支付")
    elif change == "duplicate_button":
        text_node(dialog, "positive_btn", "我知道了")
    elif change == "disabled":
        dialog[2].set("enabled", "false")
    else:
        native_button = dialog[2]
        dialog.remove(native_button)
        root.append(native_button)
    state["root"] = normalize(root)
    with pytest.raises(RuntimeError, match="提示|弹窗"):
        subject._wait_passenger_order_detail("accepted")
    button.click.assert_not_called()
    subject.client.assert_not_called()


def test_notice_click_failure_is_not_retried():
    subject, _, button = subject_with_notice()
    button.click.side_effect = RuntimeError("click result uncertain")
    with pytest.raises(RuntimeError, match="uncertain"):
        subject._android_dismiss_charter_order_notice("accepted")
    with pytest.raises(RuntimeError, match="不重复点击"):
        subject._android_dismiss_charter_order_notice("again")
    button.click.assert_called_once()


def test_notice_remaining_after_click_stops_without_retry():
    subject, _, button = subject_with_notice()
    button.click.side_effect = None

    def immediate_wait(predicate, message, **kwargs):
        if not predicate():
            raise TimeoutError(message)
        return True

    subject._wait = immediate_wait
    with pytest.raises(TimeoutError, match="未消失"):
        subject._android_dismiss_charter_order_notice("accepted")
    button.click.assert_called_once()


def test_button_position_change_stops_before_click():
    subject, _, button = subject_with_notice()
    button.bounds.x = 10
    with pytest.raises(RuntimeError, match="位置已变化"):
        subject._android_dismiss_charter_order_notice("accepted")
    button.click.assert_not_called()


def test_reopening_order_from_home_closes_notice_before_identity_check():
    subject, state, button = subject_with_notice()
    notice = state["root"]
    route = ET.Element("XCUIElementTypeApplication", bundleId=E.PASSENGER_BUNDLE_ID)
    ET.SubElement(route, "XCUIElementTypeStaticText", visible="true", label="確認呼叫")
    native_home = ET.Element("hierarchy")
    add_home_tabs(native_home)
    text_node(native_home, "tv_start_address", "蟹洞")
    text_node(native_home, "tv_destination", "想要去哪裡？")
    card_node = ET.SubElement(native_home, "android.widget.RelativeLayout", {
        "resource-id": PREFIX + "rl_order_layout", "bounds": "[0,0][400,100]",
        "displayed": "true", "enabled": "true", "clickable": "true",
    })
    text_node(card_node, "tv_tip_text", "您有1筆訂單進行中")
    text_node(card_node, "tv_tip_text_tip", "去往大潭郊野公園")
    home = normalize(native_home)
    state["root"] = route
    subject.client.back.side_effect = lambda: state.update(root=home)
    card_button = Mock(bounds=SimpleNamespace(x=0, y=0, width=400, height=100))
    card_button.click.side_effect = lambda: state.update(root=notice)
    subject.client.side_effect = lambda **kwargs: SimpleNamespace(
        find_elements=lambda: [card_button if kwargs.get("resourceId") == PREFIX + "rl_order_layout" else button])
    subject._android_click_dialog_button = Mock()
    subject._wait_passenger_order_detail("reopened")
    assert subject._assigned_driver_matches("reopened") is True
    subject.client.back.assert_called_once()
    subject._android_click_dialog_button.assert_not_called()
    card_button.click.assert_called_once()
    button.click.assert_called_once()


def test_order_detail_timeout_stops_instead_of_continuing(monkeypatch):
    subject, _, _ = subject_with_notice()
    subject._android_dismiss_charter_order_notice = Mock(return_value=False)
    subject._passenger_assigned_driver = Mock(return_value=None)
    subject._android_get_all_texts = Mock(return_value=["正在為您叫車", "取消訂單"])
    monkeypatch.setattr(order_flow.time, "monotonic", Mock(side_effect=[0, 0, 61]))
    with pytest.raises(TimeoutError, match="不推进司机状态"):
        subject._wait_passenger_order_detail("accepted")
    subject.client.assert_not_called()


def test_after_notice_and_identity_check_driver_api_advances_same_order():
    subject, _, button = subject_with_notice()
    subject.current_order_no = ORDER_NO
    subject._driver_api_login = Mock()
    subject._ui_cleanup_ongoing_order = Mock(return_value=None)
    subject._driver_use_ui = Mock(return_value=False)
    api = Mock(order_no=ORDER_NO)
    api.get_order_status.side_effect = [
        {"order_no": ORDER_NO, "status": status}
        for status in ("accepted", "arrived", "in_trip", "bill_pending", "completed", "completed")
    ]
    api.wait_completed.return_value = {"order_no": ORDER_NO, "order_status": 8, "pay_status": 1}
    for method in ("arrive_pickup", "start_trip", "arrive_destination", "submit_bill"):
        getattr(api, method).return_value = {"code": 10000}
    subject.driver_api = api
    subject._android_back_to_home = Mock(side_effect=RuntimeError("stop after driver flow"))

    def resume_after_acceptance(*args):
        subject._wait_passenger_order_detail("accepted")
        assert subject._assigned_driver_matches("accepted") is True

    subject._place_order_with_expected_driver = Mock(side_effect=resume_after_acceptance)
    with pytest.raises(RuntimeError, match="stop after driver flow"):
        subject.test_order_flow()
    button.click.assert_called_once()
    api.accept_order.assert_not_called()
    assert api.method_calls == [
        call.get_order_status(ORDER_NO), call.arrive_pickup(ORDER_NO), call.get_order_status(ORDER_NO),
        call.start_trip(ORDER_NO), call.get_order_status(ORDER_NO), call.arrive_destination(ORDER_NO),
        call.get_order_status(ORDER_NO), call.submit_bill(ORDER_NO, fare=None, surcharge=None),
        call.get_order_status(ORDER_NO), call.get_order_status(ORDER_NO), call.wait_completed(ORDER_NO, timeout=90),
    ]


@pytest.mark.skipif(os.environ.get("HK_CHARTER_NOTICE_SMOKE") != "1", reason="仅显式开启时关闭真机已有提示并读取身份")
def test_real_existing_notice_and_identity_without_driver_flow():
    class ExistingNoticeSubject(AndroidOrderBase):
        CAR_TYPE = "charter"
        PAYMENT = "alipay"
        DRIVER_REQUIRED = False

    ExistingNoticeSubject.setup_class()
    subject = ExistingNoticeSubject()
    try:
        assert subject._charter_order_notice_button(subject._passenger_root()) is not None
        subject._wait_passenger_order_detail("existing_order_notice_smoke")
        assert subject._assigned_driver_matches("existing_order_notice_smoke") is True
    finally:
        ExistingNoticeSubject.teardown_class()
