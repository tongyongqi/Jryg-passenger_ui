"""支付衔接及失败订单回查回归：纯 XML/Mock，禁止设备及真实网络。"""
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock
import json
import xml.etree.ElementTree as ET

import pytest
import requests

from ui_framework import JRYG_ios_payment as payment
from ui_framework import JRYG_driver_api as drivers
from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID
from ui_framework.JRYG_order_flow import TestOrderBase


ORDER = "TEST-BOUND-ORDER"


def source(*labels, bundle=PASSENGER_BUNDLE_ID, web=False, pay_count=0,
           parent_visible="true", parent_enabled="true", pay_enabled="true", alert=False):
    root = ET.Element("XCUIElementTypeApplication", bundleId=bundle)
    parent = ET.SubElement(root, "XCUIElementTypeWebView" if web else "XCUIElementTypeOther",
                           visible=parent_visible, enabled=parent_enabled)
    for label in labels:
        ET.SubElement(parent, "XCUIElementTypeStaticText", label=label, visible="true", enabled="true")
    for _ in range(pay_count):
        ET.SubElement(parent, "XCUIElementTypeButton", label="Pay Now", visible="true",
                      enabled=pay_enabled, x="10", y="20", width="100", height="40")
    if alert:
        ET.SubElement(root, "XCUIElementTypeAlert", name="SFDialogView", visible="true")
    return ET.tostring(root, encoding="unicode")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(payment, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(requests.sessions.Session, "request", Mock(side_effect=AssertionError("禁止网络请求")))
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(payment.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(payment.time, "sleep", lambda seconds: setattr(clock, "now", clock.now + seconds))
    return clock


@pytest.fixture
def ui():
    flow = payment.HKIOSPaymentMixin()
    flow.client = Mock()
    flow.url_alert_button = Mock(id="offline-url-alert-button", displayed=True, enabled=True)
    flow.client.return_value.find_elements.return_value = [flow.url_alert_button]
    flow._ios_get_source_xml = Mock()
    flow._ios_get_all_texts = Mock(return_value=[])
    flow._ios_screenshot = Mock()
    flow._ios_back_to_home = Mock()
    return flow


@pytest.mark.parametrize("xml,state", [
    ("", "read_error"), ("broken", "read_error"), ("<root />", "read_error"),
    (source(), "unknown"), (source("付款處理中", pay_count=1, web=True), "native_processing"),
    (source("processing payment", pay_count=1, web=True), "native_processing"),
    (source("正在處理付款", pay_count=1, web=True), "native_processing"),
    (source("Alipay HK"), "sdk"), (source(bundle="hk.alipay.wallet"), "sdk"),
    (source("Antom", web=True), "web"),
    (source(pay_count=1, bundle="com.apple.mobilesafari"), "web"),
    (source("SUCCESS", "Alipay HK"), "success"), (source("支付成功"), "success"),
    (source("SUCCESS"), "unknown"), (source("UNSUCCESSFUL", "Pay Now", web=True), "failed"),
    (source("CANCELLED", "Pay Now", web=True), "cancelled"),
    (source("Alipay HK", pay_count=1, alert=True), "dialog"),
    (source("Alipay HK", "SUCCESS", bundle="com.example.unrelated"), "unknown"),
    (source("SUCCESS", "Alipay HK", parent_visible="false"), "unknown"),
])
def test_page_classification_is_structural_and_result_first(xml, state):
    assert payment.classify_payment_page(xml)["state"] == state


@pytest.mark.parametrize("kwargs", [
    {"parent_visible": "false"}, {"parent_enabled": "false"}, {"pay_enabled": "false"},
    {"bundle": "com.example.unrelated"}, {"alert": True}, {"pay_count": 2},
])
def test_untrusted_hidden_disabled_or_ambiguous_pay_now_never_clicked(ui, kwargs):
    options = dict(web=True, pay_count=1)
    options.update(kwargs)
    ui._ios_get_source_xml.return_value = source("Alipay HK", **options)
    assert ui._ios_safari_click_by_text("Pay Now", 196, 460) is False
    ui.client.click.assert_not_called()


def test_native_sdk_web_transitions_single_payment_click(ui):
    web = source("Alipay HK", web=True, pay_count=1)
    ui._ios_get_source_xml.side_effect = [source("付款處理中"), source("Alipay HK"), web, web]
    assert ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=5) == "submitted"
    ui.client.click.assert_called_once_with(60, 40)
    ui.client.session.assert_not_called()
    ui.client.app_activate.assert_not_called()


def test_button_with_nested_label_is_one_control_not_ambiguous(ui):
    root = ET.fromstring(source("Alipay HK", web=True, pay_count=1))
    button = root.find(".//XCUIElementTypeButton")
    ET.SubElement(button, "XCUIElementTypeStaticText", label="Pay Now", visible="true", enabled="true",
                  x="10", y="20", width="100", height="40")
    xml = ET.tostring(root, encoding="unicode")
    assert len(payment.classify_payment_page(xml)["pay_nodes"]) == 1
    ui._ios_get_source_xml.return_value = xml
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0) is True
    ui.client.click.assert_called_once_with(60, 40)


def test_sdk_direct_success_skips_pay_now(ui):
    ui._ios_get_source_xml.side_effect = [source("Alipay HK", "SUCCESS"), returned_order_source()]
    ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_not_called()
    ui._ios_back_to_home.assert_not_called()


@pytest.mark.parametrize("label", ["UNSUCCESSFUL", "付款失敗", "CANCELLED", "訂單已取消"])
def test_failure_or_cancel_prevents_pay_now(ui, label):
    ui._ios_get_source_xml.return_value = source(label, "Alipay HK", pay_count=1, web=True)
    with pytest.raises(RuntimeError, match="失败或取消"):
        ui._ios_complete_alipay_payment("test")
    ui.client.click.assert_not_called()
    ui._ios_back_to_home.assert_not_called()


@pytest.mark.parametrize("xml,state", [(source("付款處理中"), "native_processing"),
                                        (source("Alipay HK"), "sdk"), ("", "read_error"),
                                        (source("unrelated"), "unknown")])
def test_transition_timeout_is_not_safari_fault_and_never_repays(ui, xml, state):
    ui._ios_get_source_xml.return_value = xml
    with pytest.raises(payment.PaymentSDKTransitionTimeout, match="衔接超时"):
        ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=3)
    assert ui.payment_ui_phase == state
    ui.client.click.assert_not_called()
    ui.client.session.assert_not_called()


def test_new_processing_overlay_between_read_and_click_blocks_tap(ui):
    ui._ios_get_source_xml.side_effect = [source("Alipay HK", web=True, pay_count=1), source("付款處理中")]
    # 此处实际付款方法自身也复核一次，读到遮罩时不点击。
    assert ui._ios_payment_page()["state"] == "web"
    assert ui._ios_safari_click_by_text("Pay Now", 196, 460) is False
    ui.client.click.assert_not_called()


def test_unknown_tap_response_waits_success_without_second_tap(ui):
    web = source("Alipay HK", web=True, pay_count=1)
    ui._ios_get_source_xml.side_effect = [web, web, source("付款處理中"), source("Alipay HK", "SUCCESS"),
                                        returned_order_source()]
    ui.client.click.side_effect = OSError("response lost")
    ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_called_once()


def test_result_timeout_never_reclicks(ui):
    ui._ios_get_source_xml.return_value = source("Alipay HK", web=True, pay_count=1)
    with pytest.raises(payment.PaymentResultTimeout):
        ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_called_once()
    ui._ios_back_to_home.assert_not_called()


def driver_flow(response):
    api = Mock()
    api._get.return_value = response
    flow = drivers.DriverAPIFlow(SimpleNamespace(), api=api)
    flow.order_no = flow.bound_order_no = ORDER
    flow.last_phase = "unpaid"
    flow.awaiting_new_order = False
    return flow


def detail(status=8, paid=1, order_no=ORDER):
    return {"code": 10000, "data": {"order": {"order_no": order_no,
                                            "order_status": status, "pay_status": paid}}}


@pytest.mark.parametrize("response,resolution", [
    (detail(), "completed_paid"), (detail(paid=0), "unresolved"), (detail(status=7), "unresolved"),
    (detail(order_no="OTHER"), "unknown"), ({"code": 10000, "data": {}}, "unknown"),
    ({"code": 10301, "data": {}}, "unknown"), (detail(status=True), "unknown"),
    (detail(paid=None), "unknown"), (detail(status="8", paid="1"), "unknown"),
    (detail(status=8.0), "unknown"), (detail(paid=True), "unknown"),
    ({**detail(paid=0), "properties": {"pay_status": 1}}, "unresolved"),
])
def test_bound_query_only_gets_current_order_and_preserves_flow(response, resolution):
    flow = driver_flow(response)
    before = dict(flow.__dict__)
    snapshot = flow.query_bound_order_status()
    assert snapshot["resolution"] == resolution
    assert snapshot["order_no"] == ORDER
    assert flow.__dict__ == before
    flow.api._get.assert_called_once_with(drivers.PATH_TRIP_DETAIL, {"order_no": ORDER},
                                         timeout=10, refresh_token=False)
    flow.api._post.assert_not_called()
    flow.api.login.assert_not_called()
    flow.api.confirm_bill.assert_not_called()
    flow.api.accept_order.assert_not_called()


def test_query_exception_yields_unknown_without_secret_or_side_effect():
    flow = driver_flow(None)
    flow.api._get.side_effect = requests.Timeout("token=secret")
    snapshot = flow.query_bound_order_status()
    assert snapshot["resolution"] == "unknown"
    assert "secret" not in str(snapshot)
    flow.api.login.assert_not_called()
    flow.api._post.assert_not_called()


