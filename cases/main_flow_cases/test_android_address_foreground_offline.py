"""地址选择前台保护回归；真机检查仅选起点，不提交订单或付款。"""

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_base import AndroidUIBase
from passenger_android_core.JRYG_android_passenger import AndroidPassengerMixin


class AddressSubject(AndroidPassengerMixin, AndroidUIBase):
    pass


def subject_for(package=E.PASSENGER_BUNDLE_ID, *, search_exists=False):
    subject = AddressSubject()
    subject.android_settings = {"packages": {"passenger_hk": E.PASSENGER_BUNDLE_ID}}
    subject.client = Mock(return_value=SimpleNamespace(exists=search_exists))
    subject.client.driver = SimpleNamespace(current_package=package)
    return subject


def test_foreground_accepts_configured_passenger():
    subject = subject_for("example.passenger")
    subject.android_settings["packages"]["passenger_hk"] = "example.passenger"
    subject._assert_passenger_foreground()
    subject.client.assert_not_called()


@pytest.mark.parametrize("package", ["com.tencent.mm", "com.sunlightmobility.driver", "android", ""])
def test_other_foreground_stops_before_address_query(package):
    subject = subject_for(package)
    with pytest.raises(RuntimeError) as error:
        subject._address_search_closed()
    assert f"当前包={package}" in str(error.value)
    assert f"预期包={E.PASSENGER_BUNDLE_ID}" in str(error.value)
    subject.client.assert_not_called()
    subject.client.app_activate.assert_not_called()


@pytest.mark.parametrize("search_exists", [True, False])
def test_search_disappearance_requires_passenger_foreground(search_exists):
    subject = subject_for(search_exists=search_exists)
    assert subject._address_search_closed() is (not search_exists)
    subject.client.assert_called_once_with(resourceId=E.PASSENGER_BUNDLE_ID + ":id/et_search")
    subject.client.app_activate.assert_not_called()


def test_foreground_change_during_search_query_stops():
    subject = subject_for()

    def switched(**kwargs):
        subject.client.driver.current_package = "com.tencent.mm"
        return SimpleNamespace(exists=False)

    subject.client.side_effect = switched
    with pytest.raises(RuntimeError, match="当前包=com.tencent.mm"):
        subject._address_search_closed()
    subject.client.app_activate.assert_not_called()


@pytest.mark.skipif(os.environ.get("HK_ANDROID_ADDRESS_SMOKE") != "1", reason="仅显式开启时连接真机")
def test_real_origin_selection_without_order():
    AddressSubject.setup_class()
    subject = AddressSubject()
    try:
        page = subject.prepare_passenger_app("address_foreground_smoke")
        assert page == "home", f"起点检查要求首页，当前页面={page}；未提交订单"
        subject._search_address(
            ["tv_start_address"], ["起點", "您從哪"], E.DEFAULT_START_ADDRESS,
            subject.order_settings["order_validation"]["start_names"],
        )
        subject._assert_passenger_foreground()
    finally:
        AddressSubject.teardown_class()
