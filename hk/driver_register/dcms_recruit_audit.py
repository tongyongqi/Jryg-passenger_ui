#!/usr/bin/env python3
"""
DCMS 司机注册审核工具（港版 test 环境）

用法:
  # 查看待审核任务列表（可按手机号过滤）
  python3 dcms_recruit_audit.py list
  python3 dcms_recruit_audit.py list --phone 11017271

  # 按手机号查找并自动审核通过（自动补齐缺失字段）
  python3 dcms_recruit_audit.py passby 11017271

  # 查看某个任务详情（URL里 #/reviewexa/ 后面的加密ID或纯数字task_id都行）
  python3 dcms_recruit_audit.py detail 79cb936be3003117
  python3 dcms_recruit_audit.py detail 1798

  # 自动补齐缺失必填字段并审核通过
  python3 dcms_recruit_audit.py pass 79cb936be3003117
  python3 dcms_recruit_audit.py pass 1798

  # 审核驳回（默认驳回车辆正面照片，可指定字段和原因）
  python3 dcms_recruit_audit.py reject 1798
  python3 dcms_recruit_audit.py reject 1798 --field car.front_url --reason "車頭需實景拍攝，請正確拍攝車輛照片"

  # 只补齐保存不审核（先看看填什么）
  python3 dcms_recruit_audit.py save 1798

凭证从 macOS 钥匙串读取，不落明文。
首次使用需先存入:
  security add-generic-password -U -s "jryg-dcms:https://dcms-test.sunlightmobility.hk" -a "18618251727" -w '你的密码'
"""


import os, sys
_root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
if _root_dir not in sys.path:
    sys.path.insert(0, _root_dir)

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

# ============================== 配置 ==============================

BASE_URL = "https://dcms-test.sunlightmobility.hk"
KEYCHAIN_SERVICE = f"jryg-dcms:{BASE_URL}"
KEYCHAIN_ACCOUNT = "18618251727"

# DES 加密 key/iv（前端固定值）
CRYPTO_KEY = "jryg_202208261530"
CRYPTO_IV = "jryg_202208261530"

# task_type → 必填字段定义
# 字段格式: (api_module, field_key, api_field_or_None, label, is_image, default_value)
REQUIRED_FIELDS = {
    1: [  # 的士司机注册
        ("identity", "name", None, "姓名", False, None),
        ("identity", "id_card_no", None, "身份证号", False, None),
        ("driver_license", "driver_lic_no", None, "驾驶执照号码", False, None),
        ("driver_license", "driver_lic_valid_begin", None, "驾驶执照有效期起始日", False, None),
        ("driver_license", "driver_lic_valid_end", None, "驾驶执照届满日", False, None),
        ("driver_license", "work_lic_no", None, "的士司机证号码", False, None),
        ("driver_license", "work_lic_valid_end", None, "的士司机证有效日期", False, None),
        ("car", "front_url", None, "车辆正面照片", True, None),
        ("car", "plate_no", None, "车牌号码", False, None),
        ("car", "color_key", "color", "车辆颜色", False, None),
        ("car", "brand_id", "brand_info", "品牌型号", False, None),
        ("car", "seats_key", "seats", "座位数目", False, None),
    ],
    2: [  # 网约车司机注册
        ("identity", "name", None, "姓名", False, None),
        ("identity", "id_card_no", None, "身份证号", False, None),
        ("driver_license", "driver_lic_no", None, "驾驶执照号码", False, None),
        ("driver_license", "driver_lic_valid_begin", None, "驾驶执照有效期起始日", False, None),
        ("driver_license", "driver_lic_valid_end", None, "驾驶执照届满日", False, None),
        ("driver_license", "net_driver_lic_url", None, "网约车驾驶许可证照片", True, None),
        ("driver_license", "net_driver_lic_no", None, "网约车驾驶许可证号码", False, None),
        ("driver_license", "net_driver_lic_begin", None, "网约车驾驶许可证有效期起始日", False, None),
        ("driver_license", "net_driver_lic_end", None, "网约车驾驶许可证届满日", False, None),
        ("car", "front_url", None, "车辆正面照片", True, None),
        ("car", "plate_no", None, "车牌号码", False, None),
        ("car", "color_key", "color", "车辆颜色", False, None),
        ("car", "brand_id", "brand_info", "品牌型号", False, None),
        ("car", "seats_key", "seats", "座位数目", False, None),
        ("car", "net_car_licence_no", None, "网约车车辆许可证号码", False, None),
        ("car", "net_car_licence_begin", None, "网约车车辆许可证有效期起始日", False, None),
        ("car", "net_car_licence_end", None, "网约车车辆许可证届满日", False, None),
        ("car", "car_producer_brand", None, "车辆制造商", False, None),
        ("car", "car_producer_brand_model", None, "车辆型号", False, None),
        ("car", "vehicle_type", None, "车辆类别", False, None),
        ("car", "vin", None, "车辆底盘号码", False, None),
        ("car", "car_lic_register_date", None, "首次登记日期", False, None),
    ],
}

