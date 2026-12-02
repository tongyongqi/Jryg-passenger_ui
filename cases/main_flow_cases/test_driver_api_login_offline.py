"""司机认证及付款前预检回归，默认不连接网络或设备。"""

import json
import os
from unittest.mock import Mock, call

import pytest
import requests

from passenger_android_core.driver_api import JRYG_driver_api_flow as driver_module
from passenger_android_core.driver_api.JRYG_driver_api_flow import (
    AREA_CODE, DriverApiFlow, PATH_SEND_CODE, PATH_SMS_CODE_LOGIN,
)
from passenger_android_core.main_flow.order_flow import TestOrderBase as OrderBase


MOBILE = "00000000"
CODE = "000000"
TOKEN = "access-token.unit-test"


def response_for(payload, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    return response


def login_success():
    return {"code": 10000, "data": {"sign_info": {"access_token": TOKEN}}}


def order_subject():
    subject = OrderBase()
    subject.CAR_TYPE = "charter"
    subject.PAYMENT = "alipay"
    subject._driver_use_ui = Mock(return_value=False)
    return subject


@pytest.mark.parametrize("error", [RuntimeError("code=23000, 服务异常"), requests.Timeout("sendCode timeout")])
def test_send_failure_preserves_cause_and_never_attempts_login(error):
    api = DriverApiFlow(token=TOKEN)
    api.driver_id = "old-driver"
    api._post = Mock(side_effect=error)
    with pytest.raises(RuntimeError, match="停止登录") as caught:
        api.login(MOBILE, CODE)
    assert caught.value.__cause__ is error
    assert api.token == ""
    assert api.driver_id == ""
    api._post.assert_called_once_with(PATH_SEND_CODE, {
        "country_code": AREA_CODE, "business_type": "driver_login_code", "mobile": MOBILE,
    })


@pytest.mark.parametrize("sent", [{}, {"code": 20150}, {"code": 0}, None])
def test_send_requires_explicit_business_success(sent):
    api = DriverApiFlow()
    api._post = Mock(return_value=sent)
    with pytest.raises(RuntimeError, match="发送验证码失败"):
        api.login(MOBILE, CODE)
    assert api._post.call_count == 1


def test_login_sends_code_once_and_acquires_token():
    api = DriverApiFlow()
    api._post = Mock(side_effect=[{"code": 10000}, login_success()])
    api.login(MOBILE, CODE)
    assert api.token == TOKEN
    assert api._post.call_args_list == [
        call(PATH_SEND_CODE, {"country_code": AREA_CODE, "business_type": "driver_login_code", "mobile": MOBILE}),
        call(PATH_SMS_CODE_LOGIN, {"country_code": AREA_CODE, "code": CODE, "codeType": "0", "mobile": MOBILE}),
    ]


@pytest.mark.parametrize("result", [
    {"code": 10000, "data": {}},
    {"code": 10000, "data": {"sign_info": {"access_token": " "}}},
    {"code": 10000, "data": {"sign_info": {"access_token": 123}}},
    {"code": 20150, "data": {"sign_info": {"access_token": TOKEN}}},
])
def test_invalid_login_result_never_retains_old_token(result):
    api = DriverApiFlow(token=TOKEN)
    api._post = Mock(side_effect=[{"code": 10000}, result])
    with pytest.raises(RuntimeError):
        api.login(MOBILE, CODE)
    assert api.token == ""


@pytest.mark.parametrize("path", [PATH_SEND_CODE, PATH_SMS_CODE_LOGIN])
def test_auth_token_error_does_not_recursively_login(path):
    api = DriverApiFlow()
    api.session.post = Mock(return_value=response_for({"code": 10301, "message": "Token无效"}))
    api.login = Mock()
    with pytest.raises(RuntimeError, match="10301"):
        api._post(path, {})
    api.session.post.assert_called_once()
    api.login.assert_not_called()


def test_expired_code_stops_without_resending_or_retrying_login():
    api = DriverApiFlow()
    api.session.post = Mock(side_effect=[
        response_for({"code": 10000}),
        response_for({"code": 23017, "message": "驗證碼已過期，重新發送"}),
    ])
    with pytest.raises(RuntimeError, match="23017"):
        api.login(MOBILE, CODE)
    assert api.session.post.call_count == 2
    assert api.token == ""


@pytest.mark.parametrize("status, content, error", [
    (200, b"", RuntimeError),
    (503, b'{"code": 10000}', requests.HTTPError),
])
def test_auth_http_error_or_empty_response_is_not_success(status, content, error):
    api = DriverApiFlow()
    response = requests.Response()
    response.status_code = status
    response._content = content
    api.session.post = Mock(return_value=response)
    with pytest.raises(error):
        api._post(PATH_SEND_CODE, {})
    api.session.post.assert_called_once()


def test_driver_login_failure_stops_before_passenger_cleanup_or_order(monkeypatch):
    monkeypatch.delenv("HK_DRIVER_UI_STOP_AFTER", raising=False)
    subject = order_subject()
    subject._driver_api_login = Mock(side_effect=RuntimeError("发送验证码失败"))
    subject._ui_cleanup_ongoing_order = Mock()
    subject._place_order_with_expected_driver = Mock()
    with pytest.raises(RuntimeError, match="发送验证码失败"):
        subject.test_order_flow()
    subject._driver_api_login.assert_called_once()
    subject._ui_cleanup_ongoing_order.assert_not_called()
    subject._place_order_with_expected_driver.assert_not_called()


def test_preflight_authenticates_once_and_online_reuses_session(monkeypatch):
    subject = order_subject()
    api = Mock(token="")
    api.login.side_effect = lambda *args: setattr(api, "token", TOKEN)
    factory = Mock(return_value=api)
    monkeypatch.setattr(driver_module, "DriverApiFlow", factory)
    assert subject._driver_api_login("preflight") is api
    api.go_online.assert_not_called()
    assert subject._driver_api_login("again") is api
    subject._driver_api_go_online("calling")
    api.login.assert_called_once()
    api.go_online.assert_called_once()
    factory.assert_called_once()


def test_failed_preflight_releases_session_and_does_not_online(monkeypatch):
    subject = order_subject()
    api = Mock(token="")
    api.login.side_effect = RuntimeError("sendCode failed")
    monkeypatch.setattr(driver_module, "DriverApiFlow", Mock(return_value=api))
    with pytest.raises(RuntimeError, match="sendCode failed"):
        subject._driver_api_go_online("calling")
    assert subject.driver_api is None
    api.close.assert_called_once()
    api.go_online.assert_not_called()


@pytest.mark.skipif(os.environ.get("HK_DRIVER_LOGIN_SMOKE") != "1", reason="仅显式开启时验证测试司机登录")
def test_real_driver_login_without_online_or_order():
    subject = order_subject()
    try:
        api = subject._driver_api_login("driver_login_smoke")
        assert isinstance(api.token, str) and api.token.strip()
        assert api._socket is None
    finally:
        api = getattr(subject, "driver_api", None)
        if api is not None:
            api.close()
