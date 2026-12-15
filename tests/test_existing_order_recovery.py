"""旧单恢复离线回归：不连接设备、网络，不发送通知或执行付款。"""
import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest
import requests

from ui_framework import JRYG_existing_order as recovery
from ui_framework import JRYG_config as config
from ui_framework import JRYG_ios_payment as payment
from ui_framework.JRYG_ios_ui_base import iOSBase
from ui_framework.JRYG_order_flow import TestOrderBase, PassengerExistingOrderError
from tests.test_ios_payment_guards import fee_page, node, postpaid_ui, wallet_page, ORDER as PAYMENT_ORDER

ORDER = "OLD-TEST-ORDER"


def xml(root):
    return ET.tostring(root, encoding="unicode")


def popup():
    root = ET.Element("XCUIElementTypeApplication", bundleId=recovery.PASSENGER_BUNDLE_ID)
    panel = node(root, "Other")
    node(panel, "StaticText", recovery.REFUSAL_MESSAGES[0])
    node(panel, "Button", "去完成", x="200", y="400", width="100", height="40")
    node(panel, "Button", "稍後再說", x="20", y="400", width="100", height="40")
    return root


def detail(car="打錶的士", mode="Alipay HK"):
    root = fee_page(order=ORDER)
    node(root[0], "StaticText", car)
    node(root[0], "StaticText", "支付方式：" + mode)
    return root


def status(paid=0, order=ORDER, state=8):
    return {"code": 10000, "data": {"order": {"order_no": order, "order_status": state, "pay_status": paid}}}


def authorization():
    return dict(order_no=ORDER, car_type="meter", payment="alipay", amount="5.00",
                allow_payment=True, no_pending_payment=True)


