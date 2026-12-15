"""真实WDA详情XML回归；fixture仅脱敏，不构造等效层级，不连接设备或网络。"""
import copy
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from ui_framework import JRYG_existing_order as recovery
from ui_framework.JRYG_ios_payment import payment_node_available, postpaid_native_evidence
from tests.test_existing_order_recovery import (
    ORDER, PAYMENT_ORDER, offline, scenario, postpaid_ui, status, xml,
)

FIXTURES = Path(__file__).parent / "fixtures" / "existing_order_device"


@pytest.fixture(params=[0, 1])
def device_root(request):
    return ET.parse(FIXTURES / f"detail_{request.param}.xml").getroot()


def badge_nodes(root):
    parents = {child: parent for parent in root.iter() for child in parent}
    badge = next(n for n in root.iter("XCUIElementTypeStaticText") if n.get("label") == "打錶的士")
    inner = parents[badge]
    outer = parents[inner]
    card = parents[outer]
    return badge, inner, outer, card, parents


def replace_order(root, order_no):
    for n in root.iter():
        for key in ("label", "name", "value"):
            if n.get(key) == "訂單編號 " + ORDER:
                n.set(key, "訂單編號 " + order_no)


def test_real_xml_parses_readonly_badge_without_widening_clickable_nodes(device_root):
    root = device_root
    before = xml(root)
    badge, inner, outer, _, parents = badge_nodes(root)
    assert all(n.get("visible") == "false" for n in (badge, inner, outer))
    assert recovery.order_identity(root) == ORDER
    assert recovery.order_profile(root) == ("meter", None)
    channels = recovery.native_channel_list(root)
    assert channels.available == ("alipay", "bankcard", "octopus")
    assert channels.selected == "alipay"
    assert postpaid_native_evidence(root, ORDER, "5")["amount"] == 5
    assert all(not payment_node_available(n, parents) for n in (badge, inner, outer))
    assert all(n not in recovery.native_nodes(root)[0] for n in (badge, inner, outer))
    assert xml(root) == before  # 不改visible、更不伪造车型节点


@pytest.mark.parametrize("fault", [
    "duplicate_same_badge", "duplicate_other_car", "disabled_badge", "disabled_inner", "disabled_outer",
    "hidden_card", "disabled_card", "hidden_ancestor", "extra_wrapper", "wrong_mask", "missing_order",
    "other_card_order", "duplicate_order", "label_conflict", "value_conflict", "order_attribute_conflict",
    "outer_bounds_mismatch", "badge_overflow", "giant_badge", "card_offscreen", "missing_bounds",
    "status_hidden", "status_changed", "web_ancestor", "alert", "wrong_bundle", "extra_control",
])
def test_real_badge_exception_requires_all_structural_evidence(device_root, fault):
    root = device_root
    badge, inner, outer, card, parents = badge_nodes(root)
    reference = next(n for n in root.iter() if n.get("label", "").startswith("訂單編號 "))
    if fault in ("duplicate_same_badge", "duplicate_other_car"):
        duplicate = copy.deepcopy(outer)
        if fault == "duplicate_other_car":
            for n in duplicate.iter("XCUIElementTypeStaticText"):
                for key in ("label", "name", "value"):
                    n.set(key, "包車價的士")
        card.append(duplicate)
    elif fault.startswith("disabled_"):
        {"disabled_badge": badge, "disabled_inner": inner, "disabled_outer": outer,
         "disabled_card": card}[fault].set("enabled", "false")
    elif fault == "hidden_card":
        card.set("visible", "false")
    elif fault == "hidden_ancestor":
        parents[card].set("visible", "false")
    elif fault == "extra_wrapper":
        wrapper = ET.Element("XCUIElementTypeOther", dict(inner.attrib))
        inner.remove(badge)
        inner.append(wrapper)
        wrapper.append(badge)
    elif fault == "wrong_mask":
        next(n for n in root.iter() if n.get("name") == "slm_icon_order_service_top_masker").set("name", "unrelated")
    elif fault == "missing_order":
        parents[reference].remove(reference)
    elif fault == "other_card_order":
        parents[reference].remove(reference)
        parents[card].append(reference)
    elif fault == "duplicate_order":
        parents[reference].append(copy.deepcopy(reference))
    elif fault in ("label_conflict", "value_conflict"):
        badge.set("name" if fault == "label_conflict" else "value", "包車價的士")
    elif fault == "order_attribute_conflict":
        reference.set("value", "訂單編號 OTHER")
    elif fault == "outer_bounds_mismatch":
        outer.set("x", "30")
    elif fault == "badge_overflow":
        badge.set("y", str(float(badge.get("y")) - 1))  # 超出已观测的1px溢出
    elif fault == "giant_badge":
        inner.set("width", "300")
        outer.set("width", "300")
    elif fault == "card_offscreen":
        root.set("height", "300")
    elif fault == "missing_bounds":
        badge.attrib.pop("width")
    elif fault == "status_hidden":
        card[0].set("visible", "false")
    elif fault == "status_changed":
        for key in ("label", "name", "value"):
            card[0].set(key, "行程中")
    elif fault == "web_ancestor":
        parents[card].tag = "XCUIElementTypeWebView"
    elif fault == "alert":
        ET.SubElement(root, "XCUIElementTypeAlert", visible="true", enabled="true")
    elif fault == "wrong_bundle":
        root.set("bundleId", "com.apple.mobilesafari")
    else:
        ET.SubElement(inner, "XCUIElementTypeButton", label="付款", visible="false", enabled="true")
    with pytest.raises(RuntimeError):
        recovery.order_profile(root)
    assert not payment_node_available(badge, {c: p for p in root.iter() for c in p})


