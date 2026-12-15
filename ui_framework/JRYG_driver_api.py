"""司机端接口操作模块：通过 HTTP API 完成出车、接单、订单流转和确认账单。

本模块替代司机端 UI 操作，通过接口完成全部司机端流程：
  1. 登录（手机号+验证码 → 获取 token）
  2. 出车（handleWorkStatus → online）+ 启动 Socket 位置上报
  3. 接单（polling 等待派单 → grab）
  4. 订单流转（serviceChange: arrival / onboard / destination）
  5. 确认账单（confirmBill）

关键：出车后必须通过 Socket 长连接（gateway:9527）持续上报位置，
否则调度引擎圈选司机时判定"坐标点上传时间不通过"，不会派单。

签名算法（与乘客端不同）：
  1. 收集请求参数 + nonce（时间戳毫秒）
  2. 参数按 key 字母升序排序拼接为 a=1&b=2&...&nonce=xxx
  3. 末尾追加 &key=RCY9H4c9Cc9z6KaKrunTToWsjCERRexY&yg_bundle_version=1.2.2
  4. 对拼接字符串做 MD5 哈希（大写），得到 sign
  5. sign 通过请求头 Sign 传递，nonce 在 body/query 中

token 传递方式：
  - 登录后通过 Cookie: yg_access_token=access-token.xxx 传递
  - access_token 从 smsCodeLogin 响应的 data.sign_info.access_token 获取

本模块不操作手机，不启动 WDA，不依赖 UI 控件树。
全部请求通过 requests 库发送，带超时和重试。
"""

import base64
import hashlib
import json
import logging
import os
import re
import sys
import time

import requests
from urllib3.exceptions import NewConnectionError, ProtocolError

from ui_framework.JRYG_config import SETTINGS
from ui_framework.JRYG_logger import get_logger

logger = get_logger("JRYG_driver_api")

# 尝试导入已验证的 JRYGSocketClient（来自 JRYG_Passenger_API_HK 项目）
_JRYGSocketClient = None
try:
    _codebuddy_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _codebuddy_root not in sys.path:
        sys.path.insert(0, _codebuddy_root)
    from JRYG_Passenger_API_HK.common.jryg_socket_client import JRYGSocketClient as _JRYGSocketClient
    logger.debug("JRYGSocketClient 已从 JRYG_Passenger_API_HK 加载")
except ImportError as _e:
    logger.debug("JRYGSocketClient 加载失败: %s", _e)

# ==================== 接口路径常量 ====================
# 从真实 App 流量和 JRYG_test_hk_driver_api.py 采集到的司机端 API 路径
PATH_LOGIN_SCENE_CHECK = "/driverApi/passport/loginSceneCheck"  # 登录场景检查
PATH_SEND_CODE = "/driverApi/passport/sendCode"           # 发送验证码
PATH_SMS_CODE_LOGIN = "/driverApi/passport/smsCodeLogin"  # 验证码登录
PATH_HANDLE_WORK_STATUS = "/driverApi/home/v1/handleWorkStatus"  # 出车/收车（注意 v1）
PATH_OUT_CAR_STATUS = "/driverApi/home/outCarStatus"         # 出车状态
PATH_ORDER_GRAB = "/driverApi/order/grab"                    # 接单
PATH_SERVICE_CHANGE = "/driverApi/order/serviceChange"       # 状态流转
PATH_SERVING_ORDER = "/driverApi/order/servingOrder"         # 当前服务订单
PATH_CONFIRM_BILL = "/driverApi/order/confirmBill"           # 确认账单
PATH_ORDER_NEW_DETAIL = "/driverApi/order/newDetail"         # 订单详情
PATH_TRIP_DETAIL = "/driverApi/order/tripDetail"             # 行程详情
PATH_POLLING = "/driverApi/order/polling"                    # 派单轮询
PATH_SERVICE_DETAIL = "/driverApi/order/serviceDetail"       # 服务详情

# ==================== 签名配置 ====================
SIGN_KEY = "RCY9H4c9Cc9z6KaKrunTToWsjCERRexY"
APP_VERSION = "1.2.2"  # 签名中的 yg_bundle_version 值

# ==================== 状态码常量（serviceChange 的 service_status 参数）====================
# 司机端订单状态流转链
STATUS_DEPARTURE = "1"    # 已出发（前往接乘客）
STATUS_ARRIVAL = "2"      # 到达上车地点
STATUS_ONBOARD = "3"      # 开始行程（接载乘客）
STATUS_DESTINATION = "4"  # 结束行程（到达目的地）
STATUS_CONFIRM = "5"      # 确认收款

# 出车/收车
HANDLE_ONLINE = "1"   # 出车上线
HANDLE_OFFLINE = "0"  # 收车下线

# 香港区号
AREA_CODE = "+852"

# 默认超时（秒）
DEFAULT_TIMEOUT = 15
# 支付后同订单只读查询的网络失败重试预算（不作用于任何写请求）。
COMPLETION_READ_RETRIES = 2
# 派单轮询间隔（秒）
POLLING_INTERVAL = 2
# 派单轮询最大等待（秒），与 order_validation.dispatch_timeout 对齐
POLLING_MAX_WAIT = 90

# 城市 ID（香港=514）
CITY_ID = "514"
# 设备标识（模拟）
DEVICE_NO = "159f07ea083a69ee-54AFF1ADC15564C60857CF74BE01F08A2A5C926D"
# 定位类型（2=GPS）
LOC_TYPE = "2"

# Socket 网关地址（港版测试环境）
SOCKET_GATEWAY_HOST = "gateway-test.sunlightmobility.hk"
SOCKET_GATEWAY_PORT = 9527


