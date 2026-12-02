# -*- coding: utf-8 -*-
# 这个文件的功能是通过接口直接创建香港环境优惠券（自动登录，不启动浏览器）
"""
==========================================================================
优惠券与工单自动化调度系统 - 香港优惠券直连接口创建脚本 (create_coupon.py)
==========================================================================
本模块自动登录香港 DCMS 后台获取 Token，直接通过接口调用
dcms-test.sunlightmobility.hk 创建优惠券接口，不启动浏览器。

使用方式：
  1. 修改本文件顶部的账号密码和默认创建参数
  2. 直接运行：python -m hk.create_coupon.create_coupon
  3. 运行时可交互式输入券名称、面值、发行量

凭证从 macOS 钥匙串读取，不落明文。
首次使用需先存入:
  security add-generic-password -U -s "jryg-dcms:https://dcms-test.sunlightmobility.hk" -a "18618251727" -w '你的密码'

依赖引入：
  - shared.logger: 提供统一持久化日志落盘
"""

import hashlib
import json
import os
import subprocess
import sys
import time

import requests
import urllib3

# 自动追加项目根目录至 Python 检索路径，保障直接运行时寻找 shared 等模块
_root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _root_dir not in sys.path:
    sys.path.insert(0, _root_dir)

from shared.logger.create_coupon_api_logger import create_coupon_api_logger as sys_logger

# 屏蔽不安全请求报警
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# ==========================================
# 香港优惠券系统专属配置区
# ==========================================

# 1. 接口网络服务地址（香港 DCMS 后台创建优惠券接口）
BASE_URL = "https://dcms-test.sunlightmobility.hk"
API_URL = f"{BASE_URL}/admin/v1/coupon/add_coupon"
LOGIN_URL = f"{BASE_URL}/admin/v1/auth/login"

# 2. 登录凭证（从 macOS 钥匙串读取）
KEYCHAIN_SERVICE = f"jryg-dcms:{BASE_URL}"
KEYCHAIN_ACCOUNT = "18618251727"

# 3. 默认创建参数（香港格式）
COUPON_NAME = "香港优惠券"
COUPON_TYPE = 1               # 1=满减券, 2=折扣券
DENOMINATION = 100            # 面值（满减券=金额，折扣券=折扣比例如9=9折）
USE_ROLE_MONEY = 1            # 使用门槛（满多少元可用）
COUPON_MAX_MONEY = 100        # 最高抵扣金额
NUMBER = 100                  # 发行量
VALIDITY_TYPE = 1             # 1=固定日期区间
START_DATE = "2026-12-02"
END_DATE = "2027-12-02"

# 香港专用参数格式（与大陆不同！）
TERMINAL = "4"                          # 终端: 4=APP
CAR_TYPE_LIMIT = "1,2,3,4,9"            # 车型ID逗号分隔
SERVER_TYPE_LIMIT = "5,6"               # 服务类型ID逗号分隔
CAR_TYPE_PAY_MODES = [                  # 车型-计费模式映射（格式: "车型ID:计费模式ID"）
    "1:3", "1:4", "2:3", "2:4",
    "3:3", "3:4", "4:3", "4:4",
    "9:3", "9:4",
]
COUPON_TAG_ID = 6             # 优惠券标签ID
GROUP_TAG_ID = 1              # 分组标签ID
AGENT_ID = "9999,447"         # 商家ID
CREATE_ID = 3586              # 创建者UID
SEND_CITY_LIMIT = "514"       # 发放城市限制（514=香港）
USE_CITY_LIMIT = []           # 使用城市限制

# 通用参数
APPROVAL = 1
IS_SPECIAL = 0                # 0=普通券, 1=特殊时间段券
IS_WECHAT_PAY_COUPON = 0
LIMIT_PER_USER = 0
NATURAL_PER_LIMIT = 0
PHONE_LIMIT = 0
CITY_LIMIT = ""
REMARK = "<p>香港测试优惠券</p>"
TIMES_VAL = "[]"              # 特殊时间段（IsSpecial=0时为空数组）
COUPON_NAME_DY = ""
CONSUME_DESC = ""
CONSUME_PATH = ""
RECEIVE_DESC = ""
BUSINESS_TYPE_LIMIT = []
COUPON_START_DATE = ""
COUPON_END_DATE = ""
LIMIT_START_TIME = ""
LIMIT_END_TIME = ""


# ==========================================
# 登录鉴权
# ==========================================

