import base64
import json
from unittest.mock import Mock

import pytest
import requests

from ui_framework import JRYG_driver_api as module
from ui_framework import JRYG_ios_ui_elements as elements
from ui_framework.JRYG_driver_ui import parser


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(requests.sessions.Session, "request", Mock(side_effect=AssertionError("禁止真实网络")))
    monkeypatch.setattr(module, "_JRYGSocketClient", Mock(side_effect=AssertionError("禁止真实Socket")))
    monkeypatch.setitem(module.SETTINGS, "driver_api", {
        "enabled": True, "start_location": {"name": "test-only", "latitude": 22.31, "longitude": 114.22}})


def api():
    return module.DriverAPI(base_url="http://example.invalid", mobile="test-only", code="test-only")


def test_hint_uses_configured_location_not_old_school():
    instance = api()
    hint = json.loads(base64.b64decode(instance._build_hint_content()))
    assert (hint["loc_lat"], hint["loc_lng"]) == ("22.31", "114.22")
    assert all(isinstance(value, str) for value in hint.values())
    instance.session.close()


def test_online_and_socket_use_identical_coordinates(monkeypatch):
    instance = api()
    instance.token = "offline-test-token"
    instance._post = Mock(return_value={"code": 10000, "data": {
        "exception": False, "exception_list": [], "car_info": {"car_id": 5586, "biz_type": 1}}})
    instance._get = Mock(return_value={"code": 10000, "data": {"is_online": 2}})
    socket = Mock()
    socket.connected = True
    factory = Mock(return_value=socket)
    monkeypatch.setattr(module, "_JRYGSocketClient", factory)
    instance.go_online()
    params = instance._post.call_args.args[1]
    assert (params["lat"], params["lng"]) == (22.31, 114.22)
    assert factory.call_args.kwargs == {"lat": 22.31, "lng": 114.22}
    socket.connect.assert_called_once()
    instance.session.close()


@pytest.mark.parametrize("location", [None, {}, {"latitude": None, "longitude": None},
                                      {"latitude": "bad", "longitude": 114.22},
                                      {"latitude": 0, "longitude": 0}])
def test_unknown_coordinates_block_before_login_online_or_orders(monkeypatch, location):
    monkeypatch.setitem(module.SETTINGS["driver_api"], "start_location", location)
    instance = api()
    instance.login = Mock()
    instance._post = Mock()
    instance._get = Mock()
    flow = module.DriverAPIFlow(parser(wda_url="").parse_args([]), api=instance)
    with pytest.raises(RuntimeError):
        flow.ensure_online()
    instance.login.assert_not_called()
    instance._post.assert_not_called()
    instance._get.assert_not_called()
    module._JRYGSocketClient.assert_not_called()
    instance.session.close()


def test_missing_destination_never_falls_back_to_old_station():
    instance = api()
    instance._post = Mock()
    with pytest.raises(RuntimeError, match="本次订单目的地坐标"):
        instance.arrive_destination()
    instance._post.assert_not_called()
    instance.session.close()


def test_route_constants_have_only_requested_places():
    assert elements.DEFAULT_START_ADDRESS == "蟹洞"
    assert "Crab Cave" in elements.START_ADDRESS_NAMES
    assert elements.DEFAULT_END_ADDRESS == "大潭郊野公園"
    assert elements.FALLBACK_END_ADDRESSES == []
    assert not hasattr(module, "DRIVER_LATITUDE")
    assert not hasattr(module, "DEST_LATITUDE")


def test_saved_crab_cave_location_matches_phone_selection(monkeypatch):
    from pathlib import Path
    import yaml

    path = Path(__file__).resolve().parents[1] / "config" / "JRYG_settings.yaml"
    location = yaml.safe_load(path.read_text(encoding="utf-8"))["driver_api"]["start_location"]
    assert location == {"name": "蟹洞 Crab Cave", "latitude": 22.205219, "longitude": 114.265569}
    monkeypatch.setitem(module.SETTINGS["driver_api"], "start_location", location)
    instance = api()
    instance.token = "offline-test-token"
    instance._post = Mock(return_value={"code": 10000, "data": {
        "exception": False, "exception_list": [], "car_info": {"car_id": 5586, "biz_type": 1}}})
    instance._get = Mock(return_value={"code": 10000, "data": {"is_online": 2}})
    socket = Mock(connected=True)
    factory = Mock(return_value=socket)
    monkeypatch.setattr(module, "_JRYGSocketClient", factory)
    assert instance.initial_location() == (22.205219, 114.265569)
    instance.go_online()
    hint = json.loads(base64.b64decode(instance._build_hint_content()))
    assert (hint["loc_lat"], hint["loc_lng"]) == ("22.205219", "114.265569")
    assert all(isinstance(value, str) for value in hint.values())
    params = instance._post.call_args.args[1]
    assert (params["lat"], params["lng"]) == (22.205219, 114.265569)
    assert factory.call_args.kwargs == {"lat": 22.205219, "lng": 114.265569}
    instance.session.close()


@pytest.mark.parametrize("endpoint", [module.PATH_SEND_CODE, module.PATH_SMS_CODE_LOGIN])
def test_login_posts_send_string_coordinates_in_encoded_header(endpoint):
    instance = api()
    instance.session.close()
    instance.session = Mock()
    response = Mock(status_code=200)
    response.json.return_value = {"code": 10000, "data": {}}
    instance.session.post.return_value = response
    instance._post(endpoint, {"mobile": "test-only"})
    headers = instance.session.post.call_args.kwargs["headers"]
    hint = json.loads(base64.b64decode(headers["Yg-Header-Hint-Content"]))
    assert type(hint["loc_lat"]) is str and type(hint["loc_lng"]) is str
    assert (float(hint["loc_lat"]), float(hint["loc_lng"])) == (22.31, 114.22)
    assert instance.session.post.call_count == 1
