"""司机端 API 接单 → 订单状态流转 → 完成订单（纯 HTTP，不操作 UI）。

基于 iOS 项目 JRYG_driver_api.py 中已验证的司机端 API 实现：
  1. 登录（sendCode → smsCodeLogin → 获取 token）
  2. 出车（handleWorkStatus → online）+ 启动 Socket 位置上报
  3. 接单（grab）
  4. 订单流转（serviceChange: arrival / onboard / destination）
  5. 确认账单（confirmBill）

关键：出车后必须通过 Socket 长连接（gateway:9527）持续上报位置，
否则调度引擎圈选司机时判定"坐标点上传时间不通过"，不会派单。

签名算法：
  1. 收集请求参数 + nonce（时间戳毫秒）
  2. 参数按 key 字母升序排序拼接为 a=1&b=2&...&nonce=xxx
  3. 末尾追加 &key=RCY9H4c9Cc9z6KaKrunTToWsjCERRexY&yg_bundle_version=1.2.2
  4. 对拼接字符串做 MD5 哈希（大写），得到 sign
  5. sign 通过请求头 Sign 传递，nonce 在 body/query 中

token 传递方式：
  - 登录后通过 Cookie: yg_access_token=access-token.xxx 传递
  - access_token 从 smsCodeLogin 响应的 data.sign_info.access_token 获取

调用方式：
    from passenger_android_core.driver_api.JRYG_driver_api_flow import DriverApiFlow
    flow = DriverApiFlow()
    flow.login("11018251", "123456")
    flow.go_online()
    flow.accept_order(order_no)
    flow.arrive_pickup(order_no)
    flow.start_trip(order_no)
    flow.arrive_destination(order_no)
    flow.submit_bill(order_no, fare="5", surcharge="0")

环境变量覆盖：
    JRYG_DRIVER_API_BASE_URL  - API 基地址
    JRYG_DRIVER_MOBILE        - 司机手机号
    JRYG_DRIVER_CODE          - 验证码
"""

import base64
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

import requests

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

logger = logging.getLogger("JRYG_driver_api")

# 尝试导入已验证的 JRYGSocketClient（来自 JRYG_Passenger_API_HK 项目）
_JRYGSocketClient = None
try:
    _codebuddy_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    if _codebuddy_root not in sys.path:
        sys.path.insert(0, _codebuddy_root)
    from JRYG_Passenger_API_HK.common.jryg_socket_client import JRYGSocketClient as _JRYGSocketClient
    logger.debug("JRYGSocketClient 已从 JRYG_Passenger_API_HK 加载")
except ImportError as _e:
    logger.debug("JRYGSocketClient 加载失败: %s", _e)

# ---------------------------------------------------------------------------
# 环境配置
# ---------------------------------------------------------------------------
_BASE_URL = os.environ.get(
    "JRYG_DRIVER_API_BASE_URL",
    "http://driver-test.sunlightmobility.hk"
).rstrip("/")

_DEFAULT_MOBILE = "11018251"
_DEFAULT_CODE = "123456"

# ---------------------------------------------------------------------------
# 司机端 API 路径（从真实 App 流量采集，路径前缀 /driverApi/）
# ---------------------------------------------------------------------------
PATH_LOGIN_SCENE_CHECK = "/driverApi/passport/loginSceneCheck"
PATH_SEND_CODE = "/driverApi/passport/sendCode"
PATH_SMS_CODE_LOGIN = "/driverApi/passport/smsCodeLogin"
PATH_HANDLE_WORK_STATUS = "/driverApi/home/v1/handleWorkStatus"
PATH_OUT_CAR_STATUS = "/driverApi/home/outCarStatus"
PATH_ORDER_GRAB = "/driverApi/order/grab"
PATH_SERVICE_CHANGE = "/driverApi/order/serviceChange"
PATH_SERVING_ORDER = "/driverApi/order/servingOrder"
PATH_CONFIRM_BILL = "/driverApi/order/confirmBill"
PATH_ORDER_NEW_DETAIL = "/driverApi/order/newDetail"
PATH_TRIP_DETAIL = "/driverApi/order/tripDetail"
PATH_POLLING = "/driverApi/order/polling"
PATH_SERVICE_DETAIL = "/driverApi/order/serviceDetail"

# ---------------------------------------------------------------------------
# 签名配置
# ---------------------------------------------------------------------------
SIGN_KEY = "RCY9H4c9Cc9z6KaKrunTToWsjCERRexY"
APP_VERSION = "1.2.2"

# ---------------------------------------------------------------------------
# 状态码常量（serviceChange 的 service_status 参数）
# ---------------------------------------------------------------------------
STATUS_DEPARTURE = "1"    # 已出发（前往接乘客）
STATUS_ARRIVAL = "2"      # 到达上车地点
STATUS_ONBOARD = "3"      # 开始行程（接载乘客）
STATUS_DESTINATION = "4"  # 结束行程（到达目的地）
STATUS_CONFIRM = "5"      # 确认收款

HANDLE_ONLINE = "1"
HANDLE_OFFLINE = "0"

AREA_CODE = "+852"

DEFAULT_TIMEOUT = 30
POLLING_INTERVAL = 2
POLLING_MAX_WAIT = 90

from passenger_android_core.JRYG_config import SETTINGS

# 实测POI坐标：起点蟹洞 Crab Cave，终点大潭郊野公園。
_LOCATION_CONFIG = SETTINGS["driver_api"]["location"]
_DESTINATION_CONFIG = SETTINGS["driver_api"]["destination"]
DRIVER_LATITUDE = str(_LOCATION_CONFIG["latitude"])
DRIVER_LONGITUDE = str(_LOCATION_CONFIG["longitude"])
DEST_LATITUDE = str(_DESTINATION_CONFIG["latitude"])
DEST_LONGITUDE = str(_DESTINATION_CONFIG["longitude"])
CITY_ID = "514"
DEVICE_NO = "159f07ea083a69ee-54AFF1ADC15564C60857CF74BE01F08A2A5C926D"
LOC_TYPE = "2"

# Socket 网关地址（港版测试环境）
SOCKET_GATEWAY_HOST = "gateway-test.sunlightmobility.hk"
SOCKET_GATEWAY_PORT = 9527

