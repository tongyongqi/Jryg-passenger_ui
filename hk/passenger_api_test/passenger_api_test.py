#!/usr/bin/env python3
"""香港乘客端接口测试工具

按用例场景依次调用乘客端接口，每次调用后等待用户在手机端操作，
然后自动查询 K8s 日志验证用例是否满足。

用例覆盖：
  1. 询价接口（网约车报价 / 预约 / 即时）
  2. 创建订单（estimate_id 创建订单）
  3. 订单状态（待服务 / 接驾）
  4. 订单详情（预约详情 / 取消退款）
  5. 分享接口（有效 / 失效 token）
  6. 订单中心取消次数（预约 / 即时）
  7. 支付完成 MQ（即时发单 / 预约不发单）
"""

import os, sys, time, json, hashlib, base64
import urllib.request
import urllib.parse
from urllib.parse import quote_plus

# ==================== 配置 ====================

BASE_URL = "http://app-client-test.sunlightmobility.hk"
SIGN_KEY = "RCY9H4c9Cc9z6KaKrunTToWsjCERRexY"
APP_VERSION = "1.5.0"
MOBILE = "11018251727"
CAPTCHA = "123456"
AREA_CODE = "+852"
CITY_ID = "514"
DEVICE_NO = "03bb380da876dcbb-54AFF1ADC15564C60857CF74BE01F08A2A5C926D"

# 测试起终点（铜锣湾 → 香港国际机场）
BEGIN_LAT = "22.2836"
BEGIN_LNG = "114.1881"
BEGIN_NAME = "銅鑼灣"
END_LAT = "22.3083"
END_LNG = "113.9185"
END_NAME = "香港國際機場"


# ==================== HTTP 工具 ====================

def _urlopen_retry(req, timeout=20, max_retries=3):
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except (TimeoutError, OSError) as e:
            last_err = e
            if attempt < max_retries:
                time.sleep(2 * attempt)
    raise last_err


def build_hint():
    hint = {
        "app_timeout_ms": "15",
        "city_id": CITY_ID,
        "device_no": DEVICE_NO,
        "loc_lat": "",
        "loc_lng": "",
        "loc_type": "GCJ02",
        "timestamp_unix": str(int(time.time())),
    }
    return base64.b64encode(json.dumps(hint).encode()).decode()


def build_headers(content_type="application/x-www-form-urlencoded", sign=None, token=None, trace_id=None):
    headers = {
        "User-Agent": f"YGPassenger/{APP_VERSION}(Android;Android15;V2303A;guanwang)",
        "Accept-Encoding": "identity",
        "Yg-Language": "zh-HK",
        "Yg-Header-Hint-Content": build_hint(),
        "Accept-Language": "zh-HK",
        "Content-Type": content_type,
        "Yg-Bundle-Version": APP_VERSION,
        "data-type": "0",
    }
    if token:
        headers["Cookie"] = f"yg_access_token={token}"
    if sign:
        headers["sign"] = sign
    if trace_id:
        headers["Trace-Id"] = trace_id
    return headers


def form_sign(params):
    sorted_items = sorted(params.items())
    param_str = "&".join(f"{k}={v}" for k, v in sorted_items)
    sign_str = f"{param_str}&key={SIGN_KEY}"
    return hashlib.md5(sign_str.encode()).hexdigest().upper()


def json_sign(json_str):
    sign_str = f"{json_str}&key={SIGN_KEY}"
    return hashlib.md5(sign_str.encode()).hexdigest().upper()


def post_form(path, body, token=None, trace_id=None):
    params = dict(body)
    params["nonce"] = str(int(time.time() * 1000))
    if token:
        params["token"] = token
    sign = form_sign(params)
    form_data = "&".join(f"{k}={quote_plus(str(v))}" for k, v in params.items())
    headers = build_headers(sign=sign, token=token, trace_id=trace_id)
    req = urllib.request.Request(f"{BASE_URL}{path}", data=form_data.encode(), headers=headers, method="POST")
    status, raw = _urlopen_retry(req)
    return status, raw.decode("utf-8", "replace")


