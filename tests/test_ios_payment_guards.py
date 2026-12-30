"""付款前异常保护：只使用XML与Mock，不读取凭据或操作设备。"""
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock
import xml.etree.ElementTree as ET
import json
import sys

import pytest

# 支持 IDE 的“运行 Python 文件”；先交给 pytest，再由其导入业务模块和执行 fixture。
# 显式限定本文件，避免 pytest.ini 默认收集 cases 下的真机订单用例。
if __name__ == "__main__":
    test_file = Path(__file__).resolve()
    project_root = test_file.parent.parent
    sys.path.insert(0, str(project_root))
    raise SystemExit(pytest.main([
        "-c", str(project_root / "pytest.ini"),
        "--confcutdir", str(test_file.parent),
        "-o", "python_files=test_*.py",
        str(test_file), "-q",
    ] + sys.argv[1:]))

import requests

from ui_framework import JRYG_ios_payment as payment
from ui_framework.JRYG_ios_ui_base import iOSBase
from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID
from ui_framework.JRYG_page_monitor import IOSPage

ORDER = "TEST-BOUND-ORDER"


def node(parent, kind, label="", **attrs):
    return ET.SubElement(parent, "XCUIElementType" + kind, label=label, visible="true", enabled="true", **attrs)


def fee_page(amount="5.00", confirm="5.00", order=ORDER, selected="true"):
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID)
    body = node(root, "Other")
    node(body, "StaticText", "行程結束")
    node(body, "StaticText", "訂單編號 " + order)
    node(body, "StaticText", "應付金額 " + amount + " HKD")
    node(body, "StaticText", "Alipay HK", selected=selected)
    node(body, "StaticText", "信用卡或扣帳卡", selected=selected)
    node(body, "Button", "確認支付 " + confirm + " HKD")
    return root


def card_page():
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID)
    web = node(root, "WebView", x="0", y="0", width="393", height="852")
    for index, label in enumerate(("卡號", "月 / 年", "CVV", "持卡人姓名")):
        row = node(web, "Other")
        node(row, "StaticText", label)
        node(row, "TextField", placeholderValue=label, x="40", y=str(100 + index * 60), width="300", height="25")
    node(web, "Button", "請支付")
    return root


def recorded_bank_page():
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID,
                      visible="true", enabled="true", x="0", y="0", width="393", height="852")
    web = root
    for _ in range(3):
        web = node(web, "WebView", x="0", y="54", width="393", height="798")
    container = node(web, "Other", x="0", y="0", width="393", height="798")
    document = node(container, "Other", x="0", y="0", width="393", height="798")
    document.set("visible", "false")
    body = document
    for _ in range(3):
        body = node(body, "Other", x="0", y="54", width="393", height="798")
    panel = node(body, "Other", x="0", y="253", width="393", height="599")
    for text in ("需付總額", "HK$", "5.00", "付款方式", "銀行卡"):
        node(panel, "StaticText", text)
    group = node(panel, "Other", x="40", y="517", width="313", height="181")
    for label, x, y, width in (("卡號", "57", "531", "271"), ("月 / 年", "57", "595", "110"),
                               ("CVV 碼", "218", "595", "86"), ("持卡人姓名", "57", "659", "271")):
        node(group, "TextField", placeholderValue=label, value=label, x=x, y=y, width=width, height="25")
    footer = node(panel, "Other", x="0", y="253", width="393", height="10")
    footer.set("visible", "false")
    node(footer, "Button", "請支付 HK$ 5.00", x="16", y="746", width="361", height="48")
    return root


