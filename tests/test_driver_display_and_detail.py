from types import SimpleNamespace
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest
import requests

from ui_framework import JRYG_driver_api as api_module
from ui_framework import JRYG_order_flow as orders
from ui_framework import JRYG_page_monitor as pages
from ui_framework.JRYG_driver_ui import parser


ORDER = "TEST12345678"
COORDS = {"start_lat": 22.28, "start_lng": 114.20, "end_lat": 22.29, "end_lng": 114.19}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(requests.sessions.Session, "request", Mock(side_effect=AssertionError("禁止真实请求")))
    monkeypatch.setattr(api_module, "_JRYGSocketClient", Mock(side_effect=AssertionError("禁止真实Socket")))
    monkeypatch.setattr(api_module.time, "sleep", Mock())
    monkeypatch.setitem(api_module.SETTINGS, "driver_api", {
        "enabled": True, "start_location": {"name": "test-only", "latitude": 22.31, "longitude": 114.22}})
    for key in ("HK_DRIVER_API_ENABLED", "HK_DRIVER_UI_STOP_AFTER", "HK_DRIVER_PASSENGER_TAIL"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def flow():
    api = Mock()
    api.wait_for_dispatch.return_value = ORDER
    api._get.return_value = {"data": {"order": dict(COORDS)}}
    api._socket.confirm_location.return_value = True
    api.FLOW_INTERVAL_NORMAL = 3
    api.FLOW_INTERVAL_ONBOARD = 30
    args = parser(wda_url="").parse_args(["--stop-after", "submitted", "--fare", "5"])
    instance = api_module.DriverAPIFlow(args, api=api)
    instance.awaiting_new_order = True
    return instance


def driver_page(plate="AB1234 · 紅色", name="測試甲師傅", contact=True, hidden=False, alert=False):
    root = ET.Element("XCUIElementTypeApplication")
    if contact:
        ET.SubElement(root, "XCUIElementTypeButton", label="聯繫司機")
    parent = ET.SubElement(root, "XCUIElementTypeOther", visible="false" if hidden else "true")
    for label in (plate, name):
        if label is not None:
            ET.SubElement(parent, "XCUIElementTypeStaticText", label=label, visible="true")
    if alert:
        ET.SubElement(root, "XCUIElementTypeAlert", label="確認取消")
    return pages.IOSPage(ET.tostring(root, encoding="unicode"))


@pytest.mark.parametrize("plate,name", [("AB1234 · 紅色", "測試甲師傅"), ("XY987 · 藍色", "測試乙師傅"),
                                        ("CD2345", "测试丙师傅")])
def test_driver_display_accepts_different_names_and_plates_without_comparison(plate, name):
    info = driver_page(plate, name).driver_info
    assert info["plate"] == plate.split(" · ")[0]
    assert info["name"] == name


@pytest.mark.parametrize("options", [{"plate": None}, {"name": None}, {"hidden": True},
                                    {"contact": False}, {"alert": True}, {"name": "師傅"}])
def test_missing_hidden_or_obscured_driver_information_is_not_ready(options):
    assert driver_page(**options).driver_info is None


def test_view_waits_for_both_fields_without_clicking_or_comparing_identity(monkeypatch):
    instance = orders.TestOrderBase()
    monitor = Mock()
    sequence = [driver_page(plate=None), driver_page(name=None), driver_page("XY9876 · 紅色", "任意師傅")]
    monitor.last_page = None
    monitor.request_timeout = 3
    monitor.inspect.side_effect = sequence
    monitor.wait_for.side_effect = lambda *args, **kwargs: pages.IOSPageMonitor.wait_for(monitor, *args, **kwargs)
    instance._ios_ensure_monitor = Mock(return_value=monitor)
    instance.client = Mock(side_effect=AssertionError("禁止点击"))
    instance._ios_view_driver_info("offline")
    assert instance.displayed_driver_info == {"plate": "XY9876", "name": "任意師傅"}
    assert monitor.inspect.call_count == 3
    instance.client.assert_not_called()
    monitor.capture.assert_not_called()


def departure_notice_page(fault=None):
    root = ET.Element("XCUIElementTypeApplication", bundleId="com.sunlightmobility.client",
                      visible="true", width="393", height="852")
    background = ET.SubElement(root, "XCUIElementTypeOther", visible="false")
    for label in ("R8419 · 紅色", "測師傅", "聯繫司機"):
        ET.SubElement(background, "XCUIElementTypeStaticText", label=label, visible="false")
    overlay = ET.SubElement(root, "XCUIElementTypeOther", visible="true", enabled="true")
    ET.SubElement(overlay, "XCUIElementTypeStaticText", label="溫馨提示", visible="true")
    body = ET.SubElement(overlay, "XCUIElementTypeStaticText", visible="true", label=
                         "如本訂單產生隧道費等額外收費。須依照指定路線行駛。中途落車仍須收取全程費用。")
    button = ET.SubElement(overlay, "XCUIElementTypeButton", label="我知道了，準備出發", visible="true",
                           enabled="true", x="50", y="489", width="293", height="47")
    ET.SubElement(button, "XCUIElementTypeStaticText", label="我知道了，準備出發", visible="true")
    if fault == "other_app":
        root.set("bundleId", "com.apple.mobilesafari")
    elif fault == "hidden_parent":
        overlay.set("visible", "false")
    elif fault == "disabled":
        button.set("enabled", "false")
    elif fault == "hidden":
        button.set("visible", "false")
    elif fault == "cancel":
        button.set("label", "確認取消")
    elif fault == "without_toll":
        body.set("label", "・本訂單須依照指定路線行駛，現階段不支持修改目的地。\n・行程途中如中途落車，仍須收取全程費用。")
    elif fault == "partial_terms":
        body.set("label", "指定路線，請確認支付全程費用。")
    elif fault == "payment":
        body.set("label", "確認支付並呼叫")
    elif fault == "different_dialog":
        overlay.remove(body)
    elif fault == "multiple":
        ET.SubElement(overlay, "XCUIElementTypeButton", **button.attrib)
    elif fault == "outside":
        button.set("y", "900")
    elif fault == "invalid_bounds":
        button.set("width", "bad")
    elif fault == "nonfinite":
        button.set("x", "nan")
    elif fault == "zero_size":
        button.set("height", "0")
    return pages.IOSPage(ET.tostring(root, encoding="unicode"))


def test_departure_notice_is_not_ready_until_underlying_driver_fields_are_visible():
    page = departure_notice_page()
    assert page.state == "departure_notice"
    assert page.driver_info is None
    assert page.departure_notice_button.get("label") == "我知道了，準備出發"


@pytest.mark.parametrize("fault", ["other_app", "hidden_parent", "disabled", "hidden", "cancel", "payment",
                                 "different_dialog", "partial_terms", "multiple", "outside", "invalid_bounds",
                                 "nonfinite", "zero_size"])
def test_only_known_unique_visible_departure_notice_is_actionable(fault):
    assert departure_notice_page(fault).departure_notice_button is None


@pytest.mark.parametrize("variant", [None, "without_toll"])
def test_driver_view_closes_notice_once_and_reads_visible_card_again(variant):
    instance = orders.TestOrderBase()
    monitor = Mock()
    notice = departure_notice_page(variant)
    ready = driver_page("R8419 · 紅色", "測師傅")
    monitor.last_page, monitor.request_timeout = None, 3
    monitor.inspect.side_effect = [notice, notice, ready]
    monitor.wait_for.side_effect = lambda *a, **k: pages.IOSPageMonitor.wait_for(monitor, *a, **k)
    instance._ios_ensure_monitor = Mock(return_value=monitor)
    instance.client = Mock()
    instance._ios_view_driver_info("offline")
    instance.client.click.assert_called_once_with(196, 512)
    assert monitor.inspect.call_count == 3
    assert instance.displayed_driver_info == {"plate": "R8419", "name": "測師傅"}
    monitor.capture.assert_not_called()


@pytest.mark.parametrize("fresh", ["ready", "payment", "multiple"])
def test_changed_page_before_notice_click_is_not_clicked(fresh):
    instance = orders.TestOrderBase()
    monitor = Mock()
    ready = driver_page("R8419 · 紅色", "測師傅")
    monitor.last_page, monitor.request_timeout = None, 3
    updated = ready if fresh == "ready" else departure_notice_page(fresh)
    monitor.inspect.side_effect = [departure_notice_page(), updated, ready]
    monitor.wait_for.side_effect = lambda *a, **k: pages.IOSPageMonitor.wait_for(monitor, *a, **k)
    instance._ios_ensure_monitor = Mock(return_value=monitor)
    instance.client = Mock()
    instance._ios_view_driver_info("offline")
    instance.client.click.assert_not_called()
    assert instance.displayed_driver_info == ready.driver_info


@pytest.mark.parametrize("click_error", [False, True])
def test_persistent_notice_or_unknown_click_result_is_not_repeated(click_error):
    instance = orders.TestOrderBase()
    monitor = Mock()
    notice = departure_notice_page()
    monitor.inspect.return_value = notice
    instance._ios_ensure_monitor = Mock(return_value=monitor)
    instance.client = Mock()
    if click_error:
        instance.client.click.side_effect = requests.exceptions.ReadTimeout("offline")

    def wait(description, predicate, **kwargs):
        assert predicate(notice) is False
        for _ in range(2):
            try:
                kwargs["recover"](notice)
            except requests.exceptions.ReadTimeout:
                pass
        raise AssertionError("提示未消失，司机字段尚不可见")

    monitor.wait_for.side_effect = wait
    with pytest.raises(AssertionError, match="尚不可见"):
        instance._ios_view_driver_info("offline")
    instance.client.click.assert_called_once_with(196, 512)
    assert not hasattr(instance, "displayed_driver_info")


@pytest.mark.parametrize("location", ["order", "top"])
@pytest.mark.parametrize("identity", [None, "order_no", "orderNo", "orderCode"])
def test_service_without_mandatory_identity_echo_can_complete_flow(flow, location, identity):
    detail = dict(COORDS, driver_id="not-compared", driver_name="not-compared")
    if identity:
        detail[identity] = ORDER
    flow.api._get.return_value = {"data": {"order": detail} if location == "order" else detail}
    viewed = Mock()
    flow.run(on_accepted=viewed)
    viewed.assert_called_once_with()
    assert flow.bound_order_no == ORDER and flow.last_phase == "unpaid"
    assert all(call.args[1]["order_no"] == ORDER for call in flow.api._post.call_args_list)
    flow.api._get.assert_called_once_with(api_module.PATH_SERVICE_DETAIL, {"order_no": ORDER})
    flow.api.confirm_bill.assert_called_once()


@pytest.mark.parametrize("field", ["order_no", "orderNo", "orderCode"])
def test_explicit_other_order_is_not_driver_identity_and_still_rejected(flow, field):
    flow.api._get.return_value = {"data": {"order": dict(COORDS, **{field: "OTHER"})}}
    with pytest.raises(RuntimeError, match="其他订单"):
        flow.run()
    flow.api._post.assert_not_called()
    flow.api.confirm_bill.assert_not_called()


def test_conflicting_outer_order_reference_cannot_be_ignored(flow):
    flow.api._get.return_value = {"data": {"order_no": "OTHER", "order": dict(COORDS, orderNo=ORDER)}}
    with pytest.raises(RuntimeError, match="其他订单"):
        flow.run()
    flow.api._post.assert_not_called()


def test_driver_info_is_viewed_after_acceptance_and_before_service_change(flow):
    def view():
        flow.api.accept_order.assert_called_once_with(ORDER)
        assert flow.last_phase == "departure"
        flow.api._get.assert_not_called()
        flow.api._post.assert_not_called()

    flow.run(on_accepted=view)
    assert flow.last_phase == "unpaid"


def test_driver_information_failure_never_reaccepts_or_submits_bill(flow):
    callback = Mock(side_effect=AssertionError("司机信息未展示"))
    with pytest.raises(AssertionError):
        flow.run(on_accepted=callback)
    with pytest.raises(RuntimeError, match="不重复"):
        flow.run(on_accepted=callback)
    flow.api.accept_order.assert_called_once()
    flow.api._get.assert_not_called()
    flow.api._post.assert_not_called()
    flow.api.confirm_bill.assert_not_called()


def test_accepted_only_views_information_without_requiring_details(flow):
    flow.args.stop_after = "accepted"
    viewed = Mock()
    flow.run(on_accepted=viewed)
    viewed.assert_called_once()
    flow.api._get.assert_not_called()
    flow.api._post.assert_not_called()
    assert flow.last_phase == "departure"


@pytest.mark.parametrize("location", ["order", "top"])
@pytest.mark.parametrize("identity", [None, "order_no", "orderNo", "orderCode"])
def test_payment_detail_without_echo_still_requires_completed_and_paid(flow, location, identity):
    detail = {"order_status": 8, "pay_status": 1}
    if identity:
        detail[identity] = ORDER
    flow.order_no = flow.bound_order_no = ORDER
    flow.awaiting_new_order = False
    flow.api._get.return_value = {"data": {"order": detail} if location == "order" else detail}
    assert flow.wait_completed() == {"order_no": ORDER, "order_status": 8, "pay_status": 1,
                                    "source": api_module.PATH_TRIP_DETAIL}
    flow.api._post.assert_not_called()


@pytest.mark.parametrize("backend", ["api", "ui"])
def test_orchestrator_only_adds_view_callback_to_api(backend, monkeypatch):
    monkeypatch.setitem(orders.SETTINGS, "driver_api", {"enabled": backend == "api"})
    if backend == "api":
        monkeypatch.setenv("HK_DRIVER_PASSENGER_TAIL", "not-used-in-api-mode")
    instance = orders.TestOrderBase()
    instance.CAR_TYPE, instance.PAYMENT = "charter", "alipay"
    instance.driver_runtime = SimpleNamespace(wda_url="")
    instance.driver_ui = Mock(backend=backend, last_phase="unpaid", order_no=ORDER)
    instance._ios_view_driver_info = Mock()
    instance._passenger_order_ready = True
    instance._driver_ui_grab_and_flow("offline")
    if backend == "api":
        callback = instance.driver_ui.run.call_args.kwargs["on_accepted"]
        callback()
        instance._ios_view_driver_info.assert_called_once_with("offline")
    else:
        instance.driver_ui.run.assert_called_once_with()
        instance._ios_view_driver_info.assert_not_called()