def get_password_from_keychain():
    """从 macOS 钥匙串读取密码"""
    try:
        result = subprocess.run(
            ["security", "find-generic-password",
             "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT,
             "-w"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip()
        else:
            print(f"⚠️  钥匙串未找到密码 (service={KEYCHAIN_SERVICE})")
            print(f"    请先存入: security add-generic-password -U -s \"{KEYCHAIN_SERVICE}\" -a \"{KEYCHAIN_ACCOUNT}\" -w '你的密码'")
            return None
    except Exception as e:
        print(f"⚠️  读取钥匙串失败: {e}")
        return None


def login():
    """登录香港 DCMS 后台获取 Bearer Token"""
    password = get_password_from_keychain()
    if not password:
        sys_logger.error("无法从钥匙串获取密码，登录中止")
        return None

    md5_pwd = hashlib.md5(password.encode()).hexdigest()
    payload = {
        "account": KEYCHAIN_ACCOUNT,
        "password": md5_pwd,
        "is_encrypt": 1,
        "origin": "company",
    }

    sys_logger.info(f"正在登录香港 DCMS 后台: {KEYCHAIN_ACCOUNT}")

    try:
        resp = requests.post(LOGIN_URL, json=payload, timeout=30, verify=False)
        data = resp.json()
        if data.get("code") == 10000:
            token = data.get("data", {}).get("token", "")
            if token:
                sys_logger.info("登录成功，已获取 Token")
                return token
            else:
                sys_logger.error(f"登录返回成功但 Token 为空: {json.dumps(data, ensure_ascii=False)}")
                return None
        else:
            sys_logger.error(f"登录失败: code={data.get('code')} msg={data.get('message')}")
            return None
    except Exception as e:
        sys_logger.error(f"登录请求异常: {e}")
        return None


# ==========================================
# 创建优惠券
# ==========================================

def create_coupon(
    coupon_name=None,
    denomination=None,
    number=None,
    start_date=None,
    end_date=None,
    remark=None,
    coupon_type=None,
    use_role_money=None,
    coupon_max_money=None,
    coupon_tag_id=None,
    car_type_limit=None,
    server_type_limit=None,
    car_type_pay_modes=None,
    agent_id=None,
    terminal=None,
):
    """
    自动登录并通过接口直接创建香港优惠券。

    参数（均可选，不传则使用顶部默认配置）：
      coupon_name (str):       优惠券名称
      denomination (int):      面值（满减券=金额，折扣券=折扣如9）
      number (int):            发行量
      start_date (str):        有效期开始 (YYYY-MM-DD)
      end_date (str):          有效期结束 (YYYY-MM-DD)
      remark (str):            使用说明（富文本HTML）
      coupon_type (int):       1=满减券 2=折扣券
      use_role_money (int):    使用门槛（满多少元可用）
      coupon_max_money (int):  最高抵扣金额
      coupon_tag_id (int):     优惠券标签ID
      car_type_limit (str):    适用车型ID（逗号分隔）
      server_type_limit (str): 适用服务类型ID（逗号分隔）
      car_type_pay_modes (list): 车型-计费模式映射列表（如 ["1:3","1:4"]）
      agent_id (str):          商家ID
      terminal (str):          终端

    返回:
      (success: bool, coupon_id: str|None)
    """
    sys_logger.info("正在准备通过接口创建香港优惠券...")

    # 1. 登录获取 Token
    token = login()
    if not token:
        return False, None

    # 2. 读取默认配置并在传入参数时重载
    target_name = coupon_name if coupon_name else COUPON_NAME
    target_denomination = float(denomination) if denomination is not None else float(DENOMINATION)
    target_number = int(number) if number is not None else NUMBER
    target_start = start_date if start_date else START_DATE
    target_end = end_date if end_date else END_DATE
    target_remark = remark if remark else REMARK
    target_coupon_type = int(coupon_type) if coupon_type is not None else COUPON_TYPE
    target_use_rule = int(use_role_money) if use_role_money is not None else USE_ROLE_MONEY
    target_max_money = int(coupon_max_money) if coupon_max_money is not None else COUPON_MAX_MONEY
    target_tag_id = int(coupon_tag_id) if coupon_tag_id is not None else COUPON_TAG_ID
    target_car = car_type_limit if car_type_limit else CAR_TYPE_LIMIT
    target_server = server_type_limit if server_type_limit else SERVER_TYPE_LIMIT
    target_pay_modes = car_type_pay_modes if car_type_pay_modes else CAR_TYPE_PAY_MODES
    target_agent = agent_id if agent_id else AGENT_ID
    target_terminal = terminal if terminal else TERMINAL

    # 3. 构建请求头
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json;charset=UTF-8",
        "User-Agent": "Mozilla/5.0",
    }

    # 4. 构建请求体（香港格式）
    payload = {
        # 基础信息
        "CouponName": target_name,
        "CouponType": target_coupon_type,
        "CouponTagID": target_tag_id,
        "GroupTagId": GROUP_TAG_ID,
        "Denomination": target_denomination,
        "Number": target_number,
        "UseRoleMoney": target_use_rule,
        "CouponMaxMoney": target_max_money,

        # 有效期
        "ValidityType": VALIDITY_TYPE,
        "StartDate": target_start,
        "EndDate": target_end,
        "CouponStartDate": COUPON_START_DATE,
        "CouponEndDate": COUPON_END_DATE,

        # 适用范围（香港格式）
        "Terminal": target_terminal,
        "CarTypeLimit": target_car,
        "ServerTypeLimit": target_server,
        "CarTypePayModes": target_pay_modes,   # 关键字段！格式: ["车型ID:计费模式ID"]
        "AgentId": target_agent,
        "SendCityLimit": SEND_CITY_LIMIT,
        "UseCityLimit": USE_CITY_LIMIT,
        "CityLimit": CITY_LIMIT,

        # 限制
        "LimitPerUser": LIMIT_PER_USER,
        "NaturalPerLimit": NATURAL_PER_LIMIT,
        "PhoneLimit": PHONE_LIMIT,
        "LimitStartTime": LIMIT_START_TIME,
        "LimitEndTime": LIMIT_END_TIME,

        # 其他
        "Approval": APPROVAL,
        "IsSpecial": IS_SPECIAL,
        "IsWechatPayCoupon": IS_WECHAT_PAY_COUPON,
        "TimesVal": TIMES_VAL,
        "Remark": target_remark,
        "CouponNameDy": COUPON_NAME_DY,
        "ConsumeDesc": CONSUME_DESC,
        "ConsumePath": CONSUME_PATH,
        "ReceiveDesc": RECEIVE_DESC,
        "BusinessTypeLimit": BUSINESS_TYPE_LIMIT,
        "CreateID": CREATE_ID,
    }

    sys_logger.info(f"接口: {API_URL}")
    sys_logger.info(f"券名称: {target_name} | 类型: {target_coupon_type} | 面值: {target_denomination} | 发行量: {target_number}")
    sys_logger.info(f"有效期: {target_start} ~ {target_end}")
    sys_logger.info(f"车型: {target_car} | 服务: {target_server} | 计费模式: {target_pay_modes}")

    # 5. 发送请求
    try:
        response = requests.post(API_URL, headers=headers, json=payload, timeout=30, verify=False)
        sys_logger.info(f"响应状态码: {response.status_code}")

        try:
            resp_json = response.json()
            code = resp_json.get("code")
            message = resp_json.get("message", "")
            data = resp_json.get("data", {})

            if code == 10000:
                coupon_id = ""
                if isinstance(data, dict):
                    coupon_id = data.get("id", data.get("CouponPlanID", ""))
                if coupon_id:
                    sys_logger.info(f"[SUCCESS] 香港优惠券创建成功！券名称: {target_name} | ID: {coupon_id}")
                else:
                    sys_logger.info(f"[SUCCESS] 香港优惠券创建成功！券名称: {target_name} | 返回: {json.dumps(data, ensure_ascii=False)}")
                return True, str(coupon_id) if coupon_id else None
            else:
                sys_logger.warning(f"接口返回非成功状态码({code}): {message}")
                sys_logger.warning(f"完整返回: {json.dumps(resp_json, ensure_ascii=False)}")
                return False, None
        except ValueError:
            sys_logger.warning(f"响应内容 (非JSON文本): {response.text}")
            return False, None

    except requests.exceptions.RequestException as e:
        sys_logger.error(f"创建优惠券请求异常: {e}")
        return False, None


# ==========================================
# 交互式入口
# ==========================================

if __name__ == "__main__":
    print()
    print("=" * 56)
    print("  🇭🇰 香港优惠券直连接口创建")
    print("=" * 56)
    print()
    print("  1. 满减券 (CouponType=1)")
    print("  2. 折扣券 (CouponType=2)")
    print()
    choice = input("  请选择类型 (1/2, 默认1): ").strip() or "1"
    coupon_type = int(choice) if choice in ("1", "2") else 1

    if coupon_type == 1:
        print()
        print("  → 满减券: Denomination=减免金额, UseRoleMoney=使用门槛")
        input_name = input(f"  优惠券名称 (默认「{COUPON_NAME}」): ").strip()
        input_denomination = input(f"  减免金额 (默认{DENOMINATION}): ").strip()
        input_threshold = input(f"  使用门槛-满多少元可用 (默认{USE_ROLE_MONEY}): ").strip()
        input_max = input(f"  最高抵扣 (默认{COUPON_MAX_MONEY}): ").strip()
    else:
        print()
        print("  → 折扣券: Denomination=折扣率(如0.01), UseRoleMoney=使用门槛")
        input_name = input(f"  优惠券名称 (默认「{COUPON_NAME}」): ").strip()
        input_denomination = input(f"  折扣率 (如0.01, 默认0.01): ").strip()
        input_threshold = input(f"  使用门槛-满多少元可用 (默认{USE_ROLE_MONEY}): ").strip()
        input_max = input(f"  最高抵扣 (默认{COUPON_MAX_MONEY}): ").strip()

    input_number = input(f"  发行量 (默认{NUMBER}): ").strip()
    input_start = input(f"  开始日期 (默认{START_DATE}): ").strip()
    input_end = input(f"  结束日期 (默认{END_DATE}): ").strip()

    kwargs = {"coupon_type": coupon_type}
    if input_name:
        kwargs["coupon_name"] = input_name
    if input_denomination:
        kwargs["denomination"] = float(input_denomination)
    if input_threshold:
        kwargs["use_role_money"] = int(input_threshold)
    if input_max:
        kwargs["coupon_max_money"] = int(input_max)
    if input_number:
        kwargs["number"] = int(input_number)
    if input_start:
        kwargs["start_date"] = input_start
    if input_end:
        kwargs["end_date"] = input_end

    print()
    print("-" * 56)
    create_coupon(**kwargs)
    print("-" * 56)
    print()
