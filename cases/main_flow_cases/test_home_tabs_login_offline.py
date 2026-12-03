"""首页按真实底部三Tab识别，拒绝地址猜测与取消详情误判。"""

from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest

from cases.main_flow_cases.home_tab_fixture import PREFIX, home_native
from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import normalized_tree
from passenger_android_core.main_flow.order import AndroidOrderBase


DIAGNOSTICS = Path(__file__).resolve().parents[2] / "report/diagnostics"


def normalize(root):
    return normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID)


def find(root, resource):
    return next(node for node in root.iter() if node.get("resource-id") == PREFIX + resource)


@pytest.mark.parametrize("addresses", [False, True])
def test_three_real_tabs_define_home_with_or_without_addresses(addresses):
    root = home_native()
    if addresses:
        for resource in ("tv_start_address", "tv_destination"):
            ET.SubElement(root, "android.widget.TextView", {
                "resource-id": PREFIX + resource, "text": "地址", "bounds": "[0,0][400,100]",
                "displayed": "true", "enabled": "true",
            })
    subject = AndroidOrderBase()
    assert subject._is_passenger_home(root)
    assert subject._is_passenger_home(normalize(root))
    assert subject._login_classify(root, E.PASSENGER_BUNDLE_ID) == "home"


@pytest.mark.parametrize("change", [
    "missing_tab", "extra_tab", "duplicate_bar", "hidden_bar", "hidden_parent", "hidden_tab",
    "disabled_tab", "not_clickable", "wrong_middle", "wrong_right", "duplicate_label",
    "missing_animation", "mine_style", "wrong_package", "out_of_bar", "overlap", "top_bar",
])
def test_partial_or_non_home_tab_style_never_counts_as_home(change):
    root = home_native()
    bar = find(root, "home_tab_bar")
    if change == "missing_tab":
        bar.remove(bar[1])
    elif change == "extra_tab":
        bar.append(deepcopy(bar[1]))
    elif change == "duplicate_bar":
        root[0].append(deepcopy(bar))
    elif change == "hidden_bar":
        bar.set("displayed", "false")
    elif change == "hidden_parent":
        root[0].set("displayed", "false")
    elif change == "hidden_tab":
        bar[1].set("displayed", "false")
    elif change == "disabled_tab":
        bar[1].set("enabled", "false")
    elif change == "not_clickable":
        bar[1].set("clickable", "false")
    elif change == "wrong_middle":
        find(bar[1], "txt_name").set("text", "我的")
    elif change == "wrong_right":
        find(bar[2], "txt_name").set("text", "其他")
    elif change == "duplicate_label":
        bar[1].append(deepcopy(find(bar[1], "txt_name")))
    elif change == "missing_animation":
        bar[0].remove(find(bar[0], "lottie_view_home"))
    elif change == "mine_style":
        animation = find(bar[0], "lottie_view_home")
        animation.set("resource-id", PREFIX + "txt_name")
        animation.set("text", "首頁")
    elif change == "wrong_package":
        bar.set("resource-id", "com.sunlightmobility.driver:id/home_tab_bar")
    elif change == "out_of_bar":
        bar[2].set("bounds", "[1200,2500][1600,2700]")
    elif change == "overlap":
        bar[2].set("bounds", "[400,2500][800,2700]")
    else:
        bar.set("bounds", "[0,0][1200,200]")
    subject = AndroidOrderBase()
    assert not subject._is_passenger_home(root)
    assert not subject._is_passenger_home(normalize(root))
    assert subject._login_classify(root, E.PASSENGER_BUNDLE_ID) != "home"


def test_addresses_and_isolated_home_mine_labels_are_not_home():
    root = ET.Element("hierarchy")
    for resource, text in (("tv_start_address", "起點"), ("tv_destination", "終點"),
                           ("txt_name", "首頁"), ("txt_name", "我的")):
        ET.SubElement(root, "android.widget.TextView", {
            "resource-id": PREFIX + resource, "text": text, "displayed": "true",
            "enabled": "true", "bounds": "[0,0][400,100]",
        })
    subject = AndroidOrderBase()
    assert not subject._is_passenger_home(root)
    assert subject._login_classify(root, E.PASSENGER_BUNDLE_ID) != "home"


