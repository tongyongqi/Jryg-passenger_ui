"""香港安卓包车两例、打表三例、网约车经济型两例，支持单例选择及七场景批量执行。"""

import importlib.util
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
SCENARIOS = (
    ("JRYG_test_android_meter_cash_order.py", "TestMeterCashAndroid"),
    ("JRYG_test_android_meter_epayment_bankcard_order.py", "TestMeterEpaymentBankcardAndroid"),
    ("JRYG_test_android_meter_epayment_alipay_order.py", "TestMeterEpaymentAlipayAndroid"),
    ("JRYG_test_android_charter_alipay_order.py", "TestCharterAlipayAndroid"),
    ("JRYG_test_android_charter_bankcard_order.py", "TestCharterBankcardAndroid"),
    ("JRYG_test_android_online_alipay_order.py", "TestOnlineAlipayAndroid"),
    ("JRYG_test_android_online_bankcard_order.py", "TestOnlineBankcardAndroid"),
)


def scenario_nodes(*, case=None):
    """获取五场景节点；指定case时只校验所选文件，批量模式校验完整清单。"""
    candidates = []
    for filename, class_name in SCENARIOS:
        path = BASE_DIR / "cases" / "main_flow_cases" / filename
        candidates.append((path, class_name, "test_order_flow", "安卓独立订单场景"))
    nodes = []
    for path, class_name, method_name, description in candidates:
        node = f"{path}::{class_name}::{method_name}"
        if case is not None and case not in (
                node, class_name, str(path), path.name, "cases/" + path.name):
            continue
        if not path.is_file():
            raise RuntimeError(f"{description}缺失：{path.name}")
        nodes.append(node)
    return nodes


def android_scenarios():
    """获取安卓平台场景列表。"""
    for filename, class_name in SCENARIOS:
        path = BASE_DIR / "cases" / "main_flow_cases" / filename
        spec = importlib.util.spec_from_file_location("hk_android_" + path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield getattr(module, class_name)
