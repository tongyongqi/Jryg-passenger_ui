"""
港版阳光出行 iOS 乘客端 —— 全局 UI 元素变量定义
==============================================================================
所有 iOS 测试用例共享的元素定位变量，统一管理，避免硬编码。
本文件只定义定位与数据，不执行点击；下单支付选项与行程结束付款渠道不可混用。

本文件定义以下几类常量：
  1. App 基本信息（Bundle ID）
  2. 首页元素（起点/终点入口、搜索框、键盘、引导页、广告弹窗）
  3. 车型选择（包車價的士/打錶的士的 XPath/Poco/坐标）
  4. 确认呼叫按钮
  5. 收银台（先付後乘预付页面）
  6. 支付方式选项（Alipay HK/信用卡/现金/电子支付）
  7. 银行卡填写页 + 3D Secure OTP 验证页
  8. Alipay HK 授权页
  9. 下单结果判断关键词（成功/失败/处理中）
  10. 优惠券
  11. 测试数据（地址、银行卡号等）

命名约定：
  - XXX_XPATH      ：XPath 定位字符串
  - XXX_POCO_REGEX ：Poco textMatches 正则表达式
  - XXX_FALLBACK_COORD：物理坐标兜底（相对比例或绝对像素）
  - XXX_KEYWORDS   ：关键词列表（简繁体混合匹配）
==============================================================================
"""

# ==================== App 基本信息 ====================
# 乘客端 App Bundle ID（港版包名，用于拉起 App）
PASSENGER_BUNDLE_ID = "com.sunlightmobility.client"

# ==================== 首页元素 ====================
# 起点入口（XPath 匹配多种占位文案）
START_GATE_XPATH = (
    '//*[contains(@label, "起點") or contains(@value, "起點") '
    'or contains(@label, "起点") or contains(@value, "起点") '
    'or contains(@label, "您從哪") or contains(@value, "您從哪")]'
)
START_GATE_POCO_REGEX = ".*起點.*|.*起点.*|.*您從哪.*|.*您从哪.*"
START_GATE_FALLBACK_COORD = (0.5, 0.72)  # 起点绿色圆点常见位置

START_GATE_TEXTS = ("起點", "起点", "請輸入起點", "请输入起点", "您從哪裡出發", "您从哪里出发",
                    "當前城市暫未開通服務", "当前城市暂未开通服务")

# 定位失败仅表示没有自动起点，不表示手动输入入口不可点击。
LOCATION_UNAVAILABLE_TEXTS = (
    "無法取得位置",
    "无法取得位置",
    "無法獲取位置",
    "无法获取位置",
)

# 首页定位按钮（触发一次重新定位）
LOCATION_BUTTON_NAME = "slm icon tool location"

# 路线页地址栏行（起点/终点均可点击进入搜索页）
ROUTE_START_ROW_XPATH = (
    '//XCUIElementTypeStaticText[@name="slm_icon_anno_start" or @label="slm_icon_anno_start"]'
)

# 终点入口
DEST_GATE_XPATH = (
    '//*[contains(@label, "想去") or contains(@value, "想去") '
    'or contains(@label, "哪裡") or contains(@value, "哪裡") '
    'or contains(@label, "哪里") or contains(@value, "哪里")]'
)
DEST_GATE_POCO_REGEX = ".*想去哪.*|.*目的地.*|.*去哪.*"
DEST_GATE_FALLBACK_COORD = (0.5, 0.68)

# 搜索页输入框
SEARCH_TEXTFIELD_TYPE = "XCUIElementTypeTextField"
SEARCH_INPUT_COORD = (0.5, 0.125)  # 搜索页输入框常见位置
SEARCH_FIRST_RESULT_COORD = (0.5, 0.25)  # 搜索结果首行常见位置

# 键盘完成按钮
KEYBOARD_DONE_XPATH = (
    '//XCUIElementTypeButton[@name="完成" or @label="完成" '
    'or @name="Done" or @label="Done"]'
)

# 引导页跳过按钮
GUIDE_SKIP_XPATH = '//XCUIElementTypeButton[@name="icon hd gb" or @label="icon hd gb"]'

# 广告弹窗关闭按钮标识
AD_CLOSE_IDENTIFIERS = ["iv_cancel", "close", "关闭", "叉号"]

# ==================== 车型选择 ====================
# 包車價的士
CHARTER_CAR_LABEL = "包車價的士"
CHARTER_CAR_XPATH_EXACT = '//*[(@label="包車價的士" or @value="包車價的士" or @name="包車價的士")]'
CHARTER_CAR_XPATH_CONTAINS = (
    '//*[contains(@label, "包車價") or contains(@value, "包車價") '
    'or contains(@label, "包车价") or contains(@value, "包车价")]'
)
CHARTER_CAR_POCO_REGEX = ".*包車價.*|.*包车价.*"
CHARTER_CAR_FALLBACK_COORD = (0.25, 0.72)

