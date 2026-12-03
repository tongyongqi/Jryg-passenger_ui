"""我的行程同单续付、空司机金额与真实乘客费用离线回归。"""

from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
import json
import os
import xml.etree.ElementTree as ET

import pytest

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import normalized_tree
from passenger_android_core.main_flow import order_flow
from passenger_android_core.main_flow.order import AndroidOrderBase
from passenger_android_core.JRYG_driver_ui import rect
from cases.main_flow_cases.home_tab_fixture import add_home_tabs


ORDER = "26C6R3DWECQ2"
OTHER = "26C6R39WECQ2"
PREFIX = E.PASSENGER_BUNDLE_ID + ":id/"


def node(parent, resource="", label=""):
    return ET.SubElement(parent, "android.widget.TextView", {
        "resource-id": PREFIX + resource if resource else "", "text": label,
        "enabled": "true", "displayed": "true", "bounds": "[0,0][400,100]",
    })


def normalize(root):
    return normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID)


def bill(order_no=ORDER, fee="5", pay="5"):
    root = ET.Element("hierarchy")
    node(root, "tv_status_name", "打錶的士行程結束")
    node(root, "tv_order_no", "訂單編號 " + order_no)
    node(root, "tv_fee", fee + " HKD")
    node(root, "tv_pay", "確認支付 " + pay + " HKD")
    return normalize(root)


def history(count=1, destination="大潭郊野公園", completed_group=True):
    root = ET.Element("hierarchy")
    node(root, "toolbar_layout", "我的行程")
    listing = node(root, "recycler_view")
    node(listing, "tv_item_group", "待支付訂單")
    for _ in range(count):
        card = node(listing, "rl_order_item_layout")
        node(card, "tv_type_order", "待支付")
        node(card, "tv_guide_city", destination)
    if completed_group:
        node(listing, "tv_item_group", "已完成訂單")
    return normalize(root)


def subject_for(root):
    subject = AndroidOrderBase()
    subject.CAR_TYPE = "meter"
    subject.PAYMENT = "epayment"
    subject.FINAL_PAYMENT = "bankcard"
    subject.android_settings = {
        "packages": {"passenger_hk": E.PASSENGER_BUNDLE_ID},
        "driver": {"use_ui": False, "fare": "999"},
        "order_validation": {"end_names": ["大潭郊野公園"]},
    }
    subject.current_order_no = ORDER
    subject.driver_api = Mock(order_no=ORDER)
    subject.driver_api.get_order_status.return_value = {
        "order_no": ORDER, "status": "unpaid", "data": {"fee_info": {"driver_order_fee": ""}},
    }
    state = {"root": root}
    subject._passenger_root = lambda: state["root"]
    subject._android_get_all_texts = lambda client: [n.get("label", "") for n in state["root"].iter()]
    subject._android_screenshot = Mock()
    subject.client = Mock()
    subject.client.driver.current_package = E.PASSENGER_BUNDLE_ID

    def wait(predicate, message, **kwargs):
        result = predicate()
        if not result:
            raise TimeoutError(message)
        return result

    subject._wait = wait
    return subject, state


@pytest.fixture(autouse=True)
def no_delay(monkeypatch, request):
    if not request.node.name.startswith("test_real_"):
        monkeypatch.setattr(order_flow.time, "sleep", lambda seconds: None)


def test_empty_driver_fee_uses_real_bound_passenger_bill_not_default_or_driver_income():
    subject, _ = subject_for(bill())
    subject._android_wait_current_payment("postpaid")
    subject.driver_api.submit_bill.assert_not_called()
    subject.client.assert_not_called()
    subject._android_screenshot.assert_called_once()


@pytest.mark.parametrize("order_no,fee,pay", [
    (OTHER, "5", "5"), (ORDER, "5", "6"), (ORDER, "0", "0"),
    (ORDER, "NaN", "5"), (ORDER, "", "5"),
])
def test_bad_native_bill_never_allows_payment(order_no, fee, pay):
    subject, _ = subject_for(bill(order_no, fee, pay))
    with pytest.raises(RuntimeError):
        subject._android_wait_current_payment("postpaid")
    subject.client.assert_not_called()


@pytest.mark.parametrize("evidence", [
    {"order_no": ORDER, "total": Decimal("6")},
    {"order_no": OTHER, "total": Decimal("5")},
])
def test_submitted_bill_mismatch_blocks_payment(evidence):
    subject, _ = subject_for(bill())
    subject._api_submitted_bill = evidence
    with pytest.raises(RuntimeError, match="成功提交"):
        subject._android_wait_current_payment("postpaid")


@pytest.mark.parametrize("root", [history(0), history(2), history(destination="其他地址")])
def test_ambiguous_or_incomplete_history_is_not_clicked(root):
    subject, _ = subject_for(root)
    with pytest.raises(RuntimeError):
        subject._passenger_unpaid_history_card(root, ["大潭郊野公園"])
    subject.client.assert_not_called()


def test_home_mine_history_unpaid_detail_are_opened_once_and_order_checked():
    home = ET.Element("hierarchy")
    node(home, "tv_start_address", "蟹洞 Crab Cave")
    node(home, "tv_destination", "目的地")
    add_home_tabs(home)
    mine = ET.Element("hierarchy")
    node(mine, label="我的行程")
    subject, state = subject_for(normalize(home))
    pages = [normalize(mine), history(), bill()]
    natives = []

    def native(root, target):
        button = Mock(rect=dict(zip(("x", "y", "width", "height"), rect(target))))
        button.click.side_effect = lambda: state.update(root=pages.pop(0))
        natives.append(button)
        return button

    subject._login_native = native
    subject._android_open_current_unpaid_order("postpaid")
    assert subject._postpaid_navigation_started == {"mine", "history", "unpaid"}
    assert len(natives) == 3
    for button in natives:
        button.click.assert_called_once()
    assert subject._postpaid_bill_amount(state["root"], ORDER) == Decimal("5")