# 驳回原因预设（繁体原值）
REJECT_REASONS = {
    "driver_license.driver_lic_url": [
        "駕駛執照未實景拍攝，請拍攝駕駛執照原件",
        "駕駛執照不清晰（須無遮擋，無反光）",
        "駕駛執照資訊有修改痕跡",
        "駕駛執照與身份資訊不一致，請核對身份資訊後重新上傳",
    ],
    "driver_license.net_driver_lic_url": [
        "網約車車輛駕駛許可證並非實拍正本，請拍攝正本",
        "網約車車輛駕駛許可證照片清晰度不足（不可有遮擋、反光）",
        "網約車車輛駕駛許可證資料有改動痕跡",
    ],
    "driver_license.work_lic_url": [
        "的士司機證未實景拍攝，請拍攝的士司機證原件",
        "的士司機證不清晰（須無遮擋，無反光）",
        "的士司機證資訊有修改痕跡",
        "的士司機證與身份資訊不一致，請核對身份資訊後重新上傳",
    ],
    "car.front_url": [
        "車頭需實景拍攝，請正確拍攝車輛照片",
        "車頭拍攝角度不正確，車牌號和車輛整體須清晰可見",
        "車頭不清晰，車牌號和車輛整體須清晰可見",
        "車輛資訊有修改痕跡",
    ],
}

# 随意图片URL（后端不校验图片内容）
DUMMY_IMAGE_URL = "https://hqygcx-imgs.oss-cn-hongkong.aliyuncs.com/test/driver/register/driverLicense/dummy_placeholder.jpeg"

# task_status 映射
TASK_STATUS_TEXT = {1: "待审核", 2: "审核通过", 3: "审核驳回", 4: "已执行", 5: "已取消"}
TASK_TYPE_TEXT = {1: "的士司机注册", 2: "网约车司机注册"}


# ============================== 工具函数 ==============================

def get_password_from_keychain():
    """从 macOS 钥匙串读取密码"""
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode != 0:
            print(f"错误: 钥匙串未找到DCMS凭证 (service={KEYCHAIN_SERVICE})")
            print(f"请先执行: security add-generic-password -U -s '{KEYCHAIN_SERVICE}' -a '{KEYCHAIN_ACCOUNT}' -w '你的密码'")
            sys.exit(1)
        return result.stdout.strip()
    except FileNotFoundError:
        print("错误: 找不到 security 命令，仅支持 macOS")
        sys.exit(1)


def decrypt_task_id(encrypted):
    """解密 URL 中的加密 task_id（DES-OFB, key=iv=jryg_202208261530）"""
    try:
        return int(encrypted)
    except ValueError:
        pass
    # 尝试用 Node.js 解密（依赖 crypto-js）
    script = f"""
const CryptoJS = require('crypto-js');
const k='{CRYPTO_KEY}';
function decrypt(key,iv,val){{
  if(!val) return '';
  const h=CryptoJS.enc.Hex.parse(val);
  const s=CryptoJS.enc.Base64.stringify(h);
  const kh=CryptoJS.enc.Utf8.parse(key);
  const ih=CryptoJS.enc.Utf8.parse(iv);
  return CryptoJS.DES.decrypt(s,kh,{{iv:ih,mode:CryptoJS.mode.OFB,padding:CryptoJS.pad.AnsiX923}}).toString(CryptoJS.enc.Utf8);
}}
console.log(decrypt(k,k,'{encrypted}'));
"""
    # 查找已有的 crypto-js
    node_modules = "/tmp/dcmsjs/node_modules"
    if not os.path.exists(node_modules):
        os.makedirs("/tmp/dcmsjs", exist_ok=True)
        subprocess.run(["npm", "install", "--prefix", "/tmp/dcmsjs", "crypto-js"],
                       capture_output=True, timeout=30)
    env = dict(os.environ, NODE_PATH=f"{node_modules}")
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, env=env)
    decrypted = result.stdout.strip()
    if not decrypted:
        print(f"错误: 无法解密 task_id: {encrypted}")
        sys.exit(1)
    try:
        return int(decrypted)
    except ValueError:
        print(f"错误: 解密结果不是数字: {decrypted}")
        sys.exit(1)