# 網約車經濟型
ONLINE_CAR_LABEL = "經濟型"
ONLINE_CAR_XPATH_EXACT = '//*[(@label="經濟型" or @value="經濟型" or @name="經濟型" or @label="经济型" or @value="经济型")]'
ONLINE_CAR_XPATH_CONTAINS = (
    '//*[contains(@label, "經濟型") or contains(@value, "經濟型") '
    'or contains(@label, "经济型") or contains(@value, "经济型")]'
)
ONLINE_CAR_POCO_REGEX = ".*經濟型.*|.*经济型.*"
ONLINE_CAR_FALLBACK_COORD = (0.5, 0.72)

# 打錶的士
METER_CAR_LABEL = "打錶的士"
METER_CAR_XPATH_EXACT = '//*[(@label="打錶的士" or @value="打錶的士" or @name="打錶的士")]'
METER_CAR_XPATH_CONTAINS = (
    '//*[contains(@label, "打錶") or contains(@value, "打錶") '
    'or contains(@label, "打表") or contains(@value, "打表")]'
)
METER_CAR_POCO_REGEX = ".*打錶.*|.*打表.*"
METER_CAR_FALLBACK_COORD = (0.75, 0.72)

# ==================== 确认呼叫按钮 ====================
CONFIRM_CALL_XPATH = (
    '//*[contains(@label, "確認呼叫") or contains(@value, "確認呼叫") '
    'or contains(@label, "确认呼叫") or contains(@value, "确认呼叫")]'
)
CONFIRM_CALL_POCO_REGEX = ".*確認呼叫.*|.*确认呼叫.*|.*呼叫.*"
CONFIRM_CALL_FALLBACK_COORD = (0.5, 0.95)
ESTIMATE_UPDATED_KEYWORDS = ("預估資訊已更新，請重新選擇", "预估信息已更新，请重新选择")
ESTIMATE_REFRESH_TIMEOUT = 30
ESTIMATE_CALL_MAX_ATTEMPTS = 3

# ==================== 收银台（先付後乘） ====================
CASHIER_PAGE_KEYWORDS = ["預付車費", "先付後乘", "確認支付並呼叫"]
CONFIRM_PAY_XPATH = (
    '//*[contains(@label, "確認支付並呼叫") or contains(@value, "確認支付並呼叫") '
    'or contains(@label, "确认支付并呼叫") or contains(@value, "确认支付并呼叫")]'
)
CONFIRM_PAY_POCO_REGEX = ".*確認支付.*|.*确认支付.*|.*支付並呼叫.*|.*支付并呼叫.*"
CONFIRM_PAY_FALLBACK_COORD = (0.5, 0.92)

# ==================== 支付方式选项 ====================
ROUTE_PAYMENT_ENTRY_TEXTS = ("支付方式", "可選服務", "可选服务")
ROUTE_PAYMENT_ENTRY_XPATH = (
    '//*[(@visible="true" and @enabled!="false") and '
    '(self::XCUIElementTypeStaticText or self::XCUIElementTypeButton) and ('
    + " or ".join(f'starts-with(@{attr},"{text}")'
                  for text in ROUTE_PAYMENT_ENTRY_TEXTS for attr in ("label", "name", "value"))
    + ')]'
)
ROUTE_PAYMENT_ENTRY_POCO_REGEX = ".*支付方式.*|.*可選服務.*|.*可选服务.*"
ROUTE_PAYMENT_PANEL_TITLES = ("請選擇本單支付方式", "请选择本单支付方式")
ROUTE_PAYMENT_CONFIRM_TEXTS = ("確認選擇", "确认选择")
ROUTE_PAYMENT_WAIT_TIMEOUT = 15

# Alipay HK
ALIPAY_KEYWORDS = ["Alipay HK", "Alipay", "支付寶HK", "支付寶"]
ALIPAY_POCO_REGEX = ".*Alipay.*|.*支付寶.*|.*支付宝.*"

# 信用卡/扣帳卡
BANKCARD_KEYWORDS = ["信用卡", "扣帳卡", "扣帐卡"]
BANKCARD_POCO_REGEX = ".*信用卡.*|.*扣帳卡.*|.*扣帐卡.*"

# 现金支付
CASH_KEYWORDS = ["現金", "现金", "Cash"]

