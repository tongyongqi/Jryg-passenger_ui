#!/usr/bin/env python3
"""
香港司机端注册工具（港版 test 环境）

通过纯接口完成司机注册（的士/网约车），模拟 H5 WebView 请求流程。

签名算法:
  - 表单POST（登录等）: 参数按key升序拼接 → MD5(params + "&key=SALT&yg_bundle_version=VERSION").toUpperCase()
  - JSON POST（注册提交）: MD5(jsonString + "&key=H5_SALT&yg_bundle_version=VERSION").toUpperCase()
  - H5注册请求不加密body（data-type=0），Sign-Channel=h5

用法:
  # 注册的士（随机车牌，默认5座）
  python3 driver_register.py taxi 11010472

  # 注册的士（指定车牌和座位）
  python3 driver_register.py taxi 11010472 AB1234 --seats 6

  # 注册网约车
  python3 driver_register.py netcar 11018965

  # 注册网约车（指定车牌和座位）
  python3 driver_register.py netcar 11018965 CD5678 --seats 5

  # 同时注册的士+网约车（两个不同手机号）
  python3 driver_register.py both 11018800 11010288

  # 查询注册状态
  python3 driver_register.py status 11010472

  # 无参数进入交互模式（引导输入，自动审核可选）

注意:
  - 座位数默认 5 座。4座及以下车辆无法开通「预约一口价」权限，需选择 5座/6座。
  - 测试环境验证码固定为 123456（仅对已存在的测试号生效）。
"""


import os, sys
_root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
if _root_dir not in sys.path:
    sys.path.insert(0, _root_dir)

import argparse
import base64
import hashlib
import json
import os
import random
import subprocess
import sys
import time
from urllib.request import Request, urlopen
from urllib.parse import quote_plus
from urllib.error import HTTPError, URLError

# ============================== 配置 ==============================

BASE = "http://driver-test.sunlightmobility.hk"

# 原生 App 签名 key（用于表单POST：登录、验证码等）
NATIVE_SIGN_KEY = "RCY9H4c9Cc9z6KaKrunTToWsjCERRexY"

# H5 签名 key（用于 JSON POST：taxiSave/netcarSave）
H5_SIGN_KEY = "0e83ef1c54f1061b43e4b33224742340"

APP_VERSION = "1.4.0"

# 测试图片URL（后端不校验图片内容）
IMG = "https://hqygcx-imgs.oss-cn-hongkong.aliyuncs.com/test/driver/register/test_photo.jpg"

# 座位数配置（来自 /driverApi/register/commonInfo 的 car_seat_new）
# 注意：4座及以下车辆无法开通「预约一口价」权限，需选择 5座/6座
SEAT_OPTIONS = {
    4: {"key": 1, "value": 4},
    5: {"key": 2, "value": 5},
    6: {"key": 3, "value": 6},
}
DEFAULT_SEAT_COUNT = 5
DEFAULT_SEATS = SEAT_OPTIONS[DEFAULT_SEAT_COUNT]

# 固定设备信息（用于 Yg-Header-Hint-Content）
DEVICE_HINT = {
    "app_timeout_ms": "15",
    "city_id": "0",
    "device_no": "159f07ea083a69ee-54AFF1ADC15564C60857CF74BE01F08A2A5C926D",
    "loc_lat": "22.277409",
    "loc_lng": "114.188752",
    "loc_type": "2",
}


# ============================== 签名工具 ==============================

def gen_form_sign(params, key):
    """表单POST签名：参数按key升序排序，原始值拼接"""
    sorted_items = sorted(params.items())
    param_str = "&".join(f"{k}={v}" for k, v in sorted_items)
    sign_str = f"{param_str}&key={key}&yg_bundle_version={APP_VERSION}"
    return hashlib.md5(sign_str.encode()).hexdigest().upper()