class DriverBusinessError(RuntimeError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(f"司机接口业务失败: code={code}, message={message}")


class DriverRequestOutcomeUnknown(RuntimeError):
    """司机写请求未收到确定响应，不自动重发。"""


def _exception_chain(error, include_context=True):
    pending, chain, seen = [error], [], set()
    while pending and len(chain) < 16:
        current = pending.pop(0)
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        pending.extend((current.__cause__, getattr(current, "reason", None), *current.args))
        if include_context and not current.__suppress_context__:
            pending.append(current.__context__)
    return chain


def _completion_read_retryable(error):
    """只识别GET传输超时/断连；不重试业务、解析、代理或证书错误。"""
    # _get仅将ConnectionError包装为RuntimeError；不泛化其他RuntimeError。
    if type(error) is RuntimeError and isinstance(error.__cause__, requests.exceptions.ConnectionError):
        error = error.__cause__
    if not isinstance(error, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return False
    excluded = (requests.exceptions.ProxyError, requests.exceptions.SSLError)
    return not any(isinstance(item, excluded) for item in _exception_chain(error, include_context=False))


def _exception_summary(error):
    """只保留异常类型和系统错误号，不记录 URL、请求正文或异常原文。"""
    parts = []
    for current in _exception_chain(error):
        name = type(current).__name__
        number = getattr(current, "errno", None)
        if type(number) is int:
            name += f"(errno={number})"
        if name not in parts:
            parts.append(name)
    return " -> ".join(parts)


class DriverLoginError(RuntimeError):
    """司机登录阶段未成功；不作为订单/UI失败，也不允许整例重试。"""


class DriverExistingOrderError(RuntimeError):
    """司机存在遗留单，阻断后续新单，不自动取消或续接。"""


class DriverLoginTransportError(DriverLoginError):
    """仅明确建连前失败可重试，连接中断及响应丢失不重发。"""

    def __init__(self, uri, error):
        chain = _exception_chain(error, include_context=False)
        unsafe = (requests.exceptions.ProxyError, requests.exceptions.SSLError,
                  requests.exceptions.ReadTimeout, ProtocolError, ConnectionResetError, BrokenPipeError)
        self.retry_safe = (isinstance(error, requests.exceptions.ConnectTimeout)
                           or any(isinstance(item, NewConnectionError) for item in chain))
        self.retry_safe = (self.retry_safe and getattr(error, "response", None) is None
                           and not any(isinstance(item, unsafe) for item in chain))
        outcome = "请求尚未发送" if self.retry_safe else "执行结果未知，不自动重发"
        super().__init__(f"{uri}: {_exception_summary(error)}；{outcome}")


def _dispatch_orders(response, allow_empty=False):
    """解析已知订单容器；仅 polling 允许已确认的成功空响应。"""
    if not isinstance(response, dict):
        raise RuntimeError("司机订单响应格式不正确")
    if "data" not in response:
        if (allow_empty and type(response.get("code")) is int
                and response["code"] == 10000
                and set(response).issubset({"code", "message"})
                and response.get("message", "") == ""):
            return None
        raise RuntimeError("司机订单响应缺少 data，不能确认派单或无遗留订单")
    data = response["data"]
    if not isinstance(data, (dict, list)):
        raise RuntimeError("司机订单数据格式不正确")
    candidates = []

    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
            return
        if not isinstance(value, dict):
            raise RuntimeError("司机订单容器格式不正确")
        numbers = {str(value[key]) for key in ("order_no", "orderNo", "orderCode") if value.get(key)}
        if len(numbers) > 1:
            raise RuntimeError("司机订单身份字段冲突，禁止接单")
        if numbers:
            candidates.append((numbers.pop(), value))
        for key in ("order", "list"):
            if key in value and value[key] is not None:
                visit(value[key])

    visit(data)
    unique = {number for number, _ in candidates}
    if len(unique) > 1:
        raise RuntimeError("司机收到多个订单，无法唯一绑定本次派单，禁止接单")
    if candidates:
        statuses = {str(value.get("order_status", 0)) for _, value in candidates}
        if len(statuses) > 1:
            raise RuntimeError("同订单派单状态冲突，禁止接单")
        return candidates[0]
    return None


def _generate_sign(params):
    """生成司机端请求签名（MD5 大写）。

    规则：
    1. 参数按 key 字母升序排序拼接为 a=1&b=2&...&nonce=xxx
    2. 末尾追加 &key=SIGN_KEY&yg_bundle_version=APP_VERSION
    3. MD5 哈希并转大写

    :param params: 请求参数字典（已包含 nonce，不含 sign）
    :return: 32 位大写 MD5 签名
    """
    sorted_items = sorted(params.items())
    param_str = "&".join(f"{k}={v}" for k, v in sorted_items)
    sign_str = f"{param_str}&key={SIGN_KEY}&yg_bundle_version={APP_VERSION}"
    return hashlib.md5(sign_str.encode()).hexdigest().upper()


def _resolve_base_url():
    """从配置或环境变量推导 API 域名。"""
    driver_api_config = SETTINGS.get("driver_api") or {}
    if driver_api_config.get("base_url"):
        return driver_api_config["base_url"].rstrip("/")
    env_url = os.environ.get("HK_DRIVER_API_BASE_URL")
    if env_url:
        return env_url.rstrip("/")
    namespace = "test"
    api_catalog = SETTINGS.get("api_catalog") or {}
    if api_catalog.get("namespace"):
        namespace = api_catalog["namespace"]
    inferred = f"http://driver-{namespace}.sunlightmobility.hk"
    logger.warning("driver_api.base_url 未配置，推导为 %s", inferred)
    return inferred


class DriverAPI:
    """司机端接口操作客户端。

    使用方式：
        api = DriverAPI()
        api.login()              # 登录获取 token
        api.go_online()          # 出车
        order = api.wait_for_dispatch()  # 等待派单
        api.accept_order(order)  # 接单
        api.arrive_pickup()      # 到达上车点
        api.pickup_passenger()   # 接载乘客
        api.arrive_destination() # 到达目的地
        api.confirm_bill(fare="5", surcharge="0")  # 确认账单
    """

    def __init__(self, base_url=None, mobile=None, code=None, biz_type=1, car_id=0):
        """初始化接口客户端。

        :param base_url: API 域名；留空自动推导。
        :param mobile: 司机手机号；留空从 config 读取。
        :param code: 验证码；留空从 config 读取。
        :param biz_type: 业务类型，1=出租车（默认），2=网约车。
        :param car_id: 出车车辆 ID；0 表示由服务端选择默认车辆。
        """
        self.base_url = base_url or _resolve_base_url()
        driver_config = SETTINGS.get("driver") or {}
        self.mobile = mobile or os.environ.get("HK_DRIVER_MOBILE") or driver_config.get("mobile")
        self.code = code or os.environ.get("HK_DRIVER_UI_CODE") or driver_config.get("code")
        self.biz_type = int(biz_type)
        self.car_id = int(car_id)
        if self.biz_type not in (1, 2):
            raise ValueError("biz_type 只能为 1（出租车）或 2（网约车）")
        if self.car_id < 0:
            raise ValueError("car_id 不得为负")
        self.token = None
        self.driver_id = None
        self.order_no = None
        self.session = requests.Session()
        self._socket = None  # Socket 位置上报客户端
        biz_label = "出租车" if self.biz_type == 1 else "网约车"
        logger.info("【司机接口】base_url=%s, mobile=%s, biz_type=%s(%s), car_id=%s",
                    self.base_url, self.mobile, self.biz_type, biz_label, self.car_id)

    # ==================== 内部方法 ====================

    def _build_hint_content(self):
        """构造 Yg-Header-Hint-Content 头（Base64 编码的 JSON）。

        包含定位信息（loc_lat/loc_lng/loc_type）和城市 ID，
        确保后端识别司机当前城市为香港（city_id=514）。
        """
        latitude, longitude = self.initial_location()
        hint = {
            "app_timeout_ms": "15",
            "city_id": CITY_ID,
            "device_no": DEVICE_NO,
            "loc_lat": str(latitude),
            "loc_lng": str(longitude),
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
            # token 从 smsCodeLogin 响应获取，格式已为 access-token.xxx
            headers["Cookie"] = f"yg_access_token={self.token}"
        if sign:
            headers["Sign"] = sign
        return headers

    def _refresh_http_connections(self, purpose="出车"):
        """清理旧连接池，保留 Session 的 Cookie、认证与代理配置。"""
        for adapter in self.session.adapters.values():
            adapter.close()
        logger.info("【司机接口】%s前已清理旧 HTTP 连接池，保留登录态，不重发请求", purpose)

    def _post(self, uri, body, timeout=DEFAULT_TIMEOUT):
        """发送 POST 表单请求。

        自动添加 nonce、生成签名、发送请求、解析响应。
        遇到 10301 Token无效时自动重新登录一次并重发，不中断流程。
        """
        def _do():
            url = f"{self.base_url}{uri}"
            sign_params = dict(body)
            nonce = str(int(time.time() * 1000))
            sign_params["nonce"] = nonce
            sign = _generate_sign(sign_params)
            final_body = dict(body)
            final_body["nonce"] = nonce
            headers = self._build_headers(sign=sign)
            if uri in (PATH_HANDLE_WORK_STATUS, PATH_SEND_CODE, PATH_SMS_CODE_LOGIN):
                headers["Connection"] = "close"
            request_options = {"timeout": timeout}
            if uri in (PATH_SEND_CODE, PATH_SMS_CODE_LOGIN):
                request_options["allow_redirects"] = False
            logger.info("【司机接口】POST %s", uri)
            try:
                resp = self.session.post(url, data=final_body, headers=headers, **request_options)
            except requests.exceptions.RequestException as exc:
                if uri in (PATH_SEND_CODE, PATH_SMS_CODE_LOGIN):
                    raise DriverLoginTransportError(uri, exc) from None
                if (uri == PATH_HANDLE_WORK_STATUS
                        and isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout))):
                    raise DriverRequestOutcomeUnknown(
                        "司机出车/收车请求连接中断或超时，执行结果未知；"
                        "停止，不自动重发、不重新下单或支付，请先核验远端状态"
                    ) from None
                if isinstance(exc, requests.exceptions.ConnectionError):
                    raise RuntimeError(f"无法连接 {self.base_url}: {exc}") from exc
                raise
            logger.info("【司机接口】响应 status=%d", resp.status_code)
            return self._parse_response(resp)
        return self._with_token_retry(_do)

    def _get(self, uri, query_params=None, timeout=DEFAULT_TIMEOUT, *, refresh_token=True):
        """发送 GET 请求。

        自动添加 nonce、生成签名、发送请求、解析响应。
        遇到 10301 Token无效时自动重新登录一次并重发，不中断流程。
        """
        def _do():
            url = f"{self.base_url}{uri}"
            sign_params = dict(query_params or {})
            nonce = str(int(time.time() * 1000))
            sign_params["nonce"] = nonce
            sign = _generate_sign(sign_params)
            send_params = dict(query_params or {})
            send_params["nonce"] = nonce
            headers = self._build_headers(sign=sign)
            logger.info("【司机接口】GET %s", uri)
            try:
                resp = self.session.get(url, params=send_params, headers=headers, timeout=timeout)
            except requests.exceptions.ConnectionError as e:
                raise RuntimeError(f"无法连接 {self.base_url}: {e}") from e
            logger.info("【司机接口】响应 status=%d", resp.status_code)
            return self._parse_response(resp)
        return self._with_token_retry(_do) if refresh_token else _do()

    def _with_token_retry(self, action):
        """执行请求，遇到 10301 Token无效时自动重新登录一次后重试。"""
        try:
            return action()
        except DriverBusinessError as exc:
            if self.token and exc.code == 10301:
                logger.warning("【司机接口】返回 Token无效，重新登录后重试")
                self.login()
                return action()
            raise

    def _parse_response(self, resp):
        """解析 HTTP 响应为 JSON 并校验业务码。"""
        if not 200 <= resp.status_code < 300:
            raise RuntimeError(f"司机接口 HTTP 失败: status={resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError("司机接口响应为空或非 JSON，不认定业务成功") from None
        if not isinstance(data, dict):
            raise RuntimeError("司机接口响应格式不正确")
        code_val = data.get("code")
        if code_val not in (10000, 0, 200):
            message = data.get("message") or data.get("msg") or "服务端未提供错误说明"
            if not isinstance(message, str):
                message = "服务端错误说明格式不正确"
            for secret in (self.token, self.mobile, self.code):
                if secret:
                    message = message.replace(str(secret), "[REDACTED]")
            message = re.sub(r"(?i)((?:access_token|refresh_token|token|cookie|password|authorization|secret|sign)"
                             r"\s*[:=]\s*)[^\s,;]+", r"\1[REDACTED]", message)
            message = " ".join(message.split())[:300]
            raise DriverBusinessError(code_val, message)

        return data

    # ==================== 登录 ====================

    def _login_request(self, uri, body):
        if uri not in (PATH_SEND_CODE, PATH_SMS_CODE_LOGIN):
            raise ValueError("登录网络恢复仅允许验证码发送和登录接口")
        phase = "验证码发送" if uri == PATH_SEND_CODE else "验证码登录"
        for attempt in range(2):
            try:
                return self._post(uri, body)
            except DriverBusinessError:
                raise
            except (RuntimeError, requests.exceptions.RequestException) as exc:
                if isinstance(exc, DriverLoginTransportError):
                    detail = str(exc)
                    if exc.retry_safe and attempt == 0:
                        logger.warning("【司机接口】%s；仅清理连接后重试一次，不重跑订单或支付", detail)
                        self._refresh_http_connections(purpose="登录恢复")
                        time.sleep(1)
                        continue
                else:
                    detail = _exception_summary(exc)
                if isinstance(exc, DriverLoginTransportError):
                    exc.args = (f"司机{phase}未确认成功（{detail}），停止；"
                                "不使用旧验证码登录，不下单或支付",)
                    # 保留分类和脱敏文案；局部重试耗尽不能升级为整例重试。
                    raise exc from None
                raise DriverLoginError(f"司机{phase}未确认成功（{detail}），停止；"
                                       "不使用旧验证码登录，不下单或支付") from None

    def login(self):
        """司机登录获取 token。

        流程：
        1. POST /driverApi/passport/sendCode 发送验证码
        2. POST /driverApi/passport/smsCodeLogin 验证码登录，返回 token

        :return: token 字符串
        :raises: RuntimeError 当手机号/验证码未配置或登录失败时
        """
        if not self.mobile:
            raise DriverLoginError("司机手机号未配置，请在 config/JRYG_settings.yaml driver.mobile 设置")
        if not self.code:
            raise DriverLoginError("司机验证码未配置，请在 config/JRYG_settings.yaml driver.code 设置")

        logger.info("【司机接口】登录: mobile=%s", self.mobile)

        self.token = None
        self.driver_id = None
        for attempt in range(2):
            self._refresh_http_connections(purpose="登录")
            self._login_request(PATH_SEND_CODE, {
                "country_code": AREA_CODE,
                "business_type": "driver_login_code",
                "mobile": self.mobile,
            })
            try:
                data = self._login_request(PATH_SMS_CODE_LOGIN, {
                    "country_code": AREA_CODE,
                    "code": self.code,
                    "codeType": "0",
                    "mobile": self.mobile,
                })
                break
            except DriverBusinessError as exc:
                if exc.code != 23017 or attempt != 0:
                    raise
                logger.warning("【司机接口】验证码已过期，仅重新发送并登录一次，不重跑订单或支付")

        # token 在 data.sign_info.access_token
        sign_info = (data.get("data") or {}).get("sign_info") or {}
        token = sign_info.get("access_token")
        if not token:
            raise DriverLoginError("司机登录响应未返回有效token，停止，不下单或支付")

        login_data = data.get("data") or {}
        driver_info = login_data.get("driver_info")
        driver_id = driver_info.get("driver_id") if isinstance(driver_info, dict) else None
        if (type(driver_id) not in (int, str) or not str(driver_id).isdigit() or int(driver_id) <= 0):
            self.token = None
            self.driver_id = None
            raise DriverLoginError("司机登录未返回有效司机 driver_id；当前接口辅助不能确认该账号可出车，"
                               "停止，不进行乘客支付或下单。请检查 driver.mobile 的司机注册、审核及绑定状态")
        self.driver_id = int(driver_id)
        self.token = token
        logger.info("【司机接口】登录成功，已确认有效司机，token 已获取")
        return token

    def login_as_mobile(self, mobile, code=None):
        """用指定手机号登录司机端（用于订单派给其他司机时接管操作）。

        复用 login() 的流程，但使用传入的 mobile 而非 self.mobile。
        登录后替换 self.token / self.mobile，后续 serviceChange / confirmBill
        都将以该司机身份执行。

        :param mobile: 司机手机号（8 位，不含区号）
        :param code: 验证码；留空使用 self.code（测试环境固定 123456）
        :return: token 字符串
        """
        code = code or self.code or "123456"
        old_mobile = self.mobile
        self.mobile = mobile
        try:
            token = self.login()
        except Exception:
            self.mobile = old_mobile
            raise
        return token

    # ==================== 出车 ====================

    def initial_location(self):
        location = (SETTINGS.get("driver_api") or {}).get("start_location")
        if not isinstance(location, dict):
            raise RuntimeError("司机初始定位未配置，禁止使用旧地点出车")
        try:
            latitude = float(location["latitude"])
            longitude = float(location["longitude"])
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("蟹洞 Crab Cave 经纬度未核实，请提供地图定位，停止，不出车或下单") from None
        if not (22 <= latitude <= 23 and 113 <= longitude <= 115):
            raise RuntimeError("司机初始定位不在香港范围，停止，不出车或下单")
        return latitude, longitude

    @staticmethod
    def _outcar_data(response):
        if (not isinstance(response, dict) or type(response.get("code")) is not int
                or response["code"] not in (10000, 0, 200) or not isinstance(response.get("data"), dict)):
            raise RuntimeError("司机出车响应未确认成功，停止，不启动听单")
        return response["data"]

    @staticmethod
    def _positive_car_id(value):
        if type(value) not in (int, str) or not str(value).isdigit() or int(value) <= 0:
            raise RuntimeError("司机出车车辆 ID 无效，停止，不任意选车")
        return int(value)

    @classmethod
    def _select_outcar_vehicle(cls, data, biz_type=1, preferred_car_id=0):
        """从出车异常的车辆选择列表中选取一辆车。

        :param data: 出车响应的 data 字段。
        :param biz_type: 业务类型，1=出租车，2=网约车。
        :param preferred_car_id: 优先选择的车辆 ID；0 表示选默认车。
        :return: 选中的 car_id。
        """
        exceptions = data.get("exception_list")
        if (not isinstance(exceptions, list) or len(exceptions) != 1
                or not isinstance(exceptions[0], dict) or exceptions[0].get("type") != 100):
            raise RuntimeError("司机出车存在未处理的业务异常，停止，不重复出车")
        groups = exceptions[0].get("car_list")
        if not isinstance(groups, list):
            raise RuntimeError("司机出车缺少车辆选择列表")
        vehicles = []
        for group in groups:
            if not isinstance(group, dict):
                raise RuntimeError("司机出车车辆分组格式不正确")
            if group.get("biz_type") != biz_type:
                continue
            cars = group.get("cars")
            if not isinstance(cars, list) or any(not isinstance(car, dict) for car in cars):
                biz_label = "出租车" if biz_type == 1 else "网约车"
                raise RuntimeError(f"司机{biz_label}车辆列表格式不正确")
            vehicles.extend(cars)
        ids = [cls._positive_car_id(car.get("car_id")) for car in vehicles]
        if not ids or len(set(ids)) != len(ids):
            biz_label = "出租车" if biz_type == 1 else "网约车"
            raise RuntimeError(f"司机没有唯一可用的{biz_label}车辆列表")
        if preferred_car_id:
            matched = [cid for cid in ids if cid == preferred_car_id]
            if len(matched) != 1:
                biz_label = "出租车" if biz_type == 1 else "网约车"
                raise RuntimeError(f"指定的{biz_label} car_id={preferred_car_id} 不在可用列表中")
            return preferred_car_id
        defaults = [car for car in vehicles if car.get("default_outcar") is True]
        if len(defaults) == 1:
            return cls._positive_car_id(defaults[0]["car_id"])
        if len(vehicles) == 1:
            return ids[0]
        biz_label = "出租车" if biz_type == 1 else "网约车"
        raise RuntimeError(f"司机有多辆{biz_label}且默认出车车辆不唯一，停止，不任取第一辆")

    def go_online(self):
        """处理一次明确的选车提示；回读出车状态确认上线后启动位置上报。"""
        latitude, longitude = self.initial_location()
        biz_label = "出租车" if self.biz_type == 1 else "网约车"
        logger.info("【司机接口】申请出车（%s），定位：蟹洞 Crab Cave(%s, %s)",
                    biz_label, latitude, longitude)
        body = {"car_id": str(self.car_id) if self.car_id else "0", "event_source": "1",
                "lat": latitude, "lng": longitude, "status": HANDLE_ONLINE}
        self._refresh_http_connections()
        response = self._post(PATH_HANDLE_WORK_STATUS, body)
        data = self._outcar_data(response)
        selected_car_id = None
        if data.get("exception") is True:
            selected_car_id = self._select_outcar_vehicle(data, biz_type=self.biz_type,
                                                          preferred_car_id=self.car_id)
            logger.info("【司机接口】服务端要求选择出车车辆，确认%s car_id=%s", biz_label, selected_car_id)
            response = self._post(PATH_HANDLE_WORK_STATUS, dict(body, car_id=str(selected_car_id)))
            data = self._outcar_data(response)
        if data.get("exception") is not False or data.get("exception_list") != []:
            raise RuntimeError("司机出车业务未完成，停止，不重复选车或启动听单")
        car_info = data.get("car_info")
        if not isinstance(car_info, dict) or car_info.get("biz_type") != self.biz_type:
            raise RuntimeError(f"司机出车未确认{biz_label}车型，停止")
        car_id = self._positive_car_id(car_info.get("car_id"))
        if selected_car_id is not None and car_id != selected_car_id:
            raise RuntimeError("司机出车返回车辆与本次选择不一致，停止")
        status = self._outcar_data(self._get(PATH_OUT_CAR_STATUS)).get("is_online")
        if type(status) is not int or status != 2:
            actual = repr(status) if type(status) in (int, bool) or status is None else f"<{type(status).__name__}>"
            raise RuntimeError(f"司机出车状态回读未确认在线：is_online 预期2（已出车），实际{actual}；"
                               "停止，不重复出车或继续派单")
        logger.info("【司机接口】已确认%s出车成功且在线，car_id=%s，is_online=2", biz_label, car_id)
        self._start_socket_location()
        return response

    def go_offline(self):
        """收车（下线）。

        POST /driverApi/home/v1/handleWorkStatus
        参数：car_id=0&event_source=1&lat=xxx&lng=xxx&nonce=xxx&status=0
        """
        logger.info("【司机接口】收车（下线）")
        # 停止 Socket 位置上报
        self._stop_socket_location()
        data = self._post(PATH_HANDLE_WORK_STATUS, {
            "car_id": "0",
            "event_source": "1",
            "lat": self.initial_location()[0],
            "lng": self.initial_location()[1],
            "status": HANDLE_OFFLINE,
        })
        logger.info("【司机接口】已收车")
        return data

    def _start_socket_location(self):
        """启动 Socket 长连接位置上报（复用 JRYG_Passenger_API_HK 的 JRYGSocketClient）。"""
        if not self.token:
            logger.warning("【司机Socket】未登录，跳过位置上报")
            return
        if self._socket and getattr(self._socket, "connected", False):
            logger.info("【司机Socket】已在运行中，跳过")
            return
        if _JRYGSocketClient is None:
            logger.warning("【司机Socket】JRYGSocketClient 未加载，跳过位置上报；"
                           "调度引擎可能因坐标时效不通过而不派单")
            return
        latitude, longitude = self.initial_location()
        self._socket = _JRYGSocketClient(
            self.token,
            lat=latitude,
            lng=longitude,
        )
        if not self._socket.connect():
            logger.warning("【司机Socket】连接失败，调度引擎可能无法派单")
        else:
            logger.info("【司机Socket】位置上报已启动（lat=%s, lng=%s）",
                        self.initial_location()[0], self.initial_location()[1])

    def _stop_socket_location(self):
        """停止 Socket 位置上报。"""
        if self._socket:
            try:
                self._socket.disconnect()
            except Exception:
                pass
            self._socket = None

    # ==================== 等待派单 ====================

    def wait_for_dispatch(self, max_wait=None):
        """轮询等待派单。

        GET /driverApi/order/polling
        当返回有订单信息时，解析订单号并返回。

        :param max_wait: 最大等待秒数；留空使用 POLLING_MAX_WAIT
        :return: 订单号字符串
        :raises: RuntimeError 当超时无派单时
        """
        max_wait = max_wait or POLLING_MAX_WAIT
        logger.info("【司机接口】等待派单，最多 %d 秒", max_wait)

        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            data = self._get(PATH_POLLING, query_params={"order_type": "0"},
                             timeout=max(0.1, min(DEFAULT_TIMEOUT, remaining)))
            candidate = _dispatch_orders(data, allow_empty=True)
            if candidate:
                order_no, order_data = candidate
                self.order_no = order_no
                self._dispatched_order_status = order_data.get("order_status", 0)
                self._dispatched_service_status = order_data.get("order_service_status", 0)
                logger.info("【司机接口】收到派单: orderNo=%s, order_status=%s, service_status=%s",
                            order_no, self._dispatched_order_status, self._dispatched_service_status)
                return order_no
            time.sleep(min(POLLING_INTERVAL, max(0, deadline - time.monotonic())))

        raise RuntimeError(f"等待派单超时（{max_wait}秒），未收到订单")

    # ==================== 接单 ====================

    def accept_order(self, order_no=None):
        """接单。

        POST /driverApi/order/grab

        如果 polling 返回的 order_status 已经是 3（已自动派单+接单），
        则跳过 grab，直接返回。

        :param order_no: 订单号；留空使用 wait_for_dispatch 获取的
        """
        order_no = order_no or self.order_no
        if not order_no:
            raise RuntimeError("接单需要订单号，请先调用 wait_for_dispatch 或传入 order_no")

        try:
            dispatched_status = int(getattr(self, "_dispatched_order_status", 0))
        except (TypeError, ValueError):
            raise RuntimeError("派单状态格式不正确，不能判断是否接单") from None
        if dispatched_status > 3:
            raise RuntimeError("派单已超出新接单阶段，不接续或冒用旧订单")
        if dispatched_status == 3:
            logger.info("【司机接口】订单 %s 已自动派单(status=%s)，跳过 grab",
                        order_no, dispatched_status)
            self.order_no = order_no
            return {"code": 10000, "data": {}, "message": "auto-dispatched"}

        logger.info("【司机接口】接单: orderNo=%s", order_no)
        data = self._post(PATH_ORDER_GRAB, {"order_no": order_no})
        self.order_no = order_no
        logger.info("【司机接口】已接单")
        return data

    # ==================== 订单流转 ====================

    # 非行程中状态流转间隔（秒）
    FLOW_INTERVAL_NORMAL = 3
    # 行程中状态后等待间隔（秒）——给乘客端足够时间展示行程过程
    FLOW_INTERVAL_ONBOARD = 30

    def depart(self):
        """出发接乘客。

        POST /driverApi/order/serviceChange → service_status=1
        """
        logger.info("【司机接口】出发接乘客")
        data = self._post(PATH_SERVICE_CHANGE, {
            "order_no": self.order_no,
            "service_status": STATUS_DEPARTURE,
            "latitude": self.initial_location()[0],
            "longitude": self.initial_location()[1],
        })
        logger.info("【司机接口】已出发")
        return data

    def arrive_pickup(self):
        """到达上车点。

        POST /driverApi/order/serviceChange → service_status=2
        """
        logger.info("【司机接口】到达上车点")
        data = self._post(PATH_SERVICE_CHANGE, {
            "order_no": self.order_no,
            "service_status": STATUS_ARRIVAL,
            "latitude": self.initial_location()[0],
            "longitude": self.initial_location()[1],
        })
        logger.info("【司机接口】已到达上车点")
        return data

    def pickup_passenger(self):
        """接载乘客（已上车，行程中）。

        POST /driverApi/order/serviceChange → service_status=3
        """
        logger.info("【司机接口】接载乘客（行程中）")
        data = self._post(PATH_SERVICE_CHANGE, {
            "order_no": self.order_no,
            "service_status": STATUS_ONBOARD,
            "latitude": self.initial_location()[0],
            "longitude": self.initial_location()[1],
        })
        logger.info("【司机接口】已接载乘客，等待 %d 秒后继续到达目的地", self.FLOW_INTERVAL_ONBOARD)
        return data

    def arrive_destination(self, dest_lat=None, dest_lng=None):
        """到达目的地。

        POST /driverApi/order/serviceChange → service_status=4

        :param dest_lat: 本次订单目的地纬度
        :param dest_lng: 本次订单目的地经度
        """
        if dest_lat is None or dest_lng is None:
            raise RuntimeError("必须使用本次订单目的地坐标，禁止使用旧终点结束行程")
        logger.info("【司机接口】到达目的地 (%s, %s)", dest_lat, dest_lng)

        # 先更新 Socket 位置到目的地附近
        if self._socket:
            try:
                self._socket.lat = float(dest_lat)
                self._socket.lng = float(dest_lng)
                # 等待位置上报生效（行程中状态后需等待30秒让乘客端展示行程过程）
                logger.info("【司机接口】位置已更新到目的地附近，等待 %d 秒后结束行程",
                            self.FLOW_INTERVAL_ONBOARD)
                time.sleep(self.FLOW_INTERVAL_ONBOARD)
            except Exception:
                pass

        data = self._post(PATH_SERVICE_CHANGE, {
            "order_no": self.order_no,
            "service_status": STATUS_DESTINATION,
            "latitude": dest_lat,
            "longitude": dest_lng,
        })
        logger.info("【司机接口】已到达目的地")
        return data

    # ==================== 确认账单 ====================

    def confirm_bill(self, fare=None, surcharge=None):
        """确认账单。

        POST /driverApi/order/confirmBill

        包车（charter）：不传金额，直接确认。
        打表（meter）：传入车费和附加费。

        :param fare: 车费（打表必传，如 "5"）
        :param surcharge: 附加费（可选，如 "0"）
        """
        body = {"order_no": self.order_no}
        if fare is not None:
            body["order_amount"] = fare
        if surcharge is not None:
            body["other_amount"] = surcharge

        logger.info("【司机接口】确认账单: orderNo=%s, fare=%s, surcharge=%s",
                    self.order_no, fare, surcharge)
        data = self._post(PATH_CONFIRM_BILL, body)
        logger.info("【司机接口】账单已确认")
        return data

    # ==================== 查询方法 ====================

    def get_serving_order(self):
        """获取当前服务订单。

        GET /driverApi/order/servingOrder
        """
        data = self._get(PATH_SERVING_ORDER, query_params={"gaode_imei": "##amap4a0898c0-4419-4a7d-8e4c-6c9b152780ef"})
        order_data = data.get("data") or {}
        order_no = order_data.get("order_no") or order_data.get("orderNo")
        if order_no and not self.order_no:
            self.order_no = order_no
        return data

    def get_order_detail(self, order_no=None):
        """获取订单详情。

        GET /driverApi/order/newDetail
        """
        order_no = order_no or self.order_no
        data = self._get(PATH_ORDER_NEW_DETAIL, query_params={"order_no": order_no})
        return data

    def get_out_car_status(self):
        """获取出车状态。

        GET /driverApi/home/outCarStatus
        """
        data = self._get(PATH_OUT_CAR_STATUS)
        return data

    # ==================== 一键流程 ====================

    def run_full_flow(self, car_type="meter", fare=None, surcharge=None):
        """执行完整司机端接口流程（出车→接单→流转→账单）。

        :param car_type: 车型 "meter"（打表）或 "charter"（包车）或 "online"（网约车经济型）
        :param fare: 车费（打表必传）
        :param surcharge: 附加费（可选）
        :return: 订单号
        """
        if not self.token:
            self.login()

        self.go_online()
        order_no = self.wait_for_dispatch()
        self.accept_order(order_no)
        self.depart()
        self.arrive_pickup()
        self.pickup_passenger()
        self.arrive_destination()

        if car_type == "meter":
            self.confirm_bill(fare=fare or "5", surcharge=surcharge or "0")
        else:
            self.confirm_bill()

        logger.info("【司机接口】全流程完成: orderNo=%s", order_no)
        return order_no


class DriverAPIFlow:
    """乘客 UI 的司机接口辅助，沿用公共编排阶段，不连接司机 WDA。"""

    backend = "api"

    def __init__(self, args, api=None):
        self.args = args
        if api is None:
            driver_api_cfg = SETTINGS.get("driver_api") or {}
            biz_type = driver_api_cfg.get("biz_type", 1)
            car_id = driver_api_cfg.get("car_id", 0)
            self.api = DriverAPI(mobile=args.mobile, code=args.code,
                                 biz_type=biz_type, car_id=car_id)
        else:
            self.api = api
        self.order_no = None
        self.last_phase = "unknown"
        self.awaiting_new_order = False
        self.completed_before_run = set()
        self.bound_order_no = None
        self.completion_verification = None
        self._bill_attempted = False
        self._cash_attempted = False
        self._prepared = False
        self._online_attempted = False

    @staticmethod
    def _order_number(response, allow_empty=False):
        candidate = _dispatch_orders(response, allow_empty=allow_empty)
        return candidate[0] if candidate else None

    def _require_location(self):
        socket = self.api._socket
        if socket is None or not socket.confirm_location(timeout=self.args.step_timeout):
            raise RuntimeError("司机定位与心跳回执未确认，停止，不继续下单或流转")

    def prepare(self, *, allow_existing_inspection=False):
        """登录后只读检查；显式检查模式仅允许转乘客查看，绝不出车或接续旧单。"""
        self.api.initial_location()
        self.last_phase = "login"
        self.api.login()
        self.last_phase = "prepared"
        pending = set()
        for response, allow_empty in ((self.api.get_serving_order(), False),
                                      (self.api._get(PATH_POLLING, {"order_type": "0"}), True)):
            old_order = self._order_number(response, allow_empty=allow_empty)
            if old_order:
                self.completed_before_run.add(str(old_order))
                pending.add(str(old_order))
                if not allow_existing_inspection:
                    raise DriverExistingOrderError("司机存在遗留或已派发订单，阻断新单；保留现场，不接续、不取消")
        self.pending_existing_orders = pending
        self.api.order_no = None
        self._prepared = not pending
        self.last_phase = "prepared"
        return False

    def verify_no_existing_orders(self):
        """旧单处理后只读复查；不重新登录、不改司机状态，未清空不得创建新单。"""
        if not getattr(self, "pending_existing_orders", set()):
            return
        for path, params, allow_empty in ((PATH_SERVING_ORDER, {}, False),
                                          (PATH_POLLING, {"order_type": "0"}, True)):
            response = self.api._get(path, params, timeout=min(DEFAULT_TIMEOUT, 10), refresh_token=False)
            if not isinstance(response, dict) or type(response.get("code")) is not int or response["code"] not in (10000, 0, 200):
                raise DriverExistingOrderError("司机旧单复查失败，不创建新单")
            if self._order_number(response, allow_empty=allow_empty):
                raise DriverExistingOrderError("司机仍有遗留或已派发订单，不创建新单")
        self.pending_existing_orders = set()
        self._prepared = True

    def ensure_online(self, resume_existing=False):
        """乘客下单成功后出车；保留直接调用时的准备步骤兼容。"""
        if self._online_attempted:
            raise RuntimeError("司机出车已尝试，禁止重复出车或重新下单")
        if getattr(self, "pending_existing_orders", set()):
            raise DriverExistingOrderError("司机旧单尚未完成复核，不出车、不重新登录")
        if not self._prepared:
            self.prepare()
        self._online_attempted = True
        self.api.go_online()
        self._require_location()
        self.last_phase = "online"
        self.awaiting_new_order = True
        return False

    def _detail_order(self, response, required_fields, description):
        if not self.bound_order_no or self.order_no != self.bound_order_no:
            raise RuntimeError("没有绑定本次订单，不能读取详情或继续流转")
        data = response.get("data") if isinstance(response, dict) else None
        order = data.get("order", data) if isinstance(data, dict) else None
        if not isinstance(order, dict) or not all(key in order for key in required_fields):
            raise RuntimeError(f"{description}缺少必要字段，停止，不判定业务成功")
        returned = {str(value[key]) for value in (data, order)
                    for key in ("order_no", "orderNo", "orderCode") if value.get(key)}
        if returned and returned != {self.bound_order_no}:
            raise RuntimeError(f"{description}明确返回其他订单或冲突订单号，停止")
        if not returned:
            if getattr(self, "require_returned_order_no", False) is True:
                raise RuntimeError("旧单恢复要求服务端明确返回同一订单号，缺失时只读阻断")
            logger.info("【司机接口】%s未回传订单号，使用本次绑定查询，不比对司机身份", description)
        return order

    def _service_order(self):
        response = self.api._get(PATH_SERVICE_DETAIL, {"order_no": self.bound_order_no})
        return self._detail_order(response, ("start_lat", "start_lng", "end_lat", "end_lng"), "服务详情")

    def run(self, on_accepted=None):
        if not self.awaiting_new_order or self.bound_order_no:
            raise RuntimeError("司机接口仅处理本轮新派单，不重复接单或提交账单")
        self._require_location()
        try:
            order_no = self.api.wait_for_dispatch(max_wait=self.args.dispatch_timeout)
        except RuntimeError as exc:
            if "等待派单超时" in str(exc):
                from ui_framework.JRYG_driver_ui import DriverDispatchTimeout
                raise DriverDispatchTimeout("司机接口等待派单超时，不重新下单") from exc
            raise
        self.order_no = str(order_no)
        if self.order_no in self.completed_before_run:
            raise RuntimeError("派单是启动前旧订单，不能作为本次结果")
        self.bound_order_no = self.order_no
        self.awaiting_new_order = False
        self.api.accept_order(self.order_no)
        self.last_phase = "departure"
        if on_accepted is not None:
            on_accepted()
        if self.args.stop_after == "accepted":
            return
        time.sleep(self.api.FLOW_INTERVAL_NORMAL)
        order = self._service_order()
        try:
            start_lat, start_lng = float(order["start_lat"]), float(order["start_lng"])
            end_lat, end_lng = float(order["end_lat"]), float(order["end_lng"])
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("订单起终点坐标缺失，停止，不使用固定地点冒充本次行程") from None
        self.api._socket.lat, self.api._socket.lng = start_lat, start_lng
        self._require_location()
        self.api._post(PATH_SERVICE_CHANGE, {"order_no": self.order_no,
                       "service_status": STATUS_ARRIVAL, "latitude": start_lat, "longitude": start_lng})
        self.last_phase = "pickup"
        time.sleep(self.api.FLOW_INTERVAL_NORMAL)
        self.api._post(PATH_SERVICE_CHANGE, {"order_no": self.order_no,
                       "service_status": STATUS_ONBOARD, "latitude": start_lat, "longitude": start_lng})
        self.last_phase = "onboard"
        time.sleep(self.api.FLOW_INTERVAL_ONBOARD)
        self.api._socket.lat, self.api._socket.lng = end_lat, end_lng
        self._require_location()
        self.api._post(PATH_SERVICE_CHANGE, {"order_no": self.order_no,
                       "service_status": STATUS_DESTINATION, "latitude": end_lat, "longitude": end_lng})
        self.last_phase = "bill"
        self._bill_attempted = True
        bill_amount = None
        if self.args.car_type == "meter" and self.args.fare not in (None, "") and self.args.surcharge not in (None, ""):
            from decimal import Decimal, InvalidOperation

            try:
                fare, surcharge = Decimal(str(self.args.fare)), Decimal(str(self.args.surcharge))
                if not fare.is_finite() or not surcharge.is_finite() or fare < 0 or surcharge < 0 or fare + surcharge <= 0:
                    raise InvalidOperation
                bill_amount = format(fare + surcharge, "f")
            except InvalidOperation:
                raise RuntimeError("同单账单金额非法，不提交账单或付款") from None
        self.api.confirm_bill(fare=self.args.fare if self.args.car_type == "meter" else None,
                              surcharge=self.args.surcharge if self.args.car_type == "meter" else None)
        self.submitted_bill = {"order_no": self.bound_order_no, "amount": bill_amount}
        self.last_phase = "unpaid"
        if self.args.payment == "cash":
            if not self.args.cash_collected or self._cash_attempted:
                raise RuntimeError("现金收款未授权或已提交，禁止重复确认")
            self._cash_attempted = True
            self.api._post(PATH_SERVICE_CHANGE, {"order_no": self.order_no,
                           "service_status": STATUS_CONFIRM, "latitude": end_lat, "longitude": end_lng})

    def query_bound_order_status(self):
        """单次只读诊断，不出车/接单/提交账单/收款/重新登录，也不修改完成凭据。"""
        bound = self.bound_order_no if isinstance(self.bound_order_no, str) and self.bound_order_no.strip() else None
        snapshot = {"order_no": bound, "resolution": "unknown", "source": "unavailable",
                    "order_status": None, "pay_status": None}
        if not bound or self.order_no != bound or self.awaiting_new_order:
            return snapshot
        try:
            response = self.api._get(PATH_TRIP_DETAIL, {"order_no": bound},
                                     timeout=min(DEFAULT_TIMEOUT, 10), refresh_token=False)
            if not isinstance(response, dict) or type(response.get("code")) is not int or response["code"] not in (10000, 0, 200):
                return snapshot
            order = self._detail_order(response, ("order_status", "pay_status"), "只读行程回查")
            values = [order["order_status"], order["pay_status"]]
            if any(type(value) is not int for value in values):
                return snapshot
            status, paid = values
            snapshot.update(order_status=status, pay_status=paid, source=PATH_TRIP_DETAIL,
                            resolution="completed_paid" if status == 8 and paid == 1 else "unresolved")
        except Exception as exc:
            logger.warning("【司机接口】绑定订单只读回查失败（%s），状态未知，禁止重付", type(exc).__name__)
        return snapshot

    def wait_completed(self):
        """总时限内有界重试同订单GET；只有完整完成/已支付凭据才返回。"""
        if not self.bound_order_no or self.order_no != self.bound_order_no or self.awaiting_new_order:
            raise RuntimeError("没有绑定本次新订单，不能核验完成结果")
        bound = self.bound_order_no
        deadline = time.monotonic() + self.args.payment_timeout
        retries = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if self.bound_order_no != bound or self.order_no != bound or self.awaiting_new_order:
                raise RuntimeError("支付核验期间订单绑定发生变化，停止，不查询其他订单")
            # connect和read共同受剩余预算约束，不延长payment_timeout。
            request_timeout = min(DEFAULT_TIMEOUT, remaining / 2)
            try:
                response = self.api._get(PATH_TRIP_DETAIL, {"order_no": bound},
                                         timeout=(request_timeout, request_timeout), refresh_token=False)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, RuntimeError) as exc:
                if not _completion_read_retryable(exc):
                    raise
                if retries >= COMPLETION_READ_RETRIES:
                    logger.warning("【司机接口】同订单支付只读核验网络重试已耗尽（%s）；不重付、不重提账单",
                                   _exception_summary(exc))
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("同订单支付只读核验网络异常且总时限已到，不重复付款") from exc
                retries += 1
                logger.warning("【司机接口】同订单支付只读核验网络异常（%s），准备重试GET %d/%d，order=%s；不重新登录、不重付、不重提账单",
                               _exception_summary(exc), retries, COMPLETION_READ_RETRIES, bound)
            else:
                if time.monotonic() >= deadline:
                    break
                if self.bound_order_no != bound or self.order_no != bound or self.awaiting_new_order:
                    raise RuntimeError("支付核验期间订单绑定发生变化，停止，不使用错单凭据")
                order = self._detail_order(response, ("order_status", "pay_status"), "行程详情")
                if type(order["order_status"]) is not int or type(order["pay_status"]) is not int:
                    raise RuntimeError("行程详情状态必须是原始整数，停止，不转换或猜测支付成功")
                if order["order_status"] == 8 and order["pay_status"] == 1:
                    self.completion_verification = {"order_no": bound,
                                                    "order_status": 8, "pay_status": 1,
                                                    "source": PATH_TRIP_DETAIL}
                    self.last_phase = "complete"
                    return self.completion_verification
            time.sleep(min(POLLING_INTERVAL, max(0, deadline - time.monotonic())))
        raise TimeoutError("本次订单未在时限内完成且支付，不重提账单、不重复付款")

    def snapshot(self, name):
        logger.info("【司机接口状态】%s | phase=%s | order=%s", name, self.last_phase, self.order_no)

    def close(self):
        self.api._stop_socket_location()
        self.api.session.close()