class Scenario(TestOrderBase):
    __test__ = False
    CAR_TYPE = "charter"
    PAYMENT = "bankcard"

    @property
    def order_settings(self):
        return self.settings


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setenv("HK_IOS_DINGTALK_ENABLED", "0")
    monkeypatch.setattr(requests.sessions.Session, "request", Mock(side_effect=AssertionError("禁止真实网络")))
    monkeypatch.setattr(config, "REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(recovery.time, "sleep", lambda _: None)
    monkeypatch.setattr(iOSBase, "_ios_get_source_xml", Mock(side_effect=AssertionError("禁止真实设备")))


@pytest.fixture
def scenario(monkeypatch, tmp_path):
    owner = Scenario()
    owner.settings = {"existing_order_recovery": authorization()}
    owner.new_order_attempted = True
    owner.batch_new_order_only = True
    owner.batch_retry = False
    owner.completed_order_no = None
    api = SimpleNamespace(_get=Mock(return_value=status()), base_url="http://driver-test.invalid", order_no=None)
    driver = SimpleNamespace(backend="api", args=SimpleNamespace(), api=api, order_no=None,
                             bound_order_no=None, awaiting_new_order=False, completed_before_run=set(),
                             completion_verification=None)
    owner.driver_ui = driver
    button = Mock(displayed=True, enabled=True)
    owner.client = Mock(return_value=Mock(find_elements=Mock(return_value=[button])))
    page = detail()
    sources = [xml(popup()), xml(popup())]
    owner._ios_get_source_xml = Mock(side_effect=lambda: sources.pop(0) if sources else xml(page))
    payments = []

    def pay(ui, tag, *, payment):
        payments.append((ui, payment))
        return True

    monkeypatch.setattr(iOSBase, "_ios_pay", pay)
    home = Mock(return_value=True)
    monkeypatch.setattr(iOSBase, "_ios_back_to_home", home)
    engine = recovery.ExistingOrderRecovery(owner, tmp_path / "ledger")
    return SimpleNamespace(owner=owner, api=api, driver=driver, button=button, page=page, sources=sources,
                           payments=payments, home=home, engine=engine, tmp=tmp_path)


def assert_isolated(s):
    assert s.owner.completed_order_no is None
    assert s.driver.order_no is None and s.driver.bound_order_no is None
    assert s.api.order_no is None
    assert s.driver.completion_verification is None
    assert s.owner.PAYMENT == "bankcard" and s.owner.CAR_TYPE == "charter"
    assert s.owner.new_order_attempted is True
    assert getattr(s.owner, "_postpaid_bound_order", None) is None
    s.owner.client.click.assert_not_called()


@pytest.mark.parametrize("batch,retry", [(False, False), (True, False), (True, True)])
def test_paid_old_order_navigates_once_despite_new_attempt_and_does_not_pay(scenario, batch, retry):
    s = scenario
    s.owner.batch_new_order_only, s.owner.batch_retry = batch, retry
    s.owner.settings = {}
    s.api._get.return_value = status(paid=1)
    assert s.engine.recover("offline", from_popup=True) == ORDER
    s.button.tap.assert_called_once()
    assert s.payments == []
    assert ORDER in s.driver.completed_before_run
    s.home.assert_called_once()
    assert_isolated(s)
    with pytest.raises(recovery.ExistingOrderRecoveryError, match="不重复点击"):
        s.engine.recover("offline", from_popup=True)
    s.button.tap.assert_called_once()


def test_authorized_old_meter_alipay_does_not_use_current_charter_bankcard(scenario):
    s = scenario
    s.api._get.side_effect = [status(), status(), status(paid=1)]
    assert s.engine.recover("offline", from_popup=True) == ORDER
    assert len(s.payments) == 1
    context, channel = s.payments[0]
    assert context is not s.owner and channel == "alipay"
    assert context.driver_ui is not s.driver
    assert context.driver_ui.bound_order_no == ORDER
    assert str(context._postpaid_amount) == "5.00"
    assert ORDER in s.driver.completed_before_run
    attempt = json.loads(next((s.tmp / "ledger").glob("*.json")).read_text())
    assert attempt["status"] == "attempted" and attempt["payment"] == "alipay"
    assert_isolated(s)


@pytest.mark.parametrize("key,value", [
    ("order_no", "OTHER"), ("car_type", "charter"), ("payment", "bankcard"),
    ("allow_payment", False), ("allow_payment", "true"), ("no_pending_payment", False),
    ("amount", "6"), ("amount", None), ("payment", "cash"),
])
def test_unpaid_requires_per_order_authorization_and_amount(scenario, key, value):
    s = scenario
    s.owner.settings["existing_order_recovery"][key] = value
    with pytest.raises(RuntimeError):
        s.engine.recover("offline", from_popup=True)
    s.button.tap.assert_called_once()
    assert not s.payments
    assert not list((s.tmp / "ledger").glob("*.json"))
    assert_isolated(s)


def test_no_policy_allows_inspection_but_not_payment(scenario):
    s = scenario
    s.owner.settings = {}
    with pytest.raises(RuntimeError, match="显式授权"):
        s.engine.recover("offline", from_popup=True)
    s.button.tap.assert_called_once()
    assert not s.payments


@pytest.mark.parametrize("car,mode", [("包車價的士", "Alipay HK"), ("經濟型", "Alipay HK"),
                                       ("打錶的士", "現金"), ("未知车型", "Alipay HK")])
def test_prepaid_cash_or_unknown_profile_not_repaid(scenario, car, mode):
    s = scenario
    s.page[:] = list(detail(car, mode))
    s.owner.settings["existing_order_recovery"]["car_type"] = {"包車價的士": "charter", "經濟型": "online"}.get(car, "meter")
    with pytest.raises(RuntimeError):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    s.owner.client.click.assert_not_called()


@pytest.mark.parametrize("flag", recovery.PAYMENT_ATTEMPT_FLAGS)
@pytest.mark.parametrize("paid", [0, 1])
def test_current_payment_attempt_flags_never_reset_or_replayed(scenario, flag, paid):
    s = scenario
    setattr(s.owner, flag, True)
    s.api._get.return_value = status(paid=paid)
    with pytest.raises(RuntimeError):
        s.engine.recover("offline", from_popup=True)
    assert getattr(s.owner, flag) is True
    s.button.tap.assert_called_once()
    assert not s.payments
    assert s.api._get.call_count == 1
    s.home.assert_not_called()


@pytest.mark.parametrize("reply", [status(state=2), status(state=5), status(state=8, paid="0"),
                                   status(state=True), status(order="OTHER"), {"code": 10000, "data": {}},
                                   {"code": 500, "data": {}}])
def test_unknown_or_active_order_only_queried_never_cancelled(scenario, reply):
    s = scenario
    s.api._get.return_value = reply
    with pytest.raises(RuntimeError):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    assert s.api._get.call_count == 1
    s.owner.client.click.assert_not_called()
    s.home.assert_not_called()


@pytest.mark.parametrize("attribute,value", [("order_no", "NEW"), ("bound_order_no", "NEW"),
                                             ("awaiting_new_order", True), ("backend", "ui")])
def test_new_binding_cannot_be_overwritten_by_old_order(scenario, attribute, value):
    s = scenario
    setattr(s.driver, attribute, value)
    with pytest.raises(RuntimeError, match="新单绑定或非API"):
        s.engine.recover("offline", from_popup=True)
    s.button.tap.assert_called_once()
    s.api._get.assert_not_called()
    assert getattr(s.driver, attribute) == value
    assert not s.payments


def test_payment_exception_claim_survives_new_process_context(scenario, monkeypatch):
    s = scenario
    pay = Mock(side_effect=RuntimeError("模拟响应未知"))
    monkeypatch.setattr(iOSBase, "_ios_pay", pay)
    with pytest.raises(RuntimeError, match="模拟响应未知"):
        s.engine.recover("offline", from_popup=True)
    pay.assert_called_once()
    # 第二个恢复实例不依赖原对象付款标志，仅依赖磁盘订单标记。
    another = recovery.ExistingOrderRecovery(s.owner, s.tmp / "ledger")
    with pytest.raises(RuntimeError, match="不重付"):
        another.recover("offline", from_popup=False)
    pay.assert_called_once()
    assert s.driver.completed_before_run == set()


def test_after_submit_unconfirmed_only_polls_and_never_starts_new_order(scenario):
    s = scenario
    with pytest.raises(RuntimeError, match="付款结果未确认"):
        s.engine.recover("offline", from_popup=True)
    assert len(s.payments) == 1
    assert s.api._get.call_count == 7  # initial + guard + 5 read-only checks
    s.home.assert_not_called()
    assert s.driver.completed_before_run == set()
    assert_isolated(s)


def test_existing_claim_still_allows_paid_query_without_payment(scenario):
    s = scenario
    ledger = recovery.RecoveryAttemptLedger(s.tmp / "ledger", s.api.base_url, ORDER)
    ledger.claim("alipay", "5")
    s.api._get.return_value = status(paid=1)
    assert s.engine.recover("offline", from_popup=True) == ORDER
    assert not s.payments


def test_ledger_is_atomic_and_scoped(tmp_path):
    a = recovery.RecoveryAttemptLedger(tmp_path, "test", ORDER)
    b = recovery.RecoveryAttemptLedger(tmp_path, "test", ORDER)
    a.claim("alipay", "5")
    with pytest.raises(RuntimeError, match="已尝试"):
        b.claim("alipay", "5")
    other = recovery.RecoveryAttemptLedger(tmp_path, "other-env", ORDER)
    assert not other.attempted()
    assert a.path.name != other.path.name


def test_ledger_write_failure_blocks_all_payment(scenario, monkeypatch):
    s = scenario
    monkeypatch.setattr(recovery.os, "fsync", Mock(side_effect=OSError("disk")))
    with pytest.raises(OSError):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    assert list((s.tmp / "ledger").glob("*.json"))  # never erase an uncertain claim


def test_current_call_unknown_does_not_become_retry_safe_from_old_paid(scenario):
    s = scenario
    s.sources.clear()
    s.api._get.return_value = status(paid=1)
    with pytest.raises(RuntimeError, match="创建结果未确认"):
        s.engine.recover("offline", from_popup=False)
    assert not s.payments
    s.home.assert_not_called()


def test_preflight_paid_order_recovery_can_return_home_without_call(scenario):
    s = scenario
    s.sources.clear()
    s.owner.new_order_attempted = False
    s.api._get.return_value = status(paid=1)
    assert s.engine.recover("offline", from_popup=False) == ORDER
    s.button.tap.assert_not_called()
    assert not s.payments


@pytest.mark.parametrize("fault", ["hidden", "duplicate", "missing", "web", "wrong_app", "conflicting_label", "unrelated_button"])
def test_refusal_navigation_never_uses_ambiguous_or_hidden_controls(scenario, fault):
    s = scenario
    page = popup()
    if fault == "hidden":
        page[0].set("visible", "false")
    elif fault == "duplicate":
        page[0].append(copy.deepcopy(page[0][1]))
    elif fault == "missing":
        page[0].remove(page[0][0])
    elif fault == "web":
        page[0].tag = "XCUIElementTypeWebView"
    elif fault == "wrong_app":
        page.set("bundleId", "com.apple.mobilesafari")
    elif fault == "conflicting_label":
        page[0][1].set("name", "付款")
    else:
        button = page[0][1]
        page[0].remove(button)
        node(page, "Other").append(button)
    s.sources[:] = [xml(page), xml(page)]
    with pytest.raises(RuntimeError):
        s.engine.navigate()
    s.button.tap.assert_not_called()
    s.owner.client.click.assert_not_called()


def test_navigation_uncertain_response_is_never_reclicked(scenario):
    s = scenario
    s.button.tap.side_effect = OSError("connection")
    for _ in range(2):
        with pytest.raises(RuntimeError):
            s.engine.navigate()
    s.button.tap.assert_called_once()
    assert not s.payments


@pytest.mark.parametrize("fault", ["missing", "duplicate", "different", "hidden", "web"])
def test_order_identity_rejects_missing_or_multiple_evidence(fault):
    page = detail()
    if fault == "missing":
        page[0].remove(page[0][1])
    elif fault in ("duplicate", "different"):
        node(page[0], "StaticText", "訂單編號 " + (ORDER if fault == "duplicate" else "OTHER"))
    elif fault == "hidden":
        page[0].set("visible", "false")
    else:
        page[0].tag = "XCUIElementTypeWebView"
    with pytest.raises(RuntimeError):
        recovery.order_identity(page)


def test_new_order_result_prioritizes_popup_over_background_success_or_cashier():
    ui = iOSBase()
    ui.client = Mock()
    ui._ios_get_all_texts = Mock(return_value=[recovery.REFUSAL_MESSAGES[0], "去完成", "取消訂單", "司機", "預付車費"])
    assert ui._ios_wait_order_result("offline", max_checks=1) == "ongoing_order"
    ui.client.click.assert_not_called()


def test_handler_uses_recovery_instead_of_unconditional_guard(scenario, monkeypatch):
    s = scenario
    s.owner._guard_existing_order_retry = Mock(side_effect=AssertionError("不可在查看前阻断"))
    recover = Mock(return_value=ORDER)
    monkeypatch.setattr(recovery.ExistingOrderRecovery, "recover", recover)
    assert s.owner._ios_handle_unfinished_order_popup("offline") == ORDER
    recover.assert_called_once_with("offline", from_popup=True)
    s.owner._guard_existing_order_retry.assert_not_called()
    assert s.owner.retry_safe is False
    assert s.owner.completed_order_no is None


def test_handler_preserves_existing_order_failure_classification(scenario, monkeypatch):
    monkeypatch.setattr(recovery.ExistingOrderRecovery, "recover", Mock(side_effect=recovery.ExistingOrderRecoveryError("unknown")))
    with pytest.raises(PassengerExistingOrderError):
        scenario.owner._ios_handle_unfinished_order_popup("offline")
    assert scenario.owner.retry_safe is False


def test_old_bankcard_stops_before_claim_without_channel_order_evidence(scenario):
    s = scenario
    s.page[:] = list(detail(mode="信用卡或扣帳卡"))
    s.owner.settings["existing_order_recovery"]["payment"] = "bankcard"
    with pytest.raises(RuntimeError, match="缺少订单关联证据"):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    assert not list((s.tmp / "ledger").glob("*.json"))


@pytest.mark.parametrize("paid", [0, 1])
def test_missing_server_order_identity_cannot_be_paid_or_count_as_resolved(scenario, paid):
    s = scenario
    reply = status(paid=paid)
    reply["data"]["order"].pop("order_no")
    s.api._get.return_value = reply
    with pytest.raises(RuntimeError, match="只读查询后停止"):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    assert s.driver.completed_before_run == set()
    s.home.assert_not_called()


def test_charter_after_recovery_requotes_then_calls_new_order_not_refresh_button(monkeypatch):
    from ui_framework import JRYG_ios_ui_elements as E

    owner = Scenario()
    owner.client = Mock()
    owner._ios_get_all_texts = Mock(side_effect=[
        [recovery.REFUSAL_MESSAGES[0], E.CASHIER_PAGE_KEYWORDS[0]], [E.CASHIER_PAGE_KEYWORDS[0]]])
    owner._ios_handle_unfinished_order_popup = Mock(return_value=ORDER)
    owner._ios_re_setup_from_current_page = Mock()
    for name in ("_ios_click_confirm_call", "_ios_click_refreshed_estimate_call", "_ios_select_payment",
                 "_ios_screenshot", "_ios_click_confirm_pay", "_ios_pay"):
        setattr(owner, name, Mock())
    owner._ios_is_login_page = Mock(return_value=False)
    owner._ios_wait_order_result = Mock(return_value="success")
    assert owner._charter_click_call_and_select_payment("offline") is True
    assert owner._ios_click_confirm_call.call_count == 2
    owner._ios_click_refreshed_estimate_call.assert_not_called()
    owner._ios_re_setup_from_current_page.assert_called_once()
    owner._ios_select_payment.assert_called_once_with("offline", payment="bankcard")
    owner._ios_pay.assert_called_once_with("offline", payment="bankcard", stage="submitted")
    assert owner._new_prepayment_attempted is True


@pytest.fixture
def pending_driver():
    from ui_framework.JRYG_driver_api import DriverAPIFlow
    api = Mock()
    api.get_serving_order.return_value = {"code": 10000, "data": {"order_no": ORDER}}
    api._get.return_value = {"code": 10000, "data": {}}
    return DriverAPIFlow(SimpleNamespace(), api=api)


def test_driver_inspection_login_once_and_never_online_until_empty(pending_driver):
    d = pending_driver
    assert d.prepare(allow_existing_inspection=True) is False
    assert d.pending_existing_orders == {ORDER}
    assert d.order_no is None and d.bound_order_no is None
    assert d._prepared is False
    with pytest.raises(RuntimeError, match="旧单尚未完成复核"):
        d.ensure_online()
    d.api.go_online.assert_not_called()
    d.api._post.assert_not_called()
    d.api._get.reset_mock()
    d.verify_no_existing_orders()
    assert d.pending_existing_orders == set() and d._prepared is True
    d.api.login.assert_called_once()
    assert d.api._get.call_count == 2
    assert all(c.kwargs["refresh_token"] is False for c in d.api._get.call_args_list)


@pytest.mark.parametrize("reply", [{"code": 10000, "data": {"order_no": ORDER}}, {"code": 500},
                                    {"code": 10000}, {"data": {}}])
def test_driver_pending_unknown_or_active_still_blocks_new_order(pending_driver, reply):
    d = pending_driver
    d.prepare(allow_existing_inspection=True)
    d.api._get.return_value = reply
    with pytest.raises(RuntimeError):
        d.verify_no_existing_orders()
    assert d.pending_existing_orders == {ORDER}
    d.api.go_online.assert_not_called()
    d.api.login.assert_called_once()


def test_main_flow_reaches_readonly_passenger_recovery_with_driver_pending(pending_driver, monkeypatch):
    owner = Scenario()
    owner.settings = {"driver_api": {"enabled": True}}
    owner._driver_parser = Mock(return_value=Mock(parse_args=Mock(return_value=SimpleNamespace())))
    owner._create_driver_flow = Mock(return_value=pending_driver)
    owner._driver_ui_go_online("offline")
    assert owner.resuming_order is False
    assert owner.driver_ui.pending_existing_orders == {ORDER}
    owner._driver_ui_go_online = Mock()  # already executed real prepare
    owner._ui_cleanup_ongoing_order = Mock(side_effect=RuntimeError("reached-passenger-inspection"))
    owner._ios_configure_addresses = Mock()
    with pytest.raises(RuntimeError, match="reached-passenger-inspection"):
        owner._run_order_flow("offline", "submitted", "包車價的士", "银行卡")
    owner._ui_cleanup_ongoing_order.assert_called_once()
    owner._ios_configure_addresses.assert_not_called()
    pending_driver.api.go_online.assert_not_called()


# 以下集成测试保留真实支付方法，只替换原生UI/HTTP边界。


@pytest.mark.parametrize("fault", [None, "other_order", "amount", "profile", "channel", "control", "api_unknown"])
def test_real_postpaid_submit_revalidates_old_order_after_finding_control(postpaid_ui, fault):
    ui, root, button = postpaid_ui
    ui._existing_order_profile = ("meter", "alipay")
    ui._postpaid_amount = payment.payment_amount("5")
    node(root[0], "StaticText", "打錶的士")
    node(root[0], "StaticText", "支付方式：Alipay HK")
    button.id = "stable-confirm-id"
    calls = []

    def find():
        calls.append(1)
        if len(calls) == 1:
            if fault == "other_order":
                root[0][1].set("label", "訂單編號 OTHER")
            elif fault == "amount":
                root[0][2].set("label", "6 HKD")
            elif fault == "profile":
                root[0][-2].set("label", "包車價的士")
            elif fault == "channel":
                next(n for n in root.iter() if n.get("label") == "Alipay HK").set("selected", "false")
            elif fault == "api_unknown":
                ui.driver_ui.query_bound_order_status.return_value = {"resolution": "unknown"}
        if len(calls) > 1 and fault == "control":
            return [Mock(id="different-id", displayed=True, enabled=True)]
        return [button]

    ui.client.return_value.find_elements.side_effect = find
    if fault:
        with pytest.raises(RuntimeError):
            ui._ios_select_postpaid_channel("offline", "alipay")
        button.tap.assert_not_called()
    else:
        ui._ios_select_postpaid_channel("offline", "alipay")
        button.tap.assert_called_once()
        assert len(calls) == 2
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault", [None, "other_order", "amount", "bundle", "button"])
def test_real_alipay_reload_uses_fresh_tree_and_rechecks_all_evidence(postpaid_ui, fault):
    ui, _, button = postpaid_ui
    ui._postpaid_bound_order = ui.passenger_order_no = PAYMENT_ORDER
    ui._postpaid_amount = payment.payment_amount("5")
    full = wallet_page()
    pending = wallet_page()
    pending[0].remove(pending[0][2])  # final check first sees incomplete amount
    loaded = wallet_page()
    if fault == "other_order":
        loaded[0][1].set("label", "Order Number OTHER")
    elif fault == "amount":
        loaded[0][2].set("label", "Order Amount 99 HKD")
    elif fault == "bundle":
        loaded.set("bundleId", "com.example.other")
    elif fault == "button":
        loaded[0][-1].set("y", "110")
    snapshots = iter([xml(full), xml(pending), xml(loaded)])
    ui._ios_get_source_xml.side_effect = lambda: next(snapshots)
    if fault in ("other_order", "amount", "button"):
        with pytest.raises(RuntimeError):
            ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True)
        button.tap.assert_not_called()
    else:
        assert ui._ios_safari_click_by_text("Pay Now", 0, 0, exact=True) is (fault is None)
        if fault is None:
            button.tap.assert_called_once()
        else:
            button.tap.assert_not_called()
    ui.client.click.assert_not_called()