def gen_json_sign(json_str, key, version):
    """JSON POST签名：对JSON字符串直接签名"""
    sign_str = f"{json_str}&key={key}&yg_bundle_version={version}"
    return hashlib.md5(sign_str.encode()).hexdigest().upper()


def build_hint():
    """构建 Yg-Header-Hint-Content"""
    hint = dict(DEVICE_HINT)
    hint["timestamp_unix"] = str(int(time.time()))
    return base64.b64encode(json.dumps(hint).encode()).decode()


# ============================== HTTP 请求 ==============================

def _urlopen_retry(req, timeout=15, max_retries=3):
    """带重试的 urlopen，应对代理虚拟 IP 间歇性超时。
    返回 (status, body_bytes) 元组。"""
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except (TimeoutError, OSError) as e:
            last_err = e
            if attempt < max_retries:
                time.sleep(2 * attempt)
    raise last_err


def post_form(path, body, token=None):
    """原生表单POST（带签名）"""
    params = dict(body)
    params["nonce"] = str(int(time.time() * 1000))
    sign = gen_form_sign(params, NATIVE_SIGN_KEY)
    form_data = "&".join(f"{k}={quote_plus(str(v))}" for k, v in params.items())
    headers = {
        "User-Agent": f"YGDriver/{APP_VERSION}(Android;Android15;V2303A;guangwang)",
        "Accept-Encoding": "gzip",
        "Yg-Language": "zh-HK",
        "Yg-Header-Hint-Content": build_hint(),
        "Accept-Language": "zh-HK",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Yg-Bundle-Version": APP_VERSION,
        "sign": sign,
        "data-type": "0",
    }
    if token:
        headers["Cookie"] = f"yg_access_token={token}"
    req = Request(f"{BASE}{path}", data=form_data.encode(), headers=headers, method="POST")
    _, body = _urlopen_retry(req)
    return body.decode("utf-8", errors="replace")


def get(path, params, token):
    """原生GET（带签名）"""
    params = dict(params)
    params["nonce"] = str(int(time.time() * 1000))
    sign = gen_form_sign(params, NATIVE_SIGN_KEY)
    query = "&".join(f"{k}={quote_plus(str(v))}" for k, v in params.items())
    headers = {
        "User-Agent": f"YGDriver/{APP_VERSION}(Android;Android15;V2303A;guangwang)",
        "Accept-Encoding": "gzip",
        "Yg-Language": "zh-HK",
        "Yg-Header-Hint-Content": build_hint(),
        "Accept-Language": "zh-HK",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Yg-Bundle-Version": APP_VERSION,
        "sign": sign,
        "data-type": "0",
        "Cookie": f"yg_access_token={token}",
    }
    req = Request(f"{BASE}{path}?{query}", headers=headers, method="GET")
    _, body = _urlopen_retry(req)
    return body.decode("utf-8", errors="replace")


def h5_post_json(path, payload, token, href):
    """H5方式提交JSON（data-type=0不加密，Sign-Channel=h5）"""
    json_str = json.dumps(payload, separators=(',', ':'), ensure_ascii=False)
    sign = gen_json_sign(json_str, H5_SIGN_KEY, APP_VERSION)
    headers = {
        "User-Agent": f"YGDriver/{APP_VERSION}(Android;Android15;V2303A;guangwang)",
        "Accept-Encoding": "gzip",
        "Yg-Language": "zh-HK",
        "Yg-Header-Hint-Content": build_hint(),
        "Accept-Language": "zh-HK",
        "Content-Type": "application/json",
        "Cookie": f"yg_access_token={token}",
        "Sign": sign,
        "data-type": "0",
        "Sign-Channel": "h5",
        "h5-agent": "app",
        "H5-Href": href,
        "Yg-Bundle-Version": APP_VERSION,
    }
    req = Request(f"{BASE}{path}", data=json_str.encode(), headers=headers, method="POST")
    status, body = _urlopen_retry(req)
    return status, body.decode('utf-8', 'replace')