def test_unbound_order_never_queries_driver():
    flow = driver_flow(detail())
    flow.bound_order_no = None
    assert flow.query_bound_order_status()["resolution"] == "unknown"
    flow.api._get.assert_not_called()


def test_readonly_get_token_expired_does_not_relogin():
    api = drivers.DriverAPI()
    api.token = "existing-token"
    api.session = Mock()
    api.session.get.return_value = Mock(status_code=200)
    api.session.get.return_value.json.return_value = {"code": 10301}
    api.login = Mock()
    with pytest.raises(drivers.DriverBusinessError):
        api._get(drivers.PATH_TRIP_DETAIL, {"order_no": ORDER}, refresh_token=False)
    api.login.assert_not_called()
    api.session.get.assert_called_once()
    api.session.post.assert_not_called()


@pytest.mark.parametrize("response,resolution", [(detail(), "completed_paid"), (detail(paid=0), "unresolved")])
def test_ui_timeout_queries_before_close_preserving_original_failure(response, resolution, monkeypatch):
    events = []
    driver = driver_flow(response)
    driver.api._get.side_effect = lambda *args, **kwargs: events.append("query") or response
    driver.close = Mock(side_effect=lambda: events.append("close"))
    driver.wait_completed = Mock(side_effect=AssertionError("不得推进或替代UI失败"))
    flow = TestOrderBase()
    flow.CAR_TYPE, flow.PAYMENT = "meter", "alipay"
    flow.driver_ui = driver
    flow._ios_screenshot = Mock()
    original = payment.PaymentSDKTransitionTimeout("sdk timeout")
    flow._run_order_flow = Mock(side_effect=original)
    monkeypatch.setenv("HK_DRIVER_UI_STOP_AFTER", "submitted")
    with pytest.raises(payment.PaymentSDKTransitionTimeout) as caught:
        flow.test_order_flow()
    assert caught.value is original
    assert events == ["query", "close"]
    assert flow.order_resolution["resolution"] == resolution
    assert flow.completed_order_no is None
    assert flow.retry_safe is False
    flow._run_order_flow.assert_called_once()
    driver.wait_completed.assert_not_called()
    driver.api._post.assert_not_called()


def test_prepaid_attempt_without_binding_records_unknown():
    flow = TestOrderBase()
    flow.new_order_attempted = True
    flow.driver_ui = SimpleNamespace(backend="api", bound_order_no=None, order_no=None)
    flow._record_failed_order_resolution("test")
    assert flow.order_resolution == {"order_no": None, "resolution": "unknown", "source": "unavailable",
                                     "order_status": None, "pay_status": None}


def url_alert(bundle="com.apple.mobilesafari", label="网址无效", count=1):
    root = ET.Element("XCUIElementTypeApplication", bundleId=bundle)
    alert = ET.SubElement(root, "XCUIElementTypeAlert", name="SFDialogView", visible="true", enabled="true")
    ET.SubElement(alert, "XCUIElementTypeStaticText", label=label, visible="true", enabled="true")
    for _ in range(count):
        ET.SubElement(alert, "XCUIElementTypeButton", label="好", visible="true", enabled="true",
                      x="20", y="40", width="80", height="40")
    return ET.tostring(root, encoding="unicode")


def recorded_safari_url_alert_source():
    root = ET.fromstring(source("Alipay HK", web=True, bundle="com.apple.mobilesafari"))
    web = root[0]
    document = ET.SubElement(web, "XCUIElementTypeOther", visible="false", enabled="true")
    ET.SubElement(document, "XCUIElementTypeButton", label="Pay Now", visible="true", enabled="true",
                  x="20", y="200", width="300", height="50")
    dialog = ET.SubElement(web, "XCUIElementTypeOther", name="SFDialogView", visible="true", enabled="true",
                           x="20", y="346", width="353", height="121")
    for text in ("Safari浏览器打不开该网页。", "因为网址无效。"):
        ET.SubElement(dialog, "XCUIElementTypeTextView", label=text, value=text,
                      visible="true", enabled="true")
    ET.SubElement(dialog, "XCUIElementTypeButton", label="好", name="好", visible="true", enabled="true",
                  x="323", y="423", width="30", height="34")
    return ET.tostring(root, encoding="unicode")


def test_recorded_native_url_dialog_under_webview_is_recognized_without_enabling_pay(ui):
    ui._ios_get_source_xml.return_value = recorded_safari_url_alert_source()
    page = ui._ios_payment_page()
    evidence = ui._ios_url_alert_control(page)
    assert page["state"] == "dialog" and evidence is not None
    assert evidence[1][2] == (323, 423, 30, 34)
    assert page["pay_diagnostic"]["candidate_count"] == 1
    assert page["pay_diagnostic"]["usable_count"] == 0 and page["pay_nodes"] == []
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    assert ui._ios_safari_click_by_text("好", 999, 999, exact=True) is True
    ui.url_alert_button.tap.assert_called_once()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault", ["hidden_web", "disabled_web", "hidden_prompt", "disabled_prompt",
                                   "unknown_prompt", "missing_role", "web_alert", "outside_button",
                                   "missing_bounds", "duplicate_button", "duplicate_dialog", "other_app",
                                   "nested_web_prompt", "nested_web_button"])
def test_recorded_url_dialog_rejects_untrusted_structure(ui, fault):
    root = ET.fromstring(recorded_safari_url_alert_source())
    web = root[0]
    dialog = web[-1]
    if fault in ("hidden_web", "disabled_web"):
        web.set("visible" if fault == "hidden_web" else "enabled", "false")
    elif fault in ("hidden_prompt", "disabled_prompt", "unknown_prompt"):
        for text in dialog.iter("XCUIElementTypeTextView"):
            if fault == "unknown_prompt":
                text.set("label", "SDK authorization"); text.set("value", "SDK authorization")
            else:
                text.set("visible" if fault == "hidden_prompt" else "enabled", "false")
    elif fault == "missing_role":
        dialog.attrib.pop("name")
    elif fault == "web_alert":
        dialog.tag = "XCUIElementTypeAlert"
    elif fault == "outside_button":
        dialog[-1].set("x", "360")
    elif fault == "missing_bounds":
        dialog.attrib.pop("width")
    elif fault == "duplicate_button":
        dialog.append(ET.fromstring(ET.tostring(dialog[-1])))
    elif fault == "duplicate_dialog":
        web.append(ET.fromstring(ET.tostring(dialog)))
    elif fault == "other_app":
        root.set("bundleId", "com.example.unrelated")
    else:
        children = list(dialog)[:-1] if fault == "nested_web_prompt" else [dialog[-1]]
        nested = ET.SubElement(dialog, "XCUIElementTypeWebView", visible="true", enabled="true")
        for child in children:
            dialog.remove(child); nested.append(child)
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("好", 999, 999, exact=True) is False
    ui.url_alert_button.tap.assert_not_called()
    ui.client.click.assert_not_called()


def test_known_safari_url_alert_cleared_then_pay_once(ui):
    alert = url_alert()
    web = source("Alipay HK", web=True, pay_count=1, bundle="com.apple.mobilesafari")
    ui._ios_get_source_xml.return_value = alert
    ui.url_alert_button.tap.side_effect = lambda: setattr(ui._ios_get_source_xml, "return_value", web)
    assert ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=5) == "submitted"
    ui.url_alert_button.tap.assert_called_once()
    assert [entry.args for entry in ui.client.click.call_args_list] == [(60, 40)]
    assert ui._alipay_url_alert_state["status"] == "closed_confirmed"


@pytest.mark.parametrize("xml", [url_alert(bundle=PASSENGER_BUNDLE_ID),
                                  url_alert(label="SDK authorization"), url_alert(count=2)])
def test_unknown_sdk_or_ambiguous_dialog_not_auto_accepted(ui, xml):
    ui._ios_get_source_xml.return_value = xml
    assert ui._ios_safari_click_by_text("好", 100, 200) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("visible,expected", [("true", "native_processing"), ("false", "web")])
def test_native_spinner_visibility_has_priority_over_pay_now(ui, visible, expected):
    root = ET.fromstring(source("Alipay HK", web=True, pay_count=1))
    ET.SubElement(root, "XCUIElementTypeActivityIndicator", visible=visible, enabled="true")
    xml = ET.tostring(root, encoding="unicode")
    assert payment.classify_payment_page(xml)["state"] == expected
    ui._ios_get_source_xml.return_value = xml
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0) is (visible == "false")
    assert ui.client.click.call_count == (0 if visible == "true" else 1)


def test_nonempty_native_processing_does_not_pass_popup_ready_gate(ui):
    ui._ios_get_source_xml.return_value = source("付款處理中")
    with pytest.raises(payment.PaymentSDKTransitionTimeout):
        ui._ios_wait_and_close_safari_alert("test", wait_seconds=4)
    ui.client.click.assert_not_called()


def safari_pay_source(kind="XCUIElementTypeLink", label="Pay Now", **attrs):
    root = ET.fromstring(source("Confirm to pay", bundle="com.apple.mobilesafari", web=True))
    web = root.find(".//XCUIElementTypeWebView")
    values = dict(label=label, visible="true", enabled="true",
                  x="20", y="200", width="300", height="50")
    values.update(attrs)
    ET.SubElement(web, kind, **values)
    return ET.tostring(root, encoding="unicode")


