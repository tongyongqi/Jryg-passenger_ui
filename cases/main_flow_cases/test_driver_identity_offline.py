"""完整车牌与目标司机身份回归，不连接设备或操作订单。"""

from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import normalized_tree
from passenger_android_core.main_flow.order import AndroidOrderBase, read_android_passenger_car_numbers


PREFIX = E.PASSENGER_BUNDLE_ID + ":id/"


def node(parent, resource, text, *, visible=True):
    return ET.SubElement(parent, "android.widget.TextView", {
        "class": "android.widget.TextView", "package": E.PASSENGER_BUNDLE_ID,
        "resource-id": PREFIX + resource, "text": text, "bounds": "[0,0][400,100]",
        "displayed": str(visible).lower(), "enabled": "true",
    })


def driver_page(area="J", number="K3652", name="A師傅"):
    root = ET.Element("hierarchy")
    node(root, "tv_status_name", "包車價的士司機正在趕來接您")
    row = ET.SubElement(root, "android.widget.LinearLayout", displayed="true")
    if area is not None:
        node(row, "tv_car_area", area)
    node(row, "tv_car_number", number)
    node(row, "tv_driver_name", name)
    return root, row


def subject_for(root):
    subject = AndroidOrderBase()
    subject.android_settings = {
        "packages": {"passenger_hk": E.PASSENGER_BUNDLE_ID},
        "driver": {"mobile": "00000000", "use_ui": False},
        "order_validation": {
            "expected_driver_phone": "00000000", "expected_driver_car_number": "JK3652",
            "expected_driver_name": "A師傅",
        },
    }
    source = ET.tostring(normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID), encoding="unicode")
    subject.client = Mock()
    subject.client.driver.current_package = E.PASSENGER_BUNDLE_ID
    subject.client.source.return_value = source
    subject._wait = lambda predicate, message, **kwargs: predicate()
    return subject


@pytest.mark.parametrize("area, number, expected", [
    ("J", "K3652", "JK3652"),
    ("T", "U7679", "TU7679"),
    ("A", "1234", "A1234"),
    (None, "JK3652", "JK3652"),
    (None, "K3652", "K3652"),
    ("j", "k 3652", "JK3652"),
])
def test_native_and_normalized_tree_read_complete_plate(area, number, expected):
    root, _ = driver_page(area, number)
    assert read_android_passenger_car_numbers(root) == {expected}
    normalized = normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID)
    assert read_android_passenger_car_numbers(normalized) == {expected}


@pytest.mark.parametrize("area, number", [("JJ", "K3652"), ("", "K3652"), ("J", "K36521"), ("J", "K3652!"), (None, "3652")])
def test_invalid_plate_never_uses_suffix_fallback(area, number):
    root, _ = driver_page(area, number)
    with pytest.raises(RuntimeError, match="车牌"):
        read_android_passenger_car_numbers(root)


def test_duplicate_prefix_stops_even_if_text_is_identical():
    root, row = driver_page()
    node(row, "tv_car_area", "J")
    with pytest.raises(RuntimeError, match="前缀不唯一"):
        read_android_passenger_car_numbers(root)


def test_duplicate_plate_numbers_stop():
    root, _ = driver_page()
    node(root, "tv_car_number", "K3652")
    with pytest.raises(RuntimeError, match="号码控件不唯一"):
        read_android_passenger_car_numbers(root)


def test_unrelated_area_or_hidden_prefix_is_not_used():
    root, row = driver_page(None, "K3652")
    other_row = ET.SubElement(root, "android.widget.LinearLayout", displayed="true")
    node(other_row, "tv_car_area", "J")
    node(row, "tv_car_area", "J", visible=False)
    assert read_android_passenger_car_numbers(root) == {"K3652"}


@pytest.mark.parametrize("area, name, expected_match", [("J", "A師傅", True), ("T", "A師傅", False), ("J", "T師傅", False)])
def test_driver_match_requires_complete_plate_and_name(monkeypatch, area, name, expected_match):
    monkeypatch.delenv("HK_DRIVER_UI_MOBILE", raising=False)
    root, _ = driver_page(area, "K3652", name)
    subject = subject_for(root)
    identity = subject._passenger_assigned_driver(allow_cached=False)
    assert identity["car_number"] == area + "K3652"
    assert identity["driver_name"] == name
    assert subject._assigned_driver_matches("identity") is expected_match
    subject.client.assert_not_called()
    subject.client.app_activate.assert_not_called()


def test_native_driver_name_has_priority_over_unrelated_page_text():
    root, _ = driver_page()
    node(root, "tv_other_text", "T師傅")
    identity = subject_for(root)._passenger_assigned_driver(allow_cached=False)
    assert identity["driver_name"] == "A師傅"


def test_ambiguous_plate_does_not_return_cached_identity():
    root, row = driver_page()
    node(row, "tv_car_area", "T")
    subject = subject_for(root)
    subject._cached_assigned_driver = {"car_number": "JK3652", "driver_name": "A師傅"}
    with pytest.raises(RuntimeError, match="前缀不唯一"):
        subject._passenger_assigned_driver()