# ============================== 业务逻辑 ==============================

def login(mobile):
    """登录获取 token（测试环境验证码 123456）"""
    post_form("/driverApi/passport/sendCode", {
        "country_code": "+852",
        "business_type": "driver_login_code",
        "mobile": mobile,
    })
    time.sleep(1)
    txt = post_form("/driverApi/passport/smsCodeLogin", {
        "country_code": "+852",
        "code": "123456",
        "codeType": "0",
        "mobile": mobile,
    })
    d = json.loads(txt)
    if d.get("code") != 10000:
        return None
    return d["data"]["sign_info"]["access_token"]


def query_status(token):
    """查询注册状态"""
    r = get("/driverApi/register/v1/statusQuery", {}, token)
    return json.loads(r)


def register_taxi(token, plate_no, seats=None):
    """注册的士司机"""
    seats = seats or DEFAULT_SEATS
    payload = {
        "task_id": 0,
        "default_car_flag": 1,  # 审核通过后设定该车辆为出车车辆
        "identity": {
            "id_card_url": IMG,
            "avatar_url": IMG,
        },
        "driver_license": {
            "driver_lic_url": IMG,
            "work_lic_url": IMG,  # 的士司机证
        },
        "car": {
            "plate_no": plate_no,
            "color": {"key": 10, "value": "紅色"},
            "brand_info": {"brand_id": 13, "brand_name": "现代-IONIQ5(NE第一代)（的士）"},
            "front_url": IMG,
            "seats": seats,
        },
    }
    href = "http://h5driver-test.sunlightmobility.hk/#/register/taxi"
    return h5_post_json("/driverApi/register/v1/taxiSave", payload, token, href)


def register_netcar(token, plate_no, seats=None):
    """注册网约车司机"""
    seats = seats or DEFAULT_SEATS
    payload = {
        "task_id": 0,
        "default_car_flag": 1,  # 审核通过后设定该车辆为出车车辆
        "identity": {
            "id_card_url": IMG,
            "avatar_url": IMG,
        },
        "driver_license": {
            "driver_lic_url": IMG,
            "net_driver_lic_url": IMG,  # 网约车驾驶许可证（无work_lic_url、无has_taxi_lic）
            "has_taxi_lic": 0,  # 无的士驾驶执照
        },
        "car": {
            "plate_no": plate_no,
            "color": {"key": 2, "value": "白色"},
            "brand_info": {"brand_id": 10, "brand_name": "宝马-5 Series Sedan (G30标准轴距)"},
            "front_url": IMG,
            "seats": seats,
            # 网约车专属字段
            "dashcam_front_url": IMG,
            "dashcam_back_url": IMG,
            "dashcam_video_url": IMG,
            "net_car_licence_url": IMG,
            "car_register_doc_url": IMG,
            "net_car_cert_url": IMG,
        },
    }
    href = "http://h5driver-test.sunlightmobility.hk/#/register/ride-hailing"
    return h5_post_json("/driverApi/register/v1/netcarSave", payload, token, href)


def random_plate():
    """生成随机车牌"""
    prefix = random.choice("ABCDEFGHJKLMNPRSTUVWXYZ")
    return prefix + str(random.randint(1000, 9999))


def resolve_seats(seats_arg):
    """解析座位数参数，返回 {key, value} 格式"""
    if seats_arg is None:
        return dict(DEFAULT_SEATS)
    if isinstance(seats_arg, dict):
        return seats_arg
    count = int(seats_arg)
    if count not in SEAT_OPTIONS:
        raise ValueError(f"座位数必须是 {list(SEAT_OPTIONS.keys())} 之一，收到: {count}")
    if count <= 4:
        print(f"⚠ 警告: {count}座车辆无法开通「预约一口价」权限（建议 5座或 6座）")
    return dict(SEAT_OPTIONS[count])


# ============================== 命令实现 ==============================