def http_request(method, path, token=None, params=None, data=None):
    """发起 HTTP 请求"""
    url = f"{BASE_URL}{path}"
    if params:
        from urllib.parse import urlencode
        url += "?" + urlencode(params)

    body = None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        body = json.dumps(data).encode("utf-8")

    req = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"code": -1, "message": raw}
    except URLError as e:
        print(f"网络错误: {e}")
        sys.exit(1)


# ============================== API 封装 ==============================

def api_login(account, password):
    """登录获取 token"""
    md5_pwd = hashlib.md5(password.encode()).hexdigest()
    resp = http_request("POST", "/admin/v1/auth/login", data={
        "account": account,
        "password": md5_pwd,
        "is_encrypt": 1,
        "origin": "company",
    })
    if resp.get("code") != 10000:
        print(f"登录失败: {resp.get('message')}")
        sys.exit(1)
    return resp["data"]["token"]


def api_get_token():
    """从钥匙串获取凭证并登录"""
    password = get_password_from_keychain()
    return api_login(KEYCHAIN_ACCOUNT, password)


def api_detail(token, task_id):
    """查询审核详情"""
    resp = http_request("GET", "/admin/v1/dcms/recruit/detail/query",
                        token=token, params={"task_id": task_id})
    if resp.get("code") != 10000:
        print(f"查询详情失败: {resp.get('message')}")
        sys.exit(1)
    return resp["data"]


def api_list(token, check_status=1, page=1, limit=20):
    """查询待审核列表 (check_status: 1=待审 2=驳回 3=通过)"""
    resp = http_request("GET", "/admin/v1/dcms/recruit/list/query",
                        token=token, params={"check_status": check_status, "page": page, "limit": limit})
    if resp.get("code") != 10000:
        print(f"查询列表失败: {resp.get('message')}")
        sys.exit(1)
    return resp["data"]


def api_save(token, task_id, payload):
    """保存资料"""
    body = {"task_id": task_id}
    body.update(payload)
    resp = http_request("POST", "/admin/v1/dcms/recruit/edit/save",
                        token=token, data=body)
    return resp


def api_audit(token, task_id, action, reject_items=None):
    """审核操作 (action: 'pass' 或 'reject')"""
    resp = http_request("POST", "/admin/v1/dcms/recruit/audit/do",
                        token=token, data={
                            "task_id": task_id,
                            "action": action,
                            "reject_items": reject_items or [],
                        })
    return resp


def api_config(token):
    """获取配置（颜色/座位选项）"""
    resp = http_request("GET", "/admin/v1/dcms/recruit/config", token=token)
    if resp.get("code") != 10000:
        return {}
    return resp.get("data", {})


def api_brand_list(token, biz_type):
    """获取品牌列表"""
    resp = http_request("GET", "/admin/v1/brand/brand-info", token=token, params={
        "biz_type": biz_type, "enabled": 0, "can_receive_order": 0,
        "page": 1, "limit": 100,
    })
    if resp.get("code") != 10000:
        return []
    return resp.get("data", {}).get("list", [])


def api_driver_detail(token, driver_id):
    """查询司机详情（含车辆信息与接单权限）"""
    resp = http_request("GET", "/admin/dcms/v1/driver/detail",
                        token=token, params={"driver_id": driver_id})
    if resp.get("code") != 10000:
        return {}
    return resp.get("data", {}) or {}


def api_driver_cars(token, driver_id):
    """查询司机名下车辆列表"""
    resp = http_request("GET", "/admin/v1/cars", token=token,
                        params={"page": 1, "limit": 20, "driver_id": driver_id})
    if resp.get("code") != 10000:
        return []
    return resp.get("data", {}).get("list", []) or []


