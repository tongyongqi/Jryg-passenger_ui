"""
港版 iOS 测试场景：網約車經濟型 + Alipay HK 支付
==============================================================================
车型：網約車經濟型（online）—— 平台计费一口价，先付後乘
支付：Alipay HK（alipay）—— 下单时通过 Safari AlipayHK 预付，结束后不重复付款
司机：biz_type=2（网约车），car_id 由配置指定或服务端默认选择

完整流程：
  阶段 0（辅助）：司机接口登录查遗留单，尚未出车
  阶段 1（UI）  ：乘客端处理遗留订单与未支付状态
  阶段 2（UI）  ：输入起点 → 输入终点 → 选择網約車經濟型
               → 確認呼叫 → 预付页面选择 Alipay HK → 確認支付並呼叫
               → Safari Pay Now → SUCCESS → 返回 App → 等待下单成功
  阶段 3（辅助）：司机接口出车（biz_type=2）→ 接单 → 流转 → 确认账单（一口价不传fare）
  阶段 4（UI）  ：乘客返回首页 → 司机核验同一订单已完成且已支付，不重复预付
==============================================================================
"""

import copy
import os
import sys
import pytest

# 获取 UI 框架根路径（本文件所在目录的上级 = JRYG_Passenger_UI_HK-ios）
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 将框架根路径加入 sys.path，确保能 import ui_framework 包
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# 导入港版 iOS 自动化配置（设备信息、平台等）
from ui_framework.JRYG_config import SETTINGS
# 导入参数化下单基类，子类只需设置 CAR_TYPE 和 PAYMENT 即可自动执行全流程
from ui_framework.JRYG_order_flow import TestOrderBase


# 当设备配置为 Android 时跳过此 iOS 测试用例，避免跨平台误执行
@pytest.mark.skipif(
    SETTINGS["device"].get("platform_name", "Android").upper() == "ANDROID",
    reason="当前配置为 Android 自动化环境，跳过 iOS 测试"
)
class TestOnlineAlipay(TestOrderBase):
    """網約車經濟型 + Alipay HK 支付

    继承 TestOrderBase：一次启动与登录核验 → 起点到终点
    → 網約車經濟型 → 確認呼叫 → Alipay HK 预付 → 司机接口接单及行程流转
    → 结束行程 → 乘客返回首页 → 同订单完成及到账核验。

    司机端使用 biz_type=2（网约车）出车，car_id 由 driver_api.car_id 配置或服务端默认选择。
    """

    __test__ = True            # 标记为可被 pytest 收集的测试类（基类中 __test__ = False）
    CAR_TYPE = "online"       # 车型：網約車經濟型（平台计费一口价，先付後乘）
    PAYMENT = "alipay"         # 支付方式：Alipay HK 预付

    @property
    def order_settings(self):
        """覆盖司机 API 为网约车业务（biz_type=2）。"""
        base = super().order_settings
        settings = copy.deepcopy(base)
        driver_api = settings.setdefault("driver_api", {})
        driver_api["biz_type"] = 2
        # 网约车 car_id=5587（已通过司机 API 查询确认）
        # 留空（0）时由服务端从可用网约车列表中选择默认车辆
        if not driver_api.get("car_id"):
            driver_api["car_id"] = 5587
        return settings


if __name__ == "__main__":
    from runners.JRYG_run_case_ios import run_case

    sys.exit(run_case(__file__))