def cmd_taxi(args):
    """注册的士"""
    mobile = args.mobile
    plate = args.plate or random_plate()
    seats = resolve_seats(getattr(args, "seats", None))
    print(f"的士注册: 手机号={mobile}  车牌={plate}  座位={seats['value']}座")

    token = login(mobile)
    if not token:
        print("✗ 登录失败（验证码错误或手机号不存在）")
        return

    # 检查状态
    d = query_status(token)
    taxi = d["data"]["taxi"]
    if taxi["check_status"] != 0:
        print(f"✗ 的士已注册 (check_status={taxi['check_status']} task_id={taxi['task_id']})")
        return

    # 提交注册
    status, body = register_taxi(token, plate, seats)
    result = json.loads(body)
    if result.get("code") == 10000:
        task_id = result["data"]["task_id"]
        print(f"✓ 注册成功! task_id={task_id}")
        # 确认状态
        d2 = query_status(token)
        taxi2 = d2["data"]["taxi"]
        print(f"  状态: {taxi2['status_text']}")
        # 自动审核
        if getattr(args, "audit", False):
            print()
            audit_by_phone(mobile)
    else:
        print(f"✗ 注册失败: {result.get('message', body)}")


def cmd_netcar(args):
    """注册网约车"""
    mobile = args.mobile
    plate = args.plate or random_plate()
    seats = resolve_seats(getattr(args, "seats", None))
    print(f"网约车注册: 手机号={mobile}  车牌={plate}  座位={seats['value']}座")

    token = login(mobile)
    if not token:
        print("✗ 登录失败（验证码错误或手机号不存在）")
        return

    # 检查状态
    d = query_status(token)
    netcar = d["data"]["netcar"]
    if netcar["check_status"] != 0:
        print(f"✗ 网约车已注册 (check_status={netcar['check_status']} task_id={netcar['task_id']})")
        return

    # 提交注册
    status, body = register_netcar(token, plate, seats)
    result = json.loads(body)
    if result.get("code") == 10000:
        task_id = result["data"]["task_id"]
        print(f"✓ 注册成功! task_id={task_id}")
        # 确认状态
        d2 = query_status(token)
        netcar2 = d2["data"]["netcar"]
        print(f"  状态: {netcar2['status_text']}")
        # 自动审核
        if getattr(args, "audit", False):
            print()
            audit_by_phone(mobile)
    else:
        print(f"✗ 注册失败: {result.get('message', body)}")


def cmd_both(args):
    """同时注册的士+网约车（两个手机号）"""
    m_taxi = args.taxi_mobile
    m_netcar = args.netcar_mobile
    plate_taxi = args.taxi_plate or random_plate()
    plate_netcar = args.netcar_plate or random_plate()
    seats_taxi = resolve_seats(getattr(args, "taxi_seats", None))
    seats_netcar = resolve_seats(getattr(args, "netcar_seats", None))

    print(f"的士: 手机号={m_taxi}  车牌={plate_taxi}  座位={seats_taxi['value']}座")
    print(f"网约车: 手机号={m_netcar}  车牌={plate_netcar}  座位={seats_netcar['value']}座")
    print()

    results = []

    # 的士
    token1 = login(m_taxi)
    if not token1:
        results.append(f"的士: {m_taxi} 登录失败")
    else:
        d1 = query_status(token1)
        if d1["data"]["taxi"]["check_status"] != 0:
            results.append(f"的士: {m_taxi} 已注册")
        else:
            _, body1 = register_taxi(token1, plate_taxi, seats_taxi)
            r1 = json.loads(body1)
            if r1.get("code") == 10000:
                results.append(f"的士: 手机号={m_taxi} task_id={r1['data']['task_id']} 车牌={plate_taxi}")
            else:
                results.append(f"的士: {m_taxi} 失败 {r1.get('message', '')}")

    # 网约车
    token2 = login(m_netcar)
    if not token2:
        results.append(f"网约车: {m_netcar} 登录失败")
    else:
        d2 = query_status(token2)
        if d2["data"]["netcar"]["check_status"] != 0:
            results.append(f"网约车: {m_netcar} 已注册")
        else:
            _, body2 = register_netcar(token2, plate_netcar, seats_netcar)
            r2 = json.loads(body2)
            if r2.get("code") == 10000:
                results.append(f"网约车: 手机号={m_netcar} task_id={r2['data']['task_id']} 车牌={plate_netcar}")
            else:
                results.append(f"网约车: {m_netcar} 失败 {r2.get('message', '')}")

    print("\n" + "=" * 50)
    print("注册结果:")
    for r in results:
        print(f"  {r}")

    # 自动审核
    if getattr(args, "audit", False):
        print()
        for r in results:
            if "task_id=" in r:
                # 从结果中提取手机号
                parts = r.split()
                for p in parts:
                    if p.startswith("手机号="):
                        mobile = p.split("=")[1]
                        audit_by_phone(mobile)
                        break


