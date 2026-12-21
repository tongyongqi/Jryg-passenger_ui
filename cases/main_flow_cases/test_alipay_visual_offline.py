"""空 WebView 与 vivo 浮层支付定位离线回归，不连接设备或提交真实付款。"""

from copy import deepcopy
from decimal import Decimal
import shlex
from types import SimpleNamespace
from unittest.mock import Mock
from xml.sax.saxutils import quoteattr

from PIL import Image
import pytest

from passenger_android_core import JRYG_alipay_visual as visual
from passenger_android_core import JRYG_shared_payment as shared
from passenger_android_core.main_flow.payment import AndroidPaymentMixin

ORDER = "26C6S4LWECQ2"
XML = ('<hierarchy><node package="com.vivo.browser" class="android.webkit.WebView" />'
       '<node text="simulation-wallet" /></hierarchy>')


def observation(text, x=0.1, y=0.3, confidence=1):
    return {"text": text, "confidence": confidence, "x": x, "y": y, "width": 0.25, "height": 0.03}


def snapshot(*, overlay=False, shaded=False):
    items = [observation("simulation-wallet", y=0.07, confidence=0.5),
             observation("Order Information", y=0.31), observation(ORDER, x=0.55, y=0.31),
             observation("Order Amount", y=0.36, confidence=0.5 if shaded else 1),
             observation("HKD 5.00", x=0.6, y=0.36, confidence=0.5 if shaded else 1),
             observation("Total Amount", y=0.4),
             observation("HKD 5.00", x=0.6, y=0.45, confidence=0.5 if shaded else 1),
             observation("Pay Now", x=0.4, y=0.58)]
    if overlay:
        items += [observation("陽光出行", y=0.15), observation("打开", x=0.8, y=0.15)]
    return {"observations": items, "size": (1000, 2000), "background": 150 if overlay else 255,
            "panel_background": 245}


@pytest.fixture
def subject(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(shared.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(shared.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + max(0.1, seconds)))
    instance = AndroidPaymentMixin()
    instance.CAR_TYPE = "meter"
    instance.current_order_no = ORDER
    instance._api_bound_order_no = ORDER
    instance._postpaid_submission_started = True
    instance.driver_api = SimpleNamespace(order_no=ORDER, get_trip_detail=Mock())
    instance._alipay_expected_amount = Decimal("5.00")
    driver = SimpleNamespace(current_package="com.vivo.browser", current_context="NATIVE_APP",
                             page_source=XML, back=Mock())
    instance.client = SimpleNamespace(driver=driver, click=Mock(), window_size=Mock(return_value=(1000, 2000)))
    instance._android_screenshot = Mock()
    instance._android_safari_click_by_text = Mock(return_value=False)
    instance._android_wait_and_close_safari_alert = Mock()
    instance._android_alipay_result = Mock(return_value=("unknown", "none"))
    instance._android_get_all_texts = Mock(return_value=["simulation-wallet", "Pay Now", "HKD 5.00"])
    return instance


def test_unobstructed_same_order_button_uses_two_fresh_snapshots(monkeypatch, subject):
    capture = Mock(side_effect=[snapshot(), snapshot()])
    monkeypatch.setattr(visual, "read_snapshot", capture)
    assert subject._android_visual_alipay_pay_now("alipay", 90) is True
    assert capture.call_count == 2
    subject.client.click.assert_called_once_with(525, 1190)
    subject.client.driver.back.assert_not_called()


def test_vivo_shaded_panel_is_dismissed_once_without_payment(monkeypatch, subject):
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=snapshot(overlay=True, shaded=True)))
    assert subject._android_visual_alipay_pay_now("overlay", 90) is False
    assert subject._android_visual_alipay_pay_now("overlay", 90) is False
    subject.client.driver.back.assert_not_called()
    subject.client.click.assert_called_once_with(225, 650)
    assert subject._alipay_next_visual_probe == 0
    assert not getattr(subject, "_alipay_pay_now_submitted", False)