def check_car_binding(token, driver_id):
    """只读核对司机当前出车车辆，不推断注册资料或改变加盟类型"""
    resp = http_request("GET", "/admin/dcms/v1/driver/detail", token=token,
                        params={"driver_id": driver_id})
    detail = resp.get("data")
    if resp.get("code") != 10000 or not isinstance(detail, dict):
        return False, f"车辆状态查询失败: {resp.get('message', '')}"
    driver_info = detail.get("driver_info") or {}
    car_info = detail.get("car_info") or {}
    allow = (detail.get("driver_status") or {}).get("allow_receive_types_desc", "")
    car_id = driver_info.get("car_id")
    if car_id and str(car_id) != "0" and str(car_id) == str(car_info.get("id")):
        return True, f"已设置出车车辆: {car_info.get('car_plate_no', '')} (car_id={car_id}) | 接单权限: {allow}"
    if car_id is None:
        return False, "后台未返回 driver.car_id，无法确认出车车辆"
    return False, (f"尚未选择出车车辆 (driver.car_id={car_id})；"
                   "审核结果不受此状态影响，请在司机App点击出车并选择车辆。"
                   f"当前接单权限: {allow or '不可接任何订单'}")


# ============================== 业务逻辑 ==============================

def get_field_value(detail, module, key, api_field):
    """从详情中读取字段值（处理 color_key/brand_id/seats_key 的映射）"""
    obj = detail.get(module, {}) or {}
    if key == "color_key":
        color = obj.get("color") or {}
        return color.get("key") if isinstance(color, dict) else color
    if key == "brand_id":
        brand = obj.get("brand_info") or {}
        return brand.get("brand_id") if isinstance(brand, dict) else brand
    if key == "seats_key":
        seats = obj.get("seats")
        if isinstance(seats, dict):
            return seats.get("key")
        return seats
    return obj.get(key)


def is_empty(value):
    if isinstance(value, str):
        return not value.strip()
    return value is None or value == 0 or value == [] or value == {}


def check_missing_fields(detail, task_type):
    """检查原审核流程的缺失字段，返回补齐项"""
    if task_type not in REQUIRED_FIELDS:
        raise ValueError(f"不支持 task_type={task_type}，停止审核")
    missing = []
    for module, key, api_field, label, is_image, _ in REQUIRED_FIELDS[task_type]:
        if is_empty(get_field_value(detail, module, key, api_field)):
            missing.append((module, key, api_field, label, is_image))
    return missing


def gen_random_hkid():
    """生成随机香港身份证号（格式：A123456(9)，校验位用简单算法）
    香港身份证校验位算法：
    字母→数字(A=1,B=2...)，首位×8，后续位×7,6,5,4,3，加和后取 11 的余数，
    余数=0 → 校验位=0，余数=1 → 校验位=A，否则 → 11-余数
    """
    import random
    import string
    for _ in range(20):
        letter = random.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        digits = "".join(random.choices(string.digits, k=6))
        # 计算校验位
        total = (ord(letter) - ord('A') + 1) * 8
        weights = [7, 6, 5, 4, 3]
        for i, w in enumerate(weights):
            total += int(digits[i]) * w
        remainder = total % 11
        if remainder == 0:
            check = "0"
        elif remainder == 1:
            check = "A"
        else:
            check = str(11 - remainder)
        hkid = f"{letter}{digits}({check})"
        return hkid
    return "Z999999(9)"