def cmd_status(args):
    """查询注册状态"""
    mobile = args.mobile
    token = login(mobile)
    if not token:
        print("✗ 登录失败")
        return

    d = query_status(token)
    taxi = d["data"]["taxi"]
    netcar = d["data"]["netcar"]
    print(f"手机号: {mobile}")
    print(f"  的士:   check_status={taxi['check_status']} task_id={taxi['task_id']} status={taxi['status_text']}")
    print(f"  网约车: check_status={netcar['check_status']} task_id={netcar['task_id']} status={netcar['status_text']}")


# ============================== 审核联动 ==============================

def audit_by_phone(mobile):
    """仅调用后台审核脚本，不进行司机登录或注册"""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    audit_script = os.path.join(script_dir, "dcms_recruit_audit.py")
    if not os.path.exists(audit_script):
        print(f"审核脚本不存在: {audit_script}")
        return False
    command = [sys.executable, "-u", audit_script, "passby", mobile]
    print(f"正在执行接口审核: {mobile}", flush=True)
    try:
        result = subprocess.run(command, timeout=300)
    except subprocess.TimeoutExpired:
        print("审核等待超时；后台可能已处理部分任务，请先回查状态，不要直接重复执行")
        return False
    except OSError as error:
        print(f"无法启动审核脚本: {error}")
        return False
    return result.returncode == 0


# ============================== 入口 ==============================