@pytest.mark.parametrize("filename,is_home", [
    ("1796210389752055000_0.xml", True), ("1796113549111355000_0.xml", True),
    ("1796212240714256000_0.xml", True), ("1795603933162766000_0.xml", False),
    ("1795434964067100000_0.xml", False), ("1796264887077099000_0.xml", False),
])
def test_saved_real_page_evidence(filename, is_home):
    path = DIAGNOSTICS / filename
    if not path.exists():
        pytest.skip("本机原始诊断XML不入库，结构fixture另行覆盖")
    root = ET.fromstring(path.read_text())
    subject = AndroidOrderBase()
    assert subject._is_passenger_home(root) is is_home
    assert subject._is_passenger_home(normalize(root)) is is_home
    assert (subject._login_classify(root, E.PASSENGER_BUNDLE_ID) == "home") is is_home


def cancelled_native():
    root = ET.Element("hierarchy")
    for resource, text in (("tv_status_name", "訂單已取消"), ("tv_order_no", "訂單編號 26C4L49WECQ2"),
                           ("iv_arrow_back", ""), ("tv_start_address", "蟹洞")):
        ET.SubElement(root, "android.widget.TextView", {
            "resource-id": PREFIX + resource, "text": text, "bounds": "[0,0][400,100]",
            "displayed": "true", "enabled": "true", "clickable": "true",
        })
    return root


def login_subject(root, monkeypatch):
    from passenger_android_core import JRYG_android_login

    monkeypatch.setattr(JRYG_android_login.time, "sleep", lambda seconds: None)
    subject = AndroidOrderBase()
    subject.android_settings = {"packages": {"passenger_hk": E.PASSENGER_BUNDLE_ID}, "login": {}}
    subject.client = Mock()
    subject._android_login_driver = subject.client.driver
    state = {"root": root}
    subject._login_snapshot = lambda: (subject._login_classify(state["root"], E.PASSENGER_BUNDLE_ID), state["root"])
    button = Mock()
    subject._login_native = Mock(return_value=button)
    subject._android_pay = Mock()
    subject._driver_api_grab_and_flow = Mock()
    return subject, state, button


def test_cancelled_detail_returns_once_then_verifies_three_tabs(monkeypatch):
    subject, state, button = login_subject(cancelled_native(), monkeypatch)
    assert subject._login_classify(state["root"], E.PASSENGER_BUNDLE_ID) == "terminal_cancelled"
    button.click.side_effect = lambda: state.update(root=home_native())
    result = subject.login_passenger(launch=False, target="home")
    assert result.verified and result.page == "home"
    button.click.assert_called_once()
    assert subject._login_native.call_args.args[1].get("resource-id") == PREFIX + "iv_arrow_back"
    subject._android_pay.assert_not_called()
    subject._driver_api_grab_and_flow.assert_not_called()


def test_cancelled_back_with_uncertain_result_is_not_repeated(monkeypatch):
    subject, _, button = login_subject(cancelled_native(), monkeypatch)
    with pytest.raises(RuntimeError, match="单次返回未确认"):
        subject.login_passenger(launch=False, target="home")
    button.click.assert_called_once()
    subject._android_pay.assert_not_called()


@pytest.mark.parametrize("flag", ["_call_submission_started", "_prepayment_submission_started"])
def test_current_submitted_cancelled_order_cannot_be_dismissed_as_old(flag, monkeypatch):
    subject, _, button = login_subject(cancelled_native(), monkeypatch)
    setattr(subject, flag, True)
    with pytest.raises(RuntimeError, match="本次提交或退款"):
        subject.login_passenger(launch=False, target="home")
    button.click.assert_not_called()
    subject._android_pay.assert_not_called()


def test_refund_unconfirmed_still_blocks_navigation(monkeypatch):
    root = cancelled_native()
    find(root, "tv_start_address").set("text", "未能查閱到付款記錄")
    subject, _, button = login_subject(root, monkeypatch)
    with pytest.raises(RuntimeError, match="付款记录或退款结果待核对"):
        subject.login_passenger(launch=False, target="home")
    button.click.assert_not_called()
    subject._android_pay.assert_not_called()


@pytest.mark.parametrize("resource", ["tv_status_name", "tv_order_no", "iv_arrow_back"])
def test_incomplete_cancelled_detail_not_classified_for_auto_back(resource):
    root = cancelled_native()
    root.remove(find(root, resource))
    assert AndroidOrderBase()._login_classify(root, E.PASSENGER_BUNDLE_ID) not in ("home", "terminal_cancelled")


def test_duplicate_cancelled_order_label_not_classified_for_auto_back():
    root = cancelled_native()
    root.append(deepcopy(find(root, "tv_order_no")))
    assert AndroidOrderBase()._login_classify(root, E.PASSENGER_BUNDLE_ID) != "terminal_cancelled"