def focus_bank_page(root, roles=(0,)):
    parents = {child: parent for parent in root.iter() for child in parent}
    fields = list(root.iter("XCUIElementTypeTextField"))
    panel = parents[parents[fields[0]]]
    shifted = {}
    for current in list(panel.iter()) + [parents[panel], parents[parents[panel]], parents[parents[parents[panel]]]]:
        if current.get("y") is not None:
            shifted[current] = current.get("y")
            current.set("y", str(float(current.get("y")) - 258))
    panel[0].set("visible", "false")
    group = parents[fields[0]]
    for index in roles:
        field = fields[index]
        x, y, width, _ = payment.payment_node_bounds(field)
        field.set("y", str(y + 9))
        prompt = node(group, "Other", x=str(x), y=str(y - 9), width=str(width + 8), height="19")
        node(prompt, "StaticText", field.get("placeholderValue"), x=str(x), y=str(y - 7), width="25", height="14")
        field.attrib.pop("placeholderValue", None)
        field.set("value", "")
    window = node(root, "Window", x="0", y="0", width="393", height="852")
    window.set("visible", "false")
    full = node(window, "Other", x="0", y="0", width="393", height="852")
    full.set("visible", "false")
    wrapper = node(full, "Other", x="0", y="517", width="393", height="335")
    wrapper.set("visible", "false")
    toolbar = node(wrapper, "Toolbar", x="0", y="517", width="393", height="44")
    done = node(toolbar, "Button", "完成", x="335", y="517", width="58", height="44")
    node(wrapper, "Keyboard", x="0", y="561", width="393", height="233")
    return shifted, window, done


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(payment, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(requests.sessions.Session, "request", Mock(side_effect=AssertionError("禁止真实接口")))
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(payment.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(payment.time, "sleep", lambda seconds: setattr(clock, "now", clock.now + seconds))
    return clock


@pytest.mark.parametrize("value", [None, "", "NaN", "Infinity", float("nan"), float("inf"),
                                  "-1", "0", 0, True, "1.001", "5 HKD", [], "1e2"])
def test_invalid_amount_never_used(value):
    with pytest.raises(RuntimeError):
        payment.payment_amount(value)


def test_fee_order_amount_and_confirm_use_same_native_snapshot():
    evidence = payment.postpaid_native_evidence(fee_page(), ORDER, "5")
    assert evidence["order_no"] == ORDER and evidence["amount"] == Decimal("5")
    assert evidence["button"].get("label") == "確認支付 5.00 HKD"


def native_fee_card(root, amount="5HKD", details="費用明細"):
    body = root[0]
    body.remove(body[2])
    card = node(node(body, "Other"), "Other")
    fee = node(card, "StaticText", amount, name=amount, value=amount)
    detail_button = node(card, "Button", details)
    node(detail_button, "StaticText", details)
    node(card, "StaticText", "全程19.7公里，1分鐘")
    body.find("XCUIElementTypeButton").set("label", "確認支付5HKD")
    return card, fee, detail_button


@pytest.mark.parametrize("amount, details", [("5HKD", "費用明細"), ("5.00 HKD", "费用明细")])
def test_native_fee_card_uses_amount_next_to_details_button(amount, details):
    root = fee_page()
    native_fee_card(root, amount, details)
    node(root[0], "StaticText", "99HKD")  # 其他页面区域的金额不能作为费用证据
    evidence = payment.postpaid_native_evidence(root, ORDER, "5")
    assert evidence["amount"] == Decimal("5")
    assert evidence["button"].get("label") == "確認支付5HKD"


@pytest.mark.parametrize("fault", ["different_container", "static_details", "hidden_fee", "disabled_details",
                                 "no_currency", "second_amount", "value_conflict", "duplicate_details",
                                 "confirm_mismatch", "bill_mismatch"])
def test_native_fee_card_rejects_missing_ambiguous_or_mismatched_amount(fault):
    root = fee_page()
    card, fee, details = native_fee_card(root)
    bill = "5"
    if fault == "different_container":
        card.remove(fee)
        root[0].append(fee)
    elif fault == "static_details":
        details.tag = "XCUIElementTypeStaticText"
    elif fault == "hidden_fee":
        fee.set("visible", "false")
    elif fault == "disabled_details":
        details.set("enabled", "false")
    elif fault == "no_currency":
        for key in ("label", "name", "value"):
            fee.set(key, "5")
    elif fault == "second_amount":
        node(card, "StaticText", "5HKD")
    elif fault == "value_conflict":
        fee.set("value", "6HKD")
    elif fault == "duplicate_details":
        node(card, "Button", "費用明細")
    elif fault == "confirm_mismatch":
        root[0].find("XCUIElementTypeButton").set("label", "確認支付6HKD")
    else:
        bill = "6"
    with pytest.raises(RuntimeError):
        payment.postpaid_native_evidence(root, ORDER, bill)


@pytest.mark.parametrize("fault", ["wrong_order", "missing_order", "duplicate_order", "no_end", "duplicate_end",
                                 "no_fee", "duplicate_fee", "confirm_mismatch", "bill_mismatch", "no_confirm",
                                 "duplicate_confirm", "disabled", "parent_hidden", "alert", "other_app", "web_only",
                                 "refund", "negative", "nan"])
def test_postpaid_missing_ambiguous_or_conflicting_evidence_blocks_payment(fault):
    root = fee_page()
    body = root[0]
    bill = "5"
    if fault == "wrong_order":
        body[1].set("label", "訂單編號 OTHER-ORDER")
    elif fault == "missing_order":
        body.remove(body[1])
    elif fault == "duplicate_order":
        node(body, "StaticText", "訂單編號 " + ORDER)
    elif fault == "no_end":
        body.remove(body[0])
    elif fault == "duplicate_end":
        node(body, "StaticText", "行程結束")
    elif fault == "no_fee":
        body.remove(body[2])
    elif fault == "duplicate_fee":
        node(body, "StaticText", "應付金額 5.00 HKD")
    elif fault == "confirm_mismatch":
        body[-1].set("label", "確認支付 6.00 HKD")
    elif fault == "bill_mismatch":
        bill = "6"
    elif fault == "no_confirm":
        body.remove(body[-1])
    elif fault == "duplicate_confirm":
        node(body, "Button", "確認支付 5.00 HKD")
    elif fault == "disabled":
        body[-1].set("enabled", "false")
    elif fault == "parent_hidden":
        body.set("visible", "false")
    elif fault == "alert":
        node(root, "Alert", "权限")
    elif fault == "other_app":
        root.set("bundleId", "com.example.other")
    elif fault == "web_only":
        body.tag = "XCUIElementTypeWebView"
    elif fault == "refund":
        node(body, "StaticText", "退款处理中")
    elif fault == "negative":
        body[2].set("label", "應付金額 -5 HKD")
    else:
        body[2].set("label", "應付金額 NaN HKD")
    with pytest.raises(RuntimeError):
        payment.postpaid_native_evidence(root, ORDER, bill)


@pytest.mark.parametrize("bill", [None, ""])
def test_empty_bill_only_uses_same_order_native_fee(bill):
    assert payment.postpaid_native_evidence(fee_page(), ORDER, bill)["amount"] == Decimal("5")
    with pytest.raises(RuntimeError):
        payment.postpaid_native_evidence(fee_page(amount=""), ORDER, bill)


@pytest.fixture
def postpaid_ui():
    root = fee_page()
    ui = iOSBase()
    ui.client = Mock()
    ui._ios_get_source_xml = Mock(side_effect=lambda: ET.tostring(root, encoding="unicode"))
    ui._ios_ensure_monitor = Mock(return_value=Mock(inspect=Mock(side_effect=lambda **kwargs: IOSPage(
        ET.tostring(root, encoding="unicode")))))
    ui.driver_ui = SimpleNamespace(backend="api", bound_order_no=ORDER, order_no=ORDER,
                                  awaiting_new_order=False, submitted_bill={"order_no": ORDER, "amount": "5"},
                                  query_bound_order_status=Mock(return_value={"order_no": ORDER,
                                  "source": "/driverApi/order/tripDetail", "order_status": 8,
                                  "pay_status": 0, "resolution": "unresolved"}))
    button = Mock(displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [button]
    return ui, root, button


@pytest.mark.parametrize("fault", ["api_unknown", "already_paid", "wrong_api_order", "api_string", "driver_mismatch",
                                 "passenger_mismatch", "orchestration_mismatch", "wrong_bill", "unbound", "ui_only"])
def test_api_and_three_order_bindings_must_agree_before_any_payment(postpaid_ui, fault):
    ui, root, button = postpaid_ui
    driver = ui.driver_ui
    status = driver.query_bound_order_status.return_value
    if fault == "api_unknown":
        status["resolution"] = "unknown"
    elif fault == "already_paid":
        status["pay_status"] = 1
    elif fault == "wrong_api_order":
        status["order_no"] = "OTHER"
    elif fault == "api_string":
        status["pay_status"] = "0"
    elif fault == "driver_mismatch":
        driver.order_no = "OTHER"
    elif fault == "passenger_mismatch":
        ui.passenger_order_no = "OTHER"
    elif fault == "orchestration_mismatch":
        ui._postpaid_bound_order = "OTHER"
    elif fault == "wrong_bill":
        driver.submitted_bill["order_no"] = "OTHER"
    elif fault == "unbound":
        driver.bound_order_no = None
    else:
        driver.backend = "ui"
    with pytest.raises(RuntimeError):
        ui._ios_select_postpaid_channel("offline", "bankcard")
    button.tap.assert_not_called()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("channel", ["bankcard", "alipay"])
@pytest.mark.parametrize("uncertain", [False, True])
def test_selected_channel_never_reselected_and_confirmation_only_once(postpaid_ui, channel, uncertain):
    ui, root, button = postpaid_ui
    if uncertain:
        button.tap.side_effect = OSError("private-payment-detail")
        with pytest.raises(RuntimeError, match="响应未知"):
            ui._ios_select_postpaid_channel("offline", channel)
    else:
        ui._ios_select_postpaid_channel("offline", channel)
    button.tap.assert_called_once()
    assert ui._postpaid_confirm_attempted is True
    with pytest.raises(RuntimeError, match="只允许查询"):
        ui._ios_select_postpaid_channel("offline", channel)
    button.tap.assert_called_once()
    ui.client.click.assert_not_called()


def postpaid_icon_rows(root, chosen):
    body = root[0]
    panel = node(body, "Other")
    rows = {}
    for label in ("Alipay HK", "信用卡或扣帳卡"):
        channel = next(child for child in body if child.get("label") == label)
        body.remove(channel)
        channel.attrib.pop("selected", None)
        channel.set("value", label)
        row = node(panel, "Other")
        row.append(channel)
        icon = node(row, "Image", name=("slm_icon_finish_pay_select" if label == chosen
                                       else "slm_main_select_cicle_no_select"))
        rows[label] = (row, channel, icon)
    return rows


@pytest.mark.parametrize("channel, label", [("alipay", "Alipay HK"), ("bankcard", "信用卡或扣帳卡")])
def test_postpaid_selected_icon_skips_channel_tap(postpaid_ui, channel, label):
    ui, root, confirm = postpaid_ui
    postpaid_icon_rows(root, label)
    ui._ios_select_postpaid_channel("offline", channel)
    confirm.tap.assert_called_once()
    assert getattr(ui, "_postpaid_channel_attempted", False) is False


def test_postpaid_bankcard_waits_for_selected_icon_before_confirm(postpaid_ui):
    ui, root, confirm = postpaid_ui
    rows = postpaid_icon_rows(root, "Alipay HK")
    channel_control = Mock(displayed=True, enabled=True)

    def change_channel():
        rows["Alipay HK"][2].set("name", "slm_main_select_cicle_no_select")
        rows["信用卡或扣帳卡"][2].set("name", "slm_icon_finish_pay_select")

    channel_control.tap.side_effect = change_channel
    ui.client.return_value.find_elements.side_effect = [[channel_control], [confirm]]
    ui._ios_select_postpaid_channel("offline", "bankcard")
    channel_control.tap.assert_called_once()
    confirm.tap.assert_called_once()


@pytest.mark.parametrize("fault", ["both_selected", "hidden_icon", "duplicate_icon", "explicit_conflict", "wrong_row"])
def test_postpaid_ambiguous_icons_do_not_submit(postpaid_ui, fault):
    ui, root, confirm = postpaid_ui
    rows = postpaid_icon_rows(root, "Alipay HK")
    row, channel, icon = rows["信用卡或扣帳卡"]
    if fault == "both_selected":
        icon.set("name", "slm_icon_finish_pay_select")
    elif fault == "hidden_icon":
        icon.set("visible", "false")
    elif fault == "duplicate_icon":
        node(row, "Image", name="slm_main_select_cicle_no_select")
    elif fault == "explicit_conflict":
        channel.set("selected", "true")
    else:
        row.remove(icon)
        rows["Alipay HK"][0].append(icon)
    with pytest.raises(RuntimeError):
        ui._ios_select_postpaid_channel("offline", "alipay")
    confirm.tap.assert_not_called()


def test_unconfirmed_channel_readback_never_submits(postpaid_ui):
    ui, root, button = postpaid_ui
    root[0][4].set("selected", "false")
    with pytest.raises(TimeoutError, match="选中状态未确认"):
        ui._ios_select_postpaid_channel("offline", "bankcard")
    button.tap.assert_called_once()
    assert getattr(ui, "_postpaid_confirm_attempted", False) is False


@pytest.mark.parametrize("fault", ["missing", "duplicate", "hidden", "disabled", "wrong_type", "other_app",
                                 "hidden_parent", "disabled_parent", "alert", "failed", "no_web", "two_webs"])
def test_bank_field_requires_semantic_unique_visible_enabled_form(fault):
    root = card_page()
    web, row = root[0], root[0][0]
    field = row[-1]
    if fault == "missing":
        row.remove(field)
    elif fault == "duplicate":
        node(row, "TextField", placeholderValue="卡號")
    elif fault == "hidden":
        field.set("visible", "false")
    elif fault == "disabled":
        field.set("enabled", "false")
    elif fault == "wrong_type":
        field.tag = "XCUIElementTypeTextView"
    elif fault == "other_app":
        root.set("bundleId", "com.example.other")
    elif fault == "hidden_parent":
        row.set("visible", "false")
    elif fault == "disabled_parent":
        row.set("enabled", "false")
    elif fault == "alert":
        node(root, "Alert")
    elif fault == "failed":
        node(web, "StaticText", "Payment Failed")
    elif fault == "no_web":
        web.tag = "XCUIElementTypeOther"
    else:
        root.append(ET.fromstring(ET.tostring(web)))
    with pytest.raises(RuntimeError):
        payment.labelled_bank_field(root, ("卡號", "Card Number"))


def test_same_parent_card_label_locates_field_without_input_index():
    root = card_page()
    root[0][0][-1].attrib.pop("placeholderValue")
    assert payment.labelled_bank_field(root, ("卡號",)) is root[0][0][-1]


@pytest.mark.parametrize("fault", ["missing", "duplicate", "disabled", "keyboard", "wrong_text"])
def test_bank_submit_never_uses_fallback_button(fault):
    root = card_page()
    if fault == "missing":
        root[0].remove(root[0][-1])
    elif fault == "duplicate":
        node(root[0], "Button", "請支付")
    elif fault == "disabled":
        root[0][-1].set("enabled", "false")
    elif fault == "keyboard":
        node(root, "Keyboard")
    else:
        root[0][-1].set("label", "確認取消")
    with pytest.raises(RuntimeError):
        payment.bank_submit_button(root)


@pytest.fixture
def bank_ui():
    root = card_page()
    ui = iOSBase()
    ui.client = Mock()
    ui._ios_get_source_xml = Mock(side_effect=lambda: ET.tostring(root, encoding="unicode"))
    ui._ios_handle_otp_page = Mock()
    controls = {}
    for index, field in enumerate(root.findall(".//XCUIElementTypeTextField")):
        element = Mock(displayed=True, enabled=True, value="", id="field-" + str(index))
        element.clear_text.side_effect = lambda target=element: setattr(target, "value", "")
        controls[payment.payment_node_xpath(root, field)] = element
    button = Mock(displayed=True, enabled=True, id="pay-button")
    controls[payment.payment_node_xpath(root, root[0][-1])] = button
    ui.client.side_effect = lambda **kwargs: Mock(find_elements=Mock(return_value=[controls[kwargs["xpath"]]]))
    return ui, root, list(controls.values())[:-1], button


@pytest.mark.parametrize("uncertain", [None, "tap", "clear", "input", "submit"])
def test_bank_unknown_action_is_never_repeated_or_coordinate_fallback(bank_ui, monkeypatch, uncertain):
    ui, root, fields, button = bank_ui
    for key, value in (("TEST_CARD_NUMBER", "offline-card"), ("TEST_CARD_EXPIRY", "01/30"),
                       ("TEST_CARD_CVV", "offline-cvv"), ("TEST_CARD_HOLDER", "offline-name")):
        monkeypatch.setattr("ui_framework.JRYG_ios_ui_elements." + key, value)
    if uncertain:
        action = {"tap": fields[0].tap, "clear": fields[0].clear_text, "input": fields[0].set_text,
                  "submit": button.tap}[uncertain]
        action.side_effect = OSError("private-card-detail")
        with pytest.raises(RuntimeError):
            ui._ios_fill_bank_card_form("offline")
        action.assert_called_once()
        if uncertain != "submit":
            button.tap.assert_not_called()
    else:
        assert ui._ios_fill_bank_card_form("offline") is True
        for field in fields:
            field.tap.assert_called_once()
            field.clear_text.assert_called_once()
            field.set_text.assert_called_once()
        button.tap.assert_called_once()
        ui._ios_handle_otp_page.assert_called_once()
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    ui.client.click.assert_not_called()
    ui.client.send_keys.assert_not_called()


@pytest.mark.parametrize("document_hidden,footer_hidden", [(True, True), (True, False), (False, True), (False, False)])
def test_recorded_bank_document_and_footer_compatibility_is_scoped(document_hidden, footer_hidden):
    root = recorded_bank_page()
    hidden = [node for node in root.iter("XCUIElementTypeOther") if node.get("visible") == "false"]
    hidden[0].set("visible", "false" if document_hidden else "true")
    hidden[1].set("visible", "false" if footer_hidden else "true")
    original = ET.tostring(root)
    form, nodes, _ = payment.bank_card_context(root)
    assert form is list(root.iter("XCUIElementTypeWebView"))[-1]
    for labels in payment.BANK_CARD_FIELD_LABELS:
        assert payment.labelled_bank_field(root, labels).tag == "XCUIElementTypeTextField"
    assert payment.bank_button_amount(payment.bank_submit_button(root)) == Decimal("5")
    assert sum(node.get("visible") == "false" for node in nodes) == document_hidden + footer_hidden
    assert ET.tostring(root) == original
    raw, _ = payment.payment_native_nodes(root, (PASSENGER_BUNDLE_ID,))
    assert (root.find(".//XCUIElementTypeTextField") in raw) is (not document_hidden)


@pytest.mark.parametrize("fault", ["doc_width", "doc_height", "doc_x", "doc_y", "second_hidden", "web_hidden",
                                   "web_disabled", "outer_web_bounds", "four_webs", "footer_width", "footer_y", "footer_height", "footer_disabled",
                                   "extra_footer_button", "field_hidden", "field_disabled", "field_outside",
                                   "button_outside", "duplicate_field", "unknown_field", "two_webs", "missing_header",
                                   "hidden_header", "duplicate_title", "amount_mismatch", "missing_currency",
                                   "duplicate_amount", "wrong_button", "other_app", "safari", "dialog", "failed"])
def test_recorded_bank_layout_never_relaxes_unknown_hidden_or_ambiguous_controls(fault):
    root = recorded_bank_page()
    parents = {child: parent for parent in root.iter() for child in parent}
    fields = list(root.iter("XCUIElementTypeTextField"))
    webs = list(root.iter("XCUIElementTypeWebView"))
    document, footer = [node for node in root.iter("XCUIElementTypeOther") if node.get("visible") == "false"]
    panel = parents[footer]
    button = footer[0]
    if fault.startswith("doc_"):
        document.set({"doc_width": "width", "doc_height": "height", "doc_x": "x", "doc_y": "y"}[fault], "1")
    elif fault == "second_hidden":
        document[0].set("visible", "false")
    elif fault in ("web_hidden", "web_disabled"):
        webs[0].set("visible" if fault == "web_hidden" else "enabled", "false")
    elif fault == "outer_web_bounds":
        webs[0].set("height", "100")
    elif fault == "four_webs":
        root.remove(webs[0])
        wrapper = node(root, "WebView", x="0", y="54", width="393", height="798")
        wrapper.append(webs[0])
    elif fault.startswith("footer_"):
        footer.set({"footer_width": "width", "footer_y": "y", "footer_height": "height",
                    "footer_disabled": "enabled"}[fault], "false" if fault == "footer_disabled" else "11")
    elif fault == "extra_footer_button":
        node(footer, "Button", "SDK authorization")
    elif fault in ("field_hidden", "field_disabled"):
        fields[0].set("visible" if fault == "field_hidden" else "enabled", "false")
    elif fault == "field_outside":
        fields[0].set("x", "390")
    elif fault == "button_outside":
        button.set("y", "850")
    elif fault == "duplicate_field":
        parents[fields[0]].append(ET.fromstring(ET.tostring(fields[0])))
    elif fault == "unknown_field":
        fields[-1].set("placeholderValue", "unknown"); fields[-1].set("value", "unknown")
    elif fault == "two_webs":
        root.append(ET.fromstring(ET.tostring(root[0])))
    elif fault == "missing_header":
        panel[3].set("label", "unknown")
    elif fault == "hidden_header":
        panel[3].set("visible", "false")
    elif fault == "duplicate_title":
        node(panel, "StaticText", "需付總額")
    elif fault == "amount_mismatch":
        panel[2].set("label", "6.00")
    elif fault == "missing_currency":
        panel[1].set("label", "USD")
    elif fault == "duplicate_amount":
        node(panel, "StaticText", "6.00")
    elif fault == "wrong_button":
        button.set("label", "確認取消")
    elif fault in ("other_app", "safari"):
        root.set("bundleId", "com.apple.mobilesafari" if fault == "safari" else "com.example.other")
    elif fault == "dialog":
        node(root, "Other", name="SFDialogView")
    else:
        node(panel, "StaticText", "Payment Failed")
    with pytest.raises(RuntimeError):
        payment.bank_submit_button(root)


@pytest.fixture
def recorded_bank_ui(monkeypatch):
    root = recorded_bank_page()
    ui = iOSBase()
    ui.client = Mock()
    ui._ios_get_source_xml = Mock(side_effect=lambda: ET.tostring(root, encoding="unicode"))
    ui._ios_handle_otp_page = Mock()
    controls = {}
    elements = []
    for index, field in enumerate(root.iter("XCUIElementTypeTextField")):
        element = Mock(displayed=True, enabled=True, value=field.get("placeholderValue"), id="recorded-field-" + str(index))
        element.clear_text.side_effect = lambda target=element: setattr(target, "value", "")

        def input_value(value, target=element, xml_field=field):
            target.value = value
            xml_field.set("value", value)

        element.set_text.side_effect = input_value
        elements.append(element)
        controls[payment.payment_node_xpath(root, field)] = element
    button = Mock(displayed=True, enabled=True, id="recorded-pay-button")
    controls[payment.payment_node_xpath(root, root.find(".//XCUIElementTypeButton"))] = button
    ui.client.side_effect = lambda **kwargs: Mock(find_elements=Mock(return_value=[controls[kwargs["xpath"]]]))
    for key, value in (("TEST_CARD_NUMBER", "offline-card"), ("TEST_CARD_EXPIRY", "01/30"),
                       ("TEST_CARD_CVV", "offline-cvv"), ("TEST_CARD_HOLDER", "offline-holder")):
        monkeypatch.setattr("ui_framework.JRYG_ios_ui_elements." + key, value)
    return ui, root, elements, button


@pytest.mark.parametrize("uncertain", [None, "input", "submit"])
def test_recorded_bank_form_single_fill_and_submit_lock_survives_layout_compatibility(recorded_bank_ui, uncertain):
    ui, _, fields, button = recorded_bank_ui
    action = fields[0].set_text if uncertain == "input" else button.tap
    if uncertain:
        action.side_effect = OSError("PRIVATE-PAYMENT-CONTENT")
        with pytest.raises(RuntimeError):
            ui._ios_fill_bank_card_form("offline")
        action.assert_called_once()
        if uncertain == "input":
            button.tap.assert_not_called()
    else:
        assert ui._ios_fill_bank_card_form("offline") is True
        for field in fields:
            field.tap.assert_called_once(); field.clear_text.assert_called_once(); field.set_text.assert_called_once()
        button.tap.assert_called_once()
        ui._ios_handle_otp_page.assert_called_once()
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    ui.client.click.assert_not_called()
    ui.client.send_keys.assert_not_called()


@pytest.mark.parametrize("fault", ["hidden", "disabled", "duplicate", "missing_id", "changed_amount"])
def test_recorded_bank_pay_final_live_recheck_still_required(recorded_bank_ui, fault):
    ui, root, _, button = recorded_bank_ui
    pay_xpath = payment.payment_node_xpath(root, payment.bank_submit_button(root))
    original_selector = ui.client.side_effect
    reads = []

    def selector(**kwargs):
        result = original_selector(**kwargs)
        if kwargs["xpath"] == pay_xpath:
            reads.append(True)
            if len(reads) == 1 and fault == "changed_amount":
                next(node for node in root.iter("XCUIElementTypeStaticText") if node.get("label") == "5.00").set("label", "6.00")
                root.find(".//XCUIElementTypeButton").set("label", "請支付 HK$ 6.00")
            if len(reads) == 2:
                if fault in ("hidden", "disabled"):
                    live = Mock(id=button.id, displayed=fault != "hidden", enabled=fault != "disabled")
                    result.find_elements.return_value = [live]
                elif fault == "duplicate":
                    result.find_elements.return_value = [button, Mock()]
                elif fault == "missing_id":
                    button.id = None
        return result

    ui.client.side_effect = selector
    with pytest.raises(RuntimeError):
        ui._ios_fill_bank_card_form("offline")
    button.tap.assert_not_called()
    assert getattr(ui, "_bank_submit_attempted", False) is False
    ui._ios_handle_otp_page.assert_not_called()
    ui.client.click.assert_not_called()


def scrolled_holder_pages():
    anchor = recorded_bank_page()
    shell = node(anchor, "Other")
    outer = anchor[0]
    anchor.remove(outer)
    shell.append(outer)
    for n in anchor.iter("XCUIElementTypeStaticText"):
        if n.get("label") in ("付款方式", "銀行卡"):
            n.attrib.update(x="16", y="300" if n.get("label") == "付款方式" else "370", width="64", height="16")
    root = ET.fromstring(ET.tostring(anchor))
    focus_bank_page(root, (3,))
    # 键盘出现后，WebView 外多一个原生兄弟；WebView 内仅整体滚动。
    root.insert(0, ET.Element("XCUIElementTypeOther", visible="true", enabled="true"))
    title = next(n for n in root.iter("XCUIElementTypeStaticText") if n.get("label") == "付款方式")
    title.set("visible", "false")
    title.set("y", "-1")
    card = next(n for n in root.iter("XCUIElementTypeStaticText") if n.get("label") == "銀行卡")
    card.set("y", "69")
    return anchor, root, title, card


def test_scrolled_holder_uses_same_webview_without_authorizing_payment():
    anchor, root, _, _ = scrolled_holder_pages()
    labels = payment.BANK_CARD_FIELD_LABELS[3]
    field = payment.anchored_bank_field(root, labels, anchor)
    assert field is list(root.iter("XCUIElementTypeTextField"))[3]
    ui = iOSBase()
    ui._ios_get_source_xml = Mock(return_value=ET.tostring(root, encoding="unicode"))
    element = Mock(displayed=True, enabled=True, id="same-holder")
    ui.client = Mock(return_value=Mock(find_elements=Mock(return_value=[element])))
    original_xpath = payment.payment_node_xpath(anchor, payment.labelled_bank_field(anchor, labels))
    assert ui._ios_wait_bank_field_focus("offline", labels, anchor, original_xpath, element.id) is element
    assert ui._ios_get_source_xml.call_count == 2
    assert ui._bank_focus_state["stable_reads"] == 2
    element.tap.assert_not_called()
    element.set_text.assert_not_called()
    with pytest.raises(RuntimeError):
        payment.bank_submit_button(root)


@pytest.mark.parametrize("fault", ["no_keyboard", "hidden_in_view", "missing_title", "duplicate_title", "card_hidden",
                                  "different_scroll", "field_duplicate", "amount_changed", "web_replaced", "other_role"])
def test_scrolled_holder_requires_unique_anchored_evidence(fault):
    anchor, root, title, card = scrolled_holder_pages()
    parents = {c: n for n in root.iter() for c in n}
    role = 3
    if fault == "no_keyboard":
        next(root.iter("XCUIElementTypeKeyboard")).set("visible", "false")
    elif fault == "hidden_in_view":
        title.set("y", "100")
    elif fault == "missing_title":
        parents[title].remove(title)
    elif fault == "duplicate_title":
        parents[title].append(ET.fromstring(ET.tostring(title)))
    elif fault == "card_hidden":
        card.set("visible", "false")
    elif fault == "different_scroll":
        card.set("y", "225")
    elif fault == "field_duplicate":
        field = list(root.iter("XCUIElementTypeTextField"))[-1]
        parents[field].append(ET.fromstring(ET.tostring(field)))
    elif fault == "amount_changed":
        next(n for n in root.iter("XCUIElementTypeButton") if payment.bank_button_amount(n)).set("label", "請支付 HK$ 6.00")
    elif fault == "web_replaced":
        root.append(ET.fromstring(ET.tostring(next(root.iter("XCUIElementTypeWebView")))))
    else:
        role = 0
    with pytest.raises(RuntimeError):
        payment.anchored_bank_field(root, payment.BANK_CARD_FIELD_LABELS[role], anchor)


@pytest.mark.parametrize("role", range(4))
def test_focused_bank_field_uses_unique_floating_label_and_anchor_without_enabling_payment(role):
    anchor = recorded_bank_page()
    root = ET.fromstring(ET.tostring(anchor))
    focus_bank_page(root, (role,))
    field = payment.anchored_bank_field(root, payment.BANK_CARD_FIELD_LABELS[role], anchor)
    assert field is list(root.iter("XCUIElementTypeTextField"))[role]
    assert not field.get("placeholderValue")
    with pytest.raises(RuntimeError):
        payment.bank_submit_button(root)
    assert payment.bank_keyboard_done(root).get("label") == "完成"


@pytest.mark.parametrize("fault", ["missing_label", "wrong_label", "hidden_label", "far_label", "duplicate_label",
                                   "extra_field", "field_hidden", "field_disabled", "field_below_keyboard",
                                   "field_outside_web", "hidden_document_changed", "extra_hidden_parent",
                                   "web_hidden", "web_bounds", "other_app", "alert", "failed", "amount_changed"])
def test_focus_anchor_rejects_ambiguous_field_or_changed_context(fault):
    anchor = recorded_bank_page()
    root = ET.fromstring(ET.tostring(anchor))
    focus_bank_page(root)
    parents = {child: parent for parent in root.iter() for child in parent}
    field = root.find(".//XCUIElementTypeTextField")
    group = parents[field]
    label = group.find(".//XCUIElementTypeStaticText")
    if fault == "missing_label":
        parents[label].remove(label)
    elif fault == "wrong_label":
        label.set("label", "unknown")
    elif fault == "hidden_label":
        label.set("visible", "false")
    elif fault == "far_label":
        label.set("x", "200")
    elif fault == "duplicate_label":
        group.append(ET.fromstring(ET.tostring(label)))
    elif fault == "extra_field":
        group.append(ET.fromstring(ET.tostring(field)))
    elif fault in ("field_hidden", "field_disabled"):
        field.set("visible" if fault == "field_hidden" else "enabled", "false")
    elif fault in ("field_below_keyboard", "field_outside_web"):
        field.set("y" if fault == "field_below_keyboard" else "x", "800")
        label.set("y" if fault == "field_below_keyboard" else "x", "785" if fault == "field_below_keyboard" else "800")
    elif fault == "hidden_document_changed":
        next(node for node in root.iter("XCUIElementTypeOther") if node.get("visible") == "false").set("height", "10")
    elif fault == "extra_hidden_parent":
        group.set("visible", "false")
    elif fault in ("web_hidden", "web_bounds"):
        root.find(".//XCUIElementTypeWebView").set("visible" if fault == "web_hidden" else "width", "false" if fault == "web_hidden" else "100")
    elif fault == "other_app":
        root.set("bundleId", "com.example.other")
    elif fault == "alert":
        node(root, "Alert")
    elif fault == "failed":
        node(group, "StaticText", "Payment Failed")
    else:
        next(node for node in root.iter("XCUIElementTypeButton") if node.get("label").startswith("請支付")).set("label", "請支付 HK$ 6.00")
    with pytest.raises(RuntimeError):
        payment.anchored_bank_field(root, payment.BANK_CARD_FIELD_LABELS[0], anchor)


@pytest.mark.parametrize("fault", ["missing", "duplicate", "disabled", "moved", "wrong_toolbar", "wrong_window", "other_app"])
def test_keyboard_done_requires_unique_known_native_toolbar(fault):
    root = recorded_bank_page()
    _, window, done = focus_bank_page(root)
    parents = {child: parent for parent in root.iter() for child in parent}
    if fault == "missing":
        done.set("label", "付款")
    elif fault == "duplicate":
        parents[done].append(ET.fromstring(ET.tostring(done)))
    elif fault == "disabled":
        done.set("enabled", "false")
    elif fault == "moved":
        done.set("y", "746")
    elif fault == "wrong_toolbar":
        parents[done].set("height", "40")
    elif fault == "wrong_window":
        window.set("height", "100")
    else:
        root.set("bundleId", "com.example.other")
    with pytest.raises(RuntimeError):
        payment.bank_keyboard_done(root)


@pytest.fixture
def focused_bank_ui(recorded_bank_ui):
    ui, root, fields, pay = recorded_bank_ui
    controls = {}
    xml_fields = list(root.iter("XCUIElementTypeTextField"))
    for xml, live in zip(xml_fields, fields):
        controls[payment.payment_node_xpath(root, xml)] = live
    controls[payment.payment_node_xpath(root, root.find(".//XCUIElementTypeButton"))] = pay
    state = {}
    done = Mock(id="keyboard-done-live", displayed=True, enabled=True)

    def focused(index):
        if not state:
            shifted, window, xml_done = focus_bank_page(root, ())
            state.update(shifted=shifted, window=window)
            controls[payment.payment_node_xpath(root, xml_done)] = done
        xml = xml_fields[index]
        parents = {child: parent for parent in root.iter() for child in parent}
        x, y, width, _ = payment.payment_node_bounds(xml)
        xml.set("y", str(y + 9))
        prompt = node(parents[xml], "Other", x=str(x), y=str(y - 9), width=str(width + 8), height="19")
        node(prompt, "StaticText", xml.get("placeholderValue"), x=str(x), y=str(y - 7), width="25", height="14")
        xml.attrib.pop("placeholderValue", None)
        if fields[index].value in payment.BANK_CARD_FIELD_LABELS[index]:
            fields[index].value = ""
            xml.set("value", "")

    for index, live in enumerate(fields):
        live.tap.side_effect = lambda index=index: focused(index)

    def closed():
        for xml, y in state["shifted"].items():
            xml.set("y", y)
        root.remove(state["window"])
        panel = next(node for node in root.iter("XCUIElementTypeStaticText") if node.get("label") == "需付總額")
        panel.set("visible", "true")
        for xml in root.iter("XCUIElementTypeStaticText"):
            if any(xml.get("label") in role for role in payment.BANK_CARD_FIELD_LABELS):
                xml.set("y", str(float(xml.get("y")) + 258))

    done.tap.side_effect = closed
    ui.client.side_effect = lambda **kwargs: Mock(find_elements=Mock(return_value=[controls[kwargs["xpath"]]]))
    return ui, root, fields, pay, done


def test_focus_keyboard_float_labels_full_flow_remains_single_input_and_payment(focused_bank_ui):
    ui, _, fields, pay, done = focused_bank_ui
    assert ui._ios_fill_bank_card_form("offline") is True
    for live in fields:
        live.tap.assert_called_once(); live.clear_text.assert_called_once(); live.set_text.assert_called_once()
    done.tap.assert_called_once()
    pay.tap.assert_called_once()
    assert ui._bank_keyboard_close_attempted and ui._bank_submit_attempted
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    ui.client.click.assert_not_called()
    ui.client.send_keys.assert_not_called()


@pytest.mark.parametrize("phase", ["focus_tap", "focus_recheck", "clear_request", "clear_readback", "input_request"])
def test_input_failure_reports_only_stage_and_preserves_single_attempt(focused_bank_ui, phase, tmp_path, caplog):
    ui, root, fields, pay, done = focused_bank_ui
    first = fields[0]
    if phase == "focus_recheck":
        type(first).displayed = PropertyMock(side_effect=[True, OSError("PRIVATE-CARD-RESPONSE")])
    elif phase == "clear_readback":
        first.clear_text.side_effect = lambda: setattr(first, "value", "PRIVATE-CARD-RESPONSE")
    else:
        getattr(first, {"focus_tap": "tap", "clear_request": "clear_text", "input_request": "set_text"}[phase]).side_effect = OSError("PRIVATE-CARD-RESPONSE")
    with pytest.raises(RuntimeError, match=phase) as error:
        ui._ios_fill_bank_card_form("offline")
    assert "PRIVATE" not in str(error.value) and "PRIVATE" not in caplog.text
    report = json.loads(next((tmp_path / "diagnostics").glob("*_bank_form.json")).read_text())
    assert report["input_failure"]["operation"] == phase and "PRIVATE" not in json.dumps(report)
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    assert first.tap.call_count == 1 and first.set_text.call_count <= 1
    done.tap.assert_not_called(); pay.tap.assert_not_called()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault", ["unknown_done_response", "keyboard_persists", "done_disabled", "amount_after_close"])
def test_focus_flow_never_submits_when_keyboard_close_or_amount_unconfirmed(focused_bank_ui, fault):
    ui, root, _, pay, done = focused_bank_ui
    if fault == "unknown_done_response":
        done.tap.side_effect = OSError("PRIVATE-KEYBOARD-RESPONSE")
    elif fault == "keyboard_persists":
        done.tap.side_effect = None
    elif fault == "done_disabled":
        done.enabled = False
    else:
        close = done.tap.side_effect

        def changed_amount():
            close()
            next(node for node in root.iter("XCUIElementTypeStaticText") if node.get("label") == "5.00").set("label", "6.00")
            next(node for node in root.iter("XCUIElementTypeButton") if node.get("label").startswith("請支付")).set("label", "請支付 HK$ 6.00")

        done.tap.side_effect = changed_amount
    with pytest.raises((RuntimeError, TimeoutError)):
        ui._ios_fill_bank_card_form("offline")
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    assert done.tap.call_count <= 1
    pay.tap.assert_not_called()
    assert getattr(ui, "_bank_submit_attempted", False) is False
    ui.client.click.assert_not_called()


@pytest.fixture
def batch_hidden_webviews_case():
    # 批次 20261216_151545_626040 第7例，金额/文本已脱敏；包含同窗隐藏空壳。
    directory = Path(__file__).parent / "fixtures" / "bank_batch_hidden_webviews"
    return (ET.parse(directory / "root.xml").getroot(),
            ET.parse(directory / "anchor.xml").getroot())


@pytest.mark.parametrize("role", range(4))
def test_batch_hidden_webviews_do_not_break_unchanged_payment_form(batch_hidden_webviews_case, role):
    root, anchor = batch_hidden_webviews_case
    assert len(list(root.iter("XCUIElementTypeWebView"))) == 6
    assert payment.bank_form_diagnostic(ET.tostring(root, encoding="unicode"))["state"] == "ready"
    fields = list(root.iter("XCUIElementTypeTextField"))
    assert payment.anchored_bank_field(root, payment.BANK_CARD_FIELD_LABELS[role], anchor) is fields[role]
    # 自身校验也必须通过，不能将不相干隐藏空壳当作可操作表单。
    assert payment.anchored_bank_field(root, payment.BANK_CARD_FIELD_LABELS[role], root) is fields[role]
    parents = {child: parent for parent in root.iter() for child in parent}
    hidden = list(root.iter("XCUIElementTypeWebView"))[:3]
    assert all(not payment.payment_node_available(web, parents) for web in hidden)


@pytest.mark.parametrize("keep_hidden", [False, True])
def test_batch_hidden_webviews_full_flow_keeps_single_actions(focused_bank_ui, batch_hidden_webviews_case, keep_hidden):
    ui, root, fields, pay, done = focused_bank_ui
    snapshot, _ = batch_hidden_webviews_case
    if keep_hidden:
        root.insert(0, ET.fromstring(ET.tostring(next(snapshot.iter("XCUIElementTypeWebView")))))

    def selector(**kwargs):
        controls = {payment.payment_node_xpath(root, xml): live
                    for xml, live in zip(root.iter("XCUIElementTypeTextField"), fields)}
        xml_pay = next(n for n in root.iter("XCUIElementTypeButton") if payment.bank_button_amount(n) is not None)
        controls[payment.payment_node_xpath(root, xml_pay)] = pay
        xml_done = next((n for n in root.iter("XCUIElementTypeButton") if n.get("label") == "完成"), None)
        if xml_done is not None:
            controls[payment.payment_node_xpath(root, xml_done)] = done
        return Mock(find_elements=Mock(return_value=[controls[kwargs["xpath"]]]))

    ui.client.side_effect = selector
    assert ui._ios_fill_bank_card_form("offline") is True
    for field in fields:
        field.tap.assert_called_once(); field.clear_text.assert_called_once(); field.set_text.assert_called_once()
    done.tap.assert_called_once(); pay.tap.assert_called_once()
    ui._ios_handle_otp_page.assert_called_once()
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    ui.client.click.assert_not_called(); ui.client.send_keys.assert_not_called()


@pytest.mark.parametrize("changed_in_both", [False, True])
@pytest.mark.parametrize("fault", ["visible", "disabled", "bounds", "descendant_visible", "descendant_bounds",
                                   "label", "name", "value", "placeholderValue", "text", "tail",
                                   "Button", "TextField", "Link", "StaticText"])
def test_batch_hidden_webviews_reject_nonempty_or_changed_shell(batch_hidden_webviews_case, changed_in_both, fault):
    root, anchor = batch_hidden_webviews_case
    for tree in ((root, anchor) if changed_in_both else (root,)):
        shell = next(tree.iter("XCUIElementTypeWebView"))
        if fault == "visible":
            shell.set("visible", "true")
        elif fault == "disabled":
            shell.set("enabled", "false")
        elif fault == "bounds":
            shell.set("width", "100")
        elif fault == "descendant_visible":
            list(shell)[0].set("visible", "true")
        elif fault == "descendant_bounds":
            list(shell)[0].set("height", "20")
        elif fault in ("label", "name", "value", "placeholderValue"):
            list(shell)[0].set(fault, "offline-not-empty")
        elif fault in ("text", "tail"):
            setattr(list(shell)[0], fault, "offline-not-empty")
        else:
            node(shell, fault, "").set("visible", "false")
    with pytest.raises(payment.BankFieldVerificationError):
        payment.anchored_bank_field(root, payment.BANK_CARD_FIELD_LABELS[0], anchor)


@pytest.mark.parametrize("fault", ["missing_shell", "extra_shell", "changed_shell_structure", "active_hidden",
                                   "active_disabled", "active_bounds", "amount", "duplicate_role", "number_disabled",
                                   "window_changed", "dialog"])
def test_batch_hidden_webviews_do_not_relax_active_form(batch_hidden_webviews_case, fault):
    root, anchor = batch_hidden_webviews_case
    parents = {child: parent for parent in root.iter() for child in parent}
    shell = next(root.iter("XCUIElementTypeWebView"))
    form, _, _ = payment.bank_card_context(root)
    fields = list(form.iter("XCUIElementTypeTextField"))
    if fault == "missing_shell":
        parents[shell].remove(shell)
    elif fault == "extra_shell":
        parents[shell].append(ET.fromstring(ET.tostring(shell)))
    elif fault == "changed_shell_structure":
        child = next(n for n in shell.iter() if len(n) == 0)
        parents[child].remove(child)
    elif fault == "active_hidden":
        form.set("visible", "false")
    elif fault == "active_disabled":
        form.set("enabled", "false")
    elif fault == "active_bounds":
        form.set("width", "100")
    elif fault == "amount":
        pay = next(n for n in form.iter("XCUIElementTypeButton") if payment.bank_button_amount(n) is not None)
        for key in ("label", "name", "value"):
            pay.set(key, "請支付 HK$ 6.00")
    elif fault == "duplicate_role":
        for key in ("label", "name", "placeholderValue"):
            fields[1].set(key, "卡號")
    elif fault == "number_disabled":
        fields[0].set("enabled", "false")
    elif fault == "window_changed":
        payment.bank_window_scope(root).set("width", "100")
    else:
        node(root, "Alert", "offline-alert")
    with pytest.raises(payment.BankFieldVerificationError):
        payment.anchored_bank_field(root, payment.BANK_CARD_FIELD_LABELS[0], anchor)


def test_batch_hidden_webviews_fixture_text_is_sanitized(batch_hidden_webviews_case):
    safe = {"", "卡號", "卡号", "Card Number", "月 / 年", "月/年", "MM/YY", "Expiry", "有效期", "CVV 碼",
            "CVV", "CVV码", "持卡人姓名", "Name", "需付總額", "需付总额", "HK$", "HKD", "付款方式", "銀行卡",
            "完成", "Done", "5.00", "HK$ 5.00", "請支付 HK$ 5.00"}
    structural = {"type", "visible", "enabled", "x", "y", "width", "height", "selected", "focused", "bundleId"}
    text_keys = {"label", "name", "value", "placeholderValue"}
    for tree in batch_hidden_webviews_case:
        for item in tree.iter():
            assert set(item.attrib) <= structural | text_keys
            assert item.get("bundleId", "com.sunlightmobility.client") == "com.sunlightmobility.client"
            assert not (item.text or "").strip()
            for key in text_keys:
                assert item.get(key, "") in safe


@pytest.mark.parametrize("phase", ["first_lookup", "later_lookup", "keyboard_done"])
def test_bank_lookup_failure_records_safe_reason_without_raw_xml(focused_bank_ui, monkeypatch, tmp_path, caplog, phase):
    monkeypatch.chdir(tmp_path)
    ui, root, fields, pay, done = focused_bank_ui
    reason = "webview_bounds_or_visibility_changed"
    if phase == "first_lookup":
        monkeypatch.setattr(payment, "anchored_bank_field", Mock(side_effect=payment.BankFieldVerificationError(reason)))
    else:
        target_index = 0 if phase == "later_lookup" else 3
        original_set = fields[target_index].set_text.side_effect
        original_lookup = payment.anchored_bank_field
        state = {"input_done": False}

        def lookup(*args, **kwargs):
            if state["input_done"]:
                raise payment.BankFieldVerificationError(reason)
            return original_lookup(*args, **kwargs)

        if phase == "later_lookup":
            monkeypatch.setattr(payment, "anchored_bank_field", lookup)
        else:
            monkeypatch.setattr(payment, "bank_keyboard_done", Mock(side_effect=RuntimeError("PRIVATE-RESPONSE")))

        def fail_after_input(value):
            original_set(value)
            next(root.iter("XCUIElementTypeTextField")).set("value", "PRIVATE-FILLED-CARD")
            state["input_done"] = True

        fields[target_index].set_text.side_effect = fail_after_input
    with pytest.raises(RuntimeError) as error:
        ui._ios_fill_bank_card_form("offline")
    paths = list(tmp_path.rglob("*_bank_form.json"))
    assert len(paths) == 1
    failure = json.loads(paths[0].read_text())["input_failure"]
    assert failure["reason"] == ("keyboard_done_unconfirmed" if phase == "keyboard_done" else reason)
    assert failure["operation"] == ("keyboard_done_lookup" if phase == "keyboard_done" else "field_lookup")
    assert not list(tmp_path.rglob("*.xml"))
    for sentinel in ("PRIVATE-FILLED-CARD", "PRIVATE-RESPONSE"):
        assert sentinel not in str(error.value) + caplog.text + paths[0].read_text()
    count = {"first_lookup": 0, "later_lookup": 1, "keyboard_done": 4}[phase]
    for index, field in enumerate(fields):
        assert field.tap.call_count == field.clear_text.call_count == field.set_text.call_count == (index < count)
    pay.tap.assert_not_called(); done.tap.assert_not_called(); ui._ios_handle_otp_page.assert_not_called()
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")


@pytest.fixture
def recorded_expiry_focus_case():
    # 2026-12-16 现场：仅保留层级/几何/可用性与白名单文案；金额及输入均为占位值。
    # root 是失败瞬间，不是“恢复”证据；恢复快照由用例显式模拟。
    fixtures = Path(__file__).parent / "fixtures" / "bank_expiry_focus"
    anchor = ET.parse(fixtures / "anchor.xml").getroot()
    root = ET.parse(fixtures / "root.xml").getroot()
    ui = iOSBase()
    ui.client = Mock()
    live = Mock(id="offline-expiry", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [live]
    ui._ios_get_source_xml = Mock(side_effect=lambda: ET.tostring(root, encoding="unicode"))
    xpath = payment.payment_node_xpath(anchor, list(anchor.iter("XCUIElementTypeTextField"))[1])
    return ui, root, anchor, xpath, live


def test_recorded_expiry_focus_reproduces_disabled_number(recorded_expiry_focus_case, monkeypatch, tmp_path):
    # 基线：禁用字段绝不作为可用字段返回，默认严格校验不变。
    monkeypatch.chdir(tmp_path)
    ui, root, anchor, xpath, live = recorded_expiry_focus_case
    fields = list(root.iter("XCUIElementTypeTextField"))
    assert fields[0].get("enabled") == "false" and fields[1].get("enabled") == "true"
    assert fields[0].get("value") == "offline-card"
    with pytest.raises(payment.BankFieldVerificationError, match="^field_unavailable_number$"):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[1], anchor, xpath, live.id)
    assert ui._bank_focus_state["reads"] == 1
    ui.client.assert_not_called()
    # 只模拟恢复 enabled；原始 fixture 不改动。
    fields[0].set("enabled", "true")
    assert ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[1], anchor, xpath, live.id) is live
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()


@pytest.mark.parametrize("recovers", [True, False])
def test_expiry_focus_number_disable_full_flow_is_read_only(focused_bank_ui, recovers, monkeypatch, tmp_path, caplog):
    monkeypatch.chdir(tmp_path)
    ui, root, fields, pay, done = focused_bank_ui
    original_focus = fields[1].tap.side_effect
    xml_number = next(root.iter("XCUIElementTypeTextField"))
    state = {"active": False, "reads": 0}

    def expiry_tap():
        original_focus()
        fields[0].set_text.assert_called_once()
        xml_number.set("enabled", "false")
        xml_number.set("value", "PRIVATE-CARD-SENTINEL")
        state["active"] = True

    def source():
        if state["active"]:
            state["reads"] += 1
            if recovers and state["reads"] == 3:
                xml_number.set("enabled", "true")
                state["active"] = False
            else:
                # 等待期连 clear 都不允许；此前卡号只写过一次。
                fields[1].clear_text.assert_not_called(); fields[1].set_text.assert_not_called()
                fields[0].tap.assert_called_once(); fields[0].set_text.assert_called_once()
                done.tap.assert_not_called(); pay.tap.assert_not_called()
        return ET.tostring(root, encoding="unicode")

    fields[1].tap.side_effect = expiry_tap
    ui._ios_get_source_xml.side_effect = source
    if recovers:
        assert ui._ios_fill_bank_card_form("offline") is True
        assert state["reads"] == 3
        for field in fields:
            field.tap.assert_called_once(); field.clear_text.assert_called_once(); field.set_text.assert_called_once()
        done.tap.assert_called_once(); pay.tap.assert_called_once()
    else:
        with pytest.raises(RuntimeError, match="月/年.*focus_recheck"):
            ui._ios_fill_bank_card_form("offline")
        assert state["reads"] == 30  # 15s 有界等待，每 0.5s 只读一次。
        fields[0].clear_text.assert_called_once(); fields[0].set_text.assert_called_once()
        fields[1].tap.assert_called_once(); fields[1].clear_text.assert_not_called()
        for field in fields[1:]:
            field.set_text.assert_not_called()
        for field in fields[2:]:
            field.tap.assert_not_called()
        done.tap.assert_not_called(); pay.tap.assert_not_called(); ui._ios_handle_otp_page.assert_not_called()
        diagnostic = json.loads(next((tmp_path / "diagnostics").glob("*_bank_form.json")).read_text())
        focus = diagnostic["input_failure"]["focus_check"]
        assert focus["reason"] == "focus_stability_timeout"
        assert focus["last_pending_reason"] == "field_disabled_pending_number"
        assert focus["stable_reads"] == 0
    assert "PRIVATE-CARD-SENTINEL" not in caplog.text
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert "PRIVATE-CARD-SENTINEL" not in path.read_text()
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    ui.client.click.assert_not_called(); ui.client.send_keys.assert_not_called()


@pytest.mark.parametrize("disabled_sequence", [
    [True, False, False],
    [True, True, False, True, False, False],
    [False, True, False, False],
])
def test_recorded_expiry_disable_waits_for_consecutive_complete_checks(recorded_expiry_focus_case, disabled_sequence):
    ui, root, anchor, xpath, live = recorded_expiry_focus_case
    snapshots = []
    for disabled in disabled_sequence:
        snapshot = ET.fromstring(ET.tostring(root))
        next(snapshot.iter("XCUIElementTypeTextField")).set("enabled", "false" if disabled else "true")
        snapshots.append(ET.tostring(snapshot, encoding="unicode"))
    ui._ios_get_source_xml.side_effect = snapshots
    assert ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[1], anchor, xpath, live.id,
                                         completed_roles=("number",)) is live
    assert ui._bank_focus_state["reads"] == len(snapshots)
    assert ui._bank_focus_state["stable_reads"] == 2
    assert ui._bank_focus_state["last_pending_reason"] == "field_disabled_pending_number"
    assert ui.client.call_count == disabled_sequence.count(False)
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()
    ui.client.click.assert_not_called(); ui.client.send_keys.assert_not_called()


def test_recorded_expiry_continuous_disable_times_out_without_controls(recorded_expiry_focus_case, offline):
    ui, _, anchor, xpath, live = recorded_expiry_focus_case
    with pytest.raises(payment.BankFieldVerificationError, match="^focus_stability_timeout$"):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[1], anchor, xpath, live.id,
                                      wait_seconds=2, completed_roles=("number",))
    assert offline.now == 2 and ui._bank_focus_state["reads"] == 4
    assert ui._bank_focus_state["last_pending_reason"] == "field_disabled_pending_number"
    assert ui._bank_focus_state["stable_reads"] == 0
    ui.client.assert_not_called()
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()