@pytest.mark.parametrize("kind", ["XCUIElementTypeLink", "XCUIElementTypeButton", "XCUIElementTypeStaticText"])
@pytest.mark.parametrize("label", ["Pay Now", " Pay Now ", "Pay\u00a0Now", "Pay\n Now"])
def test_safari_pay_now_roles_and_whitespace_are_supported(ui, kind, label):
    ui._ios_get_source_xml.return_value = safari_pay_source(kind, label)
    assert ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=3) == "submitted"
    ui.client.click.assert_called_once_with(170, 225)


@pytest.mark.parametrize("kind", ["XCUIElementTypeLink", "XCUIElementTypeButton"])
def test_same_rect_sibling_label_is_one_control(ui, kind):
    root = ET.fromstring(safari_pay_source(kind))
    web = root.find(".//XCUIElementTypeWebView")
    ET.SubElement(web, "XCUIElementTypeStaticText", label="Pay Now", visible="true", enabled="true",
                  x="20", y="200", width="300", height="50")
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is True
    ui.client.click.assert_called_once_with(170, 225)


@pytest.mark.parametrize("label", ["Repay Now", "Pay Now 5 HKD", "Do not Pay Now"])
def test_pay_now_is_not_substring_matched_even_with_legacy_defaults(ui, label):
    ui._ios_get_source_xml.return_value = safari_pay_source(label=label)
    assert ui._ios_safari_click_by_text("Pay Now", 170, 225) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("change", ["hidden", "disabled", "parent_hidden", "parent_disabled",
                                     "missing_visible", "missing_enabled", "invalid_visible",
                                     "zero_width", "nan", "offscreen", "other_role",
                                     "two_links", "two_buttons", "different_rect", "different_parent"])
def test_link_support_does_not_relax_payment_safety(ui, change):
    root = ET.fromstring(safari_pay_source())
    web = root.find(".//XCUIElementTypeWebView")
    node = root.find(".//XCUIElementTypeLink")
    if change == "hidden":
        node.set("visible", "false")
    elif change == "disabled":
        node.set("enabled", "false")
    elif change == "parent_hidden":
        web.set("visible", "false")
    elif change == "parent_disabled":
        web.set("enabled", "false")
    elif change == "missing_visible":
        node.attrib.pop("visible")
    elif change == "missing_enabled":
        node.attrib.pop("enabled")
    elif change == "invalid_visible":
        node.set("visible", "maybe")
    elif change == "zero_width":
        node.set("width", "0")
    elif change == "nan":
        node.set("x", "nan")
    elif change == "offscreen":
        node.set("x", "-10")
    elif change == "other_role":
        node.tag = "XCUIElementTypeOther"
    else:
        kind = "XCUIElementTypeLink" if change == "two_links" else "XCUIElementTypeStaticText"
        if change == "two_buttons":
            node.tag = kind = "XCUIElementTypeButton"
        parent = ET.SubElement(web, "XCUIElementTypeOther", visible="true", enabled="true") if change == "different_parent" else web
        ET.SubElement(parent, kind, **node.attrib)
        if change == "different_rect":
            parent[-1].set("x", "30")
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("Pay Now", 170, 225, exact=True) is False
    ui.client.click.assert_not_called()


def test_persistent_safari_alert_only_closed_once_then_pay_now_once(ui):
    alert, web = url_alert(), safari_pay_source()
    after_tap_reads = 0

    def observe():
        nonlocal after_tap_reads
        if ui.url_alert_button.tap.called:
            after_tap_reads += 1
        return web if after_tap_reads >= 3 else alert

    ui._ios_get_source_xml.side_effect = observe
    assert ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=7) == "submitted"
    ui.url_alert_button.tap.assert_called_once()
    assert [call.args for call in ui.client.click.call_args_list] == [(170, 225)]
    ui._ios_get_source_xml.return_value = web
    ui._ios_get_source_xml.side_effect = None
    assert ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=5) == "submitted"
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    assert ui.client.click.call_count == 1


def test_link_changed_to_processing_at_recheck_never_clicked(ui):
    ui._ios_get_source_xml.side_effect = [safari_pay_source(), source("付款處理中")]
    assert ui._ios_payment_page()["state"] == "web"
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("parent_kind", ["XCUIElementTypeButton", "XCUIElementTypeLink"])
@pytest.mark.parametrize("child_kind", ["XCUIElementTypeButton", "XCUIElementTypeLink"])
def test_nested_actual_pay_controls_remain_ambiguous(ui, parent_kind, child_kind):
    root = ET.fromstring(safari_pay_source(parent_kind))
    parent = root.find(".//" + parent_kind)
    ET.SubElement(parent, child_kind, label="Pay Now", visible="true", enabled="true",
                  x="30", y="210", width="100", height="30")
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


def test_invalid_competing_pay_now_cannot_be_discarded_to_allow_payment(ui):
    root = ET.fromstring(safari_pay_source())
    ET.SubElement(root.find(".//XCUIElementTypeWebView"), "XCUIElementTypeButton", label="Pay Now",
                  visible="true", enabled="true", x="20", y="200", width="0", height="50")
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("Pay Now", 170, 225, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("kind,label", [("XCUIElementTypeAlert", "SDK authorization"),
                                         ("XCUIElementTypeActivityIndicator", ""),
                                         ("XCUIElementTypeStaticText", "FAILED"),
                                         ("XCUIElementTypeStaticText", "CANCELLED")])
def test_link_visible_does_not_override_overlay_or_failure(ui, kind, label):
    root = ET.fromstring(safari_pay_source())
    ET.SubElement(root, kind, label=label, visible="true", enabled="true")
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


def test_tap_unknown_latches_across_payment_helper_reentry(ui):
    ui._ios_get_source_xml.return_value = safari_pay_source()
    ui.client.click.side_effect = OSError("response lost")
    with pytest.raises(payment.AlipayPaymentTapUncertainError):
        ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True)
    assert ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=3) == "submitted"
    ui.client.click.assert_called_once()


def test_timeout_keeps_redacted_candidate_and_ancestor_evidence(ui, monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(payment, "REPORT_DIR", tmp_path)
    root = ET.fromstring(safari_pay_source("XCUIElementTypeOther", name="token=SECRET-NAME"))
    web = root.find(".//XCUIElementTypeWebView")
    web.set("enabled", "false")
    ET.SubElement(web, "XCUIElementTypeStaticText", label="https://pay.example/?token=SECRET-URL",
                  value="SECRET-CARD-OTP", visible="true", enabled="true")
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    with pytest.raises(payment.PaymentSDKTransitionTimeout):
        ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=2)
    files = list((tmp_path / "diagnostics").glob("*_alipay_pay_now.*"))
    assert {path.suffix for path in files} == {".json", ".xml"}
    combined = "".join(path.read_text() for path in files)
    assert "SECRET" not in combined and "https://" not in combined
    evidence = json.loads(next(path for path in files if path.suffix == ".json").read_text())
    assert evidence["candidate_count"] == 1 and evidence["usable_count"] == 0
    assert "unsupported_type" in evidence["controls"][0]["reasons"]
    assert "ancestor_disabled" in evidence["controls"][0]["reasons"]
    assert evidence["controls"][0]["ancestors"]
    ET.fromstring(next(path for path in files if path.suffix == ".xml").read_text())
    ui.client.click.assert_not_called()


def safari_hidden_document_source():
    """复现14:11现场：可见Button位于与可见WebView同矩形的hidden Other中。"""
    root = ET.Element("XCUIElementTypeApplication", bundleId="com.apple.mobilesafari",
                      visible="true", enabled="true")
    web = ET.SubElement(root, "XCUIElementTypeWebView", visible="true", enabled="true",
                        x="0", y="0", width="393", height="852")
    wrapper = ET.SubElement(web, "XCUIElementTypeOther", visible="false", enabled="true",
                            x="0", y="0", width="393", height="852")
    body = ET.SubElement(wrapper, "XCUIElementTypeOther", visible="true", enabled="true",
                         x="0", y="59", width="393", height="695")
    ET.SubElement(body, "XCUIElementTypeStaticText", label="Confirm to pay", visible="true", enabled="true")
    ET.SubElement(body, "XCUIElementTypeButton", label="Pay Now", visible="true", enabled="true",
                  x="19", y="437", width="355", height="47")
    return ET.tostring(root, encoding="unicode")


def test_safari_full_view_document_visibility_conflict_is_recovered(ui):
    xml = safari_hidden_document_source()
    ui._ios_get_source_xml.return_value = xml
    page = payment.classify_payment_page(xml)
    assert page["state"] == "web" and len(page["pay_nodes"]) == 1
    diagnostic = page["pay_diagnostic"]["controls"][0]
    assert "ancestor_hidden" not in diagnostic["reasons"]
    assert len(diagnostic["visibility_overrides"]) == 1
    assert ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=3) == "submitted"
    ui.client.click.assert_called_once_with(196, 460)
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui.client.click.assert_called_once()


@pytest.mark.parametrize("change", ["passenger", "sdk", "hidden_web", "disabled_web", "disabled_wrapper",
                                     "hidden_app", "hidden_body", "disabled_body", "hidden_button", "disabled_button",
                                     "other_rectangle", "zero_rectangle", "missing_rectangle", "button_outside",
                                     "missing_title", "hidden_title", "two_pay_controls", "nested_hidden_web",
                                     "alert", "spinner", "failed", "cancelled"])