def build_fill_values(missing, detail, task_type, token):
    """为缺失字段生成默认值"""
    import random
    today = datetime.now().strftime("%Y-%m-%d")
    far_future = (datetime.now() + timedelta(days=365 * 5)).strftime("%Y-%m-%d")
    ts = datetime.now().strftime("%H%M%S")

    # 获取配置选项用于 color/seats
    config = api_config(token)
    color_key = task_type == 2 and "net_car_color" or "car_color"
    colors = config.get(color_key, [])
    seats = config.get("car_seat_new", [])

    # 预先生成随机值（同一批补齐保持一致）
    random_hkid = gen_random_hkid()
    # 姓名不含数字（后端 err_name_format 校验）
    random_name = "測試司機"

    fill = {}
    for module, key, api_field, label, is_image in missing:
        if module not in fill:
            fill[module] = {}

        if is_image:
            fill[module][key] = DUMMY_IMAGE_URL
        elif key in ("driver_lic_valid_begin", "net_driver_lic_begin",
                     "net_car_licence_begin", "car_lic_register_date"):
            fill[module][key] = today
        elif key in ("driver_lic_valid_end", "net_driver_lic_end",
                     "net_car_licence_end", "work_lic_valid_end"):
            fill[module][key] = far_future
        elif key == "color_key":
            if colors:
                c = colors[0]
                fill[module]["color_key"] = c.get("key")
                fill[module]["color"] = {"key": c.get("key"), "value": c.get("value")}
            else:
                fill[module]["color_key"] = 1
                fill[module]["color"] = {"key": 1, "value": "白色"}
        elif key == "seats_key":
            if seats:
                s = seats[0]
                fill[module]["seats_key"] = s.get("key")
                fill[module]["seats"] = {"key": s.get("key"), "value": int(s.get("value", 5))}
            else:
                fill[module]["seats_key"] = 2
                fill[module]["seats"] = {"key": 2, "value": 5}
        elif key == "brand_id":
            brands = api_brand_list(token, task_type)
            if brands:
                b = brands[0]
                fill[module]["brand_id"] = b.get("brand_id")
                fill[module]["brand_info"] = {"brand_id": b.get("brand_id")}
            else:
                fill[module]["brand_id"] = 10
                fill[module]["brand_info"] = {"brand_id": 10}
        elif key in ("driver_lic_no", "net_driver_lic_no", "net_car_licence_no",
                     "work_lic_no"):
            fill[module][key] = "AUTO" + ts
        elif key == "plate_no":
            fill[module][key] = "AUTO" + ts[-4:]
        elif key == "vin":
            fill[module][key] = "AUTOVIN" + ts
        elif key == "id_card_no":
            fill[module][key] = random_hkid
        elif key == "name":
            fill[module][key] = random_name
        elif key in ("car_producer_brand", "car_producer_brand_model", "vehicle_type"):
            fill[module][key] = "自動補填"
        else:
            fill[module][key] = "自動補填"

    return fill


# ============================== 命令实现 ==============================

def normalize_phone(phone):
    """将手机号规范化为 +852 前缀格式（港版DCMS列表接口需要）"""
    phone = phone.strip()
    if phone.startswith("+"):
        return phone
    # 去掉可能的 852 前缀重复
    if phone.startswith("852") and len(phone) == 11:
        return "+" + phone
    return "+852" + phone


def cmd_list(args):
    token = api_get_token()
    params = {"check_status": args.check_status, "page": args.page, "limit": args.limit}
    if args.phone:
        params["phone"] = normalize_phone(args.phone)
    resp = http_request("GET", "/admin/v1/dcms/recruit/list/query", token=token, params=params)
    if resp.get("code") != 10000:
        print(f"查询列表失败: {resp.get('message')}")
        return
    data = resp.get("data", {})
    total = data.get("total", 0)
    items = data.get("list", [])
    phone_hint = f" phone={params['phone']}" if args.phone else ""
    print(f"共 {total} 条记录 (check_status={args.check_status}{phone_hint})\n")
    for item in items:
        tid = item.get("task_id")
        ttype = item.get("task_type")
        status = item.get("check_status")
        phone = item.get("phone", "")
        name = item.get("true_name", "")
        print(f"  task_id={tid:<6} {TASK_TYPE_TEXT.get(ttype, '?'):<10} "
              f"status={status} name={name:<10} phone={phone}")


def cmd_detail(args):
    token = api_get_token()
    task_id = decrypt_task_id(args.task_id)
    detail = api_detail(token, task_id)
    ri = detail.get("register_info", {})
    ttype = ri.get("task_type", 0)
    status = ri.get("task_status", 0)

    print(f"task_id:     {task_id}")
    print(f"task_type:   {ttype} ({TASK_TYPE_TEXT.get(ttype, '?')})")
    print(f"task_status: {status} ({TASK_STATUS_TEXT.get(status, '?')})")
    print(f"driver_id:   {ri.get('driver_id')}")
    print(f"login_id:    {ri.get('login_id')}")
    print(f"name:        {detail.get('identity', {}).get('name', '')}")
    print(f"phone:       {ri.get('phone', '')}")
    print(f"id_card_no:  {detail.get('identity', {}).get('id_card_no', '')}")
    print(f"submit_time: {ri.get('submit_time', '')}")
    print()

    if status != 1:
        print(f"⚠ 当前状态为「{TASK_STATUS_TEXT.get(status)}」，不是待审核，无法审核操作\n")

    missing = check_missing_fields(detail, ttype)
    if missing:
        print(f"缺失 {len(missing)} 个必填字段:")
        for module, key, api_field, label, is_image in missing:
            tag = "[图片]" if is_image else ""
            print(f"  {module}.{key}  {label} {tag}")
    else:
        print("所有必填字段已填写")
    print()

    print("完整详情 (JSON):")
    print(json.dumps(detail, ensure_ascii=False, indent=2))