@pytest.mark.parametrize("role,completed", [(1, ()), (1, ("expiry",)), (1, ("number", "expiry")),
                                            (0, ("number",)), (2, ("number",)), (3, ("number",))])
def test_recorded_expiry_wait_permission_is_narrow(recorded_expiry_focus_case, role, completed):
    ui, _, anchor, xpath, live = recorded_expiry_focus_case
    with pytest.raises(payment.BankFieldVerificationError, match="^field_unavailable_number$"):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[role], anchor, xpath, live.id,
                                      completed_roles=completed)
    assert ui._bank_focus_state["reads"] == 1
    ui.client.assert_not_called()


@pytest.mark.parametrize("fault", ["amount", "duplicate_pay", "duplicate_role", "other_disabled", "number_hidden",
                                   "target_disabled", "target_hidden", "ancestor_disabled", "ancestor_hidden",
                                   "web_bounds", "app", "dialog", "keyboard", "missing_label", "missing_number_label"])
def test_recorded_expiry_disable_cannot_mask_hard_failure(recorded_expiry_focus_case, fault):
    ui, root, anchor, xpath, live = recorded_expiry_focus_case
    fields = list(root.iter("XCUIElementTypeTextField"))
    parents = {child: parent for parent in root.iter() for child in parent}
    pay = next(item for item in root.iter("XCUIElementTypeButton") if payment.bank_button_amount(item) is not None)
    if fault == "amount":
        for key in ("label", "name"):
            pay.set(key, "請支付 HK$ 6.00")
    elif fault == "duplicate_pay":
        parents[pay].append(ET.fromstring(ET.tostring(pay)))
    elif fault == "duplicate_role":
        fields[2].set("placeholderValue", "月 / 年")
    elif fault in ("other_disabled", "target_disabled", "target_hidden", "number_hidden"):
        index = {"other_disabled": 2, "target_disabled": 1, "target_hidden": 1, "number_hidden": 0}[fault]
        fields[index].set("visible" if fault.endswith("hidden") else "enabled", "false")
    elif fault.startswith("ancestor_"):
        parents[fields[0]].set("enabled" if fault.endswith("disabled") else "visible", "false")
    elif fault == "web_bounds":
        next(root.iter("XCUIElementTypeWebView")).set("width", "390")
    elif fault == "app":
        root.set("bundleId", "example.invalid")
    elif fault == "dialog":
        node(root, "Alert", "offline-dialog")
    elif fault == "keyboard":
        next(root.iter("XCUIElementTypeKeyboard")).set("y", "200")
    else:
        role = 0 if fault == "missing_number_label" else 1
        prompt = next(item for item in root.iter("XCUIElementTypeStaticText")
                      if payment.bank_labelled(item, payment.BANK_CARD_FIELD_LABELS[role]))
        for item in (prompt, fields[role]):
            for key in ("label", "name", "value", "placeholderValue"):
                item.set(key, "")
    with pytest.raises(payment.BankFieldVerificationError) as error:
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[1], anchor, xpath, live.id,
                                      completed_roles=("number",))
    assert not isinstance(error.value, (payment.BankFieldLabelPendingError, payment.BankFieldAvailabilityPendingError))
    assert error.value.reason != "focus_stability_timeout"
    assert ui._bank_focus_state["reads"] == 1 and ui._bank_focus_state["stable_reads"] == 0
    ui.client.assert_not_called()
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()