def test_after_panel_closes_revalidates_then_submits_once(monkeypatch, subject):
    capture = Mock(side_effect=[snapshot(overlay=True, shaded=True), snapshot(overlay=True, shaded=True),
                               snapshot(), snapshot()])
    monkeypatch.setattr(visual, "read_snapshot", capture)
    assert subject._android_wait_and_click_alipay_pay_now("alipay") is None
    subject.client.driver.back.assert_not_called()
    assert [call.args for call in subject.client.click.call_args_list] == [(225, 650), (525, 1190)]
    assert subject._alipay_pay_now_submitted is True
    assert subject._android_wait_and_click_alipay_pay_now("alipay") is None
    assert subject.client.click.call_count == 2
    assert capture.call_count == 4


def test_empty_native_alert_text_does_not_block_guarded_visual(monkeypatch, subject):
    subject._android_wait_and_close_safari_alert.side_effect = TimeoutError("empty native tree")
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=snapshot()))
    assert subject._android_wait_and_click_alipay_pay_now("empty") is None
    subject._android_safari_click_by_text.assert_not_called()
    subject.client.click.assert_called_once()


def test_uncertain_visual_payment_is_not_repeated(monkeypatch, subject):
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=snapshot()))
    subject.client.click.side_effect = RuntimeError("tap response lost")
    assert subject._android_wait_and_click_alipay_pay_now("uncertain") is None
    assert subject._alipay_pay_now_submitted is True
    assert subject._android_wait_and_click_alipay_pay_now("uncertain") is None
    subject.client.click.assert_called_once()


def test_timeout_keeps_evidence_and_does_not_pay(monkeypatch, subject):
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=None))
    with pytest.raises(TimeoutError, match="未点击付款"):
        subject._android_wait_and_click_alipay_pay_now("timeout", wait_seconds=2)
    subject.client.click.assert_not_called()
    subject.client.driver.back.assert_not_called()
    subject._android_screenshot.assert_called_once_with("alipay_page_load_timeout.png")


def test_loading_stuck_raises_page_stuck_error(monkeypatch, subject):
    """沙箱页持续loading超过30秒时抛出AlipayPageStuckError，不等到90秒超时。"""
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=None))
    subject._android_get_all_texts.return_value = ["simulation-wallet", "loading..."]
    with pytest.raises(shared.AlipayPageStuckError, match="loading超过30秒"):
        subject._android_wait_and_click_alipay_pay_now("stuck", wait_seconds=90)
    subject.client.click.assert_not_called()


@pytest.mark.parametrize("return_home", [False, True], ids=["charter-prepaid", "meter-postpaid"])
@pytest.mark.parametrize("recovers", [True, False], ids=["ready-after-reopen", "still-loading"])
def test_real_order_class_reopens_same_link_once(monkeypatch, subject, return_home, recovers):
    from cases.main_flow_cases.JRYG_test_android_charter_alipay_order import TestCharterAlipayAndroid
    from cases.main_flow_cases.JRYG_test_android_meter_epayment_alipay_order import TestMeterEpaymentAlipayAndroid

    cls = TestMeterEpaymentAlipayAndroid if return_home else TestCharterAlipayAndroid
    instance = cls()
    vars(instance).update(vars(subject))
    instance.CAR_TYPE = cls.CAR_TYPE
    instance._prepayment_submission_started = not return_home
    instance._postpaid_submission_started = return_home
    instance.current_order_no = ORDER if return_home else None
    instance.android_settings = {"device": {"udid": "offline-device"}}
    instance._android_click_confirm_pay = Mock()
    instance._android_select_postpaid_channel = Mock()
    instance._android_alipay_return_to_app = Mock(return_value=True)
    instance._android_back_to_home = Mock()
    instance._android_get_all_texts.return_value = ["simulation-wallet", "loading..."]
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=None))

    package = instance.client.driver.current_package
    url = ("https://psp.ac.alipay.com/page/simulation-wallet/acwallet/alipayconnectcode.html"
           "?code=offline-code&pspName=ALIPAY_HK&loadMode=2")
    instance.client.driver.page_source = (
        f'<hierarchy><node package="{package}" resource-id="{package}:id/url_text2" '
        f'text={quoteattr(url)} /></hierarchy>')

    def reopen(args, **kwargs):
        assert args[:4] == ["adb", "-s", "offline-device", "shell"]
        command = shlex.split(args[4])
        assert command[:4] == ["am", "start", "-W", "-S"]
        assert command[command.index("-d") + 1] == url
        assert command[command.index("-p") + 1] == package
        if recovers:
            instance._android_alipay_result.return_value = ("success", "native")
        return SimpleNamespace(stdout="Status: ok\n")

    adb = Mock(side_effect=reopen)
    monkeypatch.setattr(shared.subprocess, "run", adb)
    if recovers:
        instance._android_complete_alipay_payment("sandbox", return_home=return_home)
        instance._android_alipay_return_to_app.assert_called_once_with("sandbox")
        assert instance._android_back_to_home.call_count == int(return_home)
    else:
        with pytest.raises(shared.AlipayPageStuckError, match="重开原沙箱页面后仍在加载"):
            instance._android_complete_alipay_payment("sandbox", return_home=return_home)
        instance._android_alipay_return_to_app.assert_not_called()
    adb.assert_called_once()
    instance.client.click.assert_not_called()
    instance._android_click_confirm_pay.assert_not_called()
    instance._android_select_postpaid_channel.assert_not_called()
    assert instance._prepayment_submission_started is not return_home
    assert instance._postpaid_submission_started is return_home
    assert instance._alipay_pay_now_submitted is False