def test_transition_blank_xml_only_waits_without_second_navigation(scenario):
    s = scenario
    s.sources.extend(["", "<broken"])
    s.api._get.return_value = status(paid=1)
    assert s.engine.recover("offline", from_popup=True) == ORDER
    s.button.tap.assert_called_once()
    assert not s.payments


def test_paid_old_order_never_overrides_missing_return_home_evidence(scenario):
    s = scenario
    s.api._get.return_value = status(paid=1)
    s.home.return_value = False
    with pytest.raises(RuntimeError, match="未核验回到首页"):
        s.engine.recover("offline", from_popup=True)
    assert s.owner.completed_order_no is None
    assert s.driver.completion_verification is None
    assert not s.payments


def test_driver_pending_after_passenger_check_blocks_before_address_configuration(pending_driver):
    owner = Scenario()
    pending_driver.prepare(allow_existing_inspection=True)
    pending_driver.api._get.return_value = {"code": 10000, "data": {"order_no": ORDER}}
    owner.driver_ui = pending_driver
    owner._driver_ui_go_online = Mock()
    owner.resuming_order = False
    owner._ui_cleanup_ongoing_order = Mock()
    owner._ios_configure_addresses = Mock()
    with pytest.raises(RuntimeError, match="仍有遗留"):
        owner._run_order_flow("offline", "submitted", "包車價的士", "银行卡")
    owner._ui_cleanup_ongoing_order.assert_called_once()
    owner._ios_configure_addresses.assert_not_called()
    pending_driver.api.go_online.assert_not_called()


