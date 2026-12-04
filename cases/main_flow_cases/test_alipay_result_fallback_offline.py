"""Alipay空WebView、多源成功证据及同单只读兜底；不连接设备或提交付款。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from passenger_android_core import JRYG_alipay_result as result_reader
from passenger_android_core import JRYG_shared_payment as shared_payment
from passenger_android_core.JRYG_android_ui_elements import PASSENGER_BUNDLE_ID
from passenger_android_core.main_flow.payment import AndroidPaymentMixin


ORDER = "26C4L6XWECQ2"
OTHER = "26C6RAHWECQ2"
PAGE = ["SUCCESS", "HKD 32.80", "Order Amount", "Return to Merchant (0)"]


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    elapsed = [0.0]
    monkeypatch.setattr(shared_payment.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(shared_payment.time, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + max(0.1, seconds)))
    return elapsed


def browser_client(texts=PAGE):
    driver = SimpleNamespace(current_package="com.vivo.browser", current_context="NATIVE_APP",
                             contexts=["NATIVE_APP", "WEBVIEW_com.vivo.browser"])
    driver.switch_to = SimpleNamespace(context=Mock(side_effect=lambda context: setattr(driver, "current_context", context)))
    driver.execute_script = Mock(return_value=list(texts))
    return SimpleNamespace(driver=driver, screenshot=Mock())


def subject(*, bound=False):
    instance = AndroidPaymentMixin()
    instance.CAR_TYPE = "meter" if bound else "charter"
    instance.client = browser_client([])
    instance.client.app_activate = Mock(side_effect=lambda package: setattr(instance.client.driver, "current_package", package))
    instance._android_get_all_texts = Mock(return_value=[])
    instance._android_screenshot = Mock()
    instance._android_back_to_home = Mock()
    instance._android_wait_and_close_safari_alert = Mock()
    instance._android_safari_click_by_text = Mock(return_value=True)
    instance._wait = lambda predicate, message, **kwargs: predicate() or (_ for _ in ()).throw(TimeoutError(message))
    instance.current_order_no = ORDER if bound else None
    instance._api_bound_order_no = ORDER if bound else None
    instance._postpaid_submission_started = bound
    instance.driver_api = SimpleNamespace(order_no=ORDER if bound else "", get_trip_detail=Mock(return_value={
        "order_no": ORDER, "order_status": 8, "pay_status": 1}))
    return instance


def observations(texts=PAGE, **overrides):
    return [dict(text=text, confidence=0.99, x=0.15, y=0.3 + index * 0.1,
                 width=0.6, height=0.03, **overrides) for index, text in enumerate(texts)]


@pytest.mark.parametrize("texts, expected", [
    (["success"], "success"), (["UNSUCCESSFUL"], "failure"),
    (["SUCCESS", "FAILED"], "failure"), (["付款失敗", "SUCCESS"], "failure"),
    (["CANCELLED"], "failure"), (["waiting"], "unknown"),
])
def test_native_result_preserves_failure_priority(texts, expected):
    assert result_reader.payment_result(texts) == expected


@pytest.mark.parametrize("texts, expected", [
    (PAGE, "success"), (["success", "HKD 32.80", "Pay to"], "success"),
    (["SUCCESS"], "unknown"), (["https://test/SUCCESS", "HKD 32.80", "Order Amount"], "unknown"),
    (["SUC", "CESS", "HKD 32.80", "Order Amount"], "unknown"),
    (["SUCCESS", "HKD 32.80", "Order Amount", "FAILED"], "failure"),
])
def test_visual_result_requires_exact_status_and_payment_context(texts, expected):
    assert result_reader.payment_result(texts, require_context=True) == expected


def test_empty_native_tree_reads_dom_and_restores_context():
    client = browser_client()
    assert result_reader.read_page_result(client, [], deadline=30, expected_amount=result_reader.Decimal("32.80")) == ("success", "dom")
    assert client.driver.current_context == "NATIVE_APP"
    assert [call.args[0] for call in client.driver.switch_to.context.call_args_list] == [
        "WEBVIEW_com.vivo.browser", "NATIVE_APP"]
    client.screenshot.assert_not_called()


def test_unrelated_webview_is_not_read():
    client = browser_client()
    client.driver.contexts = ["NATIVE_APP", "WEBVIEW_other.app"]
    assert result_reader.read_dom_texts(client.driver) == []
    client.driver.execute_script.assert_not_called()


def test_dom_failure_restores_context():
    client = browser_client()
    client.driver.execute_script.side_effect = RuntimeError("DOM unavailable")
    assert result_reader.read_dom_texts(client.driver) == []
    assert client.driver.current_context == "NATIVE_APP"


def test_context_restore_failure_stops_before_ocr():
    client = browser_client()

    def switch(context):
        if context == "NATIVE_APP":
            raise RuntimeError("restore failed")
        client.driver.current_context = context

    client.driver.switch_to.context.side_effect = switch
    with pytest.raises(result_reader.AlipayContextRestoreError):
        result_reader.read_page_result(client, [], deadline=30)
    client.screenshot.assert_not_called()


def test_empty_webview_uses_fresh_ocr_and_cleans_image(monkeypatch, tmp_path):
    monkeypatch.setattr(result_reader, "BASE_DIR", tmp_path)
    (tmp_path / "data").mkdir()
    client = browser_client([])
    client.driver.contexts = ["NATIVE_APP"]
    recognize = Mock(return_value=observations())
    monkeypatch.setattr(result_reader, "recognize_map", recognize)
    assert result_reader.read_page_result(client, ["simulation-wallet"], deadline=7, expected_amount=result_reader.Decimal("32.80")) == ("success", "ocr")
    assert recognize.call_args.kwargs["timeout"] == 7
    client.screenshot.assert_called_once()
    assert not list((tmp_path / "data").iterdir())


@pytest.mark.parametrize("confidence, y", [(0.5, 0.3), (0.99, 0.02), (True, 0.3)])
def test_ocr_low_confidence_or_address_bar_success_is_rejected(confidence, y):
    items = observations()
    items[0].update(confidence=confidence, y=y)
    assert result_reader.payment_result(result_reader.ocr_payment_texts(items), require_context=True) == "unknown"


def test_ocr_timeout_is_unknown(monkeypatch, tmp_path):
    monkeypatch.setattr(result_reader, "BASE_DIR", tmp_path)
    (tmp_path / "data").mkdir()
    client = browser_client([])
    monkeypatch.setattr(result_reader, "recognize_map", Mock(side_effect=TimeoutError("OCR timeout")))
    assert result_reader.read_page_result(client, [], deadline=30) == ("unknown", "none")


def test_package_change_rejects_old_dom_result():
    client = browser_client()

    def changed(script):
        client.driver.current_package = PASSENGER_BUNDLE_ID
        return PAGE

    client.driver.execute_script.side_effect = changed
    assert result_reader.read_page_result(client, [], deadline=30) == ("unknown", "none")


def test_expired_budget_does_not_switch_context_or_take_screenshot():
    client = browser_client()
    assert result_reader.read_page_result(client, [], deadline=0) == ("unknown", "none")
    client.driver.switch_to.context.assert_not_called()
    client.screenshot.assert_not_called()


def test_dom_or_ocr_success_before_pay_now_skips_payment(monkeypatch):
    instance = subject()
    monkeypatch.setattr(result_reader, "read_page_result", Mock(return_value=("success", "ocr")))
    instance._android_complete_alipay_payment("prepaid", return_home=False)
    instance._android_safari_click_by_text.assert_not_called()
    instance._android_wait_and_close_safari_alert.assert_not_called()
    instance._android_back_to_home.assert_not_called()
    instance.client.app_activate.assert_called_once_with(PASSENGER_BUNDLE_ID)
    instance.driver_api.get_trip_detail.assert_not_called()


def test_failure_never_uses_paid_api_or_returns_app(monkeypatch):
    instance = subject(bound=True)
    monkeypatch.setattr(result_reader, "read_page_result", Mock(return_value=("failure", "dom")))
    with pytest.raises(RuntimeError, match="支付失败"):
        instance._android_complete_alipay_payment("failed")
    instance.driver_api.get_trip_detail.assert_not_called()
    instance.client.app_activate.assert_not_called()
    instance._android_safari_click_by_text.assert_not_called()


def test_same_order_paid_api_is_read_only_fallback(monkeypatch):
    instance = subject(bound=True)
    monkeypatch.setattr(result_reader, "read_page_result", Mock(return_value=("unknown", "none")))
    assert instance._android_alipay_result("paid", 30) == ("success", "same_order_api")
    instance.driver_api.get_trip_detail.assert_called_once_with(ORDER)
    instance._android_safari_click_by_text.assert_not_called()
    assert not hasattr(instance, "_api_completion_evidence")


@pytest.mark.parametrize("field, value", [
    ("order_no", OTHER), ("order_status", 7), ("order_status", 8.0),
    ("order_status", True), ("pay_status", 0), ("pay_status", True),
    ("pay_status", 1.0), ("pay_status", "1"), ("pay_status", None),
])
def test_api_wrong_order_unpaid_or_bad_types_are_rejected(field, value):
    instance = subject(bound=True)
    detail = {"order_no": ORDER, "order_status": 8, "pay_status": 1, field: value}
    instance.driver_api.get_trip_detail.return_value = detail
    assert instance._android_alipay_same_order_paid("bad") is False


@pytest.mark.parametrize("change", ["prepaid", "unbound", "api_mismatch", "old", "not_submitted"])
def test_missing_or_conflicting_binding_never_queries_or_returns_app(change):
    instance = subject(bound=True)
    if change == "prepaid":
        instance.CAR_TYPE = "charter"
    elif change == "unbound":
        instance._api_bound_order_no = None
    elif change == "api_mismatch":
        instance.driver_api.order_no = OTHER
    elif change == "old":
        instance._completed_orders_before_run = {ORDER}
    else:
        instance._postpaid_submission_started = False
    assert instance._android_alipay_same_order_paid("unbound") is False
    assert instance._android_alipay_return_to_app("unbound", allow_unconfirmed=True) is False
    instance.driver_api.get_trip_detail.assert_not_called()
    instance.client.app_activate.assert_not_called()


def test_uncertain_tap_is_not_repeated(monkeypatch):
    instance = subject()
    monkeypatch.setattr(result_reader, "read_page_result", Mock(side_effect=[
        ("unknown", "none"), ("unknown", "none"), ("success", "ocr")]))
    instance._android_safari_click_by_text.side_effect = shared_payment.AlipayPaymentTapUncertainError("sent")
    instance._android_complete_alipay_payment("uncertain", return_home=False)
    instance._android_safari_click_by_text.assert_called_once()
    assert instance._alipay_pay_now_submitted is True
    instance._android_back_to_home.assert_not_called()


def test_empty_alert_tree_does_not_block_ocr_probe(monkeypatch, clock):
    instance = subject()
    monkeypatch.setattr(result_reader, "read_page_result", Mock(side_effect=[
        ("unknown", "none"), ("success", "ocr")]))

    def alert_timeout(*args, **kwargs):
        clock[0] += kwargs["wait_seconds"]
        raise TimeoutError("empty tree")

    instance._android_wait_and_close_safari_alert.side_effect = alert_timeout
    assert instance._android_wait_and_click_alipay_pay_now("empty")[0] == "success"
    assert clock[0] == 12
    instance._android_safari_click_by_text.assert_not_called()


def test_unknown_result_returns_bound_app_then_queries_without_repay(monkeypatch):
    instance = subject(bound=True)
    instance._android_wait_and_click_alipay_pay_now = Mock(return_value=None)
    instance.driver_api.get_trip_detail.side_effect = [
        {"order_no": ORDER, "order_status": 8, "pay_status": 0},
        {"order_no": ORDER, "order_status": 8, "pay_status": 1},
    ]
    monkeypatch.setattr(result_reader, "read_page_result", Mock(return_value=("unknown", "none")))
    instance._android_complete_alipay_payment("returned")
    instance.client.app_activate.assert_called_once_with(PASSENGER_BUNDLE_ID)
    assert instance.driver_api.get_trip_detail.call_count == 2
    instance._android_safari_click_by_text.assert_not_called()
    instance._android_back_to_home.assert_called_once()


def test_returning_app_alone_is_not_success(monkeypatch):
    instance = subject(bound=True)
    instance._android_wait_and_click_alipay_pay_now = Mock(return_value=None)
    instance.driver_api.get_trip_detail.return_value["pay_status"] = 0
    monkeypatch.setattr(result_reader, "read_page_result", Mock(return_value=("unknown", "none")))
    with pytest.raises(TimeoutError, match="未确认SUCCESS或同单已支付"):
        instance._android_complete_alipay_payment("unpaid")
    instance.client.app_activate.assert_called_once()
    instance._android_back_to_home.assert_not_called()
    instance._android_safari_click_by_text.assert_not_called()
    assert instance._postpaid_submission_started is True


@pytest.mark.parametrize("texts, amount", [
    (["支付 32.8 HDK", "先付後乘"], "32.8"),
    (["HKD 32.80", "Order Amount HKD 32.80"], "32.80"),
    (["確認支付 5.00", "訂單編號 26C4L6XWECQ2"], "5.00"),
    (["HKD 5.00", "HKD 32.80"], None),
    (["確認支付", "訂單編號 26C4L6XWECQ2"], None),
])
def test_payment_amount_is_unique_and_does_not_read_order_number(texts, amount):
    assert result_reader.payment_amount(texts) == (result_reader.Decimal(amount) if amount else None)


def test_native_success_url_does_not_hide_dom_failure():
    client = browser_client(["FAILED"])
    assert result_reader.read_page_result(client, ["https://test/SUCCESS"], deadline=30) == ("failure", "dom")


def test_nonbrowser_success_is_not_channel_proof():
    client = browser_client()
    client.driver.current_package = "other.app"
    assert result_reader.read_page_result(client, ["SUCCESS"], deadline=30) == ("unknown", "none")


@pytest.mark.parametrize("amount", [None, result_reader.Decimal("5.00")])
def test_missing_amount_or_old_different_amount_page_is_not_success(monkeypatch, tmp_path, amount):
    monkeypatch.setattr(result_reader, "BASE_DIR", tmp_path)
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(result_reader, "recognize_map", Mock(return_value=observations()))
    assert result_reader.read_page_result(browser_client(), [], deadline=30, expected_amount=amount) == ("unknown", "none")


def test_low_confidence_failure_conflicts_with_high_confidence_success():
    items = observations()
    items.append(dict(text="FAILED", confidence=0.79, x=0.1, y=0.7, width=0.3, height=0.03))
    assert result_reader.payment_result(result_reader.ocr_payment_texts(items), require_context=True) == "unknown"
