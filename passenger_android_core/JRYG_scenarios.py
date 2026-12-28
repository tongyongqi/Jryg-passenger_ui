"""使用 pytest 的实际收集结果选择 Android 真机场景，不初始化设备。"""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

BASE_DIR = Path(__file__).resolve().parents[1]
CASE_DIR = BASE_DIR / "cases" / "main_flow_cases"


def is_scenario(nodeid):
    path = BASE_DIR / nodeid.partition("::")[0]
    return path.resolve().is_relative_to(CASE_DIR) and path.match("JRYG_test_android_*.py")


def is_order_node(nodeid):
    filename, _, test = nodeid.partition("::")
    return filename.endswith("_order.py") or test.split("[", 1)[0].split("::")[-1] == "test_order_flow"


def _collect():
    class Collector:
        def pytest_collection_finish(self, session):
            self.items = [(item.nodeid, item.cls) for item in session.items if is_scenario(item.nodeid)]

    collector = Collector()
    output = StringIO()
    with redirect_stdout(output):
        code = pytest.main(["-c", str(BASE_DIR / "pytest.ini"), "--collect-only", "-q",
                            str(CASE_DIR)], plugins=[collector])
    if code or not collector.items:
        raise RuntimeError(f"Android 真机用例收集失败，停止执行：\n{output.getvalue()}")
    return collector.items


def scenario_nodes(*, case=None):
    """支持文件、类、方法及 pytest 完整节点；文件和类可选中多个方法。"""
    nodes = []
    for nodeid, cls in _collect():
        filename, _, test = nodeid.partition("::")
        path = BASE_DIR / filename
        aliases = (filename, str(path), path.name, "cases/" + path.name)
        if (case is None or case in aliases or case == getattr(cls, "__name__", None)
                or case == test or case == test.split("::")[-1]
                or any(case == f"{alias}::{test}" for alias in aliases)):
            nodes.append(str(BASE_DIR / nodeid))
    if len(nodes) > 1 and case and (case.startswith("test_") or "::" in case):
        raise RuntimeError("方法名匹配多个场景，请提供唯一的 pytest 完整节点")
    return nodes


def android_scenarios():
    """兼容原有订单配置调用方，只返回订单场景类。"""
    yield from dict.fromkeys(cls for node, cls in _collect() if cls and is_order_node(node))