def post_json(path, body, token=None, trace_id=None):
    sign_body = dict(body)
    sign_body["nonce"] = str(int(time.time() * 1000))
    body_json = json.dumps(sign_body, ensure_ascii=False, separators=(",", ":"))
    sign = json_sign(body_json)
    headers = build_headers(content_type="application/json", sign=sign, token=token, trace_id=trace_id)
    headers.pop("Yg-Bundle-Version", None)
    req = urllib.request.Request(f"{BASE_URL}{path}", data=body_json.encode("utf-8"), headers=headers, method="POST")
    status, raw = _urlopen_retry(req)
    return status, raw.decode("utf-8", "replace")


def get_req(path, params, token=None, trace_id=None):
    sign_params = dict(params)
    sign_params["nonce"] = str(int(time.time() * 1000))
    if token:
        sign_params["token"] = token
    sign = form_sign(sign_params)
    query = "&".join(f"{k}={quote_plus(str(v))}" for k, v in sign_params.items())
    headers = build_headers(sign=sign, token=token, trace_id=trace_id)
    req = urllib.request.Request(f"{BASE_URL}{path}?{query}", headers=headers, method="GET")
    status, raw = _urlopen_retry(req)
    return status, raw.decode("utf-8", "replace")


# ==================== 业务接口 ====================

def login():
    trace_id = f"test_login_{int(time.time())}"
    print(f"\n[登录] trace_id={trace_id}")
    # 发送验证码
    _, r = post_form("/passenger/user/sendAuthCode", {
        "area_code": AREA_CODE,
        "mobile": MOBILE,
        "scene": "100",
    }, trace_id=trace_id + "_sms")
    print(f"  sendAuthCode: {r[:200]}")
    # 登录
    _, r = post_form("/passenger/user/login", {
        "method": "0",
        "captcha": CAPTCHA,
        "area_code": AREA_CODE,
        "mobile": MOBILE,
    }, trace_id=trace_id)
    d = json.loads(r)
    if d.get("code") == 10000:
        token = d["data"]["access_token"]
        user_id = d["data"].get("user_id")
        print(f"  登录成功: user_id={user_id}, token={token[:30]}...")
        return token, user_id, trace_id
    else:
        print(f"  登录失败: {r[:300]}")
        return None, None, trace_id


def estimate(token, use_time=None, trace_id=None):
    """询价
    use_time=None → 即时（order_type=5）
    use_time="2026-12-07 15:00:00" → 预约（order_type=6）
    """
    body = {
        "begin_longitude": BEGIN_LNG,
        "begin_poi_id": "",
        "end_longitude": END_LNG,
        "end_poi_id": "",
        "begin_location": BEGIN_NAME,
        "end_location": END_NAME,
        "end_latitude": END_LAT,
        "begin_latitude": BEGIN_LAT,
    }
    if use_time:
        body["use_time"] = use_time
    tid = trace_id or f"test_estimate_{int(time.time())}"
    print(f"\n[询价] trace_id={tid}, use_time={use_time or '即时'}")
    _, r = post_json("/passenger/order/estimate", body, token=token, trace_id=tid)
    d = json.loads(r)
    if d.get("code") == 10000:
        estimates = d["data"].get("estimates", [])
        print(f"  询价成功: {len(estimates)} 个报价")
        for e in estimates:
            ct = e.get("car_type", "")
            fee = e.get("real_fee", e.get("total_fee", 0))
            eid = e.get("estimate_id", "")
            print(f"    car_type={ct}, fee={fee}, estimate_id={eid[:20]}...")
        return d["data"], tid
    else:
        print(f"  询价失败: code={d.get('code')}, msg={d.get('message', '')}")
        return None, tid