def save_with_retry(token, task_id, missing, detail, ttype, max_retries=5):
    """只保存原流程的缺失字段，自动生成的身份证重复时重试"""
    if not missing:
        return True, {"code": 10000, "data": {"success": True}}
    for attempt in range(max_retries):
        fill = build_fill_values(missing, detail, ttype, token)
        resp = api_save(token, task_id, fill)
        data = resp.get("data") or {}
        if resp.get("code") == 10000 and isinstance(data, dict) and data.get("success"):
            return True, resp
        duplicate = resp.get("sub_code") == 54016 or "idcard_duplicate" in (resp.get("sub_msg") or "")
        if duplicate and "id_card_no" in (fill.get("identity") or {}) and attempt + 1 < max_retries:
            print(f"自动生成的身份证号重复，重新生成 (尝试 {attempt + 2}/{max_retries})...")
            continue
        return False, resp
    return False, {"code": -1, "message": "身份证号重试次数耗尽"}


def prepare_backend_review(token, task_id, detail):
    """恢复缺失字段补齐后审核，已有资料不全量重写"""
    ttype = (detail.get("register_info") or {}).get("task_type", 0)
    missing = check_missing_fields(detail, ttype)
    if not missing:
        print("原审核必填字段已填写，无需重新保存")
        return detail
    print(f"缺失 {len(missing)} 个原审核必填字段，正在补齐并保存...")
    ok, resp = save_with_retry(token, task_id, missing, detail, ttype)
    if not ok:
        print(f"资料保存失败: {resp.get('message', '')} "
              f"(sub_code={resp.get('sub_code')}, sub_msg={resp.get('sub_msg', '')})")
        data = resp.get("data") or {}
        for error in data.get("field_errors", []) if isinstance(data, dict) else []:
            print(f"  {error.get('field')}: {error.get('error')}")
        return None
    print("缺失资料已补齐保存")
    return api_detail(token, task_id)


def cmd_save(args):
    token = api_get_token()
    task_id = decrypt_task_id(args.task_id)
    detail = api_detail(token, task_id)
    status = (detail.get("register_info") or {}).get("task_status", 0)
    if status != 1:
        print(f"当前状态为「{TASK_STATUS_TEXT.get(status)}」，不是待审核，不修改已处理任务")
        return
    prepare_backend_review(token, task_id, detail)


def cmd_pass(args):
    token = api_get_token()
    task_id = decrypt_task_id(args.task_id)
    detail = api_detail(token, task_id)
    ri = detail.get("register_info", {})
    ttype = ri.get("task_type", 0)
    status = ri.get("task_status", 0)

    if status != 1:
        print(f"✗ 当前状态为「{TASK_STATUS_TEXT.get(status)}」，不是待审核，无法审核")
        print(f"  task_id={task_id} driver_id={ri.get('driver_id')} name={detail.get('identity', {}).get('name', '')}")
        return

    detail = prepare_backend_review(token, task_id, detail)
    if detail is None:
        return
    ri = detail.get("register_info") or {}
    if ri.get("task_status") != 1:
        print("后台任务状态已变化，停止审核")
        return

    # 审核通过
    print(f"正在审核通过 task_id={task_id} ...")
    resp = api_audit(token, task_id, "pass")
    if resp.get("code") == 10000 and resp.get("data", {}).get("success"):
        print(f"✓ 审核通过成功!")
        print(f"  driver_id={ri.get('driver_id')} login_id={ri.get('login_id')} name={detail.get('identity', {}).get('name', '')}")
        driver_id = ri.get("driver_id")
        if driver_id:
            has_car, msg = check_car_binding(token, driver_id)
            print(f"  {'已核实' if has_car else '待核实'}: {msg}")
    else:
        print(f"✗ 审核失败: {resp.get('message', '')}")