@pytest.mark.parametrize("fault", ["disabled", "hidden", "duplicate", "missing_id"])
def test_recorded_expiry_recovered_xml_still_requires_live_checks(recorded_expiry_focus_case, fault):
    ui, root, anchor, xpath, live = recorded_expiry_focus_case
    disabled = ET.tostring(root, encoding="unicode")
    next(root.iter("XCUIElementTypeTextField")).set("enabled", "true")
    ui._ios_get_source_xml.side_effect = [disabled, ET.tostring(root, encoding="unicode")]
    if fault == "disabled":
        live.enabled = False
    elif fault == "hidden":
        live.displayed = False
    elif fault == "duplicate":
        ui.client.return_value.find_elements.return_value = [live, live]
    else:
        live.id = None
    with pytest.raises(payment.BankFieldVerificationError, match="^live_element_"):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[1], anchor, xpath, "offline-expiry",
                                      completed_roles=("number",))
    assert ui._bank_focus_state["reads"] == 2
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()


def test_recorded_expiry_recovery_requires_stable_live_id(recorded_expiry_focus_case):
    ui, root, anchor, xpath, live = recorded_expiry_focus_case
    disabled = ET.tostring(root, encoding="unicode")
    next(root.iter("XCUIElementTypeTextField")).set("enabled", "true")
    recovered = ET.tostring(root, encoding="unicode")
    ui._ios_get_source_xml.side_effect = [disabled, recovered, recovered, recovered]
    refreshed = Mock(id="offline-refreshed", displayed=True, enabled=True)
    ui.client.return_value.find_elements.side_effect = [[live], [refreshed], [refreshed]]
    assert ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[1], anchor, xpath, live.id,
                                         completed_roles=("number",)) is refreshed
    assert ui._bank_focus_state["reads"] == 4 and ui._bank_focus_state["stable_reads"] == 2
    for field in (live, refreshed):
        field.tap.assert_not_called(); field.clear_text.assert_not_called(); field.set_text.assert_not_called()


def test_expiry_fixture_has_only_whitelisted_text_and_structure(recorded_expiry_focus_case):
    _, root, anchor, _, _ = recorded_expiry_focus_case
    safe = {"", "卡號", "卡号", "月 / 年", "月/年", "CVV 碼", "CVV", "持卡人姓名", "需付總額",
            "HK$", "付款方式", "銀行卡", "完成", "Done", "有效期", "5.00", "HK$ 5.00", "請支付 HK$ 5.00", "offline-card"}
    structural = {"type", "visible", "enabled", "x", "y", "width", "height", "selected", "focused", "bundleId"}
    text_keys = {"label", "name", "value", "placeholderValue"}
    for tree in (root, anchor):
        for item in tree.iter():
            assert set(item.attrib) <= structural | text_keys
            for key in text_keys:
                assert item.get(key, "") in safe
            assert item.text is None or not item.text.strip()