def test_vivo_title_only_reads_focused_address_without_navigating(subject):
    driver = subject.client.driver
    package = driver.current_package
    url = ("https://psp.ac.alipay.com/page/simulation-wallet/acwallet/alipayconnectcode.html"
           "?code=offline-code&pspName=ALIPAY_HK&loadMode=2")
    driver.page_source = (f'<hierarchy><node package="{package}" resource-id="{package}:id/url_text2" '
                          'text="simulation-wallet" /></hierarchy>')

    def reveal():
        driver.page_source = (f'<hierarchy><node package="{package}" resource-id="{package}:id/editor" '
                              f'class="android.widget.EditText" focused="true" text={quoteattr(url)} /></hierarchy>')

    field = Mock()
    field.click.side_effect = reveal
    client = Mock(return_value=SimpleNamespace(find_elements=lambda: [field]))
    client.driver = driver
    subject.client = client
    subject._wait = lambda predicate, message, **kwargs: predicate()
    assert subject._read_alipay_sandbox_url(package) == url
    client.assert_called_once_with(resourceId=package + ":id/address_txt_area_container_rl")
    field.click.assert_called_once_with()
    driver.back.assert_not_called()


@pytest.mark.parametrize("blocked", ["unknown-url", "other-site", "clicked", "pending-success"])
def test_reopen_without_verified_unsubmitted_sandbox_stops(monkeypatch, subject, blocked):
    subject._android_get_all_texts.return_value = ["simulation-wallet", "loading..."]
    subject._alipay_pay_now_submitted = blocked == "clicked"
    subject._alipay_success_pending = blocked == "pending-success"
    if blocked in ("unknown-url", "other-site"):
        package = "com.android.chrome"
        value = "simulation-wallet" if blocked == "unknown-url" else "https://example.invalid/?code=offline"
        subject.client.driver.current_package = package
        subject.client.driver.page_source = (
            f'<hierarchy><node package="{package}" resource-id="{package}:id/url_bar" '
            f'text={quoteattr(value)} /></hierarchy>')
    adb = Mock()
    monkeypatch.setattr(shared.subprocess, "run", adb)
    with pytest.raises(shared.AlipayPageStuckError):
        subject._reopen_stuck_alipay_page("blocked")
    adb.assert_not_called()
    subject.client.click.assert_not_called()


@pytest.mark.parametrize("change", ["amount", "order", "low_amount", "low_button", "bounds", "mask", "panel", "success"])
def test_untrusted_page_is_not_paid(monkeypatch, subject, change):
    page = snapshot()
    if change == "amount":
        page["observations"][4]["text"] = "HKD 6.00"
    elif change == "order":
        page["observations"][2]["text"] = "26C6S49WECQ2"
    elif change == "low_amount":
        for index in (4, 6):
            page["observations"][index]["confidence"] = 0.5
    elif change == "low_button":
        page["observations"][-1]["confidence"] = 0.79
    elif change == "bounds":
        page["observations"][-1]["x"] = 1.2
    elif change == "mask":
        page["background"] = 150
    elif change == "panel":
        page["observations"].append(observation("打开", x=0.8, y=0.15))
    else:
        page["observations"].append(observation("SUCCESS", y=0.5))
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=page))
    assert subject._android_visual_alipay_pay_now("bad", 90) is False
    subject.client.click.assert_not_called()
    subject.client.driver.back.assert_not_called()