def cmd_reject(args):
    token = api_get_token()
    task_id = decrypt_task_id(args.task_id)
    detail = api_detail(token, task_id)
    ri = detail.get("register_info", {})
    status = ri.get("task_status", 0)

    if status != 1:
        print(f"✗ 当前状态为「{TASK_STATUS_TEXT.get(status)}」，不是待审核，无法驳回")
        return

    field = args.field
    reason = args.reason

    # 如果未指定原因，尝试从预设中取第一条
    if not reason:
        reasons = REJECT_REASONS.get(field, [])
        if reasons:
            reason = reasons[0]
        else:
            print(f"✗ 未提供驳回原因，且字段 {field} 无预设原因")
            print(f"  可用字段: {', '.join(REJECT_REASONS.keys())}")
            return

    print(f"正在驳回 task_id={task_id}")
    print(f"  字段: {field}")
    print(f"  原因: {reason}")

    resp = api_audit(token, task_id, "reject", [{"field_name": field, "rebut_cause": reason}])
    if resp.get("code") == 10000 and resp.get("data", {}).get("success"):
        print(f"✓ 驳回成功!")
    else:
        print(f"✗ 驳回失败: {resp.get('message', '')}")


def find_pending_tasks(token, phone):
    """查询完整待审列表快照，再执行保存，避免边分页边审核导致漏任务"""
    items = []
    seen = set()
    page = 1
    total = None
    while True:
        resp = http_request("GET", "/admin/v1/dcms/recruit/list/query", token=token,
                            params={"check_status": 1, "phone": phone, "page": page, "limit": 20})
        data = resp.get("data")
        if resp.get("code") != 10000 or not isinstance(data, dict):
            raise ValueError(f"查询失败: {resp.get('message', '')}")
        current_total = data.get("total")
        batch = data.get("list")
        if not isinstance(current_total, int) or current_total < 0 or not isinstance(batch, list):
            raise ValueError("待审列表响应不完整，停止审核")
        if total is None:
            total = current_total
        if current_total != total:
            raise ValueError("分页期间待审任务数量变化，请重新预览")
        for item in batch:
            if not isinstance(item, dict):
                raise ValueError("待审列表任务格式异常，停止审核")
            task_id = item.get("task_id")
            if not isinstance(task_id, int) or task_id <= 0 or task_id in seen:
                raise ValueError("待审列表任务ID缺失或重复，停止审核")
            seen.add(task_id)
            items.append(item)
        if len(items) == total:
            return items
        if not batch or len(items) > total:
            raise ValueError("待审列表数量不一致，停止审核")
        page += 1


def matches_pending_task(detail, task_id, phone, task_type):
    info = detail.get("register_info") or {}
    return (info.get("task_id") == task_id and info.get("task_status") == 1
            and info.get("task_type") == task_type and normalize_phone(info.get("phone") or "") == phone)


def cmd_passby(args):
    """按手机号审核真机或接口已提交的待审任务，返回可靠业务退出码"""
    phone = normalize_phone(args.phone)
    number = phone[4:] if phone.startswith("+852") else ""
    if len(number) != 8 or not number.isascii() or not number.isdigit():
        print("请输入8位香港手机号，可带 +852 前缀")
        return 2
    selected_type = getattr(args, "task_type", "both")
    types = {"taxi": {1}, "netcar": {2}, "both": {1, 2}}.get(selected_type)
    if types is None:
        print("审核类型必须为 taxi、netcar 或 both")
        return 2
    preview = getattr(args, "preview", False)
    token = api_get_token()
    print(f"正在搜索手机号 {phone} 的待审核任务...")
    try:
        pending = find_pending_tasks(token, phone)
    except ValueError as error:
        print(error)
        return 1
    items = [item for item in pending if item.get("task_type") in types]
    if not items:
        print(f"未找到手机号 {phone} 的 {selected_type} 待审核任务")
        print("请先在手机App提交注册，或确认任务是否已审核；不会自动注册")
        return 1
    print(f"找到 {len(items)} 个所选类型的待审核任务:")
    for item in items:
        print(f"  task_id={item.get('task_id')} {TASK_TYPE_TEXT.get(item.get('task_type'), '?')}")
    if preview:
        print("仅预览，未保存资料或执行审核")
        return 0

    success_count = 0
    for item in items:
        task_id = item["task_id"]
        ttype = item["task_type"]
        print(f"{'='*50}\n处理 task_id={task_id} ...")
        detail = api_detail(token, task_id)
        if not matches_pending_task(detail, task_id, phone, ttype):
            print("后台任务手机号、类型或状态不匹配，跳过，未修改资料")
            continue
        detail = prepare_backend_review(token, task_id, detail)
        if detail is None:
            continue
        if not matches_pending_task(detail, task_id, phone, ttype):
            print("保存后任务手机号、类型或状态变化，停止该任务审核")
            continue
        ri = detail.get("register_info") or {}
        print(f"正在审核通过 task_id={task_id} ...")
        audit_resp = api_audit(token, task_id, "pass")
        audit_data = audit_resp.get("data") or {}
        if audit_resp.get("code") == 10000 and isinstance(audit_data, dict) and audit_data.get("success"):
            print(f"审核通过成功，driver_id={ri.get('driver_id')}")
            success_count += 1
            driver_id = ri.get("driver_id")
            if driver_id:
                has_car, msg = check_car_binding(token, driver_id)
                print(f"  {'已核实' if has_car else '待核实'}: {msg}")
        else:
            print(f"审核失败: {audit_resp.get('message', '')} (sub_code={audit_resp.get('sub_code')}, sub_msg={audit_resp.get('sub_msg', '')})")
    print(f"\n{'='*50}\n完成: {success_count}/{len(items)} 个任务审核通过")
    return 0 if success_count == len(items) else 1