@pytest.fixture
def cvv_focus_case():
    anchor = recorded_bank_page()
    root = ET.fromstring(ET.tostring(anchor))
    focus_bank_page(root, (2,))
    fields = list(root.iter("XCUIElementTypeTextField"))
    fields[0].set("width", "242")
    for field, y in zip(fields, (218, 282, 282, 337)):
        field.set("y", str(y))
    for prompt in root.iter("XCUIElementTypeStaticText"):
        if prompt.get("label") == "CVV 碼":
            prompt.set("x", "218"); prompt.set("y", "266"); prompt.set("width", "41")
    ui = iOSBase()
    ui.client = Mock()
    live = Mock(id="cvv-original-live", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [live]
    ui._ios_get_source_xml = Mock(side_effect=lambda: ET.tostring(root, encoding="unicode"))
    xpath = payment.payment_node_xpath(anchor, list(anchor.iter("XCUIElementTypeTextField"))[2])
    return ui, root, anchor, xpath, live


def test_recorded_cvv_geometry_requires_two_read_only_stable_snapshots(cvv_focus_case, offline):
    ui, root, anchor, xpath, live = cvv_focus_case
    assert ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], anchor, xpath, live.id) is live
    assert ui._bank_focus_state == {"reason": "focus_confirmed", "reads": 2, "stable_reads": 2}
    assert offline.now == 0.5
    diagnostic = payment.bank_form_diagnostic(ET.tostring(root, encoding="unicode"))
    assert diagnostic["role_match_counts"] == [1, 1, 1, 1]
    assert any(item["field_roles"] == ["cvv"] and item["bounds"] == (218, 266, 41, 14)
               for item in diagnostic["floating_labels"])
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()
    ui.client.click.assert_not_called()


def wrap_bank_window(root):
    window = node(root, "Window", x="0", y="0", width="393", height="852")
    for web in [child for child in root if child.tag == "XCUIElementTypeWebView"]:
        root.remove(web)
        window.append(web)
    return window


@pytest.fixture
def windowed_cvv_focus_case(cvv_focus_case):
    ui, root, anchor, _, live = cvv_focus_case
    wrap_bank_window(anchor)
    wrap_bank_window(root)
    xpath = payment.payment_node_xpath(anchor, list(anchor.iter("XCUIElementTypeTextField"))[2])
    return ui, root, anchor, xpath, live


@pytest.mark.parametrize("transition", ["forward", "reverse", "moving"])
def test_cvv_window_index_change_uses_exact_live_path_and_original_id(windowed_cvv_focus_case, transition):
    ui, root, anchor, xpath, live = windowed_cvv_focus_case
    window = payment.bank_window_scope(root)
    if transition == "reverse":
        extra = node(anchor, "Window", x="0", y="0", width="393", height="852")
        anchor.remove(extra)
        anchor.insert(0, extra)
        root.remove(window)
        root.insert(0, window)
        xpath = payment.payment_node_xpath(anchor, list(anchor.iter("XCUIElementTypeTextField"))[2])
    paths = []

    def source():
        if transition == "moving" and len(paths) == 1:
            root.remove(window)
            root.insert(0, window)
        paths.append(payment.payment_node_xpath(root, list(root.iter("XCUIElementTypeTextField"))[2]))
        return ET.tostring(root, encoding="unicode")

    ui._ios_get_source_xml.side_effect = source
    assert ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], anchor, xpath, live.id) is live
    assert ui._bank_focus_state["reads"] == (3 if transition == "moving" else 2)
    assert ui._bank_focus_state["stable_reads"] == 2
    assert paths[0] != xpath and all(payment.bank_window_path_key(path) == payment.bank_window_path_key(xpath) for path in paths)
    assert [call.kwargs["xpath"] for call in ui.client.call_args_list] == paths
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()
    ui.client.click.assert_not_called(); ui.client.send_keys.assert_not_called()


@pytest.mark.parametrize("fault,reason", [
    ("double_window", "payment_window_missing_or_ambiguous"),
    ("hidden_second_window", "payment_window_missing_or_ambiguous"),
    ("hidden_window", "payment_window_missing_or_ambiguous"),
    ("disabled_window", "payment_window_missing_or_ambiguous"),
    ("nested_window", "payment_window_missing_or_ambiguous"),
    ("mixed_webview", "payment_window_missing_or_ambiguous"),
    ("window_bounds", "payment_window_bounds_changed"),
    ("invalid_window_bounds", "payment_window_bounds_invalid"),
    ("hidden_container_bounds", "hidden_container_bounds_changed"),
    ("field_path", "field_count_changed"),
    ("amount_changed", "payment_button_or_amount_changed"),
    ("missing_id", "live_element_identity_changed"),
    ("duplicate_live", "live_element_identity_changed"),
    ("live_hidden", "live_element_unavailable"),
    ("live_disabled", "live_element_unavailable"),
    ("dialog", "dialog_or_payment_failure"),
    ("keyboard_occlusion", "field_keyboard_obscured"),
])
def test_cvv_window_index_change_never_relaxes_other_guards(windowed_cvv_focus_case, fault, reason):
    ui, root, anchor, xpath, live = windowed_cvv_focus_case
    window = payment.bank_window_scope(root)
    if fault in ("double_window", "hidden_second_window"):
        extra = node(root, "Window", x="0", y="0", width="393", height="852")
        node(extra, "WebView", x="0", y="54", width="393", height="798")
        if fault == "hidden_second_window":
            extra.set("visible", "false")
    elif fault in ("hidden_window", "disabled_window"):
        window.set("visible" if fault == "hidden_window" else "enabled", "false")
    elif fault == "nested_window":
        web = window[0]
        inner = node(window, "Window", x="0", y="0", width="393", height="852")
        window.remove(web)
        inner.append(web)
    elif fault == "mixed_webview":
        node(root, "WebView", x="0", y="54", width="393", height="798")
    elif fault in ("window_bounds", "invalid_window_bounds"):
        window.set("width", "390" if fault == "window_bounds" else "NaN")
    elif fault == "container_path":
        web = list(window.iter("XCUIElementTypeWebView"))[-1]
        extra = node(web, "Other")
        web.remove(extra)
        web.insert(0, extra)
    elif fault == "hidden_container_bounds":
        next(item for item in window.iter("XCUIElementTypeOther") if item.get("visible") == "false").set("height", "790")
    elif fault == "field_path":
        cvv = list(window.iter("XCUIElementTypeTextField"))[2]
        web = list(window.iter("XCUIElementTypeWebView"))[-1]
        web.append(cvv)
    elif fault == "amount_changed":
        window.find(".//XCUIElementTypeButton").set("label", "請支付 HK$ 6.00")
    elif fault in ("changed_id", "missing_id"):
        live.id = "PRIVATE-CHANGED-ID" if fault == "changed_id" else None
    elif fault == "duplicate_live":
        ui.client.return_value.find_elements.return_value = [live, Mock()]
    elif fault in ("live_hidden", "live_disabled"):
        setattr(live, "displayed" if fault == "live_hidden" else "enabled", False)
    elif fault == "dialog":
        node(root, "Alert", "PRIVATE-CONTENT")
    else:
        root.find(".//XCUIElementTypeKeyboard").set("y", "270")
    with pytest.raises(payment.BankFieldVerificationError, match=reason):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], anchor, xpath, "cvv-original-live")
    assert ui._bank_focus_state["reads"] == 1 and ui._bank_focus_state["reason"] == reason
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()
    ui.client.click.assert_not_called(); ui.client.send_keys.assert_not_called()


@pytest.mark.parametrize("fault", [None, "amount_changed"])
def test_cvv_window_reorder_full_flow_keeps_single_fill_and_payment(focused_bank_ui, fault, tmp_path, caplog):
    ui, root, fields, pay, done = focused_bank_ui
    window = wrap_bank_window(root)
    original_focus = fields[2].tap.side_effect

    def cvv_tap():
        original_focus()
        root.remove(window)
        root.append(window)
        if fault == "changed_id":
            fields[2].id = "PRIVATE-CHANGED-ID"
        elif fault == "amount_changed":
            window.find(".//XCUIElementTypeButton").set("label", "請支付 HK$ 6.00")

    def selector(**kwargs):
        controls = {payment.payment_node_xpath(root, xml): live
                    for xml, live in zip(root.iter("XCUIElementTypeTextField"), fields)}
        controls[payment.payment_node_xpath(root, window.find(".//XCUIElementTypeButton"))] = pay
        xml_done = next((item for item in root.iter("XCUIElementTypeButton") if item.get("label") == "完成"), None)
        if xml_done is not None:
            controls[payment.payment_node_xpath(root, xml_done)] = done
        return Mock(find_elements=Mock(return_value=[controls[kwargs["xpath"]]]))

    fields[2].tap.side_effect = cvv_tap
    ui.client.side_effect = selector
    if fault is None:
        assert ui._ios_fill_bank_card_form("offline") is True
        for field in fields:
            field.tap.assert_called_once(); field.clear_text.assert_called_once(); field.set_text.assert_called_once()
        done.tap.assert_called_once(); pay.tap.assert_called_once()
    else:
        with pytest.raises(RuntimeError, match="focus_recheck"):
            ui._ios_fill_bank_card_form("offline")
        diagnostic = json.loads(next((tmp_path / "diagnostics").glob("*_bank_form.json")).read_text())
        reason = "payment_button_or_amount_changed"
        assert diagnostic["input_failure"]["focus_check"]["reason"] == reason
        assert "PRIVATE" not in json.dumps(diagnostic) and "PRIVATE" not in caplog.text
        fields[0].set_text.assert_called_once(); fields[1].set_text.assert_called_once()
        fields[2].tap.assert_called_once(); fields[2].clear_text.assert_not_called(); fields[2].set_text.assert_not_called()
        fields[3].tap.assert_not_called(); done.tap.assert_not_called(); pay.tap.assert_not_called()
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    ui.client.click.assert_not_called(); ui.client.send_keys.assert_not_called()


@pytest.mark.parametrize("transition", ["label_pending", "geometry_moving"])
def test_cvv_focus_only_reads_through_transient_label_or_geometry(cvv_focus_case, transition):
    ui, root, anchor, xpath, live = cvv_focus_case
    reads = []

    def source():
        reads.append(True)
        snapshot = ET.fromstring(ET.tostring(root))
        if len(reads) <= 2:
            if transition == "label_pending":
                next(node for node in snapshot.iter("XCUIElementTypeStaticText") if node.get("label") == "CVV 碼").set("visible", "false")
            else:
                fields = list(snapshot.iter("XCUIElementTypeTextField"))
                fields[2].set("y", str(282 + len(reads)))
        return ET.tostring(snapshot, encoding="unicode")

    ui._ios_get_source_xml.side_effect = source
    assert ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], anchor, xpath, live.id) is live
    assert len(reads) == 4 and ui._bank_focus_state["stable_reads"] == 2
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault,reason", [("duplicate_label", "field_role_ambiguous_cvv"),
                                         ("hidden_field", "field_unavailable_cvv"),
                                         ("path_changed", "field_count_changed"),
                                         ("missing_id", "live_element_identity_changed"),
                                         ("duplicate_live", "live_element_identity_changed"),
                                         ("live_hidden", "live_element_unavailable"),
                                         ("live_disabled", "live_element_unavailable"),
                                         ("dialog", "dialog_or_payment_failure"),
                                         ("amount_changed", "payment_button_or_amount_changed")])
def test_cvv_focus_nontransient_failure_stops_with_redacted_reason(cvv_focus_case, fault, reason):
    ui, root, anchor, xpath, live = cvv_focus_case
    field = list(root.iter("XCUIElementTypeTextField"))[2]
    parents = {child: parent for parent in root.iter() for child in parent}
    if fault == "duplicate_label":
        label = next(node for node in root.iter("XCUIElementTypeStaticText") if node.get("label") == "CVV 碼")
        parents[label].append(ET.fromstring(ET.tostring(label)))
    elif fault == "hidden_field":
        field.set("visible", "false")
    elif fault == "path_changed":
        web = list(root.iter("XCUIElementTypeWebView"))[-1]
        web.append(field)
    elif fault in ("changed_id", "missing_id"):
        live.id = "changed-live-id" if fault == "changed_id" else None
    elif fault == "duplicate_live":
        ui.client.return_value.find_elements.return_value = [live, Mock()]
    elif fault in ("live_hidden", "live_disabled"):
        setattr(live, "displayed" if fault == "live_hidden" else "enabled", False)
    elif fault == "dialog":
        node(root, "Alert", "PRIVATE-CONTENT")
    else:
        next(node for node in root.iter("XCUIElementTypeButton") if node.get("label").startswith("請支付")).set("label", "請支付 HK$ 6.00")
    with pytest.raises(payment.BankFieldVerificationError, match=reason):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], anchor, xpath, "cvv-original-live")
    assert ui._bank_focus_state["reads"] == 1 and ui._bank_focus_state["reason"] == reason
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()
    ui.client.click.assert_not_called()


def test_cvv_label_never_ready_is_bounded_and_never_inputs(cvv_focus_case, offline):
    ui, root, anchor, xpath, live = cvv_focus_case
    next(node for node in root.iter("XCUIElementTypeStaticText") if node.get("label") == "CVV 碼").set("visible", "false")
    with pytest.raises(payment.BankFieldVerificationError, match="focus_stability_timeout"):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], anchor, xpath, live.id, wait_seconds=2)
    assert offline.now == 2 and ui._bank_focus_state["reads"] == 4
    ui.client.assert_not_called()
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()


def test_cvv_live_unknown_response_not_retried(cvv_focus_case):
    ui, _, anchor, xpath, live = cvv_focus_case
    type(live).displayed = PropertyMock(side_effect=OSError("PRIVATE-LIVE-ERROR"))
    with pytest.raises(OSError):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], anchor, xpath, live.id)
    assert ui._bank_focus_state["reads"] == 1 and ui._bank_focus_state["reason"] == "live_element_availability"
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()


def test_delayed_cvv_floating_label_full_flow_does_not_replay_prior_fields(focused_bank_ui):
    ui, root, fields, pay, done = focused_bank_ui
    original_focus = fields[2].tap.side_effect
    delay = {"remaining": 0, "observed": 0}

    def cvv_tap():
        original_focus()
        delay["remaining"] = 2

    def source():
        snapshot = ET.fromstring(ET.tostring(root))
        if delay["remaining"]:
            delay["remaining"] -= 1
            delay["observed"] += 1
            next(node for node in snapshot.iter("XCUIElementTypeStaticText") if node.get("label") == "CVV 碼").set("visible", "false")
        return ET.tostring(snapshot, encoding="unicode")

    fields[2].tap.side_effect = cvv_tap
    ui._ios_get_source_xml.side_effect = source
    assert ui._ios_fill_bank_card_form("offline") is True
    assert delay["observed"] == 2
    for field in fields:
        field.tap.assert_called_once(); field.clear_text.assert_called_once(); field.set_text.assert_called_once()
    done.tap.assert_called_once(); pay.tap.assert_called_once()
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    ui.client.click.assert_not_called(); ui.client.send_keys.assert_not_called()


def test_cvv_failure_diagnostic_identifies_exact_rejection_without_private_content(focused_bank_ui, tmp_path, caplog):
    ui, root, fields, pay, done = focused_bank_ui
    original_focus = fields[2].tap.side_effect

    def cvv_amount_changed():
        original_focus()
        next(node for node in root.iter("XCUIElementTypeButton") if node.get("label", "").startswith("請支付")).set("label", "請支付 HK$ 6.00")

    fields[2].tap.side_effect = cvv_amount_changed
    with pytest.raises(RuntimeError, match="focus_recheck"):
        ui._ios_fill_bank_card_form("offline")
    diagnostic = json.loads(next((tmp_path / "diagnostics").glob("*_bank_form.json")).read_text())
    assert diagnostic["input_failure"]["field_role"] == "CVV"
    assert diagnostic["input_failure"]["focus_check"]["reason"] == "payment_button_or_amount_changed"
    assert diagnostic["role_match_counts"] == [1, 1, 1, 1]
    assert "PRIVATE" not in json.dumps(diagnostic) and "PRIVATE" not in caplog.text
    fields[0].set_text.assert_called_once(); fields[1].set_text.assert_called_once()
    fields[2].set_text.assert_not_called(); done.tap.assert_not_called(); pay.tap.assert_not_called()
    with pytest.raises(RuntimeError, match="已尝试"):
        ui._ios_fill_bank_card_form("offline")
    ui.client.click.assert_not_called()