def test_real_recovery_reaches_authorization_instead_of_vehicle_parse_failure(device_root, scenario):
    s = scenario
    s.sources.clear()
    s.owner._ios_get_source_xml = lambda: xml(device_root)
    with pytest.raises(RuntimeError, match="allow_channel_selection"):
        s.engine.recover("offline", from_popup=False)
    assert s.owner.existing_order_payment_evidence["car_type"] == "meter"
    assert s.owner.existing_order_payment_evidence["original_payment_mode"] is None
    assert s.owner.existing_order_payment_evidence["selected_channel"] == "alipay"
    assert not s.payments
    assert not list((s.tmp / "ledger").glob("*.json"))
    folder = Path(s.owner.existing_order_diagnostics)
    evidence = json.loads((folder / "failure.json").read_text())
    assert evidence["error_type"] == "ExistingOrderRecoveryError"
    assert "allow_channel_selection" in evidence["reason"]
    assert (folder / evidence["source_files"][-1]).read_text() == xml(device_root)


def test_real_xml_recovery_keeps_old_and_new_channels_isolated(device_root, scenario):
    s = scenario
    s.sources.clear()
    s.owner._ios_get_source_xml = lambda: xml(device_root)
    s.owner.new_order_attempted = False
    s.owner.settings["existing_order_recovery"]["allow_channel_selection"] = True
    s.api._get.side_effect = [status(), status(), status(paid=1)]
    assert s.engine.recover("offline", from_popup=False) == ORDER
    context, channel = s.payments[0]
    assert channel == "alipay"
    assert context._existing_order_profile == ("meter", None)
    assert s.owner.PAYMENT == "bankcard" and s.owner.CAR_TYPE == "charter"
    assert s.owner.completed_order_no is None
    assert s.driver.order_no is None and s.driver.completion_verification is None


def test_real_submit_method_accepts_readonly_badge_and_rechecks_same_order(device_root, postpaid_ui):
    ui, _, button = postpaid_ui
    replace_order(device_root, PAYMENT_ORDER)
    ui._ios_get_source_xml.side_effect = lambda: xml(device_root)
    ui._existing_order_profile = ("meter", None)
    ui._existing_order_authorized_channel = "alipay"
    ui._existing_order_available_channels = ("alipay", "bankcard", "octopus")
    button.id = "stable-confirm"
    ui._ios_select_postpaid_channel("offline", "alipay")
    button.tap.assert_called_once()  # 仅mock确认按钮，车型从不成为点击目标
    assert ui.client.call_count == 2
    ui.client.click.assert_not_called()


@pytest.mark.parametrize("fault", ["vehicle_changes", "same_badge_duplicate", "hidden_card", "new_order"])
def test_real_submit_rechecks_badge_after_live_control_lookup(device_root, postpaid_ui, fault):
    ui, _, button = postpaid_ui
    replace_order(device_root, PAYMENT_ORDER)
    ui._ios_get_source_xml.side_effect = lambda: xml(device_root)
    ui._existing_order_profile = ("meter", None)
    ui._existing_order_authorized_channel = "alipay"
    ui._existing_order_available_channels = ("alipay", "bankcard", "octopus")
    button.id = "stable-confirm"

    def find():
        badge, _, outer, card, _ = badge_nodes(device_root)
        if fault == "vehicle_changes":
            for key in ("label", "name", "value"):
                badge.set(key, "包車價的士")
        elif fault == "same_badge_duplicate":
            card.append(copy.deepcopy(outer))
        elif fault == "hidden_card":
            card.set("visible", "false")
        else:
            for n in device_root.iter():
                for key in ("label", "name", "value"):
                    if n.get(key) == "訂單編號 " + PAYMENT_ORDER:
                        n.set(key, "訂單編號 OTHER")
        return [button]

    ui.client.return_value.find_elements.side_effect = find
    with pytest.raises(RuntimeError):
        ui._ios_select_postpaid_channel("offline", "alipay")
    button.tap.assert_not_called()
    ui.client.click.assert_not_called()


def test_parse_failure_saves_exact_input_not_a_later_page(device_root, scenario):
    s = scenario
    badge, _, _, _, _ = badge_nodes(device_root)
    badge.set("value", "包車價的士")
    source = xml(device_root)
    reads = []

    def read():
        reads.append(1)
        if len(reads) > 1:
            raise AssertionError("留存不应重新读取已变化的XML")
        return source

    s.owner._ios_get_source_xml = read
    with pytest.raises(RuntimeError, match="车型字段属性冲突"):
        s.engine.recover("offline", from_popup=False)
    folder = Path(s.owner.existing_order_diagnostics)
    metadata = json.loads((folder / "failure.json").read_text())
    assert (folder / metadata["source_files"][0]).read_text() == source
    assert len(reads) == 1
    s.owner.client.screenshot.assert_called_once()
    assert not s.payments


def test_screenshot_failure_does_not_hide_original_error(device_root, scenario):
    s = scenario
    s.owner._ios_get_source_xml = lambda: xml(device_root)
    s.owner.client.screenshot.side_effect = OSError("device disconnected")
    with pytest.raises(RuntimeError, match="allow_channel_selection"):
        s.engine.recover("offline", from_popup=False)
    metadata = json.loads((Path(s.owner.existing_order_diagnostics) / "failure.json").read_text())
    assert metadata["screenshot_saved"] is False and metadata["screenshot_error"] == "OSError"
    assert not s.payments


def test_evidence_disk_failure_never_replaces_recovery_error(device_root, scenario, monkeypatch):
    s = scenario
    s.owner._ios_get_source_xml = lambda: xml(device_root)

    def deny(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "mkdir", deny)
    with pytest.raises(RuntimeError, match="allow_channel_selection"):
        s.engine.recover("offline", from_popup=False)
    assert not s.payments