def test_duplicate_pay_now_stops_without_click(monkeypatch, subject):
    page = snapshot()
    page["observations"].append(observation("Pay Now", x=0.4, y=0.68))
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=page))
    with pytest.raises(RuntimeError, match="不唯一"):
        subject._android_visual_alipay_pay_now("duplicate", 90)
    subject.client.click.assert_not_called()


def test_page_failure_stops_before_payment(monkeypatch, subject):
    page = snapshot()
    page["observations"].append(observation("FAILED", y=0.5))
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=page))
    with pytest.raises(RuntimeError, match="失败或冲突"):
        subject._android_visual_alipay_pay_now("failure", 90)
    subject.client.click.assert_not_called()


@pytest.mark.parametrize("change", ["moved", "resized", "package", "binding", "new_overlay"])
def test_changed_page_after_first_snapshot_does_not_click(monkeypatch, subject, change):
    first = snapshot()
    second = deepcopy(first)
    if change == "moved":
        second["observations"][-1]["y"] += 0.1
    elif change == "resized":
        second["size"] = (500, 1000)
    elif change == "new_overlay":
        second = snapshot(overlay=True)

    def capture(*args):
        if change == "package":
            subject.client.driver.current_package = "other.app"
        elif change == "binding":
            subject.current_order_no = "26C6S49WECQ2"
        return second

    captures = [first]

    def changed(*args):
        if captures:
            return captures.pop()
        return capture(*args)

    monkeypatch.setattr(visual, "read_snapshot", changed)
    assert subject._android_visual_alipay_pay_now("changed", 90) is False
    subject.client.click.assert_not_called()
    subject.client.driver.back.assert_not_called()


@pytest.mark.parametrize("change", ["unbound", "no_amount", "alert", "webview", "address", "context"])
def test_missing_binding_or_native_guard_never_reads_visual(monkeypatch, subject, change):
    if change == "unbound":
        subject._api_bound_order_no = None
    elif change == "no_amount":
        subject._alipay_expected_amount = None
    elif change == "alert":
        subject.client.driver.page_source = XML.replace("</hierarchy>", '<node resource-id="android:id/button1" /></hierarchy>')
    elif change == "webview":
        subject.client.driver.page_source = "<hierarchy />"
    elif change == "address":
        subject.client.driver.page_source = XML.replace("simulation-wallet", "other-site")
    else:
        subject.client.driver.current_context = "WEBVIEW_other"
    capture = Mock()
    monkeypatch.setattr(visual, "read_snapshot", capture)
    assert subject._android_visual_alipay_pay_now("guard", 90) is False
    capture.assert_not_called()
    subject.client.click.assert_not_called()


def test_screen_size_mismatch_does_not_pay(monkeypatch, subject):
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=snapshot()))
    subject.client.window_size.return_value = (500, 1000)
    assert subject._android_visual_alipay_pay_now("size", 90) is False
    subject.client.click.assert_not_called()


def test_panel_dismiss_response_lost_does_not_repeat(monkeypatch, subject):
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=snapshot(overlay=True)))
    subject.client.click.side_effect = RuntimeError("dismiss response lost")
    with pytest.raises(RuntimeError, match="浮层关闭响应未确认"):
        subject._android_visual_alipay_pay_now("panel", 90)
    assert subject._android_visual_alipay_pay_now("panel", 90) is False
    subject.client.driver.back.assert_not_called()
    subject.client.click.assert_called_once_with(225, 650)


def test_capture_uses_current_image_and_removes_temp_files(monkeypatch, subject, tmp_path):
    monkeypatch.setattr(visual, "BASE_DIR", tmp_path)
    subject.client.screenshot = Mock(side_effect=lambda name: Image.new("RGB", (1000, 2000), "white").save(name))
    recognize = Mock(return_value=snapshot()["observations"])
    monkeypatch.setattr(visual, "recognize_map", recognize)
    page = visual.read_snapshot(subject.client, 6)
    assert page["size"] == (1000, 2000) and page["background"] == 255
    assert recognize.call_args.kwargs["timeout"] == 6
    subject.client.screenshot.assert_called_once()
    assert not list((tmp_path / "data").iterdir())