def test_bank_wait_handles_slow_loading_and_read_errors_without_clicking(offline):
    ui = iOSBase()
    ui.client = Mock()
    ready = ET.tostring(recorded_bank_page(), encoding="unicode")
    ui._ios_get_source_xml = Mock(side_effect=lambda: ready if offline.now >= 20 else "<broken")
    root = ui._ios_wait_bank_card_form("offline")
    assert root.tag == "XCUIElementTypeApplication" and offline.now == 20
    assert ui._bank_form_diagnostic["state"] == "ready"
    ui.client.assert_not_called()
    assert getattr(ui, "_bank_form_attempted", False) is False


def test_bank_wait_timeout_keeps_redacted_last_structure_without_retry(tmp_path):
    root = recorded_bank_page()
    field = root.find(".//XCUIElementTypeTextField")
    field.set("placeholderValue", "PRIVATE-CARD"); field.set("value", "PRIVATE-CARD")
    node(root, "TextField", "PRIVATE-URL", value="https://example.invalid/?token=PRIVATE-TOKEN")
    ui = iOSBase()
    ui.client = Mock()
    ui._ios_get_source_xml = Mock(return_value=ET.tostring(root, encoding="unicode"))
    with pytest.raises(TimeoutError, match="结构核验超时"):
        ui._ios_wait_bank_card_form("offline", wait_seconds=2)
    assert ui._ios_get_source_xml.call_count == 4
    saved = next((tmp_path / "diagnostics").glob("*_bank_form.json")).read_text()
    diagnostic = json.loads(saved)
    assert diagnostic["state"] == "not_ready" and diagnostic["field_count"] == 5
    assert "PRIVATE" not in saved and "https://" not in saved
    assert any(ancestor["visible"] == "false" for control in diagnostic["controls"] for ancestor in control["ancestors"])
    ui.client.assert_not_called()
    assert getattr(ui, "_bank_form_attempted", False) is False
    assert getattr(ui, "_bank_submit_attempted", False) is False


def test_bank_diagnostic_write_failure_keeps_original_timeout(monkeypatch, tmp_path):
    blocked = tmp_path / "not-directory"
    blocked.write_text("file")
    monkeypatch.setattr(payment, "REPORT_DIR", blocked)
    ui = iOSBase()
    ui.client = Mock()
    ui._ios_get_source_xml = Mock(return_value="<broken")
    with pytest.raises(TimeoutError, match="结构核验超时"):
        ui._ios_wait_bank_card_form("offline", wait_seconds=1)
    ui.client.assert_not_called()


def wallet_page(order=ORDER, amount="5", success=False):
    root = ET.Element("XCUIElementTypeApplication", bundleId="com.apple.mobilesafari")
    web = node(root, "WebView")
    node(web, "StaticText", "Alipay HK")
    node(web, "StaticText", "Order Number " + order)
    node(web, "StaticText", "Order Amount " + amount + " HKD")
    if success:
        node(web, "StaticText", "SUCCESS")
    else:
        node(web, "Button", "Pay Now", x="10", y="100", width="100", height="40")
    return root


@pytest.mark.parametrize("fault", ["wrong_order", "missing_order", "other_order", "wrong_amount", "two_amounts",
                                 "missing_amount", "address_only", "wrong_app"])
def test_wallet_body_requires_same_order_and_unique_amount(fault):
    root = wallet_page(success=True)
    web = root[0]
    if fault == "wrong_order":
        web[1].set("label", "Order Number OTHER")
    elif fault == "missing_order":
        web.remove(web[1])
    elif fault == "other_order":
        node(web, "StaticText", "Order Number OTHER")
    elif fault == "wrong_amount":
        web[2].set("label", "Order Amount 6 HKD")
    elif fault == "two_amounts":
        node(web, "StaticText", "Order Amount 5 HKD")
    elif fault == "missing_amount":
        web.remove(web[2])
    elif fault == "address_only":
        web.tag = "XCUIElementTypeOther"
    else:
        root.set("bundleId", "com.example.other")
    with pytest.raises(RuntimeError):
        payment.alipay_bound_document(root, ORDER, "5")


def split_wallet_page(hidden_document=False):
    root = ET.Element("XCUIElementTypeApplication", bundleId="com.apple.mobilesafari")
    bounds = dict(x="0", y="60", width="393", height="700")
    web = node(root, "WebView", **bounds)
    document = node(web, "Other", **bounds)
    if hidden_document:
        document.set("visible", "false")
    panel = node(document, "Other", **bounds)
    node(panel, "StaticText", "Confirm to pay", x="30", y="90", width="110", height="20")
    for index, (label, values) in enumerate((("Order Information", (ORDER,)),
                                               ("Order Amount", ("HKD", "5.00")),
                                               ("Total Amount", ("HKD", "5")))):
        y = str(220 + index * 40)
        node(panel, "StaticText", label, x="30", y=y, width="120", height="20")
        box = node(panel, "Other", x="200", y=y, width="160", height="20")
        for idx, value in enumerate(values):
            node(box, "StaticText", value, name=value, value=value,
                 x=str(200 + idx * 45), y=y, width="43", height="20")
    node(panel, "Button", "Pay Now", x="50", y="400", width="110", height="40")
    return root, panel


@pytest.mark.parametrize("hidden_document", [False, True])
def test_wallet_split_fields_match_same_order_and_hkd_total(hidden_document):
    root, _ = split_wallet_page(hidden_document)
    assert payment.alipay_bound_document(root, ORDER, "5") is root[0]


@pytest.mark.parametrize("fault", ["wrong_order", "wrong_total", "currency", "outside", "hidden", "disabled",
                                 "duplicate_label", "mixed_order", "outside_box", "wrong_amount"])
def test_wallet_split_fields_fail_closed(fault):
    root, panel = split_wallet_page(hidden_document=True)
    item = panel[2][0]
    expected = "6" if fault == "wrong_amount" else "5"
    if fault in ("wrong_order", "wrong_total", "currency"):
        item, value = {"wrong_order": (item, "OTHER"), "wrong_total": (panel[6][1], "6"),
                       "currency": (panel[4][0], "USD")}[fault]
        item.attrib.update(label=value, name=value, value=value)
    elif fault in ("hidden", "disabled"):
        item.set("visible" if fault == "hidden" else "enabled", "false")
    elif fault == "duplicate_label":
        node(panel, "StaticText", "Order Information", x="30", y="360", width="120", height="20")
    elif fault == "mixed_order":
        node(panel, "StaticText", "Order Number OTHER", x="30", y="360", width="120", height="20")
    elif fault == "outside_box":
        item.set("x", "401")
    elif fault == "outside":
        panel[2].remove(item)
        panel.append(item)
    with pytest.raises(RuntimeError):
        payment.alipay_bound_document(root, ORDER, expected)


@pytest.mark.parametrize("hidden_document", [False, True])
@pytest.mark.parametrize("combined_rows", [(4,), (6,), (4, 6)])
def test_wallet_combined_currency_amount_layouts(hidden_document, combined_rows):
    root, panel = split_wallet_page(hidden_document)
    for index in combined_rows:
        box = panel[index]
        text = " ".join(child.get("value") for child in box)
        box[0].attrib.update(label=text, name=text, value=text)
        box.remove(box[1])
    assert payment.alipay_bound_document(root, ORDER, "5") is root[0]


def device_wallet_page():
    return ET.parse(Path(__file__).parent / "fixtures/alipay_device/combined_amount.xml").getroot()


def test_wallet_real_device_combined_amount_replay():
    root = device_wallet_page()
    web = payment.alipay_bound_document(root, ORDER, "5.00")
    assert web.tag == "XCUIElementTypeWebView"
    page = payment.classify_payment_page(ET.tostring(root, encoding="unicode"))
    assert page["state"] == "web"
    assert len(page["pay_nodes"]) == 1


@pytest.mark.parametrize("fault", ["wrong_order", "wrong_amount", "wrong_total", "currency",
                                 "missing_currency", "extra_text", "too_many_decimals", "negative",
                                 "conflicting_attrs", "hidden", "disabled", "hidden_box", "disabled_box",
                                 "duplicate_value", "extra_wrapper", "outside_document", "duplicate_label"])
def test_wallet_real_device_combined_amount_fail_closed(fault):
    root = device_wallet_page()
    panel = next(n for n in root.iter() if n.get("label") == "simulation-wallet")
    order, amount, total = panel[4][0], panel[6][0], panel[8][0]
    replacement = {
        "wrong_order": (order, "OTHER-ORDER"), "wrong_amount": (amount, "HKD 6.00"),
        "wrong_total": (total, "HKD 6.00"), "currency": (amount, "USD 5.00"),
        "missing_currency": (amount, "5.00"), "extra_text": (amount, "HKD 5.00 paid"),
        "too_many_decimals": (amount, "HKD 5.000"), "negative": (amount, "HKD -5.00"),
    }
    if fault in replacement:
        item, value = replacement[fault]
        item.attrib.update(label=value, name=value, value=value)
    elif fault == "conflicting_attrs":
        amount.set("value", "HKD 6.00")
    elif fault in ("hidden", "disabled"):
        amount.set("visible" if fault == "hidden" else "enabled", "false")
    elif fault in ("hidden_box", "disabled_box"):
        panel[6].set("visible" if fault == "hidden_box" else "enabled", "false")
    elif fault == "duplicate_value":
        panel[6].append(ET.fromstring(ET.tostring(amount)))
    elif fault == "extra_wrapper":
        panel[6].remove(amount)
        wrapper = node(panel[6], "Other", x="163", y="259", width="201", height="20")
        wrapper.append(amount)
    elif fault == "outside_document":
        amount.set("x", "999")
    elif fault == "duplicate_label":
        panel.append(ET.fromstring(ET.tostring(panel[5])))
    with pytest.raises(RuntimeError):
        payment.alipay_bound_document(root, ORDER, "5.00")


def test_wallet_success_is_pending_and_persists_when_page_goes_blank(postpaid_ui):
    ui, _, button = postpaid_ui
    ui._postpaid_bound_order = ui.passenger_order_no = ORDER
    ui._postpaid_amount = Decimal("5")
    ui._ios_get_source_xml.return_value = ET.tostring(wallet_page(success=True), encoding="unicode")
    ui._ios_get_source_xml.side_effect = None
    assert ui._ios_wait_and_click_alipay_pay_now("offline") == "pending_success"
    assert getattr(ui.driver_ui, "completion_verification", None) is None
    ui._ios_get_source_xml.return_value = "<broken"
    assert ui._ios_wait_and_click_alipay_pay_now("offline") == "pending_success"
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    button.tap.assert_not_called()
    ui.client.click.assert_not_called()


def test_later_explicit_failure_overrides_success_candidate(postpaid_ui):
    ui, _, button = postpaid_ui
    ui._ios_screenshot = Mock()
    ui._alipay_success_candidate = True
    root = wallet_page(success=True)
    node(root[0], "StaticText", "Payment Failed")
    ui._ios_get_source_xml.side_effect = None
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    with pytest.raises(RuntimeError, match="失败或取消"):
        ui._ios_wait_and_click_alipay_pay_now("offline")
    ui._ios_get_source_xml.return_value = ET.tostring(wallet_page(), encoding="unicode")
    with pytest.raises(RuntimeError, match="失败或取消"):
        ui._ios_wait_and_click_alipay_pay_now("offline")
    button.tap.assert_not_called()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("state", ["paid", "unknown", "unpaid"])
def test_bound_pay_now_queries_api_and_never_uses_coordinates(postpaid_ui, state):
    ui, _, button = postpaid_ui
    ui._postpaid_bound_order = ui.passenger_order_no = ORDER
    ui._postpaid_amount = Decimal("5")
    root = wallet_page()
    ui._ios_get_source_xml.side_effect = None
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    if state == "paid":
        ui.driver_ui.query_bound_order_status.return_value.update(pay_status=1, resolution="completed_paid")
    elif state == "unknown":
        ui.driver_ui.query_bound_order_status.return_value = {"resolution": "unknown", "order_no": ORDER}
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) == (state == "unpaid")
    ui.driver_ui.query_bound_order_status.assert_called_once()
    if state == "unpaid":
        button.tap.assert_called_once()
        assert ui._alipay_pay_now_attempted is True
    else:
        button.tap.assert_not_called()
    ui.client.click.assert_not_called()


def test_bound_pay_now_response_unknown_not_retried(postpaid_ui):
    ui, _, button = postpaid_ui
    ui._postpaid_bound_order = ui.passenger_order_no = ORDER
    ui._postpaid_amount = Decimal("5")
    ui._ios_get_source_xml.side_effect = None
    ui._ios_get_source_xml.return_value = ET.tostring(wallet_page(), encoding="unicode")
    button.tap.side_effect = OSError("private-wallet-detail")
    with pytest.raises(payment.AlipayPaymentTapUncertainError):
        ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True)
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    button.tap.assert_called_once()
    ui.client.click.assert_not_called()


def navigation_page():
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID)
    node(root, "StaticText", "行程詳情")
    node(root, "Button", "返回", name="slm_icon_navi_arrow_left", x="10", y="30", width="30", height="30")
    return root


@pytest.mark.parametrize("uncertain", [False, True])
def test_same_navigation_step_never_repeated_even_if_page_stays(uncertain):
    root = navigation_page()
    ui = iOSBase()
    ui.client = Mock()
    button = Mock(displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [button]
    ui._ios_get_source_xml = Mock(return_value=ET.tostring(root, encoding="unicode"))
    ui._ios_screenshot = Mock()
    if uncertain:
        button.tap.side_effect = OSError("private-return-detail")
        with pytest.raises(RuntimeError, match="返回响应未知"):
            ui._ios_back_to_home("offline")
    else:
        with pytest.raises(TimeoutError, match="同一步已点击"):
            ui._ios_back_to_home("offline")
    with pytest.raises(TimeoutError):
        ui._ios_back_to_home("offline")
    button.tap.assert_called_once()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "duplicate", "disabled", "moved", "web", "alert"])
def test_navigation_missing_or_changed_control_never_guessed(fault):
    root = navigation_page()
    fresh = ET.fromstring(ET.tostring(root))
    if fault == "missing":
        root.remove(root[-1])
    elif fault == "duplicate":
        root.append(ET.fromstring(ET.tostring(root[-1])))
    elif fault == "disabled":
        root[-1].set("enabled", "false")
    elif fault == "moved":
        fresh[-1].set("y", "300")
    elif fault == "web":
        node(root, "WebView")
    else:
        node(root, "Alert")
    ui = iOSBase()
    ui.client = Mock()
    button = Mock(displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [button]
    ui._ios_get_source_xml = Mock(side_effect=[ET.tostring(root, encoding="unicode"), ET.tostring(fresh, encoding="unicode")])
    with pytest.raises(RuntimeError):
        ui._ios_back_to_home("offline")
    button.tap.assert_not_called()
    ui.client.click.assert_not_called()


def native_home_xml():
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID)
    node(root, "StaticText", "想去哪裡？")
    return ET.tostring(root, encoding="unicode")


def trip_history_pages():
    def app():
        return ET.Element('XCUIElementTypeApplication', bundleId=PASSENGER_BUNDLE_ID)

    home, mine, trips = app(), app(), app()
    node(home, 'StaticText', '想去哪裡？')
    node(home, 'StaticText', '我的')
    node(mine, 'StaticText', '首頁')
    table = node(mine, 'Table')
    for container in (node(table, 'Other'), table):
        node(container, 'StaticText', '我的行程', x='25', y='283', width='160', height='25')
    node(node(trips, 'NavigationBar', '我的行程'), 'Button', 'slm base back arrow')
    table = node(trips, 'Table')
    for status in ('已取消', '已完成', '已完成'):
        node(node(table, 'Cell'), 'StaticText', status)

    def detail(order):
        root = app()
        node(root, 'StaticText', '行程結束')
        node(root, 'StaticText', '訂單編號 ' + order)
        node(root, 'Image', 'slm_icon_navi_arrow_left')
        return root
    return home, mine, trips, detail('OTHER'), detail(ORDER)