# ============================== 入口 ==============================

def main():
    parser = argparse.ArgumentParser(description="DCMS 司机注册审核工具（港版 test）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="查询待审核任务列表")
    p_list.add_argument("--check_status", type=int, default=1, help="1=待审 2=驳回 3=通过")
    p_list.add_argument("--page", type=int, default=1)
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--phone", default=None, help="按手机号过滤（如 11017271，自动补+852前缀）")
    p_list.set_defaults(func=cmd_list)

    p_detail = sub.add_parser("detail", help="查看任务详情")
    p_detail.add_argument("task_id", help="加密ID或纯数字task_id")
    p_detail.set_defaults(func=cmd_detail)

    p_save = sub.add_parser("save", help="自动补齐缺失必填字段并保存")
    p_save.add_argument("task_id", help="加密ID或纯数字task_id")
    p_save.set_defaults(func=cmd_save)

    p_pass = sub.add_parser("pass", help="补齐必填字段并审核通过")
    p_pass.add_argument("task_id", help="加密ID或纯数字task_id")
    p_pass.set_defaults(func=cmd_pass)

    p_reject = sub.add_parser("reject", help="审核驳回")
    p_reject.add_argument("task_id", help="加密ID或纯数字task_id")
    p_reject.add_argument("--field", default="car.front_url",
                          help=f"驳回字段名，可选: {', '.join(REJECT_REASONS.keys())}")
    p_reject.add_argument("--reason", default=None, help="驳回原因（不填则取预设第一条）")
    p_reject.set_defaults(func=cmd_reject)

    p_passby = sub.add_parser("passby", help="按手机号查找待审核任务并审核通过")
    p_passby.add_argument("phone", help="手机号（如 11017271，自动补+852前缀）")
    p_passby.add_argument("--type", dest="task_type", choices=["taxi", "netcar", "both"], default="both",
                        help="审核类型，默认两类；支持真机App已提交的任务")
    p_passby.add_argument("--preview", action="store_true", help="仅查询待审任务，不保存或审核")
    p_passby.set_defaults(func=cmd_passby)

    args = parser.parse_args()
    result = args.func(args)
    sys.exit(result if isinstance(result, int) else 0)


def interactive_mode():
    """交互模式：直接运行脚本（无参数）时，提示输入手机号并执行审核通过"""
    print("=" * 50)
    print("DCMS 司机注册审核工具（港版 test）")
    print("=" * 50)

    while True:
        print()
        try:
            phone_input = input("请输入需要审核的手机号（输入 q 退出）: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出")
            break

        if not phone_input:
            continue
        if phone_input.lower() == "q":
            print("已退出")
            break

        # 复用 passby 逻辑
        class _Args:
            pass
        args = _Args()
        args.phone = phone_input

        try:
            cmd_passby(args)
        except Exception as e:
            print(f"✗ 执行出错: {e}")

        print()
        try:
            again = input("是否继续审核其他手机号？(y/n): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出")
            break
        if again != "y":
            print("已退出")
            break


if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1:
        main()
    else:
        interactive_mode()