def native_list_page(selected="alipay", *, order=ORDER, original=None):
    """失败截图的等效布局（非真机XML）：费用卡片＋三渠道独立行，无原方式字段。"""
    from tests.test_ios_payment_guards import native_fee_card, postpaid_icon_rows

    root = fee_page(order=order)
    native_fee_card(root)
    node(root[0], "StaticText", "打錶的士")
    if original is not None:
        node(root[0], "StaticText", "支付方式：" + original)
    rows = postpaid_icon_rows(root, "Alipay HK" if selected == "alipay" else "信用卡或扣帳卡")
    panel = next(n for n in root[0] if n.tag == "XCUIElementTypeOther" and rows["Alipay HK"][0] in list(n))
    octopus = node(panel, "Other")
    node(octopus, "StaticText", "八達通")
    node(octopus, "Image", name="slm_icon_finish_pay_select" if selected == "octopus" else "slm_main_select_cicle_no_select")
    if selected == "octopus":
        rows["信用卡或扣帳卡"][2].set("name", "slm_main_select_cicle_no_select")
    return root, rows, panel


@pytest.mark.parametrize("selected", ["alipay", "bankcard", "octopus"])
def test_list_selection_never_becomes_original_payment_mode(selected):
    root, _, _ = native_list_page(selected)
    assert recovery.order_profile(root) == ("meter", None)
    channels = recovery.native_channel_list(root)
    assert channels.available == ("alipay", "bankcard", "octopus")
    assert channels.selected == selected
    evidence = payment.postpaid_native_evidence(root, ORDER, "5")
    assert evidence["amount"] == payment.payment_amount("5")