@pytest.mark.parametrize('fault', [None, 'wrong_id', 'duplicate_id', 'unpaid_detail', 'unpaid_api', 'no_completed_rows'])
def test_history_after_home_requires_list_row_detail_and_same_paid_order(fault, monkeypatch):
    home, mine, trips, other, target = trip_history_pages()
    if fault == 'wrong_id':
        target = other
    if fault == 'duplicate_id':
        node(target, 'StaticText', '訂單編號 ' + ORDER)
    if fault == 'unpaid_detail':
        node(target, 'Button', '確認支付 5 HKD')
    if fault == 'no_completed_rows':
        for n in trips.iter('XCUIElementTypeStaticText'):
            n.set('label', '待支付')
    path = iter([mine, trips, other, trips, target, trips, mine, home])
    current = [home]
    ui = iOSBase()
    ui._ios_get_source_xml = lambda: ET.tostring(current[0], encoding='unicode')
    ui._postpaid_bound_order = ORDER
    ui._ios_wait_and_click_alipay_pay_now = Mock(return_value='submitted')
    ui._ios_alipay_bound_state = Mock(side_effect=['paid', 'unpaid' if fault == 'unpaid_api' else 'paid'])
    control = Mock(id='navigation', displayed=True, enabled=True)
    control.tap.side_effect = lambda: current.__setitem__(0, next(path))
    ui.client = Mock()
    ui.client.return_value.find_elements.return_value = [control]
    clock = [0]
    monkeypatch.setattr(payment.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(payment.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + max(s, .1)))
    if fault:
        with pytest.raises(payment.PaymentResultTimeout):
            ui._ios_complete_alipay_payment('offline')
    else:
        ui._ios_complete_alipay_payment('offline')
        assert ui.payment_ui_phase == 'app_returned_via_history' and current[0] is home
        assert control.tap.call_count == 8
        taps = [c.kwargs['xpath'] for c in ui.client.call_args_list][::2]
        assert 'Cell[2]' in taps[2] and 'Cell[3]' in taps[4]  # 跳过取消行，不能用第一条已完成的其他订单冒充。
    ui._ios_wait_and_click_alipay_pay_now.assert_called_once()
    ui.client.app_activate.assert_not_called()
    ui.client.click.assert_not_called()


@pytest.fixture
def navigation_ui():
    root = navigation_page()
    ui = iOSBase()
    ui.client = Mock()
    button = Mock(id="live-native-back", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [button]
    ui._ios_get_source_xml = Mock(return_value=ET.tostring(root, encoding="unicode"))
    ui._ios_screenshot = Mock()
    return ui, root, button


def test_navigation_already_home_never_queries_back_or_records_order_success(navigation_ui):
    ui, _, button = navigation_ui
    ui.completed_order_no = None
    ui._ios_get_source_xml.return_value = native_home_xml()
    assert ui._ios_back_to_home("offline") is True
    ui.client.assert_not_called()
    button.tap.assert_not_called()
    assert ui.completed_order_no is None and not ui._payment_navigation_attempted


def test_navigation_fresh_home_skips_stale_old_control_properties(navigation_ui):
    ui, root, button = navigation_ui
    stale = PropertyMock(side_effect=payment.WDAStaleElementReferenceError(110, {"error": "stale element reference"}))
    type(button).displayed = stale
    ui._ios_get_source_xml.side_effect = [ET.tostring(root, encoding="unicode"), native_home_xml()]
    assert ui._ios_back_to_home("offline") is True
    stale.assert_not_called()
    button.tap.assert_not_called()
    assert ui.client.call_count == 1 and not ui._payment_navigation_attempted
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("stage", ["first_lookup", "fresh_lookup", "old_displayed", "old_enabled",
                                   "fresh_displayed", "fresh_enabled"])
def test_navigation_pre_click_stale_reacquires_stable_new_control_once(navigation_ui, stage):
    ui, _, old = navigation_ui
    fresh = Mock(id="fresh-before-stale", displayed=True, enabled=True)
    new = Mock(id="new-after-stale", displayed=True, enabled=True)
    stale = payment.WDAStaleElementReferenceError(110, {"error": "stale element reference"})
    fresh.id = old.id
    if stage == "first_lookup":
        results = [stale, [new], [new]]
    elif stage == "fresh_lookup":
        results = [[old], stale, [new], [new]]
    else:
        target = old if stage.startswith("old_") else fresh
        type(target).displayed = PropertyMock(side_effect=stale) if stage.endswith("displayed") else PropertyMock(return_value=True)
        if stage.endswith("enabled"):
            type(target).enabled = PropertyMock(side_effect=stale)
        results = [[old], [fresh], [new], [new]]
    ui.client.return_value.find_elements.side_effect = results
    new.tap.side_effect = lambda: setattr(ui._ios_get_source_xml, "return_value", native_home_xml())
    assert ui._ios_back_to_home("offline") is True
    old.tap.assert_not_called()
    fresh.tap.assert_not_called()
    new.tap.assert_called_once()
    assert len(ui._payment_navigation_attempted) == 1
    ui.client.click.assert_not_called()
    ui.client.app_activate.assert_not_called()


def test_navigation_stale_read_followed_by_natural_home_does_not_click(navigation_ui):
    ui, _, old = navigation_ui

    def disappeared():
        ui._ios_get_source_xml.return_value = native_home_xml()
        raise payment.WDAStaleElementReferenceError(110, {"error": "stale element reference"})

    type(old).displayed = PropertyMock(side_effect=disappeared)
    assert ui._ios_back_to_home("offline") is True
    old.tap.assert_not_called()
    assert ui.client.call_count == 2 and not ui._payment_navigation_attempted
    ui.client.click.assert_not_called()


def test_navigation_persistent_stale_has_bounded_read_budget_and_no_attempt(navigation_ui, offline):
    ui, _, old = navigation_ui
    type(old).displayed = PropertyMock(side_effect=payment.WDAStaleElementReferenceError(
        110, {"error": "stale element reference", "message": "PRIVATE-CONTENT"}))
    with pytest.raises(TimeoutError, match="首页未确认") as error:
        ui._ios_back_to_home("offline")
    assert offline.now == 10 and "PRIVATE" not in str(error.value)
    assert not ui._payment_navigation_attempted
    old.tap.assert_not_called()
    ui._ios_screenshot.assert_called_once_with("payment_back_home_unconfirmed.png")
    ui.client.click.assert_not_called()


def test_navigation_unknown_property_error_not_treated_as_stale(navigation_ui):
    ui, _, old = navigation_ui
    type(old).displayed = PropertyMock(side_effect=OSError("property response unknown"))
    with pytest.raises(OSError):
        ui._ios_back_to_home("offline")
    assert ui._ios_get_source_xml.call_count == 2
    old.tap.assert_not_called()
    assert not ui._payment_navigation_attempted


def test_navigation_stale_during_tap_keeps_attempt_and_never_replays(navigation_ui):
    ui, _, button = navigation_ui
    button.tap.side_effect = payment.WDAStaleElementReferenceError(110, {"error": "stale element reference"})
    with pytest.raises(RuntimeError, match="返回响应未知"):
        ui._ios_back_to_home("offline")
    assert len(ui._payment_navigation_attempted) == 1
    with pytest.raises(TimeoutError):
        ui._ios_back_to_home("offline")
    button.tap.assert_called_once()
    ui.client.click.assert_not_called()


def test_navigation_changed_page_discards_old_control_before_revalidation(navigation_ui):
    ui, root, old = navigation_ui
    first = ET.tostring(root, encoding="unicode")
    root[0].set("label", "已完成行程")
    second = ET.tostring(root, encoding="unicode")
    pages = iter([first, second])
    current = {"xml": second}
    ui._ios_get_source_xml.side_effect = lambda: next(pages, current["xml"])
    stale = PropertyMock(side_effect=payment.WDAStaleElementReferenceError(110, {"error": "stale element reference"}))
    type(old).displayed = stale
    new = Mock(id="new-page-back", displayed=True, enabled=True)
    ui.client.return_value.find_elements.side_effect = [[old], [new], [new]]
    new.tap.side_effect = lambda: current.update(xml=native_home_xml())
    assert ui._ios_back_to_home("offline") is True
    stale.assert_not_called()
    old.tap.assert_not_called()
    new.tap.assert_called_once()
    assert len(ui._payment_navigation_attempted) == 1


@pytest.mark.parametrize("fault", ["different_id", "missing_id", "duplicate", "hidden", "disabled"])
def test_navigation_fresh_real_control_identity_and_availability_required(navigation_ui, fault):
    ui, _, old = navigation_ui
    fresh = Mock(id=old.id, displayed=True, enabled=True)
    result = [fresh]
    if fault == "different_id":
        fresh.id = "different-back-control"
    elif fault == "missing_id":
        old.id = None; fresh.id = None
    elif fault == "duplicate":
        result.append(Mock())
    elif fault == "hidden":
        fresh.displayed = False
    else:
        fresh.enabled = False
    ui.client.return_value.find_elements.side_effect = [[old], result]
    with pytest.raises(RuntimeError, match="导航控件身份变化"):
        ui._ios_back_to_home("offline")
    old.tap.assert_not_called()
    fresh.tap.assert_not_called()
    assert not ui._payment_navigation_attempted


@pytest.mark.parametrize("fault", ["other_app", "web", "alert", "native_dialog", "hidden", "disabled"])
def test_navigation_home_marker_on_untrusted_fresh_page_is_not_success(navigation_ui, fault):
    ui, root, button = navigation_ui
    home = ET.fromstring(native_home_xml())
    if fault == "other_app":
        home.set("bundleId", "com.example.unrelated")
    elif fault == "web":
        node(home, "WebView")
    elif fault == "alert":
        node(home, "Alert")
    elif fault == "native_dialog":
        node(home, "Other", name="SFDialogView")
    else:
        home[0].set("visible" if fault == "hidden" else "enabled", "false")
    fresh_xml = ET.tostring(home, encoding="unicode")
    pages = iter([ET.tostring(root, encoding="unicode"), fresh_xml])
    ui._ios_get_source_xml.side_effect = lambda: next(pages, fresh_xml)
    with pytest.raises(RuntimeError):
        ui._ios_back_to_home("offline")
    button.tap.assert_not_called()
    assert not ui._payment_navigation_attempted


def test_navigation_no_click_when_preflight_exhausts_budget(navigation_ui, offline):
    ui, root, button = navigation_ui
    xml = ET.tostring(root, encoding="unicode")
    reads = []

    def source():
        reads.append(True)
        if len(reads) == 2:
            offline.now = 11
        return xml

    ui._ios_get_source_xml.side_effect = source
    with pytest.raises(TimeoutError):
        ui._ios_back_to_home("offline")
    button.tap.assert_not_called()
    assert not ui._payment_navigation_attempted


@pytest.mark.parametrize("fault", [None, "wrong_app_title", "duplicate", "unknown_response", "moved"])
def test_native_return_dialog_title_live_button_and_single_attempt(fault):
    root = ET.Element("XCUIElementTypeApplication", bundleId="com.apple.mobilesafari")
    alert = node(root, "Alert", name="SFDialogView", x="10", y="300", width="300", height="200")
    node(alert, "StaticText", '要在「陽光出行」中打開此頁嗎？')
    node(alert, "Button", "打開", x="200", y="400", width="100", height="40")
    if fault == "wrong_app_title":
        alert[0].set("label", '要在「其他应用」中打開此頁嗎？')
    elif fault == "duplicate":
        node(alert, "Button", "打開", x="100", y="400", width="100", height="40")
    fresh = ET.fromstring(ET.tostring(root))
    if fault == "moved":
        fresh[0][-1].set("y", "500")
    ui = iOSBase()
    ui.client = Mock()
    button = Mock(displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [button]
    ui._ios_get_source_xml = Mock(return_value=ET.tostring(root, encoding="unicode"))
    if fault == "moved":
        ui._ios_get_source_xml.side_effect = [ET.tostring(root, encoding="unicode"), ET.tostring(fresh, encoding="unicode")]
    if fault == "unknown_response":
        button.tap.side_effect = OSError("private-return-response")
    if fault is None:
        assert ui._ios_payment_return_dialog("offline") is True
        button.tap.assert_called_once()
    else:
        with pytest.raises(RuntimeError):
            ui._ios_payment_return_dialog("offline")
        if fault == "unknown_response":
            button.tap.assert_called_once()
        else:
            button.tap.assert_not_called()
    if fault in (None, "unknown_response"):
        with pytest.raises(RuntimeError, match="不重复返回"):
            ui._ios_payment_return_dialog("offline")
        button.tap.assert_called_once()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("mode", ["manual", "batch", "retry", "new_order_attempted", "bound_order"])
def test_unverified_old_order_always_blocks_without_cancelling_or_payment(mode):
    from ui_framework.JRYG_order_flow import TestOrderBase, PassengerExistingOrderError

    ui = TestOrderBase()
    ui.client = Mock()
    ui.driver_ui = SimpleNamespace(order_no=ORDER if mode == "bound_order" else None)
    ui.batch_new_order_only = mode == "batch"
    ui.batch_retry = mode == "retry"
    ui.new_order_attempted = mode == "new_order_attempted"
    ui._ios_complete_payment = Mock()
    ui._ios_click_dialog_button = Mock()
    ui._bank_submit_attempted = ui._postpaid_confirm_attempted = True
    with pytest.raises(PassengerExistingOrderError):
        ui._ios_handle_unfinished_order_popup("offline")
    assert ui.retry_safe is False
    assert ui._bank_submit_attempted is True and ui._postpaid_confirm_attempted is True
    ui._ios_complete_payment.assert_not_called()
    ui._ios_click_dialog_button.assert_not_called()
    ui.client.click.assert_not_called()
    assert getattr(ui, "completed_order_no", None) is None


@pytest.mark.parametrize("receipt,accepted", [
    (None, False),
    ({"order_no": ORDER, "source": "driver_ui", "completed_label": "已完成", "paid_label": "已支付"}, True),
    ({"order_no": "OTHER", "source": "driver_ui", "completed_label": "已完成", "paid_label": "已支付"}, False),
    ({"order_no": ORDER, "source": "driver_ui", "completed_label": "已完成", "paid_label": "未支付"}, False),
    ({"order_no": ORDER, "source": "history", "completed_label": "已完成", "paid_label": "已支付"}, False),
    ({"order_no": ORDER, "source": "homepage", "completed_label": "已完成", "paid_label": "已支付"}, False),
])
def test_ui_completion_gate_requires_current_order_terminal_evidence(receipt, accepted):
    from runners.JRYG_run_main_ios import CompletedOrderGate

    driver = SimpleNamespace(backend="ui", order_no=ORDER, awaiting_new_order=False, completed_before_run=set(),
                             last_phase="complete", completion_verification=receipt)
    instance = SimpleNamespace(driver_ui=driver, completed_order_no=ORDER)
    gate = CompletedOrderGate()
    hook = gate.pytest_runtest_call(SimpleNamespace(instance=instance, nodeid="offline-ui"))
    next(hook)
    outcome = Mock(excinfo=None)
    with pytest.raises(StopIteration):
        hook.send(outcome)
    assert bool(gate.completed_orders) == accepted
    assert outcome.force_exception.called is not accepted


@pytest.mark.parametrize("fault", ["duplicate_order", "hidden_parent", "wrong_order"])
def test_driver_ui_order_identity_is_native_unique_and_visible(fault):
    from ui_framework.JRYG_driver_ui import read_order_no

    order = "26C6S19WECQ2"
    root = ET.Element("XCUIElementTypeApplication")
    body = node(root, "Other")
    node(body, "StaticText", order)
    if fault == "duplicate_order":
        node(body, "StaticText", order)
    elif fault == "hidden_parent":
        body.set("visible", "false")
    else:
        body[0].set("label", "26C6S1BWECQ2")
    with pytest.raises(RuntimeError):
        read_order_no(root, expected=order)


@pytest.mark.parametrize("status,paid", [("已完成", "已支付"), ("已完成", "未支付"), ("已取消", "已支付")])
def test_driver_ui_completion_receipt_only_after_matching_terminal_page(status, paid):
    from ui_framework.JRYG_driver_ui import DriverUIFlow, detect_phase

    order = "26C6S19WECQ2"
    root = ET.Element("XCUIElementTypeApplication")
    node(root, "StaticText", order)
    node(root, "StaticText", status)
    node(root, "StaticText", paid)
    args = SimpleNamespace(accept_label=[], payment_timeout=5)
    driver = DriverUIFlow(args, client=Mock())
    driver.order_no = order
    driver._activate_driver_app = Mock()
    driver.wait_for = Mock(return_value=(root, "complete"))
    driver.snapshot = Mock()
    if detect_phase(root) == "complete":
        driver.wait_completed()
        assert driver.completion_verification == {"order_no": order, "completed_label": "已完成",
                                                  "paid_label": "已支付", "source": "driver_ui"}
    else:
        with pytest.raises(RuntimeError, match="终态"):
            driver.wait_completed()
        assert driver.completion_verification is None


@pytest.mark.parametrize("fault", ["duplicate", "disabled", "already_selected", "uncertain"])
def test_route_cash_option_is_unique_available_and_only_attempted_once(fault):
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID)
    option = node(root, "StaticText", "現金")
    if fault == "duplicate":
        node(root, "StaticText", "現金")
    elif fault == "disabled":
        option.set("enabled", "false")
    elif fault == "already_selected":
        option.set("selected", "true")
    page = IOSPage(ET.tostring(root, encoding="unicode"))
    ui = iOSBase()
    ui.client = Mock()
    if fault == "duplicate":
        with pytest.raises(RuntimeError, match="不唯一"):
            ui._ios_click_payment_text(page, ("現金",))
    elif fault == "disabled":
        assert ui._ios_click_payment_text(page, ("現金",)) is False
    elif fault == "already_selected":
        assert ui._ios_click_payment_text(page, ("現金",)) is True
    else:
        ui.client.return_value.click.side_effect = OSError("offline-response")
        with pytest.raises(RuntimeError, match="响应未知"):
            ui._ios_click_payment_text(page, ("現金",))
        with pytest.raises(RuntimeError, match="不重复点击"):
            ui._ios_click_payment_text(page, ("現金",))
        ui.client.return_value.click.assert_called_once()
    if fault != "uncertain":
        ui.client.assert_not_called()


def test_native_fee_detail_title_is_not_a_second_amount():
    root = fee_page()
    node(root[0], "StaticText", "費用明細")
    assert payment.postpaid_native_evidence(root, ORDER, "5")["amount"] == Decimal("5")


def test_native_amount_remains_locked_when_bill_empty(postpaid_ui):
    ui, root, button = postpaid_ui
    ui.driver_ui.submitted_bill["amount"] = None
    ui._ios_postpaid_guard("offline")
    root[0][2].set("label", "應付金額 6 HKD")
    root[0][-1].set("label", "確認支付 6 HKD")
    with pytest.raises(RuntimeError, match="费用发生变化"):
        ui._ios_postpaid_guard("offline")
    assert ui._postpaid_amount == Decimal("5")
    button.tap.assert_not_called()


@pytest.mark.parametrize("text,expected", [("Incorrect OTP", "failed"), ("Authentication Error", "failed"),
                                         ("退款待核对", "failed"), ("REFUNDED", "failed"),
                                         ("Loading", "native_processing"), ("结果查询中", "native_processing")])
def test_wallet_auth_refund_loading_blocks_residual_success_and_pay_now(text, expected):
    root = wallet_page()
    node(root[0], "StaticText", "SUCCESS")
    node(root[0], "StaticText", text)
    page = payment.classify_payment_page(ET.tostring(root, encoding="unicode"))
    assert page["state"] == expected
    assert page["channel_success"] is False
    assert page["pay_nodes"] == []


# ==================== 2026-12-21 批量第七例：通知横幅导致前台身份抖动 ====================
# 现场：网约车经济型+信用卡，填完月/年后填 CVV 阶段报 foreground_changed。
# 截图显示乘客 App 仍在前台（表单、已填卡号/有效期、CVV 聚焦框、数字键盘均在），
# 顶部叠加 QQ 浏览器通知横幅；WDA 在横幅可见时返回通知宿主的树，根 bundleId 变。

def banner_page(host_bundle="com.tencent.mqq"):
    """模拟通知横幅可见时 WDA 返回的页面树：根为通知宿主，树内含乘客 App 节点。"""
    root = ET.Element("XCUIElementTypeApplication", bundleId=host_bundle,
                      visible="true", enabled="true", x="0", y="0", width="393", height="852")
    banner = node(root, "Other", x="0", y="60", width="393", height="160")
    node(banner, "StaticText", "QQ 浏览器")
    node(banner, "StaticText", "1个通知")
    node(banner, "Button", "现在")
    # 乘客 App 仍在前台，其视图仍在树内（与现场截图一致）。
    passenger = node(root, "Other", x="0", y="0", width="393", height="852")
    passenger.set("bundleId", PASSENGER_BUNDLE_ID)
    web = node(passenger, "WebView", x="0", y="0", width="393", height="852")
    for index, label in enumerate(("卡號", "月 / 年", "CVV 碼", "持卡人姓名")):
        row = node(web, "Other")
        node(row, "StaticText", label)
        node(row, "TextField", placeholderValue=label, x="40", y=str(100 + index * 60),
             width="300", height="25")
    node(web, "Button", "請支付 HK$ 21.00")
    return root


def other_app_page():
    """模拟用户真的切到另一款 App：树内完全没有乘客 App 节点。"""
    root = ET.Element("XCUIElementTypeApplication", bundleId="com.example.other",
                      visible="true", enabled="true", x="0", y="0", width="393", height="852")
    body = node(root, "Other")
    node(body, "StaticText", "另一个应用")
    return root


def test_banner_tree_with_passenger_nodes_is_recoverable_foreground_pending():
    # 基线：根 bundleId 变了但树内仍有乘客 App 节点 → 判定为可恢复的浮层抖动。
    root = banner_page()
    anchor = card_page()
    error = payment.bank_foreground_verification_error(root, anchor.get("bundleId"))
    assert isinstance(error, payment.BankFieldForegroundPendingError)
    assert error.reason == "foreground_changed"


def test_other_app_tree_without_passenger_nodes_is_hard_failure():
    # 反向回归：真的切到别的 App → 立即硬失败，不做只读等待。
    root = other_app_page()
    anchor = card_page()
    error = payment.bank_foreground_verification_error(root, anchor.get("bundleId"))
    assert isinstance(error, payment.BankFieldVerificationError)
    assert not isinstance(error, payment.BankFieldForegroundPendingError)
    assert error.reason == "foreground_changed"


def test_same_bundle_never_reports_foreground_error():
    anchor = card_page()
    assert payment.bank_foreground_verification_error(anchor, anchor.get("bundleId")) is None


@pytest.fixture
def banner_focus_case(monkeypatch):
    """聚焦复核阶段：先读到通知横幅树，再恢复到正常乘客树。"""
    normal = card_page()
    banner = banner_page()
    ui = iOSBase()
    ui.client = Mock()
    live = Mock(id="offline-cvv", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [live]
    reads = {"count": 0}

    def source():
        reads["count"] += 1
        return ET.tostring(banner if reads["count"] <= 1 else normal, encoding="unicode")

    ui._ios_get_source_xml = Mock(side_effect=source)
    ui._ios_active_bundle = Mock(return_value=PASSENGER_BUNDLE_ID)
    anchor = normal
    xpath = payment.payment_node_xpath(anchor, list(anchor.iter("XCUIElementTypeTextField"))[2])
    return ui, normal, banner, anchor, xpath, live, reads


def test_focus_recheck_survives_banner_and_continues_without_retap(banner_focus_case):
    # 回归：横幅抖动后只读恢复即可继续，不重复点击字段、不重复输入。
    ui, normal, banner, anchor, xpath, live, reads = banner_focus_case
    result = ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], anchor, xpath, live.id)
    assert result is live
    assert reads["count"] >= 2
    assert ui._bank_focus_state["reads"] >= 2
    live.tap.assert_not_called(); live.clear_text.assert_not_called(); live.set_text.assert_not_called()


