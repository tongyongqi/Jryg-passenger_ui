# 编写时间：2026-12-11
# 本期功能：網約車經濟型＋银行卡及 OTP 预付下单，行程结束后不重复支付
"""網約車經濟型＋银行卡及OTP预付，完成行程后不重复支付。"""

import copy
from pathlib import Path
import sys

BASE_DIR = Path(__file__).resolve().parents[2]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from passenger_android_core.main_flow.order import AndroidOrderBase


class TestOnlineBankcardAndroid(AndroidOrderBase):
    """TestOnlineBankcardAndroid类。

    网约车经济型先付：使用 biz_type=2（网约车）司机出车，
    car_id=5576（NC7029 宝马5系），乘客端核验车牌 NC7029。
    """
    __test__ = True
    CAR_TYPE = "online"
    PAYMENT = "bankcard"
    FINAL_PAYMENT = ""
    android_scenario_name = "TestOnlineBankcard"

    @property
    def order_settings(self):
        """覆盖司机 API 为网约车业务（biz_type=2, car_id=5576, 车牌NC7029）。"""
        base = super().order_settings
        settings = copy.deepcopy(base)
        driver_api = settings.setdefault("driver_api", {})
        driver_api["biz_type"] = 2
        driver_api["car_id"] = 5576
        validation = settings.setdefault("order_validation", {})
        validation["expected_driver_car_number"] = "NC7029"
        return settings

    def test_order_flow(self):
        """经济型银行卡表单及OTP预付→司机行程及只读账单→同订单到账核验。"""
        self._run_order_flow()


if __name__ == "__main__":
    from JRYG_run_main import run_tests
    sys.exit(run_tests(["--case", str(Path(__file__).resolve()), *sys.argv[1:]]))