@pytest.mark.parametrize("original,expected", [("現金", "cash"), ("電子支付", "epayment"),
                                               ("Alipay HK", "alipay"), ("信用卡或扣帳卡", "bankcard")])
@pytest.mark.parametrize("selected", ["alipay", "bankcard", "octopus"])
def test_explicit_original_mode_is_independent_of_current_selection(original, expected, selected):
    root, _, _ = native_list_page(selected, original=original)
    assert recovery.order_profile(root) == ("meter", expected)
    assert recovery.native_channel_list(root).selected == selected


@pytest.mark.parametrize("fault", ["double_selected", "none_selected", "hidden_icon", "disabled_icon",
                                   "duplicate_icon", "wrong_row", "explicit_conflict", "duplicate_channel",
                                   "different_panel", "unknown_row", "missing_bank", "hidden_bank",
                                   "conflicting_label", "conflicting_icon", "web", "alert", "wrong_app"])
def test_invalid_native_channel_list_blocks_instead_of_inventing_original_mode(fault):
    root, rows, panel = native_list_page()
    alipay, bank = rows["Alipay HK"], rows["信用卡或扣帳卡"]
    if fault == "double_selected":
        bank[2].set("name", "slm_icon_finish_pay_select")
    elif fault == "none_selected":
        alipay[2].set("name", "slm_main_select_cicle_no_select")
    elif fault == "hidden_icon":
        alipay[2].set("visible", "false")
    elif fault == "disabled_icon":
        alipay[2].set("enabled", "false")
    elif fault == "duplicate_icon":
        alipay[0].append(copy.deepcopy(alipay[2]))
    elif fault == "wrong_row":
        alipay[0].remove(alipay[2])
        bank[0].append(alipay[2])
    elif fault == "explicit_conflict":
        alipay[1].set("selected", "false")
    elif fault == "duplicate_channel":
        panel.append(copy.deepcopy(alipay[0]))
    elif fault == "different_panel":
        panel.remove(bank[0])
        node(root[0], "Other").append(bank[0])
    elif fault == "unknown_row":
        other = node(panel, "Other")
        node(other, "StaticText", "Unknown Pay")
        node(other, "Image", name="slm_main_select_cicle_no_select")
    elif fault == "missing_bank":
        panel.remove(bank[0])
    elif fault == "hidden_bank":
        bank[0].set("visible", "false")
    elif fault == "conflicting_label":
        alipay[1].set("name", "信用卡或扣帳卡")
    elif fault == "conflicting_icon":
        alipay[2].set("label", "slm_main_select_cicle_no_select")
    elif fault == "web":
        panel.tag = "XCUIElementTypeWebView"
    elif fault == "alert":
        node(root, "Alert", "提示")
    else:
        root.set("bundleId", "com.apple.mobilesafari")
    with pytest.raises(RuntimeError):
        recovery.order_profile(root)