def test_safari_document_visibility_compatibility_is_narrow(ui, change):
    root = ET.fromstring(safari_hidden_document_source())
    web = root.find(".//XCUIElementTypeWebView")
    wrapper = web[0]
    body = wrapper[0]
    button = body.find("XCUIElementTypeButton")
    title = body.find("XCUIElementTypeStaticText")
    if change in ("passenger", "sdk"):
        root.set("bundleId", PASSENGER_BUNDLE_ID if change == "passenger" else "hk.alipay.wallet")
    elif change in ("hidden_web", "disabled_web", "hidden_app", "disabled_wrapper", "hidden_body", "disabled_body",
                    "hidden_button", "disabled_button", "hidden_title"):
        targets = {"web": web, "app": root, "wrapper": wrapper, "body": body, "button": button, "title": title}
        mode, target = change.split("_")
        targets[target].set("visible" if mode == "hidden" else "enabled", "false")
    elif change == "other_rectangle":
        wrapper.set("height", "700")
    elif change == "zero_rectangle":
        wrapper.set("width", "0")
    elif change == "missing_rectangle":
        wrapper.attrib.pop("x")
    elif change == "button_outside":
        button.set("x", "390")
    elif change == "missing_title":
        title.set("label", "Unrelated page")
    elif change == "two_pay_controls":
        ET.SubElement(body, button.tag, **button.attrib)
    elif change == "nested_hidden_web":
        wrapper.tag = "XCUIElementTypeWebView"
    else:
        kind, text = {"alert": ("XCUIElementTypeAlert", "SDK authorization"),
                      "spinner": ("XCUIElementTypeActivityIndicator", ""),
                      "failed": ("XCUIElementTypeStaticText", "FAILED"),
                      "cancelled": ("XCUIElementTypeStaticText", "CANCELLED")}[change]
        ET.SubElement(root, kind, label=text, visible="true", enabled="true")
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("Pay Now", 196, 460, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("width", ["1000", "0"])
def test_nested_visible_label_cannot_authorize_outside_or_invalid_button(ui, width):
    root = ET.fromstring(safari_hidden_document_source())
    button = root.find(".//XCUIElementTypeButton")
    label_attrs = dict(button.attrib)
    button.set("width", width)
    ET.SubElement(button, "XCUIElementTypeStaticText", **label_attrs)
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


def test_safari_document_new_alert_between_read_and_click_still_blocks(ui):
    normal = safari_hidden_document_source()
    root = ET.fromstring(normal)
    ET.SubElement(root, "XCUIElementTypeAlert", visible="true", enabled="true")
    ui._ios_get_source_xml.side_effect = [normal, ET.tostring(root, encoding="unicode")]
    assert ui._ios_payment_page()["pay_nodes"]
    assert ui._ios_safari_click_by_text("Pay Now", 196, 460, exact=True) is False
    ui.client.click.assert_not_called()


def test_diagnostic_write_error_does_not_replace_payment_timeout(ui, monkeypatch, tmp_path):
    monkeypatch.setattr(payment, "REPORT_DIR", tmp_path / "not_directory")
    (tmp_path / "not_directory").write_text("file")
    ui._ios_get_source_xml.return_value = safari_pay_source(visible="false")
    with pytest.raises(payment.PaymentSDKTransitionTimeout):
        ui._ios_wait_and_click_alipay_pay_now("test", wait_seconds=2)
    ui.client.click.assert_not_called()


def merchant_return_source(*, success=True, prompt='在“陽光出行”中打开此页？', label="打开"):
    """合成最新截图的结构假设，不把截图当作原始真机XML。"""
    root = ET.fromstring(source("Alipay HK", *( ["SUCCESS"] if success else []),
                                bundle="com.apple.mobilesafari", web=True))
    alert = ET.SubElement(root, "XCUIElementTypeAlert", visible="true", enabled="true")
    ET.SubElement(alert, "XCUIElementTypeStaticText", label=prompt, visible="true", enabled="true")
    ET.SubElement(alert, "XCUIElementTypeButton", label=label, visible="true", enabled="true",
                  x="200", y="400", width="120", height="40")
    return ET.tostring(root, encoding="unicode")


def returned_order_source():
    return source("正在為您呼叫車輛", "取消訂單")


def test_success_under_return_dialog_is_not_a_payable_page():
    page = payment.classify_payment_page(merchant_return_source())
    assert page["state"] == "dialog"
    assert page["channel_success"] is True
    assert page["return_open_label"] == "打开"
    assert page["app_order_ready"] is False
    assert page["pay_nodes"] == []


@pytest.mark.parametrize("return_home", [False, True])
def test_success_return_dialog_during_result_wait_returns_to_order_once(ui, return_home):
    web, dialog, returned = safari_pay_source(), merchant_return_source(), returned_order_source()
    ui._ios_get_source_xml.side_effect = [web, web, dialog, dialog, returned]
    ui._ios_complete_alipay_payment("test", return_home=return_home)
    assert [call.args for call in ui.client.click.call_args_list] == [(170, 225), (260, 420)]
    assert ui.payment_ui_phase == "app_returned"
    assert ui._ios_back_to_home.call_count == int(return_home)
    ui.client.app_activate.assert_not_called()
    ui.client.session.assert_not_called()


def test_sdk_direct_success_with_dialog_never_submits_pay_now(ui):
    dialog = merchant_return_source()
    ui._ios_get_source_xml.side_effect = [dialog, dialog, dialog, returned_order_source()]
    ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_called_once_with(260, 420)
    ui._ios_back_to_home.assert_not_called()


@pytest.mark.parametrize("response_lost", [False, True])
def test_return_dialog_stuck_or_tap_uncertain_does_not_replay_on_reentry(ui, response_lost):
    ui._alipay_pay_now_attempted = True
    ui._ios_get_source_xml.return_value = merchant_return_source()
    if response_lost:
        ui.client.click.side_effect = OSError("response lost")
    for _ in range(2):
        with pytest.raises(payment.PaymentResultTimeout, match="回跳"):
            ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_called_once_with(260, 420)
    ui._ios_back_to_home.assert_not_called()
    ui.client.app_activate.assert_not_called()


@pytest.mark.parametrize("change", ["wrong_bundle", "wrong_app", "background_only", "hidden_prompt",
                                     "disabled_parent", "hidden_parent", "multiple_dialogs",
                                     "multiple_buttons", "nested_buttons", "bad_bounds", "processing",
                                     "failed", "cancelled"])
def test_return_dialog_scope_and_controls_are_strict(ui, change):
    root = ET.fromstring(merchant_return_source())
    alert = root.find(".//XCUIElementTypeAlert")
    button = alert.find(".//XCUIElementTypeButton")
    prompt = alert.find(".//XCUIElementTypeStaticText")
    if change == "wrong_bundle":
        root.set("bundleId", PASSENGER_BUNDLE_ID)
    elif change == "wrong_app":
        prompt.set("label", '在“其他App”中打开此页？')
    elif change == "background_only":
        prompt.set("label", "允许授权给其他App？")
        ET.SubElement(root, "XCUIElementTypeStaticText", label="陽光出行", visible="true", enabled="true")
    elif change == "hidden_prompt":
        prompt.set("visible", "false")
    elif change in ("disabled_parent", "hidden_parent"):
        alert.set("enabled" if change == "disabled_parent" else "visible", "false")
    elif change == "multiple_dialogs":
        ET.SubElement(root, "XCUIElementTypeAlert", visible="true", enabled="true")
    elif change in ("multiple_buttons", "nested_buttons"):
        ET.SubElement(button if change == "nested_buttons" else alert, "XCUIElementTypeButton", **button.attrib)
    elif change == "bad_bounds":
        button.set("width", "0")
    elif change == "processing":
        ET.SubElement(root, "XCUIElementTypeActivityIndicator", visible="true", enabled="true")
    else:
        ET.SubElement(root, "XCUIElementTypeStaticText", label="FAILED" if change == "failed" else "CANCELLED",
                      visible="true", enabled="true")
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("打开", 336, 429, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("label,prompt", [("打開", '在「陽光出行」中打開此頁？'),
                                         ("Open", 'Open this page in “Sunlight”?')])
def test_return_prompt_localizations(ui, label, prompt):
    ui._ios_get_source_xml.return_value = merchant_return_source(label=label, prompt=prompt)
    assert ui._ios_safari_click_by_text(label, 0, 0, exact=True) is True
    ui.client.click.assert_called_once_with(260, 420)


def test_return_button_recheck_does_not_accept_changed_authorization(ui):
    good, changed = merchant_return_source(), merchant_return_source(prompt='在“其他App”中打开此页？')
    ui._alipay_pay_now_attempted = True
    pages = iter([good, changed])
    ui._ios_get_source_xml.side_effect = lambda: next(pages, changed)
    with pytest.raises(payment.PaymentResultTimeout):
        ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("xml,ready", [
    (returned_order_source(), True),
    (source("聯繫司機", "司機已到達"), True),
    (source("行程結束", "訂單編號 TEST"), True),
    (source("已完成", "服務完成時間"), True),
    (source("行程結束後支付", "Alipay HK"), False),
    (source("行程結束"), False),
    (source("想去哪裡", "您有1筆訂單進行中"), False),
    (source("正在為您呼叫車輛"), False),
    (source("聯繫司機", "司機已到達", bundle="com.apple.mobilesafari"), False),
    (source("聯繫司機", "司機已到達", parent_visible="false"), False),
    (source("聯繫司機", "司機已到達", parent_enabled="false"), False),
    (source("聯繫司機", "司機已到達", alert=True), False),
    (source("聯繫司機", "司機已到達", "付款失敗"), False),
    (source("聯繫司機", "司機已到達", "訂單已取消"), False),
    (source("行程結束", "訂單編號 TEST", "確認支付"), False),
    (source("正在為您呼叫車輛", "取消訂單", "請輸入手機號"), False),
    (source("聯繫司機", "司機已到達", web=True), False),
    ("", False),
])
def test_returned_app_requires_native_order_combination(xml, ready):
    assert payment.classify_payment_page(xml)["app_order_ready"] is ready


@pytest.mark.parametrize("xml", [source("想去哪裡"), source("Alipay HK", "SUCCESS"),
                                 source("正在為您呼叫車輛"), ""])
def test_channel_success_without_order_return_never_reports_ready(ui, xml):
    ui._alipay_pay_now_attempted = True
    success = source("Alipay HK", "SUCCESS", bundle="com.apple.mobilesafari", web=True)
    pages = iter([success])
    ui._ios_get_source_xml.side_effect = lambda: next(pages, xml)
    with pytest.raises(payment.PaymentResultTimeout, match="回跳"):
        ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_not_called()
    ui._ios_back_to_home.assert_not_called()
    ui.client.app_activate.assert_not_called()


def test_return_dialog_without_success_does_not_invent_channel_result(ui):
    ui._alipay_pay_now_attempted = True
    dialog = merchant_return_source(success=False)
    pages = iter([dialog, dialog])
    ui._ios_get_source_xml.side_effect = lambda: next(pages, returned_order_source())
    with pytest.raises(payment.PaymentResultTimeout, match="结果未确认"):
        ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_called_once_with(260, 420)
    ui._ios_back_to_home.assert_not_called()


def test_merchant_link_then_open_dialog_then_order_return_once(ui):
    root = ET.fromstring(source("Alipay HK", "SUCCESS", bundle="com.apple.mobilesafari", web=True))
    ET.SubElement(root.find(".//XCUIElementTypeWebView"), "XCUIElementTypeLink", label="Return to Merchant",
                  visible="true", enabled="true", x="20", y="300", width="300", height="50")
    success = ET.tostring(root, encoding="unicode")
    dialog = merchant_return_source()
    ui._alipay_pay_now_attempted = True
    ui._ios_get_source_xml.side_effect = [success, success, dialog, dialog, returned_order_source()]
    ui._ios_complete_alipay_payment("test", return_home=False)
    assert [call.args for call in ui.client.click.call_args_list] == [(170, 325), (260, 420)]


def test_lock_failure_during_return_wait_propagates_without_actions(ui):
    ui._alipay_pay_now_attempted = True
    ui._ios_get_source_xml.side_effect = payment.DeviceUnlockError("locked")
    with pytest.raises(payment.DeviceUnlockError):
        ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_not_called()
    ui._ios_back_to_home.assert_not_called()


@pytest.mark.parametrize("action", ["打开", "Return to Merchant"])
def test_pay_now_document_override_never_authorizes_hidden_return_actions(ui, action):
    root = ET.fromstring(safari_hidden_document_source())
    document = root.find(".//XCUIElementTypeOther")
    if action == "打开":
        document.append(ET.fromstring(merchant_return_source()).find(".//XCUIElementTypeAlert"))
    else:
        ET.SubElement(document, "XCUIElementTypeLink", label=action, visible="true", enabled="true",
                      x="20", y="300", width="300", height="50")
    ui._alipay_channel_success = True
    ui._alipay_pay_now_attempted = True
    xml = ET.tostring(root, encoding="unicode")
    assert payment.classify_payment_page(xml)["pay_diagnostic"]["visibility_override_count"] == 1
    ui._ios_get_source_xml.return_value = xml
    assert ui._ios_safari_click_by_text(action, 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("action", ["打开", "Return to Merchant"])
@pytest.mark.parametrize("control", ["missing", "different", "disabled", "hidden"])
def test_standalone_return_text_cannot_replace_actual_control(ui, action, control):
    root = ET.fromstring(merchant_return_source() if action == "打开" else
                         source("Alipay HK", "SUCCESS", bundle="com.apple.mobilesafari", web=True))
    parent = root.find(".//XCUIElementTypeAlert" if action == "打开" else ".//XCUIElementTypeWebView")
    if action == "打开":
        parent.remove(parent.find(".//XCUIElementTypeButton"))
    attrs = dict(label=action, visible="true", enabled="true", x="200", y="400", width="120", height="40")
    ET.SubElement(parent, "XCUIElementTypeStaticText", **attrs)
    if control != "missing":
        button = ET.SubElement(parent, "XCUIElementTypeButton", **attrs)
        if control == "different":
            button.set("label", "允许授权")
        else:
            button.set("enabled" if control == "disabled" else "visible", "false")
    ui._alipay_channel_success = True
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text(action, 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("state", ["FAILED", "CANCELLED", "PROCESSING"])
def test_success_under_return_dialog_does_not_override_failure_or_processing(state):
    root = ET.fromstring(merchant_return_source())
    ET.SubElement(root, "XCUIElementTypeStaticText", label=state, visible="true", enabled="true")
    page = payment.classify_payment_page(ET.tostring(root, encoding="unicode"))
    assert page["channel_success"] is False
    assert page["return_open_label"] is None
    assert page["pay_nodes"] == []


def test_hidden_success_under_return_dialog_is_not_evidence():
    root = ET.fromstring(merchant_return_source())
    next(node for node in root.iter() if node.get("label") == "SUCCESS").set("visible", "false")
    assert payment.classify_payment_page(ET.tostring(root, encoding="unicode"))["channel_success"] is False


def recorded_safari_result_source(dialog=False):
    """脱敏复现已存10/30真机树：TextView提示、LRM地址、全屏hidden文档。

    弹框遮罩时两层WebView隐藏；未把本次截图冒充本次原始XML。
    """
    root = ET.Element("XCUIElementTypeApplication", bundleId="com.apple.mobilesafari",
                      visible="true", enabled="true")
    web = ET.SubElement(root, "XCUIElementTypeWebView", visible="true", enabled="true",
                        x="0", y="0", width="393", height="852")
    for _ in range(2):
        web = ET.SubElement(web, "XCUIElementTypeWebView", visible="false" if dialog else "true", enabled="true",
                            x="0", y="0", width="393", height="852")
    document = ET.SubElement(web, "XCUIElementTypeOther", visible="false", enabled="true",
                             x="0", y="0", width="393", height="852")
    body = ET.SubElement(document, "XCUIElementTypeOther", visible="true", enabled="true",
                         x="0", y="59", width="393", height="695")
    for label, x, y, width, height in [("SUCCESS", 164, 185, 65, 18), ("Pay to", 30, 268, 43, 19),
                                      ("Order Amount", 30, 316, 97, 19)]:
        ET.SubElement(body, "XCUIElementTypeStaticText", label=label, visible="true", enabled="true",
                      x=str(x), y=str(y), width=str(width), height=str(height))
    ET.SubElement(root, "XCUIElementTypeTextField", label="地址", value="\u200epsp.ac.alipay.com/result",
                  visible="true", enabled="true", x="136", y="784", width="124", height="21")
    if dialog:
        popup = ET.SubElement(root, "XCUIElementTypeOther", name="SFDialogView", visible="true", enabled="true",
                              x="20", y="357", width="353", height="99")
        wrapper = ET.SubElement(popup, "XCUIElementTypeStaticText", visible="true", enabled="true")
        text_view = ET.SubElement(wrapper, "XCUIElementTypeTextView", value='在“陽光出行”中打开此页？',
                                  visible="true", enabled="true")
        ET.SubElement(text_view, "XCUIElementTypeTextView", label='在“陽光出行”中打开此页？',
                      visible="true", enabled="true")
        button = ET.SubElement(popup, "XCUIElementTypeButton", label="打开", visible="true", enabled="true",
                               x="319", y="412", width="34", height="34")
        ET.SubElement(button, "XCUIElementTypeStaticText", label="打开", visible="true", enabled="true")
    return ET.tostring(root, encoding="unicode")


def test_recorded_textview_prompt_and_readonly_result_do_not_pay_twice(ui):
    web, dialog, success = safari_pay_source(), recorded_safari_result_source(True), recorded_safari_result_source()
    page = payment.classify_payment_page(dialog)
    assert page["channel_success"] is True  # 仅指定原生回跳遮罩下的唯一同文档摘要只读兼容。
    assert page["result_diagnostic"]["result_overlay_compatibility"] is True
    assert page["pay_nodes"] == [] and page["return_action_nodes"] == [page["return_nodes"][0]]
    assert page["return_open_label"] == "打开"
    ui._ios_get_source_xml.side_effect = [web, web, dialog, dialog, success, returned_order_source()]
    ui._ios_complete_alipay_payment("test", return_home=False)
    assert [call.args for call in ui.client.click.call_args_list] == [(170, 225), (336, 429)]
    assert ui.payment_ui_phase == "app_returned"
    ui._ios_back_to_home.assert_not_called()
    ui.client.app_activate.assert_not_called()


def test_recorded_result_document_compatibility_is_read_only(ui):
    xml = recorded_safari_result_source()
    page = payment.classify_payment_page(xml)
    assert page["channel_success"] is True
    assert page["result_diagnostic"]["result_document_compatibility"] is True
    assert page["pay_nodes"] == [] and page["return_action_nodes"] == []
    ui._ios_get_source_xml.side_effect = [xml, returned_order_source()]
    ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("change", ["wrong_host", "host_suffix", "host_userinfo", "host_port", "host_http",
                                     "address_hidden", "address_disabled", "address_wrong_role", "address_in_web",
                                     "hidden_web", "disabled_web", "disabled_document", "wrong_document_bounds",
                                     "second_hidden_parent", "own_success_hidden", "success_outside", "success_nan",
                                     "missing_pay_to", "missing_amount", "two_success", "pay_now_residue",
                                     "failed", "processing", "cancelled", "unknown_dialog", "wrong_bundle"])
def test_result_document_compatibility_never_relaxes_payment_or_hidden_web(ui, change):
    root = ET.fromstring(recorded_safari_result_source())
    address = root.find(".//XCUIElementTypeTextField")
    webs = list(root.iter("XCUIElementTypeWebView"))
    document = next(node for node in root.iter("XCUIElementTypeOther") if node.get("visible") == "false")
    success = next(node for node in root.iter() if node.get("label") == "SUCCESS")
    if change.startswith("host_") or change == "wrong_host":
        address.set("value", {"wrong_host": "other.example/result", "host_suffix": "psp.ac.alipay.com.evil.example",
                              "host_userinfo": "https://user@psp.ac.alipay.com/result",
                              "host_port": "https://psp.ac.alipay.com:8443/result",
                              "host_http": "http://psp.ac.alipay.com/result"}[change])
    elif change == "address_hidden":
        address.set("visible", "false")
    elif change == "address_disabled":
        address.set("enabled", "false")
    elif change == "address_wrong_role":
        address.set("label", "普通输入框")
    elif change == "address_in_web":
        root.remove(address); webs[0].append(address)
    elif change == "hidden_web":
        webs[1].set("visible", "false")
    elif change == "disabled_web":
        webs[1].set("enabled", "false")
    elif change == "disabled_document":
        document.set("enabled", "false")
    elif change == "wrong_document_bounds":
        document.set("width", "392")
    elif change == "second_hidden_parent":
        document[0].set("visible", "false")
    elif change == "own_success_hidden":
        success.set("visible", "false")
    elif change == "success_outside":
        success.set("x", "390")
    elif change == "success_nan":
        success.set("width", "nan")
    elif change in ("missing_pay_to", "missing_amount"):
        next(node for node in root.iter() if node.get("label") == ("Pay to" if change == "missing_pay_to" else "Order Amount")).set("visible", "false")
    elif change == "two_success":
        ET.SubElement(document[0], "XCUIElementTypeStaticText", **success.attrib)
    elif change == "pay_now_residue":
        ET.SubElement(document[0], "XCUIElementTypeButton", label="Pay Now", visible="true", enabled="true",
                      x="20", y="400", width="300", height="40")
    elif change == "unknown_dialog":
        ET.SubElement(root, "XCUIElementTypeAlert", visible="true", enabled="true")
    elif change == "wrong_bundle":
        root.set("bundleId", PASSENGER_BUNDLE_ID)
    else:
        ET.SubElement(document[0], "XCUIElementTypeStaticText",
                      label={"failed": "FAILED", "processing": "PROCESSING", "cancelled": "CANCELLED"}[change],
                      visible="true", enabled="true", x="20", y="400", width="100", height="20")
    xml = ET.tostring(root, encoding="unicode")
    assert payment.classify_payment_page(xml)["channel_success"] is False
    ui._ios_get_source_xml.return_value = xml
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("change", ["hidden", "disabled", "other_app", "outside_popup", "two_open_buttons"])
def test_textview_prompt_does_not_accept_hidden_or_unknown_authorization(ui, change):
    root = ET.fromstring(recorded_safari_result_source(True))
    popup = next(node for node in root.iter() if node.get("name") == "SFDialogView")
    views = list(popup.iter("XCUIElementTypeTextView"))
    if change in ("hidden", "disabled"):
        popup[0].set("visible" if change == "hidden" else "enabled", "false")
    elif change == "other_app":
        for node in views:
            for key in ("label", "value"):
                if node.get(key): node.set(key, '在“其他App”中打开此页？')
    elif change == "outside_popup":
        popup.remove(popup[0]); root.append(views[0])
    else:
        ET.SubElement(popup, "XCUIElementTypeButton", **popup.find(".//XCUIElementTypeButton").attrib)
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("打开", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("part", ["prompt", "button"])
def test_return_popup_embedded_web_content_never_authorizes_native_return(ui, part):
    root = ET.fromstring(recorded_safari_result_source(True))
    popup = next(node for node in root.iter() if node.get("name") == "SFDialogView")
    node = popup[0] if part == "prompt" else popup.find("./XCUIElementTypeButton")
    popup.remove(node)
    web = ET.SubElement(popup, "XCUIElementTypeWebView", visible="true", enabled="true",
                        x="20", y="357", width="353", height="99")
    web.append(node)
    xml = ET.tostring(root, encoding="unicode")
    page = payment.classify_payment_page(xml)
    assert page["return_open_label"] is None and page["channel_success"] is False
    ui._ios_get_source_xml.return_value = xml
    assert ui._ios_safari_click_by_text("打开", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("kind,label", [("XCUIElementTypeAlert", "unknown"),
                                       ("XCUIElementTypeOther", "SFDialogView"),
                                       ("XCUIElementTypeStaticText", "PAYMENT IN PROGRESS"),
                                       ("XCUIElementTypeStaticText", "正在支付"),
                                       ("XCUIElementTypeStaticText", "正在付款"),
                                       ("XCUIElementTypeStaticText", "訂單已取消"),
                                       ("XCUIElementTypeStaticText", "订单已取消"),
                                       ("XCUIElementTypeStaticText", "正在處理付款"),
                                       ("XCUIElementTypeActivityIndicator", "")])
def test_result_compatibility_rejects_in_document_overlays_and_all_statuses(kind, label):
    root = ET.fromstring(recorded_safari_result_source())
    document = next(node for node in root.iter("XCUIElementTypeOther") if node.get("visible") == "false")
    ET.SubElement(document[0], kind, label=label, name=label, visible="true", enabled="true",
                  x="20", y="350", width="100", height="40")
    assert payment.classify_payment_page(ET.tostring(root, encoding="unicode"))["channel_success"] is False


@pytest.mark.parametrize("where", ["outer_web", "app", "other_document"])
def test_visible_pay_now_anywhere_blocks_result_document_compatibility(ui, where):
    root = ET.fromstring(recorded_safari_result_source())
    parent = root if where == "app" else root.find("./XCUIElementTypeWebView")
    if where == "other_document":
        parent = ET.SubElement(parent, "XCUIElementTypeOther", visible="true", enabled="true")
    ET.SubElement(parent, "XCUIElementTypeButton", label="Pay Now", visible="true", enabled="true",
                  x="20", y="400", width="300", height="40")
    page = payment.classify_payment_page(ET.tostring(root, encoding="unicode"))
    assert page["channel_success"] is False and page["result_diagnostic"]["result_document_compatibility"] is False
    assert len(page["pay_nodes"]) == 1  # 保留原可用候选，不用结果兼容清掉付款按钮。


def test_historical_sfdialog_web_wrapper_is_native_not_inner_web_content(ui):
    root = ET.fromstring(recorded_safari_result_source(True))
    popup = next(node for node in root.iter() if node.get("name") == "SFDialogView")
    root.remove(popup)
    root.find("./XCUIElementTypeWebView").append(popup)  # 历史真实树：可见外层WDA容器下的原生弹框。
    xml = ET.tostring(root, encoding="unicode")
    page = payment.classify_payment_page(xml)
    assert page["channel_success"] is True and page["return_open_label"] == "打开"
    assert page["result_diagnostic"]["result_overlay_compatibility"] is True
    ui._ios_get_source_xml.side_effect = [xml, xml, xml, returned_order_source()]
    ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_called_once_with(336, 429)


@pytest.mark.parametrize("outcome", ["success", "stuck", "response_lost"])
def test_recorded_return_to_app_can_skip_intermediate_success_frame(ui, outcome):
    web, dialog = safari_pay_source(), recorded_safari_result_source(True)
    pages = iter([web, web, dialog, dialog])
    final = returned_order_source() if outcome == "success" else dialog
    ui._ios_get_source_xml.side_effect = lambda: next(pages, final)
    if outcome == "response_lost":
        ui.client.click.side_effect = [None, OSError("lost")]
    if outcome == "success":
        ui._ios_complete_alipay_payment("test", return_home=False)
        assert ui.payment_ui_phase == "app_returned"
    else:
        with pytest.raises(payment.PaymentResultTimeout, match="回跳"):
            ui._ios_complete_alipay_payment("test", return_home=False)
    assert [call.args for call in ui.client.click.call_args_list] == [(170, 225), (336, 429)]
    ui._ios_back_to_home.assert_not_called()


@pytest.mark.parametrize("change", ["outer_web_hidden", "three_hidden_webs", "web_bounds", "unknown_dialog",
                                     "fake_dialog_role", "hidden_dialog", "disabled_dialog", "hidden_button",
                                     "hidden_prompt", "summary_outside", "pay_now_residue", "in_document_dialog"])
def test_native_result_overlay_compatibility_remains_read_only_and_scoped(ui, change):
    root = ET.fromstring(recorded_safari_result_source(True))
    webs = list(root.iter("XCUIElementTypeWebView"))
    popup = next(node for node in root.iter() if node.get("name") == "SFDialogView")
    document = next(node for node in root.iter("XCUIElementTypeOther") if node.get("visible") == "false")
    if change == "outer_web_hidden":
        webs[0].set("visible", "false")
    elif change == "three_hidden_webs":
        parent = webs[-1]
        parent.remove(document)
        child = ET.SubElement(parent, "XCUIElementTypeWebView", **parent.attrib)
        child.append(document)
    elif change == "web_bounds":
        webs[1].set("width", "392")
    elif change == "unknown_dialog":
        ET.SubElement(root, "XCUIElementTypeAlert", visible="true", enabled="true")
    elif change == "fake_dialog_role":
        popup.attrib.pop("name"); popup.tag = "XCUIElementTypeAlert"
    elif change == "hidden_dialog":
        popup.set("visible", "false")
    elif change == "disabled_dialog":
        popup.set("enabled", "false")
    elif change == "hidden_button":
        popup.find("./XCUIElementTypeButton").set("visible", "false")
    elif change == "hidden_prompt":
        popup[0].set("visible", "false")
    elif change == "summary_outside":
        next(node for node in document.iter() if node.get("label") == "Order Amount").set("x", "392")
    elif change == "pay_now_residue":
        ET.SubElement(root, "XCUIElementTypeButton", label="Pay Now", visible="true", enabled="true",
                      x="20", y="400", width="300", height="40")
    else:
        root.remove(popup); document[0].append(popup)
    xml = ET.tostring(root, encoding="unicode")
    page = payment.classify_payment_page(xml)
    assert page["channel_success"] is False
    assert page["pay_nodes"] == []  # 弹框或未知结果不提供付款候选。
    ui._ios_get_source_xml.return_value = xml
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


def test_result_timeout_preserves_redacted_structure_not_payment_content(ui, tmp_path):
    import json

    root = ET.fromstring(recorded_safari_result_source(True))
    root.find(".//XCUIElementTypeTextField").set("value", "\u200epsp.ac.alipay.com/result?token=SECRET-URL")
    for label in ("SECRET-ACCOUNT", "SECRET-CARD", "SECRET-OTP"):
        ET.SubElement(root, "XCUIElementTypeStaticText", label=label, name=label, value=label,
                      visible="true", enabled="true", x="20", y="400", width="100", height="20")
    ui._alipay_pay_now_attempted = True
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    with pytest.raises(payment.PaymentResultTimeout, match="回跳"):
        ui._ios_complete_alipay_payment("test", return_home=False)
    files = list((tmp_path / "diagnostics").glob("*_alipay_result.*"))
    assert {path.suffix for path in files} == {".json", ".xml"}
    combined = "".join(path.read_text() for path in files)
    assert "SECRET" not in combined and "https://" not in combined and "psp.ac.alipay.com" not in combined
    diagnostic = json.loads(next(path for path in files if path.suffix == ".json").read_text())
    assert diagnostic["channel_success"] is False and diagnostic["return_control_count"] == 1
    assert diagnostic["success_candidate"] is True
    assert any(node["role"] == "text_view" for node in diagnostic["controls"])
    assert any(ancestor["visible"] == "false" for node in diagnostic["controls"] for ancestor in node["ancestors"])
    ET.fromstring(next(path for path in files if path.suffix == ".xml").read_text())
    ui.client.click.assert_called_once_with(336, 429)


def test_result_diagnostic_io_error_does_not_hide_original_timeout(ui, monkeypatch, tmp_path):
    blocked = tmp_path / "not_directory"
    blocked.write_text("file")
    monkeypatch.setattr(payment, "REPORT_DIR", blocked)
    ui._alipay_pay_now_attempted = True
    ui._ios_get_source_xml.return_value = source("Alipay HK", "SUCCESS")
    with pytest.raises(payment.PaymentResultTimeout, match="回跳"):
        ui._ios_complete_alipay_payment("test", return_home=False)
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("location", ["address", "address_child", "navigation", "toolbar", "status", "url_text"])
def test_success_outside_wallet_body_is_not_result_evidence(ui, location):
    root = ET.fromstring(source("Alipay HK", web=True, bundle="com.apple.mobilesafari"))
    if location == "address":
        ET.SubElement(root, "XCUIElementTypeTextField", label="地址", value="SUCCESS", visible="true", enabled="true")
    elif location == "url_text":
        ET.SubElement(root[0], "XCUIElementTypeStaticText", label="https://example.invalid/SUCCESS",
                      visible="true", enabled="true")
    else:
        kind = {"address_child": "TextField", "navigation": "NavigationBar", "toolbar": "Toolbar", "status": "StatusBar"}[location]
        parent = ET.SubElement(root, "XCUIElementType" + kind, visible="true", enabled="true")
        ET.SubElement(parent, "XCUIElementTypeStaticText", label="SUCCESS", visible="true", enabled="true")
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    page = ui._ios_payment_page()
    assert page["state"] != "success" and page["channel_success"] is False
    assert getattr(ui, "_alipay_success_candidate", False) is False
    assert getattr(ui, "_alipay_channel_success", False) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("dialog", [False, True])
@pytest.mark.parametrize("negative,state", [("FAILED", "failed"), ("CANCELLED", "cancelled"), ("Loading", "native_processing")])
def test_hidden_result_negative_overrides_visible_success_and_residual_pay_now(ui, dialog, negative, state):
    root = ET.fromstring(recorded_safari_result_source(dialog))
    body = next(node for node in root.iter("XCUIElementTypeOther") if node.get("y") == "59")
    ET.SubElement(body, "XCUIElementTypeStaticText", label=negative, visible="true", enabled="true")
    ET.SubElement(root, "XCUIElementTypeStaticText", label="Alipay HK", visible="true", enabled="true")
    ET.SubElement(root, "XCUIElementTypeStaticText", label="SUCCESS", visible="true", enabled="true")
    ET.SubElement(root, "XCUIElementTypeButton", label="Pay Now", visible="true", enabled="true",
                  x="10", y="50", width="100", height="40")
    xml = ET.tostring(root, encoding="unicode")
    page = payment.classify_payment_page(xml)
    assert page["state"] == state
    assert page["channel_success"] is False
    assert page["pay_nodes"] == [] and page["return_nodes"] == []
    ui._ios_get_source_xml.return_value = xml
    if state in ("failed", "cancelled"):
        with pytest.raises(RuntimeError, match="失败或取消"):
            ui._ios_wait_and_click_alipay_pay_now("offline")
    else:
        with pytest.raises(payment.PaymentSDKTransitionTimeout):
            ui._ios_wait_and_click_alipay_pay_now("offline", wait_seconds=1)
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("unknown", [False, True])
def test_url_alert_response_unknown_or_persistent_never_clicked_again(ui, unknown):
    ui._ios_get_source_xml.return_value = url_alert()
    if unknown:
        ui.url_alert_button.tap.side_effect = OSError("private-alert-response")
    assert ui._ios_safari_click_by_text("好", 0, 0, exact=True) is (not unknown)
    assert ui._alipay_url_alert_attempted is True
    assert ui._ios_safari_click_by_text("好", 0, 0, exact=True) is False
    ui.url_alert_button.tap.assert_called_once()
    ui.client.click.assert_not_called()


def test_success_candidate_does_not_close_alert_to_resume_payment(ui):
    ui._alipay_success_candidate = True
    ui._ios_get_source_xml.return_value = url_alert()
    assert ui._ios_safari_click_by_text("好", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("dialog", [False, True])
def test_result_titles_without_amount_or_order_only_record_pending_candidate(ui, dialog):
    ui._ios_get_source_xml.return_value = recorded_safari_result_source(dialog)
    page = ui._ios_payment_page()
    assert page["state"] == ("dialog" if dialog else "pending_success")
    assert page["success_candidate"] is True and page["channel_success"] is False
    assert ui._alipay_success_candidate is True
    assert getattr(ui, "_alipay_channel_success", False) is False
    assert getattr(ui, "_alipay_bound_paid", False) is False
    assert ui._ios_wait_and_click_alipay_pay_now("offline") == "pending_success"
    ui._ios_get_source_xml.return_value = "<broken"
    assert ui._ios_wait_and_click_alipay_pay_now("offline") == "pending_success"
    ui.client.click.assert_not_called()


def confirm_url_alert_disappeared(ui, clock):
    ui._ios_get_source_xml.return_value = source("Alipay HK", web=True, bundle="com.apple.mobilesafari")
    ui._ios_payment_page()
    clock.now += 1
    ui._ios_payment_page()


def test_two_confirmed_distinct_alert_episodes_then_pay_now_only_once(ui, offline):
    alert = url_alert(label="Safari浏览器打不开该网页，因为网址无效。")
    ui._ios_get_source_xml.return_value = alert
    assert ui._ios_safari_click_by_text("好", 999, 999, exact=True) is True
    assert ui._ios_safari_click_by_text("好", 999, 999, exact=True) is False
    confirm_url_alert_disappeared(ui, offline)
    assert ui._alipay_url_alert_attempted is False
    ui._ios_get_source_xml.return_value = alert
    ui.url_alert_button.id = "second-alert-instance"
    assert ui._ios_safari_click_by_text("好", 999, 999, exact=True) is True
    assert ui._alipay_url_alert_state["count"] == 2
    confirm_url_alert_disappeared(ui, offline)
    ui._ios_get_source_xml.return_value = safari_pay_source()
    assert ui._ios_wait_and_click_alipay_pay_now("offline", wait_seconds=2) == "submitted"
    assert ui._ios_safari_click_by_text("Pay Now", 999, 999, exact=True) is False
    assert ui.url_alert_button.tap.call_count == 2
    assert [call.args for call in ui.client.click.call_args_list] == [(170, 225)]


@pytest.mark.parametrize("disruption", ["<broken", source("Alipay HK"), source("Loading", web=True),
                                     source("Alipay HK", web=True, alert=True)])
def test_unconfirmed_gap_does_not_rearm_alert(ui, offline, disruption):
    alert = url_alert()
    ui._ios_get_source_xml.return_value = alert
    assert ui._ios_safari_click_by_text("好", 0, 0) is True
    ui._ios_get_source_xml.return_value = disruption
    ui._ios_payment_page()
    offline.now += 2
    ui._ios_payment_page()
    ui._ios_get_source_xml.return_value = alert
    ui.url_alert_button.displayed = False
    second = Mock(id="different-id-after-untrusted-gap", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [second]
    assert ui._ios_safari_click_by_text("好", 0, 0) is False
    ui.url_alert_button.tap.assert_called_once()
    second.tap.assert_not_called()
    ui.client.click.assert_not_called()


def test_one_clear_frame_cannot_rearm_or_allow_pay_now(ui, offline):
    ui._ios_get_source_xml.return_value = url_alert()
    assert ui._ios_safari_click_by_text("好", 0, 0) is True
    ui._ios_get_source_xml.return_value = safari_pay_source()
    ui._ios_payment_page()
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui._ios_get_source_xml.return_value = url_alert()
    offline.now += 3
    assert ui._ios_safari_click_by_text("好", 0, 0, exact=True) is False
    ui.url_alert_button.tap.assert_called_once()
    ui.client.click.assert_not_called()


def test_unknown_native_close_never_rearmed_even_after_clear_page(ui, offline):
    ui._ios_get_source_xml.return_value = url_alert()
    ui.url_alert_button.tap.side_effect = OSError("private-alert-response")
    assert ui._ios_safari_click_by_text("好", 0, 0) is False
    confirm_url_alert_disappeared(ui, offline)
    ui._ios_get_source_xml.return_value = safari_pay_source()
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui._ios_get_source_xml.return_value = url_alert()
    assert ui._ios_safari_click_by_text("好", 0, 0) is False
    assert ui._alipay_url_alert_state["status"] == "close_response_unknown"
    ui.url_alert_button.tap.assert_called_once()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("alert", [url_alert(), recorded_safari_url_alert_source()])
@pytest.mark.parametrize("old_gone", ["hidden", "stale"])
def test_consecutive_native_alerts_require_old_button_gone_then_pay_only_once(ui, alert, old_gone):
    first = ui.url_alert_button
    second = Mock(id="second-live-alert", displayed=True, enabled=True)
    ui._ios_get_source_xml.return_value = alert

    def first_closed():
        if old_gone == "stale":
            type(first).displayed = PropertyMock(side_effect=payment.WDAStaleElementReferenceError(
                10, {"error": "stale element reference"}))
        else:
            first.displayed = False
        ui.client.return_value.find_elements.return_value = [second]

    def second_closed():
        second.displayed = False
        ui._ios_get_source_xml.return_value = safari_pay_source()

    first.tap.side_effect = first_closed
    second.tap.side_effect = second_closed
    assert ui._ios_wait_and_click_alipay_pay_now("offline", wait_seconds=6) == "submitted"
    assert ui._ios_wait_and_click_alipay_pay_now("offline", wait_seconds=6) == "submitted"
    first.tap.assert_called_once()
    second.tap.assert_called_once()
    assert ui._alipay_url_alert_state["count"] == 2
    assert ui._alipay_url_alert_state["status"] == "closed_confirmed"
    ui.client.click.assert_called_once_with(170, 225)


@pytest.mark.parametrize("fault", ["old_visible", "old_reappears", "stale_then_visible", "old_read_error", "same_id",
                                   "unstable_new_id", "missing_previous", "uncertain_first"])
def test_consecutive_alert_never_replays_unproven_close(ui, fault):
    ui._ios_get_source_xml.return_value = recorded_safari_url_alert_source()
    first = ui.url_alert_button
    if fault == "uncertain_first":
        first.tap.side_effect = OSError("private-response")
    assert ui._ios_safari_click_by_text("好", 0, 0) is (fault != "uncertain_first")
    second = Mock(id="second-live-alert", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [second]
    if fault != "old_visible":
        first.displayed = False
    if fault == "old_reappears":
        type(first).displayed = PropertyMock(side_effect=[False, True])
    elif fault == "stale_then_visible":
        type(first).displayed = PropertyMock(side_effect=[payment.WDAStaleElementReferenceError(
            10, {"error": "stale element reference"}), True])
    elif fault == "old_read_error":
        type(first).displayed = PropertyMock(side_effect=OSError("private-element-error"))
    elif fault == "same_id":
        second.id = first.id
    elif fault == "unstable_new_id":
        third = Mock(id="changed-during-recheck", displayed=True, enabled=True)
        ui.client.return_value.find_elements.side_effect = [[second], [third]]
    elif fault == "missing_previous":
        ui._alipay_url_alert_state["last_control"] = None
    assert ui._ios_safari_click_by_text("好", 0, 0) is False
    assert ui._alipay_url_alert_state["count"] == 1
    first.tap.assert_called_once()
    second.tap.assert_not_called()
    ui._ios_get_source_xml.return_value = safari_pay_source()
    assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is False
    ui.client.click.assert_not_called()


def test_untrusted_gap_can_only_recover_after_confirmed_clear_page(ui, offline):
    ui._ios_get_source_xml.return_value = recorded_safari_url_alert_source()
    assert ui._ios_safari_click_by_text("好", 0, 0) is True
    ui._ios_get_source_xml.return_value = "<broken"
    ui._ios_payment_page()
    assert ui._alipay_url_alert_state["gap_invalidated"] is True
    confirm_url_alert_disappeared(ui, offline)
    assert ui._alipay_url_alert_state["gap_invalidated"] is False
    assert ui._alipay_url_alert_state["last_control"] is None
    ui._ios_get_source_xml.return_value = recorded_safari_url_alert_source()
    second = Mock(id="second-after-confirmed-clear", displayed=True, enabled=True)
    ui.client.return_value.find_elements.return_value = [second]
    assert ui._ios_safari_click_by_text("好", 0, 0) is True
    assert ui._alipay_url_alert_state["count"] == 2
    second.tap.assert_called_once()
    ui.client.click.assert_not_called()


def test_recurring_known_alerts_have_two_episode_budget(ui, offline):
    for _ in range(2):
        ui._ios_get_source_xml.return_value = url_alert()
        assert ui._ios_safari_click_by_text("好", 0, 0) is True
        confirm_url_alert_disappeared(ui, offline)
    ui._ios_get_source_xml.return_value = url_alert()
    assert ui._ios_safari_click_by_text("好", 0, 0) is False
    assert ui._alipay_url_alert_state["count"] == 2
    assert ui.url_alert_button.tap.call_count == 2
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault", ["different_id", "duplicate", "hidden", "disabled", "missing_id"])
def test_url_alert_live_button_identity_and_availability_required(ui, fault):
    ui._ios_get_source_xml.return_value = url_alert()
    if fault == "different_id":
        other = Mock(id="other-button", displayed=True, enabled=True)
        ui.client.return_value.find_elements.side_effect = [[ui.url_alert_button], [other]]
    elif fault == "duplicate":
        ui.client.return_value.find_elements.return_value = [ui.url_alert_button, Mock()]
    elif fault == "hidden":
        ui.url_alert_button.displayed = False
    elif fault == "disabled":
        ui.url_alert_button.enabled = False
    else:
        ui.url_alert_button.id = None
    assert ui._ios_safari_click_by_text("好", 0, 0) is False
    ui.url_alert_button.tap.assert_not_called()
    ui.client.click.assert_not_called()
    assert getattr(ui, "_alipay_url_alert_attempted", False) is False


@pytest.mark.parametrize("fault", ["moved", "different_message", "success", "unknown_dialog"])
def test_url_alert_changed_on_fresh_snapshot_never_closed(ui, fault):
    alert = url_alert()
    if fault == "moved":
        root = ET.fromstring(alert)
        root[0][-1].set("y", "500")
        fresh = ET.tostring(root, encoding="unicode")
    elif fault == "different_message":
        fresh = url_alert(label="Safari浏览器打不开该网页，因为网址无效。")
    elif fault == "success":
        fresh = source("Alipay HK", "SUCCESS", web=True)
    else:
        fresh = url_alert(label="SDK authorization")
    ui._ios_get_source_xml.side_effect = [alert, fresh]
    assert ui._ios_safari_click_by_text("好", 0, 0) is False
    ui.url_alert_button.tap.assert_not_called()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault", ["two_dialogs", "web_dialog", "hidden_parent", "disabled_parent", "static_text_only"])
def test_url_alert_only_one_real_native_button_in_native_dialog(ui, fault):
    root = ET.fromstring(url_alert())
    dialog = root[0]
    if fault == "two_dialogs":
        root.append(ET.fromstring(ET.tostring(dialog)))
    elif fault in ("web_dialog", "hidden_parent", "disabled_parent"):
        root.remove(dialog)
        parent = ET.SubElement(root, "XCUIElementTypeWebView" if fault == "web_dialog" else "XCUIElementTypeOther",
                               visible="false" if fault == "hidden_parent" else "true",
                               enabled="false" if fault == "disabled_parent" else "true")
        parent.append(dialog)
    else:
        dialog[-1].tag = "XCUIElementTypeStaticText"
    ui._ios_get_source_xml.return_value = ET.tostring(root, encoding="unicode")
    assert ui._ios_safari_click_by_text("好", 0, 0) is False
    ui.url_alert_button.tap.assert_not_called()
    ui.client.click.assert_not_called()


def test_persistent_alert_timeout_saves_only_safe_close_diagnostic(ui, tmp_path):
    ui._ios_get_source_xml.return_value = url_alert(label="Safari浏览器打不开该网页，因为网址无效。")
    with pytest.raises(payment.PaymentSDKTransitionTimeout):
        ui._ios_wait_and_click_alipay_pay_now("offline", wait_seconds=3)
    ui.url_alert_button.tap.assert_called_once()
    ui.client.click.assert_not_called()
    saved = json.loads(next((tmp_path / "diagnostics").glob("*_alipay_pay_now.json")).read_text())
    assert saved["url_alert"] == {"count": 1, "status": "awaiting_clear", "uncertain": False, "close_pending": True}
    text = json.dumps(saved)
    assert "offline-url-alert-button" not in text and "Safari浏览器" not in text