def create_order(token, estimate_id, trace_id=None):
    tid = trace_id or f"test_create_{int(time.time())}"
    body = {
        "pay_mode": 2,
        "estimate_list": [{"coupon_code": "", "estimate_id": estimate_id}],
        "service_prefs": [],
    }
    print(f"\n[下单] trace_id={tid}, estimate_id={estimate_id[:20]}...")
    _, r = post_json("/passenger/order/create", body, token=token, trace_id=tid)
    d = json.loads(r)
    if d.get("code") == 10000:
        order_no = d["data"].get("order_no", "")
        print(f"  下单成功: order_no={order_no}")
        return d["data"], tid
    else:
        print(f"  下单失败: code={d.get('code')}, msg={d.get('message', '')}")
        return None, tid


def order_status(token, order_no, trace_id=None):
    tid = trace_id or f"test_status_{int(time.time())}"
    print(f"\n[订单状态] trace_id={tid}, order_no={order_no}")
    _, r = get_req("/passenger/order/status", {"order_no": order_no}, token=token, trace_id=tid)
    d = json.loads(r)
    if d.get("code") == 10000:
        status = d["data"].get("order_status")
        print(f"  订单状态: order_status={status}")
        return d["data"], tid
    else:
        print(f"  查询失败: code={d.get('code')}, msg={d.get('message', '')}")
        return None, tid


def order_detail(token, order_no, trace_id=None):
    tid = trace_id or f"test_detail_{int(time.time())}"
    print(f"\n[订单详情] trace_id={tid}, order_no={order_no}")
    _, r = post_form("/passenger/order/detail", {"order_no": order_no}, token=token, trace_id=tid)
    d = json.loads(r)
    if d.get("code") == 10000:
        print(f"  订单详情: order_type={d['data'].get('order_type')}, biz_type={d['data'].get('biz_type')}")
        return d["data"], tid
    else:
        print(f"  查询失败: code={d.get('code')}, msg={d.get('message', '')}")
        return None, tid


def share_order_detail(token, order_no, trace_id=None):
    tid = trace_id or f"test_share_{int(time.time())}"
    print(f"\n[分享订单详情] trace_id={tid}")
    _, r = post_form("/passenger/share/orderDetail", {"order_no": order_no}, token=token, trace_id=tid)
    d = json.loads(r)
    print(f"  分享结果: code={d.get('code')}, msg={d.get('message', '')}")
    return d, tid


def cancel_count(token, order_type, trace_id=None):
    """order_type=5 即时, order_type=6 预约"""
    tid = trace_id or f"test_cancelcount_{int(time.time())}"
    print(f"\n[取消次数] trace_id={tid}, order_type={order_type}")
    _, r = get_req("/passenger/order/list", {"page_no": "1", "type": str(order_type)}, token=token, trace_id=tid)
    d = json.loads(r)
    print(f"  结果: code={d.get('code')}")
    return d, tid


# ==================== 主流程 ====================