@pytest.mark.parametrize("fault", ["unknown_original", "duplicate_original", "conflicting_original", "empty_field"])
def test_malformed_original_field_never_falls_back_to_channel_list(fault):
    root, _, _ = native_list_page()
    if fault == "unknown_original":
        node(root[0], "StaticText", "支付方式：未知")
    elif fault == "empty_field":
        node(root[0], "StaticText", "支付方式：")
    else:
        node(root[0], "StaticText", "支付方式：Alipay HK")
        node(root[0], "StaticText", "支付方式：" + ("Alipay HK" if fault == "duplicate_original" else "現金"))
    with pytest.raises(RuntimeError, match="原支付方式"):
        recovery.order_profile(root)


@pytest.mark.parametrize("flag", [None, False, "true", 1])
def test_list_only_payment_needs_additional_explicit_channel_choice_authorization(scenario, flag):
    s = scenario
    s.page[:] = list(native_list_page()[0])
    if flag is not None:
        s.owner.settings["existing_order_recovery"]["allow_channel_selection"] = flag
    with pytest.raises(RuntimeError, match="allow_channel_selection"):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    assert not list((s.tmp / "ledger").glob("*.json"))
    evidence = s.owner.existing_order_payment_evidence
    assert evidence["original_payment_mode"] is None
    assert evidence["original_payment_source"] == "unavailable"
    assert evidence["selected_channel"] == "alipay"
    assert_isolated(s)