def test_capture_timeout_never_clicks(monkeypatch, subject, tmp_path):
    monkeypatch.setattr(visual, "BASE_DIR", tmp_path)
    subject.client.screenshot = Mock(side_effect=lambda name: Image.new("RGB", (1000, 2000), "white").save(name))
    monkeypatch.setattr(visual, "recognize_map", Mock(side_effect=TimeoutError()))
    assert visual.read_snapshot(subject.client, 6) is None
    assert not list((tmp_path / "data").iterdir())
    subject.client.click.assert_not_called()


@pytest.mark.parametrize("success_on", [1, 2])
def test_success_underlay_during_visual_check_stops_payment_and_panel_back(monkeypatch, subject, success_on):
    page = snapshot(overlay=True, shaded=True)
    page["observations"].append(observation("SUCCESS", y=0.5, confidence=0.6))
    capture = Mock(side_effect=[page] if success_on == 1 else [snapshot(), page])
    monkeypatch.setattr(visual, "read_snapshot", capture)
    assert subject._android_wait_and_click_alipay_pay_now("underlay success") == ("pending_success", "ocr_underlay")
    assert subject._alipay_success_pending is True
    assert subject._alipay_pay_now_submitted is False
    assert capture.call_count == success_on
    subject.client.click.assert_not_called()
    subject.client.driver.back.assert_not_called()


@pytest.mark.parametrize("change", ["no_heading", "low_heading", "multiple_heading", "moved_heading", "overlap", "size"])
def test_overlay_dismiss_requires_unique_stable_nonpayment_title(monkeypatch, subject, change):
    first = snapshot(overlay=True)
    second = deepcopy(first)
    if change == "no_heading":
        first["observations"].pop(1)
        second = deepcopy(first)
    elif change == "low_heading":
        first["observations"][1]["confidence"] = 0.6
        second = deepcopy(first)
    elif change == "multiple_heading":
        first["observations"].append(observation("Order Information", y=0.4))
        second = deepcopy(first)
    elif change == "moved_heading":
        second["observations"][1]["x"] += 0.1
    elif change == "overlap":
        first["observations"][1].update(x=0.4, y=0.5, height=0.12)
        second = deepcopy(first)
    else:
        subject.client.window_size.return_value = (500, 1000)
    monkeypatch.setattr(visual, "read_snapshot", Mock(side_effect=[first, second]))
    assert subject._android_visual_alipay_pay_now("unsafe dismiss", 90) is False
    subject.client.click.assert_not_called()
    subject.client.driver.back.assert_not_called()
    assert not getattr(subject, "_alipay_browser_panel_dismissed", False)


def test_overlay_dismiss_can_never_trigger_another_payment_when_it_returns_app(monkeypatch, subject):
    from passenger_android_core.JRYG_android_ui_elements import PASSENGER_BUNDLE_ID

    capture = Mock(return_value=snapshot(overlay=True))
    monkeypatch.setattr(visual, "read_snapshot", capture)
    subject.client.click.side_effect = lambda *args: setattr(subject.client.driver, "current_package", PASSENGER_BUNDLE_ID)
    assert subject._android_wait_and_click_alipay_pay_now("left browser") is None
    assert subject._alipay_payment_page_left is True
    assert subject._alipay_browser_seen is True
    assert subject._alipay_pay_now_submitted is False
    assert capture.call_count == 2
    subject.client.click.assert_called_once_with(225, 650)
    subject.client.driver.back.assert_not_called()
    assert subject._android_wait_and_click_alipay_pay_now("same order again") is None
    subject.client.click.assert_called_once()


def test_overlay_not_dismissible_does_not_retry_or_fall_back_to_back(monkeypatch, subject):
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=snapshot(overlay=True)))
    with pytest.raises(TimeoutError, match="未点击付款"):
        subject._android_wait_and_click_alipay_pay_now("panel remains", wait_seconds=3)
    subject.client.click.assert_called_once_with(225, 650)
    subject.client.driver.back.assert_not_called()
    assert subject._alipay_pay_now_submitted is False