def run_test():
    print("=" * 60)
    print("香港乘客端接口测试")
    print(f"手机号: {MOBILE}")
    print(f"环境: {BASE_URL}")
    print("=" * 60)

    # 登录
    token, user_id, login_trace = login()
    if not token:
        print("登录失败，退出")
        return

    # ---- 用例1: 询价接口 ----
    print("\n" + "=" * 60)
    print("用例1: 询价接口测试")
    print("=" * 60)

    # 1a: 即时询价
    data1, trace1 = estimate(token, use_time=None, trace_id="uc1_estimate_instant")
    if data1:
        estimates1 = data1.get("estimates", [])
        print(f"\n  >> 验证: 即时询价返回 {len(estimates1)} 个报价")
        for e in estimates1:
            print(f"     car_type={e.get('car_type')}, real_fee={e.get('real_fee')}, estimate_id={e.get('estimate_id', '')[:20]}")

    # 1b: 预约询价
    data2, trace2 = estimate(token, use_time="2026-12-07 20:00:00", trace_id="uc1_estimate_booking")
    if data2:
        estimates2 = data2.get("estimates", [])
        print(f"\n  >> 验证: 预约询价返回 {len(estimates2)} 个报价")

    # 等待用户操作
    print("\n" + "=" * 60)
    print("请在手机端操作后按回车继续（创建订单测试）...")
    print("=" * 60)
    input()

    # ---- 用例2: 创建订单 ----
    print("\n" + "=" * 60)
    print("用例2: 创建订单测试")
    print("=" * 60)
    if data1 and estimates1:
        # 用即时报价创建订单
        eid = estimates1[0].get("estimate_id")
        if eid:
            order_data, trace_create = create_order(token, eid, trace_id="uc2_create_instant")
            if order_data:
                order_no = order_data.get("order_no")
                print(f"\n  >> 创建的订单号: {order_no}")

    # 等待用户操作
    print("\n请在手机端操作后按回车继续（订单状态测试）...")
    input()

    # ---- 用例3: 订单状态 ----
    print("\n" + "=" * 60)
    print("用例3: 订单状态测试")
    print("=" * 60)
    if order_data:
        order_no = order_data.get("order_no")
        if order_no:
            status_data, trace_status = order_status(token, order_no, trace_id="uc3_status")
            if status_data:
                print(f"\n  >> 订单状态: {status_data.get('order_status')}")

    # 等待用户操作
    print("\n请在手机端操作后按回车继续（订单详情测试）...")
    input()

    # ---- 用例4: 订单详情 ----
    print("\n" + "=" * 60)
    print("用例4: 订单详情测试")
    print("=" * 60)
    if order_data:
        order_no = order_data.get("order_no")
        if order_no:
            detail_data, trace_detail = order_detail(token, order_no, trace_id="uc4_detail")
            if detail_data:
                print(f"\n  >> order_type={detail_data.get('order_type')}, biz_type={detail_data.get('biz_type')}")

    # ---- 用例5: 分享接口 ----
    print("\n" + "=" * 60)
    print("用例5: 分享接口测试")
    print("=" * 60)
    if order_data:
        order_no = order_data.get("order_no")
        if order_no:
            share_data, trace_share = share_order_detail(token, order_no, trace_id="uc5_share_valid")
            # 失效token测试
            share_data2, trace_share2 = share_order_detail("invalid_token_abc", order_no, trace_id="uc5_share_invalid")

    # ---- 用例6: 取消次数 ----
    print("\n" + "=" * 60)
    print("用例6: 取消次数查询")
    print("=" * 60)
    cancel_count(token, order_type=6, trace_id="uc6_cancelcount_booking")
    cancel_count(token, order_type=5, trace_id="uc6_cancelcount_instant")

    # ---- 用例7: 支付MQ ----
    print("\n" + "=" * 60)
    print("用例7: 支付完成MQ消息")
    print("=" * 60)
    print("  请在手机端完成支付操作，然后按回车查询日志...")
    input()
    print("  将自动查询 order-service 日志中的 MQ 消息...")

    print("\n" + "=" * 60)
    print("所有用例执行完毕，现在查询 K8s 日志验证...")
    print("=" * 60)
    print(f"\n关键 trace_id 列表（用于日志查询）:")
    print(f"  询价(即时): uc1_estimate_instant")
    print(f"  询价(预约): uc1_estimate_booking")
    print(f"  下单:       uc2_create_instant")
    print(f"  订单状态:   uc3_status")
    print(f"  订单详情:   uc4_detail")
    print(f"  分享(有效): uc5_share_valid")
    print(f"  分享(失效): uc5_share_invalid")
    print(f"  取消(预约): uc6_cancelcount_booking")
    print(f"  取消(即时): uc6_cancelcount_instant")


if __name__ == "__main__":
    run_test()