_CONNECT_TIMEOUT = 10
_READ_TIMEOUT = 30


def _generate_sign(params):
    """生成司机端请求签名（MD5 大写）。

    规则：
    1. 参数按 key 字母升序排序拼接为 a=1&b=2&...&nonce=xxx
    2. 末尾追加 &key=SIGN_KEY&yg_bundle_version=APP_VERSION
    3. MD5 哈希并转大写
    """
    sorted_items = sorted(params.items())
    param_str = "&".join(f"{k}={v}" for k, v in sorted_items)
    sign_str = f"{param_str}&key={SIGN_KEY}&yg_bundle_version={APP_VERSION}"
    return hashlib.md5(sign_str.encode()).hexdigest().upper()


class DriverWriteUnconfirmed(RuntimeError):
    """业务写请求可能已到达服务端；只能读取结果，不得重发。"""


class DriverApiFlow:
    """司机端 API 订单流转，纯 HTTP 调用，不操作 UI。

    使用方式：
        flow = DriverApiFlow()
        flow.login("11018251", "123456")
        flow.go_online()
        flow.accept_order(order_no)
        flow.arrive_pickup(order_no)
        flow.start_trip(order_no)
        flow.arrive_destination(order_no)
        flow.submit_bill(order_no, fare="5", surcharge="0")
    """

    def __init__(self, base_url=None, token=None, mobile=None, code=None,
                 car_id=0, biz_type=1):
        self.base_url = (base_url or _BASE_URL).rstrip("/")
        self.token = token or ""
        self.mobile = mobile or ""
        self.code = code or ""
        self.driver_id = ""
        self.order_no = ""
        self._dispatch_order = None
        self.last_dispatch_diagnostic = None
        self._grab_submissions = set()
        self._unconfirmed_writes = set()
        self.car_id = int(car_id)
        self.biz_type = int(biz_type)
        if self.car_id < 0 or self.biz_type not in (1, 2):
            raise ValueError("出车车辆ID不得为负，业务类型只能为1（的士）或2（网约车）")
        self.session = requests.Session()
        # 港版 test 环境为公网直连，禁用系统代理避免 macOS 代理(7890)导致超时
        self.session.trust_env = False
        self._socket = None
        self.location_latitude = DRIVER_LATITUDE
        self.location_longitude = DRIVER_LONGITUDE
        logger.info("【司机接口】base_url=%s, mobile=%s", self.base_url, self.mobile or "(待登录)")

    # ------------------------------------------------------------------
    # 内部请求封装
    # ------------------------------------------------------------------
    def _build_hint_content(self):
        """构造 Yg-Header-Hint-Content 头（Base64 编码的 JSON）。"""
        hint = {
            "app_timeout_ms": "15",
            "city_id": CITY_ID,
            "device_no": DEVICE_NO,
            "loc_lat": self.location_latitude,
            "loc_lng": self.location_longitude,
            "loc_type": LOC_TYPE,
            "timestamp_unix": str(int(time.time())),
        }
        return base64.b64encode(json.dumps(hint).encode()).decode()

    def _build_headers(self, sign=None, content_type="application/x-www-form-urlencoded"):
        """构建统一请求头。"""
        headers = {
            "User-Agent": f"YGDriver/{APP_VERSION}(Android;Android15;V2303A;guangwang)",
            "Accept-Encoding": "gzip",
            "Yg-Language": "zh-HK",
            "Yg-Header-Hint-Content": self._build_hint_content(),
            "Accept-Language": "zh-HK",
            "Content-Type": content_type,
            "Yg-Bundle-Version": APP_VERSION,
        }
        if self.token:
            headers["Cookie"] = f"yg_access_token={self.token}"
        if sign:
            headers["Sign"] = sign
        return headers

    def _request(self, method, path, **kwargs):
        """兼容旧调用签名的通用请求（保留但不用于核心流程）。"""
        url = self.base_url + path
        kwargs.setdefault("timeout", (_CONNECT_TIMEOUT, _READ_TIMEOUT))
        logger.info("[API] %s %s", method, url)
        if "json" in kwargs:
            logger.debug("[API] body: %s", json.dumps(kwargs["json"], ensure_ascii=False))
        resp = self.session.request(method, url, **kwargs)
        logger.info("[API] %s -> status=%s", path, resp.status_code)
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text}
        logger.debug("[API] response: %s", json.dumps(data, ensure_ascii=False)[:500])
        return data

    def _post(self, uri, body, timeout=DEFAULT_TIMEOUT):
        """POST 一律只发一次，不跟随重定向，也不重新登录后重放。"""
        business_write = uri in (PATH_HANDLE_WORK_STATUS, PATH_ORDER_GRAB,
                                 PATH_SERVICE_CHANGE, PATH_CONFIRM_BILL)
        action_key = (uri, body.get("order_no"), body.get("service_status"), body.get("status"))
        if business_write and action_key in self._unconfirmed_writes:
            raise DriverWriteUnconfirmed(f"司机 POST {uri} 此动作结果曾未确认，只允许查询状态，不重发")
        final_body = dict(body, nonce=str(int(time.time() * 1000)))
        headers = self._build_headers(sign=_generate_sign(final_body))
        logger.info("【司机接口】POST %s（仅提交一次）", uri)

        def unconfirmed(reason):
            if business_write:
                self._unconfirmed_writes.add(action_key)
            error_type = DriverWriteUnconfirmed if business_write else RuntimeError
            return error_type(f"司机 POST {uri} 结果未确认（{reason}），只允许查询状态，不重发")

        try:
            resp = self.session.post(self.base_url + uri, data=final_body, headers=headers,
                                     timeout=timeout, allow_redirects=False)
        except requests.exceptions.RequestException as exc:
            raise unconfirmed(type(exc).__name__) from exc
        logger.info("【司机接口】响应 status=%d", resp.status_code)
        if not 200 <= resp.status_code < 300:
            raise unconfirmed(f"HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise unconfirmed("空响应或非 JSON") from exc
        if not isinstance(data, dict) or type(data.get("code")) is not int:
            raise unconfirmed("缺少明确业务码")
        if data["code"] not in (10000, 0, 200, 20156, 20150):
            raise RuntimeError(f"司机 POST {uri} 业务失败：code={data['code']}，不重发")
        return data

    def _get(self, uri, query_params=None, timeout=DEFAULT_TIMEOUT, *, retry=True):
        """读取 GET；派单轮询可自行控制重试和等待预算。"""
        def _do():
            url = f"{self.base_url}{uri}"
            sign_params = dict(query_params or {})
            nonce = str(int(time.time() * 1000))
            sign_params["nonce"] = nonce
            sign = _generate_sign(sign_params)
            send_params = dict(query_params or {})
            send_params["nonce"] = nonce
            headers = self._build_headers(sign=sign)
            logger.info("【司机接口】GET %s | params=%s", uri, query_params)
            try:
                resp = self.session.get(url, params=send_params, headers=headers, timeout=timeout)
                resp.raise_for_status()
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                raise RuntimeError(f"无法连接司机服务：{type(e).__name__}") from e
            logger.info("【司机接口】响应 status=%d", resp.status_code)
            return self._parse_response(resp)
        return self._with_conn_retry(_do) if retry else _do()

    def _with_conn_retry(self, action):
        """连接断开时重试最多2次（间隔1秒），Token无效时重新登录后重试。"""
        max_retries = 2
        for attempt in range(max_retries + 1):
            try:
                return action()
            except RuntimeError as exc:
                msg = str(exc)
                if "10301" in msg and attempt == 0:
                    logger.warning("【司机接口】返回 Token无效，重新登录后重试")
                    self.login(self.mobile, self.code)
                    continue
                # 连接断开类错误自动重试
                if any(kw in msg for kw in ("RemoteDisconnected", "ConnectionAborted",
                                            "ConnectionReset", "无法连接")):
                    if attempt < max_retries:
                        logger.warning("【司机接口】连接断开，%d秒后重试(%d/%d): %s",
                                       1, attempt + 1, max_retries, msg[:120])
                        time.sleep(1)
                        continue
                raise
        raise RuntimeError("连接重试耗尽")

    def _parse_response(self, resp):
        """解析 HTTP 响应为 JSON 并校验业务码。"""
        text = resp.text.strip()
        if not text:
            raise RuntimeError("司机 GET 返回空响应，未取得业务状态")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RuntimeError("司机 GET 响应不是 JSON，未取得业务状态") from exc
        if not isinstance(data, dict):
            raise RuntimeError("司机 GET 返回非对象，未取得业务状态")

        code_val = data.get("code")
        # 港版接口 code=10000 表示成功
        # 20156="請按照導航繼續送乘客" 是业务提示，不阻断流程
        # 20150="订单状态不正确" 在复用旧订单时可能出现，不阻断
        # 23000="服務暫時出現問題" 在已自动派单时grab会返回，已在前置逻辑跳过
        if code_val not in (10000, 0, 200, None, 20156, 20150):
            code_label = code_val if type(code_val) is int else "无效"
            logger.error("【司机接口】GET 业务失败：code=%s", code_label)
            raise RuntimeError(f"司机接口业务失败: code={code_label}")

        return data

    # ------------------------------------------------------------------
    # 登录
    # ------------------------------------------------------------------
    def login(self, mobile=None, code=None):
        """司机登录获取 token。

        流程：
        1. POST /driverApi/passport/sendCode 发送验证码
        2. POST /driverApi/passport/smsCodeLogin 验证码登录，返回 token

        Args:
            mobile: 手机号，默认从环境变量或配置读取
            code: 验证码，默认 123456

        Returns:
            dict: 登录响应
        """
        mobile = mobile or os.environ.get("JRYG_DRIVER_MOBILE", _DEFAULT_MOBILE)
        code = code or os.environ.get("JRYG_DRIVER_CODE", _DEFAULT_CODE)
        self.mobile = mobile
        self.code = code
        self.token = ""
        self.driver_id = ""

        logger.info("【司机接口】登录: mobile=%s", mobile)

        # 步骤1：发送验证码
        try:
            sent = self._post(PATH_SEND_CODE, {
                "country_code": AREA_CODE,
                "business_type": "driver_login_code",
                "mobile": mobile,
            })
            if not isinstance(sent, dict) or sent.get("code") != 10000:
                raise RuntimeError("司机发送验证码未返回明确的业务成功")
        except (RuntimeError, requests.exceptions.RequestException) as exc:
            raise RuntimeError(
                f"司机发送验证码失败（{PATH_SEND_CODE}）：{exc}；"
                "停止登录，不使用过期验证码继续验证") from exc

        # 步骤2：验证码登录
        data = self._post(PATH_SMS_CODE_LOGIN, {
            "country_code": AREA_CODE,
            "code": code,
            "codeType": "0",
            "mobile": mobile,
        })

        if not isinstance(data, dict) or data.get("code") != 10000:
            raise RuntimeError("司机验证码登录未返回明确的业务成功，停止出车接单")
        # token 在 data.sign_info.access_token
        sign_info = (data.get("data") or {}).get("sign_info") or {}
        token = sign_info.get("access_token")
        if isinstance(token, str) and token.strip():
            self.token = token
            logger.info("【司机接口】登录成功，token 已获取")
        else:
            raise RuntimeError("司机登录响应未包含 token，停止出车接单")

        # 尝试提取 driver_id（在 data.driver_info.driver_id 中）
        inner_data = data.get("data") or {}
        driver_info = inner_data.get("driver_info") or {}
        driver_id = driver_info.get("driver_id") or driver_info.get("driverId")
        if not driver_id:
            driver_id = inner_data.get("driver_id") or inner_data.get("driverId")
        if driver_id:
            self.driver_id = str(driver_id)

        return data

    # ------------------------------------------------------------------
    # 出车 / 听单
    # ------------------------------------------------------------------
    def _online_result(self, response):
        if not isinstance(response, dict) or response.get("code") != 10000:
            raise RuntimeError("司机出车接口未返回业务成功，停止听单")
        result = response.get("data")
        if not isinstance(result, dict) or not isinstance(result.get("exception"), bool):
            raise RuntimeError("司机出车结果缺少明确的exception状态，停止听单")
        return result

    def _choose_online_car(self, result):
        exceptions = result.get("exception_list") or []
        if not exceptions or any(item.get("type") != 100 for item in exceptions):
            raise RuntimeError("司机出车存在非车辆选择异常，停止听单")
        cars = [car for item in exceptions for group in item.get("car_list", [])
                if group.get("biz_type") == self.biz_type for car in group.get("cars", [])
                if isinstance(car.get("car_id"), int) and car["car_id"] > 0]
        if self.car_id:
            cars = [car for car in cars if car["car_id"] == self.car_id]
        elif len(cars) > 1:
            cars = [car for car in cars if car.get("default_outcar") is True]
        if len(cars) != 1:
            raise RuntimeError("无法唯一确定本业务出车车辆，请明确设置car_id，禁止随意选择")
        return cars[0]["car_id"]

    def go_online(self):
        """选择匹配业务的车辆并确认出车成功后，才启动Socket听单。"""
        self.location_latitude, self.location_longitude = DRIVER_LATITUDE, DRIVER_LONGITUDE
        if self._socket:
            self._socket.lat, self._socket.lng = float(DRIVER_LATITUDE), float(DRIVER_LONGITUDE)
        logger.info("【司机接口】出车（上线听单），定位：(%s, %s)", DRIVER_LATITUDE, DRIVER_LONGITUDE)
        body = {
            "car_id": str(self.car_id),
            "event_source": "1",
            "lat": DRIVER_LATITUDE,
            "lng": DRIVER_LONGITUDE,
            "status": HANDLE_ONLINE,
        }
        response = self._post(PATH_HANDLE_WORK_STATUS, body)
        result = self._online_result(response)
        if result["exception"]:
            selected_car_id = self._choose_online_car(result)
            logger.info("【司机接口】需要选择出车车辆：biz_type=%s，car_id=%s", self.biz_type, selected_car_id)
            body = dict(body, car_id=str(selected_car_id))
            response = self._post(PATH_HANDLE_WORK_STATUS, body)
            result = self._online_result(response)
        else:
            selected_car_id = self.car_id
        if result["exception"]:
            raise RuntimeError("选择车辆后仍存在出车异常，停止Socket及派单轮询")
        car_info = result.get("car_info") or {}
        confirmed_car_id = car_info.get("car_id")
        if (not isinstance(confirmed_car_id, int) or confirmed_car_id <= 0
                or (selected_car_id and confirmed_car_id != selected_car_id)):
            raise RuntimeError("出车响应未确认所选车辆，停止Socket及派单轮询")
        self.car_id = confirmed_car_id
        logger.info("【司机接口】出车业务确认成功：car_id=%s", self.car_id)
        self._start_socket_location()
        return response

    def go_offline(self):
        """司机下线，停止听单。"""
        logger.info("【司机接口】收车（下线）")
        self._stop_socket_location()
        data = self._post(PATH_HANDLE_WORK_STATUS, {
            "car_id": "0",
            "event_source": "1",
            "lat": DRIVER_LATITUDE,
            "lng": DRIVER_LONGITUDE,
            "status": HANDLE_OFFLINE,
        })
        logger.info("【司机接口】已收车")
        return data

    def get_driver_status(self):
        """查询司机当前状态（在线/离线/行程中）。"""
        return self._get(PATH_OUT_CAR_STATUS)

    # ------------------------------------------------------------------
    # Socket 位置上报
    # ------------------------------------------------------------------
    def _start_socket_location(self):
        """启动 Socket 长连接位置上报。"""
        if not self.token:
            raise RuntimeError("司机Socket未登录，停止派单轮询")
        if (self._socket and getattr(self._socket, "connected", False)
                and getattr(self._socket, "logged_in", False)):
            logger.info("【司机Socket】已在运行中，跳过")
            return
        if _JRYGSocketClient is None:
            raise RuntimeError("司机Socket客户端未加载，停止派单轮询")
        self._socket = _JRYGSocketClient(
            self.token,
            lat=DRIVER_LATITUDE,
            lng=DRIVER_LONGITUDE,
        )
        for attempt in range(1, 4):
            if self._socket.connect():
                logger.info("【司机Socket】位置上报已启动（lat=%s, lng=%s）",
                            DRIVER_LATITUDE, DRIVER_LONGITUDE)
                return
            logger.warning("【司机Socket】连接未确认，第%s/3次；仅重建连接，不重发订单或付款", attempt)
            self._socket.disconnect()
            if attempt < 3:
                time.sleep(2)
        self._stop_socket_location()
        raise RuntimeError("司机Socket三次连接均未确认，停止派单轮询，不重下单或付款")

    def _stop_socket_location(self):
        """停止 Socket 位置上报。"""
        if self._socket:
            try:
                self._socket.disconnect()
            except Exception:
                pass
            self._socket = None

    # ------------------------------------------------------------------
    # 订单查询
    # ------------------------------------------------------------------
    def get_order_list(self, status=None):
        """查询司机订单列表。

        通过 servingOrder 接口获取当前服务订单。
        """
        return self._get(PATH_SERVING_ORDER, query_params={"gaode_imei": "##amap4a0898c0-4419-4a7d-8e4c-6c9b152780ef"})

    def get_order_detail(self, order_no=None):
        """查询订单详情。"""
        order_no = order_no or self.order_no
        return self._get(PATH_ORDER_NEW_DETAIL, query_params={"order_no": order_no})

    def _bound_order_detail(self, path, order_no):
        if not order_no:
            raise ValueError("同订单查询缺少订单号，停止")
        result = self._get(path, query_params={"order_no": order_no})
        inner = result.get("data") if isinstance(result, dict) else None
        if (not isinstance(inner, dict) or result.get("code") != 10000
                or inner.get("order_no") != order_no):
            raise RuntimeError("司机详情业务失败或订单号不一致，停止，不重放订单动作")
        return inner

    def get_trip_detail(self, order_no=None):
        """只读已绑定订单的行程及支付终态，不把 newDetail 错误当作成功。"""
        order_no = order_no or self.order_no
        inner = self._bound_order_detail(PATH_TRIP_DETAIL, order_no)
        order = inner.get("order") or {}
        return {"order_no": order_no, "order_status": order.get("order_status"),
                "pay_status": order.get("pay_status"), "data": inner}

    def get_order_status(self, order_no=None):
        """读取 serviceDetail 的真实服务阶段，完单必须另查同单支付状态。"""
        order_no = order_no or self.order_no
        inner = self._bound_order_detail(PATH_SERVICE_DETAIL, order_no)
        order_status = (inner.get("order") or {}).get("order_status")
        service_status = (inner.get("service") or {}).get("service_status")
        if type(order_status) is not int or type(service_status) is not int:
            raise RuntimeError("司机订单状态字段缺失或类型无效，停止")
        stages = {(3, 1): "accepted", (4, 2): "arrived", (5, 3): "in_trip", (7, 4): "bill_pending"}
        status = stages.get((order_status, service_status))
        pay_status = None
        if order_status == 8 and service_status == 4:
            trip = self.get_trip_detail(order_no)
            pay_status = trip["pay_status"]
            if trip["order_status"] != 8 or pay_status not in (0, 1) or isinstance(pay_status, bool):
                raise RuntimeError("司机同订单终态或支付状态未确认，停止")
            status = "completed" if pay_status == 1 else "unpaid"
        if status is None:
            raise RuntimeError(f"司机订单阶段未识别：order_status={order_status}, service_status={service_status}；停止")
        return {"status": status, "order_no": order_no, "order_status": order_status,
                "service_status": service_status, "pay_status": pay_status,
                "order_type": inner.get("order_type"), "data": inner}

    def wait_completed(self, order_no=None, timeout=90):
        """仅轮询同单已完成且已支付，未支付或未知状态不提交收款。"""
        order_no = order_no or self.order_no
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            detail = self.get_trip_detail(order_no)
            if (detail["order_status"] == 8 and detail["pay_status"] == 1
                    and not isinstance(detail["order_status"], bool)
                    and not isinstance(detail["pay_status"], bool)):
                return {"order_no": order_no, "order_status": 8, "pay_status": 1}
            time.sleep(1)
        raise TimeoutError(f"订单 {order_no} 未确认已完成且已支付，不重放状态或付款")

    def get_serving_order(self):
        """获取当前服务订单。"""
        return self.get_order_list()

    def get_bind_info(self, order_no):
        """查询绑单信息（通过订单详情判断）。"""
        return self.get_order_detail(order_no)

    # ------------------------------------------------------------------
    # 接单（绑单）
    # ------------------------------------------------------------------
    def has_auto_assignment(self, order_no):
        """仅认可本次轮询已核验、且未主动抢单的接驾中订单。"""
        snapshot = self._dispatch_order or {}
        return (bool(self.driver_id) and bool(order_no) and self.order_no == order_no == snapshot.get("order_no")
                and order_no not in self._grab_submissions
                and snapshot.get("order_status") == 3 and snapshot.get("order_service_status") == 1
                and ("driver_id" not in snapshot or str(snapshot["driver_id"]) == self.driver_id))

    def accept_order(self, order_no=None, business_type=None, order_type=None, *,
                     allow_grab=True, require_socket=False):
        """核对当前司机同订单状态；已指派已出发不重复请求grab。"""
        order_no = order_no or self.order_no
        if not order_no:
            raise RuntimeError("接单需要订单号")
        if require_socket:
            self.require_dispatch_socket(order_no)
        response = self._get(PATH_POLLING, query_params={"order_type": "0"}, retry=not require_socket)
        if require_socket:
            self.require_dispatch_socket(order_no)
        if not isinstance(response, dict) or response.get("code") != 10000:
            raise RuntimeError("接单前未获取有效司机订单状态，禁止抢单")
        current = response.get("data")
        if not isinstance(current, dict) or current.get("order_no") != order_no:
            raise RuntimeError("当前司机订单与目标订单不一致或已消失，禁止抢单")
        for field in ("order_id", "order_type", "order_status", "order_service_status"):
            if type(current.get(field)) is not int:
                raise RuntimeError(f"司机订单状态缺少有效{field}，禁止抢单")
        if current["order_id"] <= 0 or current["order_type"] <= 0:
            raise RuntimeError("司机订单标识无效，禁止抢单")
        snapshot = self._dispatch_order
        if snapshot and snapshot.get("order_no") == order_no:
            if (snapshot.get("order_id") != current["order_id"]
                    or snapshot.get("order_type") != current["order_type"]):
                raise RuntimeError("同订单派单标识发生变化，禁止抢单")
        if self.order_no and self.order_no != order_no:
            raise RuntimeError("司机会话已绑定其他订单，禁止抢单")
        if "driver_id" in current and str(current["driver_id"]) != self.driver_id:
            raise RuntimeError("订单司机与当前登录司机不一致，禁止抢单")
        if order_type is not None and str(order_type) != str(current["order_type"]):
            raise RuntimeError("订单类型与目标不一致，禁止抢单")
        state = (current["order_status"], current["order_service_status"])
        logger.info("【司机接口】同订单状态核验：order_no=%s，order_status=%s，service_status=%s",
                    order_no, *state)
        if state == (3, 1):
            self._dispatch_order = dict(current)
            self.order_no = order_no
            logger.info("【司机接口】订单已指派给当前司机并已出发，跳过重复grab：%s", order_no)
            return response
        if state != (0, 0):
            raise RuntimeError("订单已进入后续阶段或状态不明，禁止重复接单")
        if not allow_grab:
            raise RuntimeError("缺少乘客侧同单编号，禁止主动抢单；仅可核对已自动指派的订单")
        if order_no in self._grab_submissions:
            raise RuntimeError("本订单grab已提交或结果不确定，禁止重复提交")
        self._grab_submissions.add(order_no)
        data = self._post(PATH_ORDER_GRAB, {"order_no": order_no})
        if not isinstance(data, dict) or data.get("code") != 10000:
            raise RuntimeError("抢单未确认成功，停止后续流程")
        self._dispatch_order = dict(current)
        self.order_no = order_no
        logger.info("【司机接口】已接单：%s", order_no)
        return data

    # ------------------------------------------------------------------
    # 订单状态流转
    # ------------------------------------------------------------------
    def arrive_pickup(self, order_no=None):
        """到达上车点。

        POST /driverApi/order/serviceChange → service_status=2
        """
        order_no = order_no or self.order_no
        logger.info("【司机接口】到达上车点: orderNo=%s", order_no)
        data = self._post(PATH_SERVICE_CHANGE, {
            "order_no": order_no,
            "service_status": STATUS_ARRIVAL,
            "latitude": DRIVER_LATITUDE,
            "longitude": DRIVER_LONGITUDE,
        })
        logger.info("【司机接口】已到达上车点")
        return data

    def start_trip(self, order_no=None):
        """开始行程（接载乘客上车）。

        POST /driverApi/order/serviceChange → service_status=3
        """
        order_no = order_no or self.order_no
        logger.info("【司机接口】开始行程: orderNo=%s", order_no)
        data = self._post(PATH_SERVICE_CHANGE, {
            "order_no": order_no,
            "service_status": STATUS_ONBOARD,
            "latitude": DRIVER_LATITUDE,
            "longitude": DRIVER_LONGITUDE,
        })
        logger.info("【司机接口】已开始行程")
        return data

    def arrive_destination(self, order_no=None):
        """到达目的地。

        POST /driverApi/order/serviceChange → service_status=4
        """
        order_no = order_no or self.order_no
        logger.info("【司机接口】到达目的地: orderNo=%s", order_no)
        self.location_latitude, self.location_longitude = DEST_LATITUDE, DEST_LONGITUDE

        # 先更新 Socket 位置到目的地附近
        if self._socket:
            try:
                self._socket.lat = float(DEST_LATITUDE)
                self._socket.lng = float(DEST_LONGITUDE)
            except Exception:
                pass

        data = self._post(PATH_SERVICE_CHANGE, {
            "order_no": order_no,
            "service_status": STATUS_DESTINATION,
            "latitude": DEST_LATITUDE,
            "longitude": DEST_LONGITUDE,
        })
        self.order_no = order_no
        logger.info("【司机接口】已到达目的地")
        return data

    # ------------------------------------------------------------------
    # 账单
    # ------------------------------------------------------------------
    def submit_bill(self, order_no=None, fare="5", surcharge="0", passenger_tail=""):
        """提交/确认账单。

        POST /driverApi/order/confirmBill

        包车（charter）：不传金额，直接确认。
        打表（meter）：传入车费和附加费。

        Args:
            order_no: 订单号
            fare: 车费
            surcharge: 附加费
            passenger_tail: 乘客手机号尾号（可选）
        """
        order_no = order_no or self.order_no
        body = {"order_no": order_no}
        if fare is not None:
            body["order_amount"] = str(fare)
        if surcharge is not None:
            body["other_amount"] = str(surcharge)

        logger.info("【司机接口】确认账单: orderNo=%s, fare=%s, surcharge=%s",
                    order_no, fare, surcharge)
        data = self._post(PATH_CONFIRM_BILL, body)
        self.order_no = order_no
        logger.info("【司机接口】账单已确认")
        return data

    def confirm_payment(self, order_no=None):
        """确认收款（乘客支付完成后确认）。

        复用 confirmBill 接口，不传金额。
        """
        order_no = order_no or self.order_no
        return self.submit_bill(order_no, fare=None, surcharge=None)

    # ------------------------------------------------------------------
    # 取消订单
    # ------------------------------------------------------------------
    def cancel_order(self, order_no=None, cancel_reason=None, order_type=6):
        """取消订单（通过 serviceChange 或其他途径）。"""
        order_no = order_no or self.order_no
        logger.info("【司机接口】取消订单: orderNo=%s", order_no)
        # 司机端没有直接的取消接口，此处保留兼容签名
        body = {"order_no": order_no, "order_type": str(order_type)}
        if cancel_reason:
            body["cancel_reason"] = cancel_reason
        return self._post(PATH_SERVICE_CHANGE, body)

    # ------------------------------------------------------------------
    # 等待派单
    # ------------------------------------------------------------------
    def _dispatch_diagnostic(self, outcome, expected, *, observed=None, polls=0, state=None):
        if state is None:
            snapshot = getattr(self._socket, "readiness_status", None)
            state = snapshot() if callable(snapshot) else {}
        fields = ("connected", "logged_in", "running", "workers_alive", "location_ack_count",
                  "location_ack_sequence", "location_age", "heart_ack_sequence", "heart_age")
        diagnostic = {"outcome": outcome, "expected_order_no": expected, "observed_order_no": observed,
                      "driver_id": self.driver_id or None, "car_id": self.car_id, "biz_type": self.biz_type,
                      "polls": polls, **{key: state.get(key) for key in fields}}
        self.last_dispatch_diagnostic = diagnostic
        logger.info("【派单诊断】%s", diagnostic)

    def require_dispatch_socket(self, expected, *, polls=0):
        """轮询前后验证连接与最新回执，不把 Socket 登录等同于有效定位。"""
        ready = getattr(self._socket, "wait_until_ready", None)
        snapshot = getattr(self._socket, "readiness_status", None)
        if not callable(ready) or not callable(snapshot):
            self._dispatch_diagnostic("socket_evidence_unavailable", expected, polls=polls)
            raise RuntimeError("司机 Socket 不提供回执证据，停止派单和接单")
        if ready(timeout=0):
            return
        state = snapshot()
        if not all(state.get(key) is True for key in ("connected", "logged_in", "running", "workers_alive")):
            self._dispatch_diagnostic("socket_disconnected", expected, polls=polls, state=state)
            raise RuntimeError("司机 Socket 已断开或上报线程已停止，禁止接单")
        outcome = "socket_ack_stale" if polls else "socket_ack_not_ready"
        self._dispatch_diagnostic(outcome, expected, polls=polls, state=state)
        raise RuntimeError("司机 Socket 的定位或心跳回执未确认或已失效，禁止接单")

    def wait_for_dispatch(self, max_wait=None, *, expected_order_no=None, excluded_order_nos=()):
        """在健康 Socket 上只读轮询；命中其他单或旧单时停在写动作之前。"""
        max_wait = POLLING_MAX_WAIT if max_wait is None else max_wait
        if isinstance(max_wait, bool) or not isinstance(max_wait, (int, float)) or not 0 < max_wait < float("inf"):
            raise ValueError("派单等待时限必须为有限正数")
        self._dispatch_order = None
        deadline = time.monotonic() + max_wait
        self._dispatch_diagnostic("waiting_for_socket", expected_order_no)
        ready = getattr(self._socket, "wait_until_ready", None)
        if not callable(ready) or not ready(timeout=min(15, max_wait)):
            self.require_dispatch_socket(expected_order_no)
        self._dispatch_diagnostic("socket_ready", expected_order_no)

        polls = 0
        valid_polls = 0
        while time.monotonic() < deadline:
            self.require_dispatch_socket(expected_order_no, polls=polls)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            polls += 1
            try:
                response = self._get(PATH_POLLING, query_params={"order_type": "0"},
                                     timeout=min(5, remaining), retry=False)
            except (RuntimeError, requests.exceptions.RequestException) as exc:
                self.require_dispatch_socket(expected_order_no, polls=polls)
                if not str(exc).startswith("无法连接司机服务"):
                    self._dispatch_diagnostic("poll_error", expected_order_no, polls=polls)
                    raise RuntimeError("司机派单轮询失败，停止接单") from exc
                self._dispatch_diagnostic("poll_transport_error", expected_order_no, polls=polls)
            else:
                self.require_dispatch_socket(expected_order_no, polls=polls)
                if time.monotonic() >= deadline:
                    self._dispatch_diagnostic("poll_reply_after_deadline", expected_order_no, polls=polls)
                    return None
                if (not isinstance(response, dict) or response.get("code") != 10000
                        or "data" not in response
                        or not (response["data"] is None or isinstance(response["data"], dict))):
                    self._dispatch_diagnostic("invalid_poll_response", expected_order_no, polls=polls)
                    raise RuntimeError("司机轮询未返回有效业务状态，禁止接单")
                valid_polls += 1
                order_data = response["data"] or {}
                identifiers = [order_data[key] for key in ("order_no", "orderNo", "orderCode")
                               if key in order_data and order_data[key] not in (None, "")]
                if identifiers:
                    order_no = identifiers[0]
                    if (not isinstance(order_no, str) or len(order_no) != 12
                            or not order_no.isascii() or not order_no.isalnum() or not order_no.isupper()
                            or not any(char.isdigit() for char in order_no)
                            or any(value != order_no for value in identifiers)):
                        self._dispatch_diagnostic("invalid_order_identity", expected_order_no, polls=polls)
                        raise RuntimeError("轮询订单号无效或冲突，禁止接单")
                    if (order_no in excluded_order_nos
                            or expected_order_no not in (None, order_no)
                            or self.order_no not in (None, "", order_no)):
                        self._dispatch_diagnostic("order_mismatch", expected_order_no, observed=order_no, polls=polls)
                        raise RuntimeError(f"司机轮询命中其他订单或旧单（{order_no}），禁止接单")
                    self._dispatch_order = dict(order_data, order_no=order_no)
                    self._dispatch_diagnostic("matched" if expected_order_no else "candidate_only",
                                              expected_order_no, observed=order_no, polls=polls)
                    return order_no
            time.sleep(min(POLLING_INTERVAL, max(0, deadline - time.monotonic())))

        outcome = "no_dispatch_before_deadline" if valid_polls else "no_valid_poll_before_deadline"
        self._dispatch_diagnostic(outcome, expected_order_no, polls=polls)
        return None

    def wait_for_order_status(self, order_no=None, target_status="completed", timeout=60, interval=2):
        """轮询等待订单到达指定状态。"""
        order_no = order_no or self.order_no
        if isinstance(target_status, str):
            target_statuses = {target_status}
        else:
            target_statuses = set(target_status)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data = self.get_order_status(order_no)
            status = ""
            if isinstance(data, dict):
                status = str(data.get("status") or (data.get("data") or {}).get("status") or "")
            logger.debug("订单状态: %s (等待: %s)", status, target_statuses)
            if status in target_statuses:
                return status
            time.sleep(interval)

        logger.warning("等待订单状态超时: order_no=%s, target=%s", order_no, target_statuses)
        return None

    # ------------------------------------------------------------------
    # 一键完整流程
    # ------------------------------------------------------------------
    def run_full_flow(self, order_no=None, fare="5", surcharge="0",
                      passenger_tail="", step_delay=3, passenger_calling=False):
        """确认乘客呼叫中后，出车、接单并完成司机 API 流程。

        Args:
            order_no: 订单号，为 None 时通过 polling 获取
            fare: 车费
            surcharge: 附加费
            passenger_tail: 乘客手机号尾号
            step_delay: 常规步骤间隔秒数

        Returns:
            dict: 每步的结果
        """
        results = {}

        logger.info("=" * 60)
        logger.info("开始司机 API 完整流程: order_no=%s", order_no or "(待派单)")
        logger.info("=" * 60)

        if passenger_calling is not True:
            raise RuntimeError("请先确认乘客订单已进入呼叫中，再执行司机出车接单")
        if not self.token:
            self.login(self.mobile or None, self.code or None)
        results["online"] = self.go_online()
        if not order_no:
            candidate = self.wait_for_dispatch()
            raise RuntimeError(f"缺少乘客同单订单号，轮询候选={candidate or '无'}，停止接单及账单操作")
        if self.wait_for_dispatch(expected_order_no=order_no) != order_no:
            raise RuntimeError("司机出车后未收到目标订单派单，停止接单及后续账单操作")

        # 1. 接单
        logger.info("[1/7] 接单...")
        results["accept"] = self.accept_order(order_no, require_socket=True)
        time.sleep(step_delay)

        # 2. 到达上车点
        logger.info("[2/7] 到达上车点...")
        results["arrive_pickup"] = self.arrive_pickup(order_no)
        time.sleep(step_delay)

        # 3. 开始行程
        logger.info("[3/7] 开始行程...")
        results["start_trip"] = self.start_trip(order_no)
        time.sleep(30)

        # 4. 到达目的地
        logger.info("[4/7] 到达目的地...")
        results["arrive_destination"] = self.arrive_destination(order_no)
        time.sleep(step_delay)

        # 5. 提交账单
        logger.info("[5/7] 提交账单...")
        results["submit_bill"] = self.submit_bill(
            order_no, fare=fare, surcharge=surcharge, passenger_tail=passenger_tail
        )
        time.sleep(step_delay)

        # 6. 查询最终状态
        logger.info("[6/7] 查询最终状态...")
        results["final_status"] = self.get_order_status(order_no)

        logger.info("=" * 60)
        logger.info("司机 API 完整流程结束: order_no=%s", order_no)
        logger.info("=" * 60)

        return results

    def close(self):
        """关闭 HTTP 会话和 Socket。"""
        self._stop_socket_location()
        self.session.close()


def _read_passenger_texts(adb, udid, package, timeout):
    command = [adb, "-s", udid, "exec-out", "uiautomator", "dump", "/dev/tty"]
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=timeout, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("无法读取乘客页面，请检查ADB连接、设备授权及屏幕状态；不出车") from exc
    start = result.stdout.find("<hierarchy")
    end = result.stdout.rfind("</hierarchy>")
    if start < 0 or end < start:
        raise RuntimeError("ADB未返回有效乘客页面XML，不出车")
    try:
        root = ET.fromstring(result.stdout[start:end + len("</hierarchy>")])
    except ET.ParseError as exc:
        raise RuntimeError("乘客页面XML解析失败，不出车") from exc
    return [text for node in root.iter("node")
            if node.get("package") == package
            and node.get("visible-to-user", "true") != "false"
            and node.get("displayed", "true") != "false"
            for text in (node.get("text", ""), node.get("content-desc", "")) if text]


def wait_for_passenger_calling(udid=None, timeout=300):
    """无交互、只读等待乘客下单成功；不创建Appium会话或操作乘客App。"""
    from passenger_android_core.JRYG_config import SETTINGS

    if timeout <= 0:
        raise RuntimeError("乘客下单等待超时必须大于0")
    udid = udid or (SETTINGS.get("device") or {}).get("udid")
    if not udid:
        raise RuntimeError("未指定乘客设备UDID，不自动选择其他设备")
    adb = shutil.which("adb")
    if not adb:
        candidate = os.path.expanduser("~/Library/Android/sdk/platform-tools/adb")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            adb = candidate
    if not adb:
        raise RuntimeError("未找到adb，请配置Android SDK；不出车")
    package = (SETTINGS.get("packages") or {}).get("passenger_hk", "com.sunlightmobility.client")
    logger.info("自动等待乘客下单成功并进入呼叫中，最多%s秒；无需输入确认", timeout)
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("等待乘客下单超时，未确认呼叫中，不出车、不接单")
        texts = _read_passenger_texts(adb, udid, package, min(15, remaining))
        if any(keyword in text for text in texts for keyword in
               ("已取消", "叫車失敗", "叫车失败", "呼叫超時", "呼叫超时",
                "司機正在趕來", "司机正在赶来")):
            raise RuntimeError("乘客订单已失败、取消或被接单，停止自动出车")
        if any(keyword in text for text in texts for keyword in
               ("正在為您叫車", "正在为您叫车", "正在為您呼叫", "正在为您呼叫")):
            logger.info("已自动检测到乘客呼叫中，开始司机出车接单")
            return
        time.sleep(min(2, max(0, deadline - time.monotonic())))


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------
def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="乘客进入呼叫中 → 司机出车接单 → 订单流转")
    parser.add_argument("--order-no", default=None, help="订单号（不传则等待派单）")
    parser.add_argument("--mobile", default=_DEFAULT_MOBILE, help="司机手机号")
    parser.add_argument("--code", default=_DEFAULT_CODE, help="验证码")
    parser.add_argument("--fare", default="5", help="车费")
    parser.add_argument("--surcharge", default="0", help="附加费")
    parser.add_argument("--passenger-tail", default="", help="乘客手机号尾号")
    parser.add_argument("--base-url", default=_BASE_URL, help="API 基地址")
    parser.add_argument("--car-id", type=int, default=0, help="出车车辆ID，0为按响应唯一选择")
    parser.add_argument("--biz-type", type=int, choices=[1, 2], default=1,
                        help="出车业务：1的士，2网约车")
    parser.add_argument("--step", default="full", choices=["full", "accept", "arrive_pickup",
                                                             "start_trip", "arrive_destination",
                                                             "submit_bill", "confirm_payment",
                                                             "go_online", "go_offline"],
                        help="执行单步或完整流程")
    parser.add_argument("--step-delay", type=int, default=3, help="常规步骤间隔秒数")

    parser.add_argument("--passenger-calling", action="store_true",
                        help="集成流程已检测到乘客呼叫中，省略独立页面检测")
    parser.add_argument("--udid", default=None, help="乘客设备UDID，默认读取项目配置")
    parser.add_argument("--passenger-timeout", type=int, default=300,
                        help="自动等待乘客下单的最长秒数，默认300")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    if args.step in ("full", "go_online") and not args.passenger_calling:
        try:
            wait_for_passenger_calling(udid=args.udid, timeout=args.passenger_timeout)
        except RuntimeError as exc:
            logger.error("司机流程停止：%s", exc)
            return 1
        args.passenger_calling = True

    flow = DriverApiFlow(base_url=args.base_url, car_id=args.car_id, biz_type=args.biz_type)
    try:
        flow.login(args.mobile, args.code)
        if args.step == "full":
            data = flow.run_full_flow(
                args.order_no, fare=args.fare, surcharge=args.surcharge,
                passenger_tail=args.passenger_tail, step_delay=args.step_delay,
                passenger_calling=args.passenger_calling,
            )
        elif args.step in ("go_online", "go_offline"):
            data = getattr(flow, args.step)()
        elif args.step == "submit_bill":
            data = flow.submit_bill(args.order_no, fare=args.fare, surcharge=args.surcharge,
                                    passenger_tail=args.passenger_tail)
        else:
            data = getattr(flow, args.step)(args.order_no)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    except RuntimeError as exc:
        logger.error("司机流程停止：%s", exc)
        return 1
    finally:
        flow.close()


if __name__ == "__main__":
    sys.exit(main())