# 电子支付
EPAYMENT_KEYWORDS = ["電子支付", "电子支付", "Electronic", "e-payment", "E-Payment"]

# ==================== 银行卡填写页 ====================
BANK_PAGE_KEYWORDS = ["銀行卡", "卡號", "需付總額"]
FINAL_PAY_XPATH = (
    '//*[contains(@label, "請支付") or contains(@value, "請支付") '
    'or contains(@label, "请支付") or contains(@value, "请支付")]'
)
FINAL_PAY_POCO_REGEX = ".*請支付.*|.*请支付.*|.*支付.*"
FINAL_PAY_FALLBACK_COORD = (0.5, 0.92)

# OTP / 3D Secure 验证页
OTP_PAGE_KEYWORDS = ["安全結帳", "One-Time Password", "OTP"]
OTP_VERIFY_XPATH = (
    '//XCUIElementTypeButton[contains(@label, "Verify") or contains(@name, "Verify") '
    'or contains(@label, "验证") or contains(@name, "验证")]'
)
# Verify 按钮实测位置：x=44 y=585 w=305 h=53 → 中心 (196, 611)，屏幕高 852 → 比例 0.717
OTP_VERIFY_FALLBACK_COORD = (0.5, 0.717)
OTP_DEFAULT_CODE = "123456"
OTP_FALLBACK_COORD = (196, 539)
# 输入框残留字符清空次数（退格次数需 >= 已有字符数）
OTP_CLEAR_TIMES = 12
# Verify 后 3DS 成功页关键词（用于等待页面跳转）
OTP_SUCCESS_KEYWORDS = ["SUCCESS", "成功", "Payment Successful", "交易成功"]
# Verify 后需返回 App 的提示（"打開"/"打开"）
OTP_RETURN_APP_KEYWORDS = ["打開", "打开"]

# ==================== Alipay HK 授权页 ====================
ALIPAY_AUTH_KEYWORDS = ["Alipay", "支付寶", "支付宝", "AlipayHK", "付款", "支付"]
ALIPAY_CONFIRM_BUTTONS = ["確認支付", "確認付款", "立即支付", "確認", "Confirm", "Pay", "支付"]

# ==================== 下单结果判断 ====================
ORDER_SUCCESS_KEYWORDS = ["正在為您呼叫車輛", "取消訂單", "附近車輛較少", "司機"]
ORDER_FAIL_KEYWORDS = ["未能查閱到付款記錄", "支付失敗", "支付失败",
                       "訂單已取消", "订单已取消",
                       "訂單已超時", "订单已超时",
                       "暫無司機接單", "暂无司机接单",
                       "系統繁忙", "系统繁忙"]
ORDER_PROCESSING_KEYWORDS = ["查詢結果中", "正在確認起終點", "處理中"]

# ==================== 优惠券 ====================
COUPON_XPATH = (
    '//*[contains(@label, "優惠券") or contains(@value, "優惠券") '
    'or contains(@label, "优惠券") or contains(@value, "优惠券") '
    'or contains(@label, "优惠") or contains(@value, "优惠") '
    'or contains(@label, "折扣") or contains(@value, "折扣")]'
)
COUPON_POCO_REGEX = ".*優惠券.*|.*优惠券.*|.*优惠.*|.*優惠.*|.*折扣.*"
COUPON_FALLBACK_COORD = (0.85, 0.8)
COUPON_TARGET_TEXTS = ["100元优惠卷", "100元优惠券", "100", "100元"]

# ==================== 测试数据 ====================
# 指定路线只选择精确 POI，不自动切换其他起终点。
DEFAULT_START_ADDRESS = "蟹洞"
START_ADDRESS_NAMES = (DEFAULT_START_ADDRESS, "蟹洞 Crab Cave", "Crab Cave")
START_ROUTE_PREFIXES = START_ADDRESS_NAMES
DEFAULT_END_ADDRESS = "大潭郊野公園"

FALLBACK_END_ADDRESSES = []

# 距离太近提示关键词（简繁体混合）
DISTANCE_TOO_CLOSE_KEYWORDS = ["距離太近", "距离太近", "太近", "距离过近", "距離過近"]

# 预约单测试终点（暂未使用；起点统一使用DEFAULT_START_ADDRESS）
BOOKING_END_ADDRESS = "香港大学"

# 银行卡测试数据（Sandbox 测试环境专用卡号）
TEST_CARD_NUMBER = "4054695723100768"  # 测试卡号（VISA）
TEST_CARD_EXPIRY = "0929"              # 有效期：09月/29年
TEST_CARD_CVV = "999"                  # CVV 安全码
TEST_CARD_HOLDER = "TEST USER"         # 持卡人姓名
