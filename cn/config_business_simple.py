import path_setup  # noqa: F401  — 引导 shared/ 模块路径

# config_business.py
# ==========================================
# ⚙️ 业务个性化参数配置文件 (create_coupon / send_coupon 各自专有)
# ==========================================

# 🎫 1. 创建优惠券 (create_coupon.py) 专属业务配置
COUPON_NAME = "自动化创建优惠卷1000元"        # 拟创建的优惠券名称
FACE_VALUE = "1000"                          # 优惠券面值金额 (元)
USE_RULE = "1"                               # 使用门槛：满多少元可用 (元)
MAX_DISCOUNT = "100"                         # 最高抵扣比例百分比 (100 代表 100%)
COUPON_QTY = "100000"                        # 优惠券发行量 (张)
START_DATE = "2026-08-12"                    # 有效期开始日期 (YYYY-MM-DD)
END_DATE = "2048-09-30"                      # 有效期结束日期 (YYYY-MM-DD)
REMARK_HTML = "<p>123</p>"                   # 富文本使用说明 (HTML 格式)
CITY_LIMIT = "全国"                           # 发券覆盖城市

# 适用商家勾选列表 (可根据喜好自由增减商家名称)
MERCHANTS = ["小马智行", "金葵花", "阳光智行", "阳光自营"]

# ------------------------------------------

# 🚀 2. 发放优惠券 (send_coupon.py) 专属业务配置
TARGET_PHONE = "18618251727"                 # 接收优惠券的目标客户手机号 (支持多手机号换行输入)
SEND_QTY = "1"                               # 每次给客户发放的优惠券张数
REMARK_TEXT = "自动发送优惠卷"                # 发放备注说明
SEND_COUPON_BATCH = "34303"                  # 要高精度过滤并选中的发放优惠券批次号

# 3. 发放时浏览器调试设置
HEADLESS_DEBUG = True                       # 是否开启调试：False 代表真实弹出浏览器看效果并停留10秒，True 代表无头静默运行