@pytest.mark.parametrize("selected", ["alipay", "bankcard"])
def test_list_only_recovers_explicitly_authorized_channel_without_rewriting_original(scenario, selected):
    s = scenario
    s.page[:] = list(native_list_page(selected)[0])
    s.owner.settings["existing_order_recovery"]["allow_channel_selection"] = True
    s.api._get.side_effect = [status(), status(), status(paid=1)]
    assert s.engine.recover("offline", from_popup=True) == ORDER
    context, channel = s.payments[0]
    assert channel == "alipay"  # 来自按单授权，不是selected或本次用例PAYMENT。
    assert context._existing_order_profile == ("meter", None)
    assert context._existing_order_authorized_channel == "alipay"
    assert context._existing_order_available_channels == ("alipay", "bankcard", "octopus")
    assert s.owner.existing_order_payment_evidence["selected_channel"] == selected
    assert s.owner.existing_order_payment_evidence["original_payment_mode"] is None
    assert_isolated(s)


@pytest.mark.parametrize("key,value", [("order_no", "OTHER"), ("car_type", "charter"), ("amount", "99"),
                                      ("amount", None), ("allow_payment", False), ("no_pending_payment", False),
                                      ("payment", None), ("payment", "octopus"), ("payment", "bankcard")])
def test_list_choice_permission_does_not_bypass_same_order_authorization(scenario, key, value):
    s = scenario
    s.page[:] = list(native_list_page()[0])
    policy = s.owner.settings["existing_order_recovery"]
    policy["allow_channel_selection"] = True
    policy[key] = value
    with pytest.raises(RuntimeError):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    assert not list((s.tmp / "ledger").glob("*.json"))


@pytest.mark.parametrize("original", ["現金", "信用卡或扣帳卡"])
def test_list_permission_cannot_override_known_incompatible_original(scenario, original):
    s = scenario
    s.page[:] = list(native_list_page(original=original)[0])
    s.owner.settings["existing_order_recovery"]["allow_channel_selection"] = True
    with pytest.raises(RuntimeError, match="原支付方式不符"):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments


def test_list_permission_does_not_auto_switch_from_octopus(scenario):
    s = scenario
    s.page[:] = list(native_list_page("octopus")[0])
    s.owner.settings["existing_order_recovery"]["allow_channel_selection"] = True
    with pytest.raises(RuntimeError, match="不支持自动恢复"):
        s.engine.recover("offline", from_popup=True)
    assert s.owner.existing_order_payment_evidence["selected_channel"] == "octopus"
    assert not s.payments


@pytest.mark.parametrize("fault", ["other_order", "amount", "original_appears", "available_changes", "conflicting_icons"])
def test_list_recovery_rechecks_identity_and_channel_evidence_before_claim(scenario, fault):
    s = scenario
    root, _, _ = native_list_page()
    changed, rows, panel = native_list_page()
    if fault == "other_order":
        changed[0][1].set("label", "訂單編號 OTHER")
    elif fault == "amount":
        next(n for n in changed.iter() if n.get("label") == "確認支付5HKD").set("label", "確認支付99HKD")
    elif fault == "original_appears":
        node(changed[0], "StaticText", "支付方式：現金")
    elif fault == "available_changes":
        panel.remove(panel[-1])  # 八达通被移除，列表集合改变。
    else:
        rows["信用卡或扣帳卡"][2].set("name", "slm_icon_finish_pay_select")
    s.page[:] = list(changed)
    s.sources.append(xml(root))
    s.owner.settings["existing_order_recovery"]["allow_channel_selection"] = True
    with pytest.raises(RuntimeError):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    assert not list((s.tmp / "ledger").glob("*.json"))


@pytest.mark.parametrize("original,mode", [(None, None), ("Alipay HK", "alipay"), ("電子支付", "epayment")])
@pytest.mark.parametrize("selected", ["alipay", "bankcard"])
def test_real_native_list_switch_preserves_original_fact_and_submits_once(postpaid_ui, selected, original, mode):
    ui, root, confirm = postpaid_ui
    current, rows, _ = native_list_page(selected, order=PAYMENT_ORDER, original=original)
    root[:] = list(current)
    ui._existing_order_profile = ("meter", mode)
    ui._existing_order_authorized_channel = "alipay"
    ui._existing_order_available_channels = ("alipay", "bankcard", "octopus")
    confirm.id = "confirmed-button"
    channel = Mock(displayed=True, enabled=True)

    def select():
        rows["Alipay HK"][2].set("name", "slm_icon_finish_pay_select")
        rows["信用卡或扣帳卡"][2].set("name", "slm_main_select_cicle_no_select")

    channel.tap.side_effect = select
    ui.client.return_value.find_elements.side_effect = ([[channel]] if selected == "bankcard" else []) + [[confirm], [confirm]]
    ui._ios_select_postpaid_channel("offline", "alipay")
    assert channel.tap.call_count == (1 if selected == "bankcard" else 0)
    confirm.tap.assert_called_once()
    assert ui._existing_order_profile == ("meter", mode)
    assert recovery.native_channel_list(root).selected == "alipay"
    with pytest.raises(RuntimeError, match="只允许查询"):
        ui._ios_select_postpaid_channel("offline", "alipay")
    confirm.tap.assert_called_once()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault", ["no_authorization", "wrong_authorization", "wrong_list", "octopus", "double_selected"])
