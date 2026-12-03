"""首页单父卡片两段文案、原生点击与单次恢复订单详情回归。"""

import os
from types import SimpleNamespace
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import normalized_tree
from passenger_android_core.main_flow import order_flow
from passenger_android_core.main_flow.order import AndroidOrderBase
from cases.main_flow_cases.home_tab_fixture import add_home_tabs


PREFIX = E.PASSENGER_BUNDLE_ID + ":id/"
END_NAMES = ["大潭郊野公園"]


def node(parent, resource, text="", *, clickable=False):
    return ET.SubElement(parent, "android.widget.RelativeLayout" if clickable else "android.widget.TextView", {
        "resource-id": PREFIX + resource, "text": text, "bounds": "[0,0][400,100]",
        "displayed": "true", "enabled": "true", "clickable": str(clickable).lower(),
    })


def home_page(title="您有1筆訂單進行中", destination="去往大潭郊野公園"):
    root = ET.Element("hierarchy")
    add_home_tabs(root)
    node(root, "tv_start_address", "蟹洞 Crab Cave")
    node(root, "tv_destination", "想要去哪裡？")
    card = node(root, "rl_order_layout", clickable=True)
    node(card, "tv_tip_text", title)
    node(card, "tv_tip_text_tip", destination)
    return root, card


def normalize(root):
    return normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID)


def ready_page():
    root = ET.Element("hierarchy")
    node(root, "tv_status_name", "包車價的士司機正在趕來接您")
    card = node(root, "driver_info")
    node(card, "tv_car_area", "J")
    node(card, "tv_car_number", "K3652")
    node(card, "tv_driver_name", "A師傅")
    return normalize(root)


def subject_for(root=None):
    subject = AndroidOrderBase()
    subject.CAR_TYPE = "charter"
    subject.PAYMENT = "alipay"
    subject.android_settings = {
        "packages": {"passenger_hk": E.PASSENGER_BUNDLE_ID},
        "driver": {"use_ui": False, "mobile": "00000000"},
        "order_validation": {"end_names": END_NAMES, "expected_driver_phone": "00000000",
                             "expected_driver_car_number": "JK3652", "expected_driver_name": "A師傅"},
    }
    state = {"root": normalize(root if root is not None else home_page()[0])}
    subject._passenger_root = lambda: state["root"]
    subject.client = Mock()
    subject.client.driver.current_package = E.PASSENGER_BUNDLE_ID
    subject.client.source.side_effect = lambda **kwargs: ET.tostring(state["root"], encoding="unicode")
    button = Mock(bounds=SimpleNamespace(x=0, y=0, width=400, height=100))
    button.click.side_effect = lambda: state.update(root=ready_page())
    subject.client.return_value.find_elements.return_value = [button]
    subject._android_get_all_texts = Mock(side_effect=lambda client: [item.get("label", "") for item in state["root"].iter()])
    return subject, state, button


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(order_flow.time, "sleep", lambda seconds: None)
    monkeypatch.delenv("HK_DRIVER_UI_MOBILE", raising=False)


@pytest.mark.parametrize("title", ["您有1筆訂單進行中", "您有1笔订单进行中", "您有 1 筆訂單進行中"])
def test_two_texts_are_one_card_and_complete_home_recovery(title):
    subject, _, button = subject_for(home_page(title)[0])
    card = subject._home_single_order_card(subject._passenger_root(), END_NAMES)
    assert card.get("resource-id") == PREFIX + "rl_order_layout"
    assert card.get("clickable") == "true"
    subject._wait_passenger_order_detail("existing")
    assert subject._assigned_driver_matches("existing") is True
    subject.client.assert_called_once_with(resourceId=PREFIX + "rl_order_layout")
    button.click.assert_called_once()
    subject.client.back.assert_not_called()
    subject.client.app_activate.assert_not_called()
    assert subject._android_open_home_order_card("again") is False
    button.click.assert_called_once()


@pytest.mark.parametrize("title", ["您有2筆訂單進行中", "您有0筆訂單進行中", "您有01筆訂單進行中", "進行中"])
def test_non_single_or_unrecognized_count_stops(title):
    subject, _, button = subject_for(home_page(title)[0])
    if title == "您有01筆訂單進行中":
        assert subject._android_open_home_order_card("existing") is True
        return
    with pytest.raises(RuntimeError, match="非唯一单笔"):
        subject._android_open_home_order_card("existing")
    subject.client.assert_not_called()
    button.click.assert_not_called()


@pytest.mark.parametrize("change", ["second_card", "second_tip", "disabled", "not_clickable", "detached_title", "wrong_destination"])
def test_card_ambiguity_or_mismatch_never_clicks(change):
    root, card = home_page()
    if change == "second_card":
        node(root, "rl_order_layout", clickable=True)
    elif change == "second_tip":
        node(card, "tv_tip_text", "您有1筆訂單進行中")
    elif change == "disabled":
        card.set("enabled", "false")
    elif change == "not_clickable":
        card.set("clickable", "false")
    elif change == "wrong_destination":
        card[1].set("text", "去往北角")
    else:
        title = card[0]
        card.remove(title)
        root.append(title)
    subject, _, button = subject_for(root)
    with pytest.raises(RuntimeError):
        subject._android_open_home_order_card("existing")
    subject.client.assert_not_called()
    button.click.assert_not_called()


def test_click_response_uncertain_never_reclicks_card():
    subject, _, button = subject_for()
    button.click.side_effect = RuntimeError("uncertain")
    with pytest.raises(RuntimeError, match="uncertain"):
        subject._android_open_home_order_card("existing")
    with pytest.raises(RuntimeError, match="不重复点击"):
        subject._android_open_home_order_card("again")
    button.click.assert_called_once()


def test_home_remains_after_click_is_not_success():
    subject, _, button = subject_for()
    button.click.side_effect = None

    def immediate_wait(predicate, message, **kwargs):
        if not predicate():
            raise TimeoutError(message)
        return True

    subject._wait = immediate_wait
    with pytest.raises(TimeoutError, match="未进入详情"):
        subject._android_open_home_order_card("existing")
    button.click.assert_called_once()


def test_changed_bounds_stops_before_native_click():
    subject, _, button = subject_for()
    button.bounds.x = 5
    with pytest.raises(RuntimeError, match="位置变化"):
        subject._android_open_home_order_card("existing")
    button.click.assert_not_called()


@pytest.mark.skipif(os.environ.get("HK_HOME_ORDER_CARD_SMOKE") != "1", reason="仅显式开启时打开真机已有订单卡片")
def test_real_existing_home_order_card_without_driver_flow_or_payment():
    class ExistingHomeOrder(AndroidOrderBase):
        CAR_TYPE = "charter"
        PAYMENT = "alipay"
        DRIVER_REQUIRED = False

    ExistingHomeOrder.setup_class()
    subject = ExistingHomeOrder()
    try:
        assert subject._home_single_order_card(subject._passenger_root(), END_NAMES) is not None
        subject._wait_passenger_order_detail("existing_home_order_card_smoke")
        assert subject._assigned_driver_matches("existing_home_order_card_smoke") is True
    finally:
        ExistingHomeOrder.teardown_class()