def main():
    parser = argparse.ArgumentParser(description="香港司机端注册工具（港版 test）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_taxi = sub.add_parser("taxi", help="注册的士司机")
    p_taxi.add_argument("mobile", help="手机号（如 11010472）")
    p_taxi.add_argument("plate", nargs="?", default=None, help="车牌号（不填随机生成）")
    p_taxi.add_argument("--seats", type=int, default=None, choices=[4, 5, 6],
                        help=f"座位数（默认{DEFAULT_SEAT_COUNT}座；4座无法开通预约一口价）")
    p_taxi.add_argument("--audit", action="store_true", help="注册后自动审核通过")
    p_taxi.set_defaults(func=cmd_taxi)

    p_netcar = sub.add_parser("netcar", help="注册网约车司机")
    p_netcar.add_argument("mobile", help="手机号（如 11018965）")
    p_netcar.add_argument("plate", nargs="?", default=None, help="车牌号（不填随机生成）")
    p_netcar.add_argument("--seats", type=int, default=None, choices=[4, 5, 6],
                          help=f"座位数（默认{DEFAULT_SEAT_COUNT}座；4座无法开通预约一口价）")
    p_netcar.add_argument("--audit", action="store_true", help="注册后自动审核通过")
    p_netcar.set_defaults(func=cmd_netcar)

    p_both = sub.add_parser("both", help="同时注册的士+网约车")
    p_both.add_argument("taxi_mobile", help="的士手机号")
    p_both.add_argument("netcar_mobile", help="网约车手机号")
    p_both.add_argument("--taxi_plate", default=None, help="的士车牌（不填随机）")
    p_both.add_argument("--netcar_plate", default=None, help="网约车车牌（不填随机）")
    p_both.add_argument("--taxi_seats", type=int, default=None, choices=[4, 5, 6],
                        help=f"的士座位数（默认{DEFAULT_SEAT_COUNT}座）")
    p_both.add_argument("--netcar_seats", type=int, default=None, choices=[4, 5, 6],
                        help=f"网约车座位数（默认{DEFAULT_SEAT_COUNT}座）")
    p_both.add_argument("--audit", action="store_true", help="注册后自动审核通过")
    p_both.set_defaults(func=cmd_both)

    p_status = sub.add_parser("status", help="查询注册状态")
    p_status.add_argument("mobile", help="手机号")
    p_status.set_defaults(func=cmd_status)

    args = parser.parse_args()
    result = args.func(args)
    sys.exit(result if isinstance(result, int) else 0)


def interactive_mode():
    """交互模式：直接运行脚本（无参数）时，引导选择注册类型并输入手机号"""
    print("=" * 50)
    print("香港司机端注册工具（港版 test）")
    print("=" * 50)
    print()
    print("  1. 注册的士")
    print("  2. 注册网约车")
    print("  3. 同时注册的士+网约车")
    print("  4. 查询注册状态")
    print("  5. 注册并自动审核（的士）")
    print("  6. 注册并自动审核（网约车）")
    print("  q. 退出")
    print()

    try:
        choice = input("请选择 [1-6/q]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已退出")
        return

    if choice.lower() == "q" or not choice:
        print("已退出")
        return

    try:
        choice = int(choice)
    except ValueError:
        print("✗ 无效选择")
        return

    if choice == 4:
        mobile = input("手机号: ").strip()
        if not mobile:
            return
        cmd_status(type("Args", (), {"mobile": mobile})())
        return

    if choice in (1, 2, 5, 6):
        mobile = input("手机号: ").strip()
        if not mobile:
            return
        plate = input("车牌号（回车随机）: ").strip() or None
        seats_input = input(f"座位数 [4/5/6，回车默认{DEFAULT_SEAT_COUNT}座]: ").strip()
        seats = int(seats_input) if seats_input else None
        if seats is not None and seats not in SEAT_OPTIONS:
            print(f"✗ 座位数必须是 {list(SEAT_OPTIONS.keys())} 之一")
            return
        do_audit = choice in (5, 6)

        class _Args:
            pass
        args = _Args()
        args.mobile = mobile
        args.plate = plate
        args.seats = seats
        args.audit = do_audit

        if choice in (1, 5):
            cmd_taxi(args)
        else:
            cmd_netcar(args)

    elif choice == 3:
        m1 = input("的士手机号: ").strip()
        m2 = input("网约车手机号: ").strip()
        if not m1 or not m2:
            print("✗ 手机号不能为空")
            return
        s1_input = input(f"的士座位数 [4/5/6，回车默认{DEFAULT_SEAT_COUNT}座]: ").strip()
        s2_input = input(f"网约车座位数 [4/5/6，回车默认{DEFAULT_SEAT_COUNT}座]: ").strip()
        do_audit = input("注册后自动审核？(y/N): ").strip().lower() == "y"

        class _Args:
            pass
        args = _Args()
        args.taxi_mobile = m1
        args.netcar_mobile = m2
        args.taxi_plate = None
        args.netcar_plate = None
        args.taxi_seats = int(s1_input) if s1_input else None
        args.netcar_seats = int(s2_input) if s2_input else None
        args.audit = do_audit
        cmd_both(args)
    else:
        print("✗ 无效选择")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        main()
    else:
        result = interactive_mode()
        sys.exit(result if isinstance(result, int) else 0)