def test_real_native_list_payment_never_uses_selected_value_as_authorization(postpaid_ui, fault):
    ui, root, confirm = postpaid_ui
    current, rows, _ = native_list_page("octopus" if fault == "octopus" else "alipay", order=PAYMENT_ORDER)
    root[:] = list(current)
    ui._existing_order_profile = ("meter", None)
    if fault != "no_authorization":
        ui._existing_order_authorized_channel = "bankcard" if fault == "wrong_authorization" else "alipay"
        ui._existing_order_available_channels = ("alipay",) if fault == "wrong_list" else ("alipay", "bankcard", "octopus")
    if fault == "double_selected":
        rows["信用卡或扣帳卡"][2].set("name", "slm_icon_finish_pay_select")
    with pytest.raises(RuntimeError):
        ui._ios_select_postpaid_channel("offline", "alipay")
    confirm.tap.assert_not_called()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("original,mode", [(None, None), ("Alipay HK", "alipay"), ("電子支付", "epayment")])
@pytest.mark.parametrize("fault", ["original", "selected", "available", "octopus_double"])
def test_real_native_list_final_recheck_rejects_changes_after_live_lookup(postpaid_ui, fault, original, mode):
    ui, root, confirm = postpaid_ui
    current, rows, panel = native_list_page(order=PAYMENT_ORDER, original=original)
    root[:] = list(current)
    ui._existing_order_profile = ("meter", mode)
    ui._existing_order_authorized_channel = "alipay"
    ui._existing_order_available_channels = ("alipay", "bankcard", "octopus")
    confirm.id = "confirm-id"

    def find():
        if fault == "original":
            node(root[0], "StaticText", "支付方式：現金")
        elif fault == "selected":
            rows["Alipay HK"][2].set("name", "slm_main_select_cicle_no_select")
            rows["信用卡或扣帳卡"][2].set("name", "slm_icon_finish_pay_select")
        elif fault == "available":
            panel.remove(panel[-1])
        else:
            panel[-1][-1].set("name", "slm_icon_finish_pay_select")
        return [confirm]

    ui.client.return_value.find_elements.side_effect = find
    with pytest.raises(RuntimeError):
        ui._ios_select_postpaid_channel("offline", "alipay")
    confirm.tap.assert_not_called()
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault", ["label_name", "label_value", "name_only", "key_label", "value_label", "value_value"])
def test_original_field_attribute_conflict_is_not_unknown_authorizable_mode(scenario, fault):
    s = scenario
    root, _, _ = native_list_page()
    if fault == "label_name":
        node(root[0], "StaticText", "支付方式：現金", name="支付方式：Alipay HK")
    elif fault == "label_value":
        node(root[0], "StaticText", "支付方式：Alipay HK", value="支付方式：現金")
    elif fault == "name_only":
        node(root[0], "StaticText", "其他文案", name="支付方式：現金")
    else:
        row = node(root[0], "Other")
        key = node(row, "StaticText", "支付方式")
        value = node(row, "StaticText", "Alipay HK")
        if fault == "key_label":
            key.set("name", "其他标题")
        elif fault == "value_label":
            value.set("name", "現金")
        else:
            value.set("value", "現金")
    s.page[:] = list(root)
    s.owner.settings["existing_order_recovery"]["allow_channel_selection"] = True
    with pytest.raises(RuntimeError, match="原支付方式"):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    assert not list((s.tmp / "ledger").glob("*.json"))


def test_standalone_original_key_value_row_does_not_capture_option_list():
    root, _, _ = native_list_page("bankcard")
    row = node(root[0], "Other")
    node(row, "StaticText", "支付方式")
    node(row, "StaticText", "Alipay HK", name="Alipay HK", value="Alipay HK")
    # 原字段值与选项列表中的同名标签必须独立，不能当作重复渠道。
    assert recovery.order_profile(root) == ("meter", "alipay")


@pytest.mark.parametrize("original", ["Alipay HK", "電子支付"])
def test_known_original_mode_still_rejects_double_selected_octopus_before_claim(scenario, original):
    s = scenario
    root, _, panel = native_list_page(original=original)
    panel[-1][-1].set("name", "slm_icon_finish_pay_select")
    s.page[:] = list(root)
    with pytest.raises(RuntimeError):
        s.engine.recover("offline", from_popup=True)
    assert not s.payments
    assert not list((s.tmp / "ledger").glob("*.json"))