def test_history_wrong_order_detail_stops_without_payment_or_reopening():
    subject, state = subject_for(history())
    button = Mock(rect={"x": 0, "y": 0, "width": 400, "height": 100})
    button.click.side_effect = lambda: state.update(root=bill(OTHER))
    subject._login_native = Mock(return_value=button)
    with pytest.raises(RuntimeError, match="订单号"):
        subject._android_open_current_unpaid_order("postpaid")
    button.click.assert_called_once()
    subject.driver_api.submit_bill.assert_not_called()


def test_uncertain_history_click_is_not_repeated():
    subject, _ = subject_for(history())
    button = Mock(rect={"x": 0, "y": 0, "width": 400, "height": 100})
    subject._login_native = Mock(return_value=button)
    with pytest.raises(TimeoutError):
        subject._android_open_current_unpaid_order("postpaid")
    with pytest.raises(RuntimeError, match="已经点击"):
        subject._android_open_current_unpaid_order("postpaid")
    button.click.assert_called_once()


@pytest.mark.skipif(os.environ.get("HK_POSTPAID_RESUME_SMOKE") != "1", reason="仅显式开启时续付绑定当前订单")
def test_real_resume_current_postpaid_bankcard_without_new_order_or_driver_actions():
    from cases.main_flow_cases.JRYG_test_android_meter_epayment_bankcard_order import TestMeterEpaymentBankcardAndroid as C

    C.setup_class()
    subject = C()
    api = None
    tag = "当前打表银行卡订单续付"
    try:
        api = subject._driver_api_login(tag)
        assert str(api.driver_id) == "1002", "当前不是目标测试司机，禁止付款"
        subject.current_order_no = ORDER
        subject._api_bound_order_no = ORDER
        api.order_no = ORDER
        state = api.get_order_status(ORDER)
        assert state["order_no"] == ORDER and state["status"] in ("unpaid", "completed")
        subject._android_back_to_home(tag)
        if state["status"] == "unpaid":
            subject._android_wait_current_payment(tag)
            assert subject._android_complete_payment(tag) is True, "付款渠道提交未确认，禁止重试"
        proof = api.wait_completed(ORDER, timeout=90)
        subject._api_completion_evidence = proof
        subject.completed_order_no = ORDER
        subject._android_back_to_home(tag)
        assert subject._is_passenger_home(subject._passenger_root())
        report = Path(__file__).resolve().parents[2] / "report" / ("current_order_" + ORDER + "_result.json")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(proof, ensure_ascii=False, indent=2))
    finally:
        if api is not None:
            api.close()
        C.teardown_class()


def test_default_alipay_only_confirms_once_without_clicking_channel_label():
    subject, _ = subject_for(bill())
    subject._android_get_all_texts = Mock(return_value=["Alipay HK", "確認支付 5 HKD"])
    subject._click_text = Mock()
    subject._android_select_postpaid_channel("alipay", "alipay")
    subject._click_text.assert_called_once_with(["確認支付", "确认支付"])


def test_missing_postpaid_confirm_is_not_assumed_to_be_submitted():
    subject, _ = subject_for(bill())
    subject._android_get_all_texts = Mock(return_value=["Alipay HK", "確認支付 5 HKD"])
    subject._click_text = Mock(side_effect=RuntimeError("确认按钮缺失"))
    with pytest.raises(RuntimeError, match="缺失"):
        subject._android_select_postpaid_channel("alipay", "alipay")
    subject._click_text.assert_called_once()


@pytest.mark.skipif(os.environ.get("HK_ALIPAY_CHANNEL_RESUME_SMOKE") != "1", reason="仅显式开启时继续当前已打开Alipay渠道")
def test_real_continue_open_alipay_channel_without_reconfirming_or_new_order():
    from cases.main_flow_cases.JRYG_test_android_meter_epayment_alipay_order import TestMeterEpaymentAlipayAndroid as C

    order_no = "26C6R41WECQ2"
    C.setup_class()
    subject = C()
    api = None
    tag = "当前已打开Alipay渠道续付"
    try:
        api = subject._driver_api_login(tag)
        assert str(api.driver_id) == "1002"
        subject.current_order_no = order_no
        subject._api_bound_order_no = order_no
        api.order_no = order_no
        state = api.get_order_status(order_no)
        assert state["order_no"] == order_no and state["status"] in ("unpaid", "completed")
        if state["status"] == "unpaid":
            assert subject.client.driver.current_package in {"com.vivo.browser", "com.android.chrome", "com.android.browser"}
            texts = subject._android_get_all_texts(subject.client)
            assert "simulation-wallet" in texts and order_no in texts and texts.count("HKD 5.00") == 2
            subject._postpaid_submission_started = True
            subject._android_complete_alipay_payment(tag)
        proof = api.wait_completed(order_no, timeout=90)
        subject._api_completion_evidence = proof
        subject.completed_order_no = order_no
        subject._android_back_to_home(tag)
        assert subject._is_passenger_home(subject._passenger_root())
        report = Path(__file__).resolve().parents[2] / "report" / ("current_order_" + order_no + "_result.json")
        report.write_text(json.dumps(proof, ensure_ascii=False, indent=2))
    finally:
        if api is not None:
            api.close()
        C.teardown_class()