def test_focus_recheck_banner_recovery_never_asks_active_app_twice(banner_focus_case):
    # 树内含乘客 App 节点时直接判定可恢复，无需再查系统前台 App。
    ui, normal, banner, anchor, xpath, live, reads = banner_focus_case
    ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], anchor, xpath, live.id)
    ui._ios_active_bundle.assert_not_called()


def test_focus_recheck_other_app_with_passenger_foreground_waits_then_fails():
    # 树内没有乘客 App 节点，但系统真实前台仍是乘客 App（横幅劫持 WDA 树）：
    # 允许有界只读等待；始终不恢复则仍以 foreground_changed 硬失败。
    normal = card_page()
    other = other_app_page()
    ui = iOSBase()
    ui.client = Mock()
    live = Mock(id="offline-cvv", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [live]
    ui._ios_get_source_xml = Mock(side_effect=lambda: ET.tostring(other, encoding="unicode"))
    ui._ios_active_bundle = Mock(return_value=PASSENGER_BUNDLE_ID)
    xpath = payment.payment_node_xpath(normal, list(normal.iter("XCUIElementTypeTextField"))[2])
    with pytest.raises(payment.BankFieldVerificationError, match="^foreground_changed$"):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], normal, xpath, live.id,
                                      wait_seconds=30)
    assert ui._bank_focus_state["foreground_reads"] > 1
    live.tap.assert_not_called(); live.set_text.assert_not_called()


def test_focus_recheck_other_app_and_foreground_left_is_immediate_failure():
    # 真切换到别的 App（系统前台也不是乘客 App）→ 立即硬失败，不做多余只读重读。
    normal = card_page()
    other = other_app_page()
    ui = iOSBase()
    ui.client = Mock()
    live = Mock(id="offline-cvv", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [live]
    ui._ios_get_source_xml = Mock(side_effect=lambda: ET.tostring(other, encoding="unicode"))
    ui._ios_active_bundle = Mock(return_value="com.example.other")
    xpath = payment.payment_node_xpath(normal, list(normal.iter("XCUIElementTypeTextField"))[2])
    with pytest.raises(payment.BankFieldVerificationError, match="^foreground_changed$"):
        ui._ios_wait_bank_field_focus("offline", payment.BANK_CARD_FIELD_LABELS[2], normal, xpath, live.id)
    assert ui._bank_focus_state["reads"] == 1
    ui.client.assert_not_called()


def test_locate_bank_field_recovers_from_banner_without_tapping():
    # field_lookup 阶段同样只读等待恢复，不点击、不输入。
    normal = card_page()
    banner = banner_page()
    ui = iOSBase()
    ui.client = Mock()
    reads = {"count": 0}

    def source():
        reads["count"] += 1
        return ET.tostring(banner if reads["count"] <= 1 else normal, encoding="unicode")

    ui._ios_get_source_xml = Mock(side_effect=source)
    ui._ios_active_bundle = Mock(return_value=PASSENGER_BUNDLE_ID)
    source_xml, root, node = ui._ios_locate_bank_field("offline", payment.BANK_CARD_FIELD_LABELS[2], normal)
    assert node is not None
    assert reads["count"] >= 2
    ui.client.assert_not_called()


def test_locate_bank_field_real_switch_is_immediate_failure():
    normal = card_page()
    other = other_app_page()
    ui = iOSBase()
    ui.client = Mock()
    ui._ios_get_source_xml = Mock(side_effect=lambda: ET.tostring(other, encoding="unicode"))
    ui._ios_active_bundle = Mock(return_value="com.example.other")
    with pytest.raises(payment.BankFieldVerificationError, match="^foreground_changed$"):
        ui._ios_locate_bank_field("offline", payment.BANK_CARD_FIELD_LABELS[2], normal)
    ui.client.assert_not_called()


def test_bank_form_diagnostic_separates_system_overlay_from_untrusted():
    # 诊断分类：树内含乘客 App 节点 → system_overlay（横幅叠加，可恢复）；
    # 树内不含 → untrusted（真实切换），便于下次直接定位横幅。
    overlay = payment.bank_form_diagnostic(ET.tostring(banner_page("com.tencent.mqq"), encoding="unicode"))
    assert overlay["bundle"] == "system_overlay" and overlay["state"] == "not_ready"
    other = payment.bank_form_diagnostic(ET.tostring(other_app_page(), encoding="unicode"))
    assert other["bundle"] == "untrusted" and other["state"] == "not_ready"


def test_bank_form_diagnostic_untrusted_when_driver_app_takes_over():
    # 司机端抢占乘客端属于真实切换，诊断必须标为 untrusted 便于区分。
    driver = ET.Element("XCUIElementTypeApplication", bundleId="com.sunlightmobility.driver")
    node(driver, "Other")
    diagnostic = payment.bank_form_diagnostic(ET.tostring(driver, encoding="unicode"))
    assert diagnostic["bundle"] == "untrusted"


# ==================== 2026-12-30 定时任务连续失败：行程结束详情页返回首页 ====================
# 现场：包車價的士+Alipay HK（12-29、12-30 连续两次失败）。
# 截图 payment_back_home_unconfirmed.png 显示停在「行程結束」详情页：
# 该页只有地图浮层返回键 slm_icon_navi_arrow_left，且无底部 Tab 栏。
# 点它回到「我的行程」列表页后，列表页的返回键是导航栏内的 slm base back arrow，
# 原实现不认这个 name，于是卡在列表页等满 10 秒抛 TimeoutError。

def ended_detail_page():
    """行程结束详情页：仅地图浮层返回键，无底部 Tab 栏。"""
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID)
    node(root, "StaticText", "行程結束")
    node(root, "StaticText", "訂單編號 26C6THHWECQ2")
    node(root, "Image", name="slm_icon_navi_arrow_left", x="10", y="30", width="30", height="30")
    return root


def trip_list_page():
    """我的行程列表页：返回键在导航栏内，名为 slm base back arrow，无底部 Tab 栏。"""
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID)
    bar = node(root, "NavigationBar", "我的行程")
    node(bar, "Button", "返回", name="slm base back arrow", x="10", y="30", width="30", height="30")
    table = node(root, "Table")
    node(node(table, "Cell"), "StaticText", "已完成")
    return root


def mine_page_with_home_tab():
    """我的页：带底部 Tab 栏的首頁标签。"""
    root = ET.Element("XCUIElementTypeApplication", bundleId=PASSENGER_BUNDLE_ID)
    node(root, "StaticText", "我的")
    node(root, "StaticText", "標籤頁欄")
    node(root, "StaticText", "首頁", x="30", y="780", width="80", height="40")
    return root


def test_back_to_home_walks_ended_detail_to_list_to_mine_to_home():
    """完整返回链：详情页→列表页→我的页→首页，各级只点一次原生返回/首页入口。"""
    ui = iOSBase()
    ui.client = Mock()
    control = Mock(id="native-nav", displayed=True, enabled=True)
    state = {"page": "detail"}
    order = ["detail", "list", "mine", "home"]

    def source():
        page = {"detail": ended_detail_page, "list": trip_list_page,
                "mine": mine_page_with_home_tab, "home": native_home_xml}[state["page"]]()
        return page if isinstance(page, str) else ET.tostring(page, encoding="unicode")

    def tap():
        state["page"] = order[order.index(state["page"]) + 1]

    ui._ios_get_source_xml = Mock(side_effect=source)
    ui._ios_screenshot = Mock()
    control.tap.side_effect = tap
    ui.client.return_value.find_elements.return_value = [control]
    assert ui._ios_back_to_home("offline") is True
    assert control.tap.call_count == 3
    assert state["page"] == "home"
    ui.client.click.assert_not_called()


def test_back_to_home_uses_navigation_bar_back_arrow_on_trip_list():
    """行程列表页必须认导航栏内的 slm base back arrow，否则卡死到超时。"""
    ui = iOSBase()
    ui.client = Mock()
    control = Mock(id="list-back", displayed=True, enabled=True)
    state = {"page": "list"}

    def source():
        page = {"list": trip_list_page, "home": native_home_xml}[state["page"]]()
        return page if isinstance(page, str) else ET.tostring(page, encoding="unicode")

    ui._ios_get_source_xml = Mock(side_effect=source)
    ui._ios_screenshot = Mock()
    control.tap.side_effect = lambda: state.update(page="home")
    ui.client.return_value.find_elements.return_value = [control]
    assert ui._ios_back_to_home("offline") is True
    assert control.tap.call_count == 1


def test_back_to_home_ended_detail_without_list_back_never_guesses_coordinates():
    """详情页返回后仍是同一页且无 Tab 栏：只读等待到超时，不猜坐标、不重复点击。"""
    root = ended_detail_page()
    ui = iOSBase()
    ui.client = Mock()
    control = Mock(id="detail-back", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [control]
    ui._ios_get_source_xml = Mock(return_value=ET.tostring(root, encoding="unicode"))
    ui._ios_screenshot = Mock()
    with pytest.raises(TimeoutError, match="首页未确认"):
        ui._ios_back_to_home("offline")
    assert control.tap.call_count == 1
    ui.client.click.assert_not_called()