def test_overlay_closes_to_success_page_no_payment_click(monkeypatch, subject):
    success = snapshot()
    success["observations"].append(observation("SUCCESS", y=0.5))
    monkeypatch.setattr(visual, "read_snapshot", Mock(side_effect=[snapshot(overlay=True), snapshot(overlay=True), success]))
    assert subject._android_wait_and_click_alipay_pay_now("success after dismiss") == ("pending_success", "ocr_underlay")
    subject.client.click.assert_called_once_with(225, 650)
    subject.client.driver.back.assert_not_called()
    assert subject._alipay_success_pending is True
    assert subject._alipay_pay_now_submitted is False


@pytest.fixture
def prepaid_subject(subject):
    """预付场景：订单号尚未由API绑定，只有页面唯一订单号可用。"""
    subject.CAR_TYPE = "online"
    subject.current_order_no = None
    subject._api_bound_order_no = None
    subject._postpaid_submission_started = False
    subject._prepayment_submission_started = True
    subject.driver_api = SimpleNamespace(order_no=None, get_trip_detail=Mock())
    return subject


def test_prepaid_binds_single_page_order_no_and_pays(monkeypatch, prepaid_subject):
    capture = Mock(side_effect=[snapshot(), snapshot()])
    monkeypatch.setattr(visual, "read_snapshot", capture)
    assert prepaid_subject._android_visual_alipay_pay_now("prepaid", 90) is True
    prepaid_subject.client.click.assert_called_once_with(525, 1190)
    prepaid_subject.client.driver.back.assert_not_called()


def test_prepaid_rejects_page_with_multiple_order_numbers(monkeypatch, prepaid_subject):
    page = snapshot()
    page["observations"].append(observation("26C6S49WECQ2", x=0.55, y=0.2))
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=page))
    assert prepaid_subject._android_visual_alipay_pay_now("prepaid multi", 90) is False
    prepaid_subject.client.click.assert_not_called()


def test_prepaid_rejects_page_without_any_order_number(monkeypatch, prepaid_subject):
    page = snapshot()
    page["observations"] = [item for item in page["observations"] if item["text"] != ORDER]
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=page))
    assert prepaid_subject._android_visual_alipay_pay_now("prepaid none", 90) is False
    prepaid_subject.client.click.assert_not_called()


def test_prepaid_rejects_order_completed_before_run(monkeypatch, prepaid_subject):
    prepaid_subject._completed_orders_before_run = {ORDER}
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=snapshot()))
    assert prepaid_subject._android_visual_alipay_pay_now("prepaid old", 90) is False
    prepaid_subject.client.click.assert_not_called()


def test_prepaid_rejects_order_without_letters_or_digits(monkeypatch, prepaid_subject):
    page = snapshot()
    page["observations"][2]["text"] = "ABCDEFGHIJKL"
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=page))
    assert prepaid_subject._android_visual_alipay_pay_now("prepaid invalid", 90) is False
    prepaid_subject.client.click.assert_not_called()


def test_prepaid_dismisses_overlay_then_pays_on_page_order(monkeypatch, prepaid_subject):
    capture = Mock(side_effect=[snapshot(overlay=True, shaded=True), snapshot(overlay=True, shaded=True),
                               snapshot(), snapshot()])
    monkeypatch.setattr(visual, "read_snapshot", capture)
    assert prepaid_subject._android_wait_and_click_alipay_pay_now("prepaid overlay") is None
    assert [call.args for call in prepaid_subject.client.click.call_args_list] == [(225, 650), (525, 1190)]
    assert prepaid_subject._alipay_pay_now_submitted is True


def test_prepaid_page_order_still_must_match_amount_and_labels(monkeypatch, prepaid_subject):
    page = snapshot()
    page["observations"][4]["text"] = "HKD 6.00"
    monkeypatch.setattr(visual, "read_snapshot", Mock(return_value=page))
    assert prepaid_subject._android_visual_alipay_pay_now("prepaid amount", 90) is False
    prepaid_subject.client.click.assert_not_called()
