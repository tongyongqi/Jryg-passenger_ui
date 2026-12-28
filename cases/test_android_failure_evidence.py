"""离线契约测试：地址输入控件重定位与失败证据采集。

验证范围（当前版本，离线，非端到端）：
1. AndroidPassengerMixin._replace_address_query：输入前重新确认搜索页并唯一定位最新控件，
   页面已变立即停止，单次写入，StaleElementReferenceException 不重试且保留原异常。
2. cases/conftest.py 的 _capture_failure_evidence/_failure_devices/_png_bytes：
   截图先于 XML、内嵌 pytest-html extras、ADB 只读后备、异常不覆盖原始失败。
3. 一个 pytest-html 集成测试：runpytest 进程内嵌套假测试，纯 mock，无真实设备。

安全隔离：本文件所有函数测试均无 Test 类和 instance，conftest hook 在 _failure_devices
中 owner=None 时直接返回 {}（不读配置不执行 ADB）。额外通过 autouse fixture 全局
mock subprocess.run，确保任何遗漏场景都不会执行真实 ADB。

不操作真机/ADB/Appium/HTTP/下单/支付/通知。
"""

import base64
import importlib.util
import struct
import subprocess
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BUNDLE = "com.sunlightmobility.client"
RID = BUNDLE + ":id/et_search"
PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _png_chunk(kind, payload):
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xffffffff))


VALID_PNG = (PNG_SIG
             + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
             + _png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00\xff"))
             + _png_chunk(b"IEND", b""))


# ==================== 安全隔离：全局 mock ADB ====================

@pytest.fixture(autouse=True)
def _mock_adb_globally(monkeypatch):
    """autouse：mock 真实 cases.conftest.subprocess.run 和全局 subprocess.run，
    确保本文件任何测试失败触发 hook 时都不会执行真实 ADB。"""
    # mock 真实 conftest 模块的 subprocess.run
    import cases.conftest as real_cf
    monkeypatch.setattr(real_cf.subprocess, "run", MagicMock(return_value=MagicMock(stdout=b"")))
    # mock 全局 subprocess.run（兜底）
    monkeypatch.setattr(subprocess, "run", MagicMock(return_value=MagicMock(stdout=b"")))


# ==================== helpers ====================

def _xml(et_search_nodes):
    """构造 normalized_tree 格式 XML，et_search_nodes 为属性 dict 列表。"""
    root = ET.Element("XCUIElementTypeApplication", {"bundleId": BUNDLE, "visible": "true"})
    for n in et_search_nodes:
        ET.SubElement(root, "XCUIElementTypeTextField", {
            "label": n.get("text", ""), "name": RID, "value": n.get("text", ""),
            "placeholderValue": n.get("placeholder", ""), "resource-id": RID,
            "visible": n.get("visible", "true"), "enabled": n.get("enabled", "true"),
            "class": n.get("class", "android.widget.EditText"),
        })
    return ET.tostring(root, encoding="unicode")


def _native(cls="android.widget.EditText", enabled=True, eid="e1", stale=False):
    from selenium.common.exceptions import StaleElementReferenceException
    m = MagicMock()
    m.id = eid
    if stale:
        m.get_attribute.side_effect = StaleElementReferenceException("stale")
    else:
        m.get_attribute.return_value = cls
    m.is_enabled.return_value = enabled
    return m


def _elem(native):
    e = MagicMock()
    e.native = native
    return e


class _FakeClient:
    """模拟 AndroidClient.__call__ → selector.find_elements。"""
    def __init__(self, elements, driver):
        self.driver = driver
        self._elements = elements

    def __call__(self, **query):
        s = MagicMock()
        s.find_elements.return_value = self._elements
        return s


def _mixin(xml_src, elements, origin_ok=True, fg_ok=True):
    """构造 AndroidPassengerMixin 离线 mock 实例，绑定真实 _replace_address_query。"""
    from passenger_android_core.JRYG_android_passenger import AndroidPassengerMixin
    inst = MagicMock(spec=AndroidPassengerMixin)
    inst.order_settings = {"packages": {"passenger_hk": BUNDLE}}

    def _root():
        if not fg_ok:
            raise RuntimeError("不在前台")
        r = ET.fromstring(xml_src)
        assert r.get("bundleId") == BUNDLE
        return r
    inst._passenger_root = _root
    inst._assert_passenger_foreground = lambda: (_ for _ in ()).throw(
        RuntimeError("不在前台")) if not fg_ok else None

    real_check = AndroidPassengerMixin._assert_origin_search_mode
    inst._assert_origin_search_mode = (
        lambda root: real_check(root)) if origin_ok else (
        lambda root: (_ for _ in ()).throw(AssertionError("起点模式错误")))

    driver = MagicMock()
    driver.execute_script = MagicMock()
    inst.client = _FakeClient(elements, driver)
    inst._replace_address_query = (
        lambda value, *, is_start: AndroidPassengerMixin._replace_address_query(
            inst, value, is_start=is_start))
    return inst, driver


def _load_conftest(tmp_path, monkeypatch):
    """从真实 conftest.py 通过 spec 加载模块，monkeypatch __file__ 至 tmp_path/cases。

    不复制文件、不创建 stub package、不修改 sys.path。
    """
    real = PROJECT_ROOT / "cases" / "conftest.py"
    mod_name = f"_conftest_test_{id(tmp_path)}"
    spec = importlib.util.spec_from_file_location(mod_name, real)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake_file = tmp_path / "cases" / "conftest.py"
    fake_file.parent.mkdir(parents=True, exist_ok=True)
    fake_file.touch()
    monkeypatch.setattr(mod, "__file__", str(fake_file))
    # mock 加载模块的 subprocess.run（安全隔离）
    monkeypatch.setattr(mod.subprocess, "run", MagicMock(return_value=MagicMock(stdout=b"")))
    return mod


def _report(when="call", failed=True, extras=None):
    r = MagicMock()
    r.when = when
    r.failed = failed
    r.longrepr = "原始失败"
    r.sections = []
    r.extras = list(extras or [])
    return r


def _item(owner):
    item = MagicMock()
    item.instance = owner if not isinstance(owner, type) else None
    item.cls = owner if isinstance(owner, type) else owner
    return item


def _owner_with_client(screenshot_side=None, page_source="<xml/>"):
    client = MagicMock()
    if screenshot_side:
        client.screenshot.side_effect = screenshot_side
    else:
        client.screenshot.side_effect = lambda p: Path(p).write_bytes(VALID_PNG)
    client.driver.page_source = page_source
    owner = MagicMock()
    owner.clients = {"udid-1": client}
    owner.DRIVER_REQUIRED = False
    return owner


# ==================== Part 1: _replace_address_query ====================

@pytest.mark.parametrize("nodes,elements,origin_ok,is_start,exc_match", [
    ([{"text": "", "placeholder": "您從哪裡出發"}], [_elem(_native(eid="latest"))],
     True, True, None),
    ([{"text": "", "placeholder": "想去哪"}], [_elem(_native(eid="latest"))],
     True, False, None),
    ([{"text": "", "placeholder": "想去哪"}], [_elem(_native())],
     True, True, "起点模式"),
    ([], [_elem(_native())], True, False, "已变化"),
    ([{"text": ""}, {"text": ""}], [_elem(_native())], True, False, "已变化"),
    ([{"text": "", "enabled": "false"}], [_elem(_native())], True, False, "不可用"),
    ([{"text": "", "placeholder": "您從哪裡出發"}], [_elem(_native(cls="android.widget.TextView"))],
     True, True, "不是可用原生输入框"),
    ([{"text": "", "placeholder": "您從哪裡出發"}], [_elem(_native(enabled=False))],
     True, True, "不是可用原生输入框"),
    ([{"text": "", "placeholder": "您從哪裡出發"}], [_elem(_native()), _elem(_native())],
     True, True, "缺失或不唯一"),
    ([{"text": "", "placeholder": "您從哪裡出發"}], [],
     True, True, "缺失或不唯一"),
], ids=[
    "normal_start", "normal_end", "origin_mode_error", "no_et_search",
    "multiple_et_search", "disabled_in_tree", "not_edittext",
    "native_disabled", "find_not_unique", "find_empty",
])
def test_replace_address_query_branches(nodes, elements, origin_ok, is_start, exc_match):
    """各分支：正常单次写入 / 页面已变停止 / 起点模式错误停止 / 控件异常停止。"""
    inst, driver = _mixin(_xml(nodes), elements, origin_ok=origin_ok)
    if exc_match:
        with pytest.raises(AssertionError, match=exc_match):
            inst._replace_address_query("addr", is_start=is_start)
        driver.execute_script.assert_not_called()
    else:
        inst._replace_address_query("addr", is_start=is_start)
        driver.execute_script.assert_called_once_with(
            "mobile: replaceElementValue", {"elementId": "latest", "text": "addr"})


def test_replace_uses_latest_control_not_old():
    """_replace_address_query 内部 find_elements 返回最新控件，不依赖旧 field 变量。"""
    inst, driver = _mixin(_xml([{"text": "", "placeholder": "您從哪裡出發"}]), [_elem(_native(eid="new-id"))])
    inst._replace_address_query("addr", is_start=True)
    payload = driver.execute_script.call_args.args[1]
    assert payload["elementId"] == "new-id"


@pytest.mark.parametrize("stage", ["attribute", "write"])
def test_replace_stale_no_retry_original_preserved(stage):
    """属性读取或写入命令发生stale时不重试，保留同一个原始异常。"""
    from selenium.common.exceptions import StaleElementReferenceException
    native = _native()
    inst, driver = _mixin(_xml([{"text": "", "placeholder": "您從哪裡出發"}]), [_elem(native)])
    failure = StaleElementReferenceException("搜索控件已失效")
    if stage == "attribute":
        native.get_attribute.side_effect = failure
    else:
        driver.execute_script.side_effect = failure
    with pytest.raises(StaleElementReferenceException) as caught:
        inst._replace_address_query("addr", is_start=True)
    assert caught.value is failure
    assert driver.execute_script.call_count == (1 if stage == "write" else 0)


def test_replace_foreground_changed_stops():
    """_assert_passenger_foreground 失败 → 不写入。"""
    inst, driver = _mixin(_xml([{"text": "", "placeholder": "您從哪裡出發"}]), [_elem(_native())], fg_ok=False)
    with pytest.raises(RuntimeError, match="不在前台"):
        inst._replace_address_query("addr", is_start=True)
    driver.execute_script.assert_not_called()


@pytest.mark.parametrize("entry_ids,is_start,address", [
    (["tv_start_address"], True, "蟹洞"),
    (["tv_destination"], False, "大潭郊野公園"),
], ids=["start", "end"])
def test_search_address_ready_delegates(entry_ids, is_start, address):
    """_search_address_ready 委托 _replace_address_query 重新定位（截断后续 select_result）。"""
    from passenger_android_core.JRYG_android_passenger import AndroidPassengerMixin
    inst = MagicMock(spec=AndroidPassengerMixin)
    inst.order_settings = {"packages": {"passenger_hk": BUNDLE},
                           "order_validation": {"start_names": ["蟹洞"], "end_names": ["大潭郊野公園"]}}
    inst._android_call_route_key = None
    inst._android_retry_estimate_quote = None
    inst._assert_passenger_foreground = MagicMock()
    inst._click_text = MagicMock()
    inst._wait = MagicMock(return_value=[MagicMock()])
    inst._replace_address_query = MagicMock()
    inst._check_address_query = MagicMock()
    inst._passenger_root = MagicMock(return_value=ET.fromstring(
        f'<XCUIElementTypeApplication bundleId="{BUNDLE}"/>'))
    client = MagicMock()
    client.driver = MagicMock()
    sel = MagicMock()
    sel.find_elements.return_value = [MagicMock()]
    client.__call__ = MagicMock(return_value=sel)
    inst.client = client
    try:
        AndroidPassengerMixin._search_address_ready(inst, entry_ids, ["kw"], address, [address])
    except (TimeoutError, AssertionError, RuntimeError):
        pass
    inst._replace_address_query.assert_called_once_with(address, is_start=is_start)


# ==================== Part 2: conftest 失败证据采集 ====================

def test_png_bytes_valid(tmp_path):
    from cases.conftest import _png_bytes
    p = tmp_path / "ok.png"
    p.write_bytes(VALID_PNG)
    assert _png_bytes(p) == VALID_PNG


def test_png_bytes_invalid(tmp_path):
    from cases.conftest import _png_bytes
    p = tmp_path / "bad.txt"
    p.write_bytes(b"not png")
    with pytest.raises(ValueError, match="不是有效的PNG"):
        _png_bytes(p)


@pytest.mark.parametrize("clients,settings,driver_req,expect_keys,expect_section", [
    ({"u1": MagicMock()}, None, False, ["u1"], False),
    ({}, {"device": {"udid": "cfg"}, "driver": {"udid": ""}}, False, ["cfg"], False),
    ({}, {"device": {"udid": "p"}, "driver": {"udid": "d"}}, True, ["p", "d"], False),
    ({}, {"device": {"udid": ""}, "driver": {"udid": ""}}, False, [], True),
], ids=["with_clients", "from_settings", "driver_required", "no_udid"])
def test_failure_devices(clients, settings, driver_req, expect_keys, expect_section):
    from cases.conftest import _failure_devices
    owner = MagicMock()
    owner.clients = clients
    owner.android_settings = settings
    owner.DRIVER_REQUIRED = driver_req
    report = _report()
    devices = _failure_devices(_item(owner), report)
    assert set(devices.keys()) == set(expect_keys)
    assert any(s[0] == "失败截图不可用" for s in report.sections) == expect_section


def test_failure_devices_no_owner_no_adb():
    """无 instance 无 cls → 返回 {}，不读配置不执行 ADB。"""
    from cases.conftest import _failure_devices
    item = MagicMock()
    item.instance = None
    item.cls = None
    report = _report()
    devices = _failure_devices(item, report)
    assert devices == {}
    assert any(s[0] == "失败截图不可用" for s in report.sections)


def test_failure_devices_no_driver_required_attr_no_adb():
    """owner 无 DRIVER_REQUIRED 属性且 settings=None → 不读配置不执行 ADB。"""
    from cases.conftest import _failure_devices
    owner = MagicMock()
    owner.clients = {}
    owner.android_settings = None
    # 移除 DRIVER_REQUIRED 属性
    del owner.DRIVER_REQUIRED
    report = _report()
    devices = _failure_devices(_item(owner), report)
    assert devices == {}
    assert any("失败截图不可用" in s[0] for s in report.sections)


def test_failure_devices_driver_required_false_reads_shared_settings(monkeypatch):
    """owner 有 DRIVER_REQUIRED=False 且 settings=None → 读 shared_settings 后备。"""
    from cases.conftest import _failure_devices
    owner = MagicMock()
    owner.clients = {}
    owner.android_settings = None
    owner.DRIVER_REQUIRED = False
    # mock shared_settings 避免读取真实配置文件
    fake_settings = {"device": {"udid": "fake-udid"}, "driver": {"udid": ""}}
    monkeypatch.setattr(
        "passenger_android_core.JRYG_shared.shared_settings", lambda: fake_settings)
    report = _report()
    devices = _failure_devices(_item(owner), report)
    assert "fake-udid" in devices


@pytest.mark.parametrize("when", ["setup", "call", "teardown"])
def test_evidence_screenshot_embedded_by_phase(when, tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    report = _report(when=when)
    cf._capture_failure_evidence(_item(_owner_with_client()), report)
    assert len(report.extras) == 1
    assert when in report.extras[0]["name"]
    assert base64.b64decode(report.extras[0]["content"]) == VALID_PNG
    assert report.failed is True and report.longrepr == "原始失败"


def test_evidence_screenshot_before_xml(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    order = []
    client = MagicMock()
    client.screenshot.side_effect = lambda p: (order.append("png"), Path(p).write_bytes(VALID_PNG))[1]
    type(client.driver).page_source = property(lambda s: (order.append("xml"), "<xml/>")[1])
    owner = MagicMock()
    owner.clients = {"u": client}
    owner.DRIVER_REQUIRED = False
    cf._capture_failure_evidence(_item(owner), _report())
    assert order.index("png") < order.index("xml")


def test_evidence_client_fail_adb_fallback(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    owner = _owner_with_client(screenshot_side=RuntimeError("失败"))
    monkeypatch.setattr(cf.subprocess, "run", MagicMock(return_value=MagicMock(stdout=VALID_PNG)))
    report = _report()
    cf._capture_failure_evidence(_item(owner), report)
    assert len(report.extras) == 1
    names = [s[0] for s in report.sections]
    assert any("截图来源" in name and "ADB" in detail for name, detail in report.sections)
    assert any("截图取证失败" in n for n in names)
    cf.subprocess.run.assert_called_once_with(
        ["adb", "-s", "udid-1", "exec-out", "screencap", "-p"],
        capture_output=True, timeout=10, check=True,
    )


def test_evidence_no_session_adb_backup(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    owner = MagicMock()
    owner.clients = {}
    owner.android_settings = {"device": {"udid": "adb-u"}, "driver": {"udid": ""}}
    owner.DRIVER_REQUIRED = False
    monkeypatch.setattr(cf.subprocess, "run", MagicMock(return_value=MagicMock(stdout=VALID_PNG)))
    report = _report()
    cf._capture_failure_evidence(_item(owner), report)
    assert len(report.extras) == 1
    assert any("XML不可用" in s[0] for s in report.sections)


def test_evidence_screenshot_xml_fail_independent(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    client = MagicMock()
    client.screenshot.side_effect = RuntimeError("截图失败")
    type(client.driver).page_source = property(lambda s: (_ for _ in ()).throw(RuntimeError("XML失败")))
    owner = MagicMock()
    owner.clients = {"u": client}
    owner.DRIVER_REQUIRED = False
    monkeypatch.setattr(cf.subprocess, "run", MagicMock(return_value=MagicMock(stdout=b"not_png")))
    report = _report()
    cf._capture_failure_evidence(_item(owner), report)
    names = [s[0] for s in report.sections]
    assert any("截图不可用" in n for n in names)
    assert any("XML取证失败" in n for n in names)
    assert len(report.extras) == 0 and report.failed is True


def test_evidence_xml_failure_keeps_successful_screenshot(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    owner = _owner_with_client()
    client = owner.clients["udid-1"]
    type(client.driver).page_source = property(
        lambda _: (_ for _ in ()).throw(RuntimeError("XML失败")))
    report = _report()
    cf._capture_failure_evidence(_item(owner), report)
    assert len(report.extras) == 1
    assert base64.b64decode(report.extras[0]["content"]) == VALID_PNG
    assert any("XML取证失败" in name for name, _ in report.sections)
    assert report.failed is True and report.longrepr == "原始失败"
    cf.subprocess.run.assert_not_called()


def test_evidence_adb_non_png(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    owner = _owner_with_client(screenshot_side=RuntimeError("失败"))
    monkeypatch.setattr(cf.subprocess, "run", MagicMock(return_value=MagicMock(stdout=b"not_png")))
    report = _report()
    cf._capture_failure_evidence(_item(owner), report)
    assert any("截图不可用" in s[0] for s in report.sections)
    assert len(report.extras) == 0


def test_evidence_adb_timeout(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    owner = _owner_with_client(screenshot_side=RuntimeError("失败"))
    monkeypatch.setattr(cf.subprocess, "run", MagicMock(
        side_effect=subprocess.TimeoutExpired(cmd="adb", timeout=10)))
    report = _report()
    cf._capture_failure_evidence(_item(owner), report)
    assert any("截图不可用" in s[0] for s in report.sections)


def test_evidence_existing_extras_preserved(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    existing = {"name": "已有", "format_type": "text", "content": "d",
                "mime_type": None, "extension": None}
    report = _report(extras=[existing])
    cf._capture_failure_evidence(_item(_owner_with_client()), report)
    assert report.extras[0] == existing
    assert len(report.extras) == 2 and "失败现场" in report.extras[1]["name"]


def test_evidence_no_devices_returns(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    item = MagicMock()
    item.instance = None
    item.cls = None
    report = _report()
    cf._capture_failure_evidence(item, report)
    assert len(report.extras) == 0


def test_evidence_mkdir_fail(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, "mkdir", lambda self, **kw: (_ for _ in ()).throw(OSError("权限")))
    report = _report()
    cf._capture_failure_evidence(_item(_owner_with_client()), report)
    names = [s[0] for s in report.sections]
    assert any("证据目录创建失败" in n for n in names)
    assert len(report.extras) == 0


def _run_hook(cf, failed, monkeypatch, capture_mock=None):
    if capture_mock is not None:
        monkeypatch.setattr(cf, "_capture_failure_evidence", capture_mock)
    outcome = MagicMock()
    report = _report(failed=failed)
    outcome.get_result.return_value = report
    item = MagicMock()
    item.instance = None
    gen = cf.pytest_runtest_makereport(item, MagicMock())
    gen.send(None)
    try:
        gen.send(outcome)
    except StopIteration:
        pass
    return report


def test_hook_failed_triggers_capture(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    called = []
    _run_hook(cf, True, monkeypatch, capture_mock=lambda i, r: called.append(True))
    assert called


def test_hook_passed_no_capture(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    called = []
    _run_hook(cf, False, monkeypatch, capture_mock=lambda i, r: called.append(True))
    assert not called


def test_hook_capture_exc_no_override(tmp_path, monkeypatch):
    cf = _load_conftest(tmp_path, monkeypatch)
    report = _run_hook(cf, True, monkeypatch,
                       capture_mock=lambda i, r: (_ for _ in ()).throw(RuntimeError("内部错误")))
    assert report.failed is True and report.longrepr == "原始失败"
    assert any(s[0] == "失败取证异常" for s in report.sections)


# ==================== Part 3: pytest-html 集成（runpytest 进程内） ====================

# 需要注册 pytester 插件
pytest_plugins = ["pytester"]


def test_pytest_html_integration(pytester):
    """嵌套假测试失败 → conftest hook 采集 → PNG base64 内嵌 HTML 报告。

    使用 pytester.runpytest_inprocess 进程内运行，不启动 shell 子进程。
    conftest 中 mock subprocess.run 返回 PNG，确保不执行真实 ADB。
    """
    real_cf = PROJECT_ROOT / "cases" / "conftest.py"
    cf_body = real_cf.read_text("utf-8")
    # 在 conftest 顶部插入 mock subprocess.run
    mock_prefix = (
        "import subprocess as _sp\n"
        "from unittest.mock import MagicMock as _M\n"
        f"_sp.run = lambda *a, **k: _M(stdout={VALID_PNG!r})\n"
    )
    pytester.makeconftest(mock_prefix + cf_body)
    pytester.makepyfile(test_fake=(
        "import pytest\n"
        "from unittest.mock import MagicMock\n"
        "class TestFake:\n"
        "    DRIVER_REQUIRED=False\n"
        "    clients={}\n"
        "    android_settings={'device':{'udid':'u'},'driver':{'udid':''}}\n"
        "    @classmethod\n"
        "    def setup_class(cls):\n"
        "        c=MagicMock(); c.screenshot.side_effect=RuntimeError('fail')\n"
        "        c.driver.page_source='<x/>'\n"
        "        cls.clients={'u':c}; cls.client=c\n"
        "    def test_fail(self):\n"
        "        pytest.fail('intentional')\n"
    ))
    pytester.makeini((
        "[pytest]\n"
        "addopts=--import-mode=importlib --html={html} --self-contained-html\n"
    ).format(html=str(pytester.path / "r.html")))
    # stub passenger_android_core
    core = pytester.path / "passenger_android_core"
    core.mkdir()
    (core / "__init__.py").write_text("")
    (core / "JRYG_shared.py").write_text(
        "def shared_settings():\n    return {'device':{'udid':''},'driver':{'udid':''}}\n")
    result = pytester.runpytest_inprocess("-v", "--no-header", "-p", "no:cacheprovider")
    result.assert_outcomes(failed=1)
    html = pytester.path / "r.html"
    assert html.exists(), f"HTML未生成:\n{result.stderr.str() if hasattr(result, 'stderr') else ''}"
    html_content = html.read_text("utf-8")
    assert "iVBORw0KGgo" in html_content or "data:image/png;base64" in html_content, (
        f"PNG未内嵌HTML:\n{html_content[:1000]}")


@pytest.fixture
def bankcard_flow(monkeypatch):
    from passenger_android_core.main_flow.payment import AndroidPaymentMixin
    flow = AndroidPaymentMixin()
    flow.client = MagicMock()
    flow.order_settings = {"packages": {"passenger_hk": BUNDLE}}
    flow._android_payment_guard = MagicMock()
    flow._android_bankcard_controls_ready = MagicMock(return_value=True)
    flow._android_record_bankcard_wait_failure = MagicMock()
    flow._android_restart_for_bankcard_wait = MagicMock()
    flow._fill_payment_field = MagicMock()
    flow._click_text = MagicMock()
    flow._android_handle_otp_page = MagicMock()
    return flow


@pytest.mark.parametrize("success_attempt", [1, 2, 3, None])
def test_bankcard_wait_two_extra_restarts(bankcard_flow, success_attempt):
    flow = bankcard_flow
    attempts = []
    flow._android_get_all_texts = MagicMock(return_value=["卡號"])

    def wait(predicate, message, timeout):
        attempts.append(timeout)
        if len(attempts) == success_attempt:
            return predicate()
        raise TimeoutError(message)

    flow._wait = MagicMock(side_effect=wait)
    if success_attempt is None:
        with pytest.raises(TimeoutError, match="2次App重启重试均未恢复"):
            flow._android_wait_bankcard_form("场景")
    else:
        assert flow._android_wait_bankcard_form("场景") is True
    count = success_attempt or 3
    assert attempts == [15] * count
    assert flow._android_restart_for_bankcard_wait.call_count == min(count - 1, 2)
    assert flow._android_record_bankcard_wait_failure.call_count == count - (success_attempt is not None)
    flow._click_text.assert_not_called()
    flow._fill_payment_field.assert_not_called()


@pytest.mark.parametrize("failure", [RuntimeError("控件读取失败"), TimeoutError("页面树读取超时")])
def test_bankcard_wait_does_not_retry_other_errors(bankcard_flow, failure):
    flow = bankcard_flow
    flow._wait = MagicMock(side_effect=failure)
    with pytest.raises(type(failure)) as caught:
        flow._android_wait_bankcard_form("场景")
    assert caught.value is failure
    flow._android_restart_for_bankcard_wait.assert_not_called()


def test_bankcard_restart_failure_stops(bankcard_flow):
    flow = bankcard_flow
    flow._wait = MagicMock(side_effect=TimeoutError("Android 银行卡表单未出现"))
    flow._android_restart_for_bankcard_wait.side_effect = RuntimeError("App重启失败")
    with pytest.raises(RuntimeError, match="App重启失败"):
        flow._android_wait_bankcard_form("场景")
    flow._android_record_bankcard_wait_failure.assert_called_once()
    flow._android_restart_for_bankcard_wait.assert_called_once()


def test_bankcard_unknown_payment_not_resubmitted_after_restart(bankcard_flow):
    flow = bankcard_flow
    flow._android_get_all_texts = MagicMock(side_effect=[["我們仍然無法確認您的付款"], ["卡號"]])

    def wait(predicate, message, timeout):
        if not predicate():
            raise TimeoutError(message)
        return True

    flow._wait = MagicMock(side_effect=wait)
    with pytest.raises(RuntimeError, match="本单曾出现付款结果未知"):
        flow._android_fill_bank_card_form("场景")
    flow._android_restart_for_bankcard_wait.assert_called_once_with("场景", 1)
    flow._fill_payment_field.assert_not_called()
    flow._click_text.assert_not_called()


def test_bankcard_form_and_otp_submit_only_once_after_recovery(bankcard_flow):
    flow = bankcard_flow
    flow._android_get_all_texts = MagicMock(return_value=["卡號"])
    wait_attempt = 0

    def wait(predicate, message, timeout):
        nonlocal wait_attempt
        wait_attempt += 1
        if wait_attempt <= 2:
            raise TimeoutError(message)
        return predicate()

    flow._wait = MagicMock(side_effect=wait)
    assert flow._android_fill_bank_card_form("场景") is True
    assert flow._android_restart_for_bankcard_wait.call_count == 2
    assert flow._fill_payment_field.call_count == 4
    flow._click_text.assert_called_once_with(["請支付"])
    flow._android_handle_otp_page.assert_called_once_with("场景")


@pytest.mark.parametrize("foreground,stopped,error", [(BUNDLE, True, None), ("other.app", True, "禁止终止其他App"),
                                                      (BUNDLE, False, "未确认停止")])
def test_bankcard_restart_terminates_only_configured_app(bankcard_flow, foreground, stopped, error):
    from passenger_android_core.main_flow.payment import AndroidPaymentMixin
    flow = bankcard_flow
    events = []
    flow.client.driver.current_package = foreground
    flow.client.driver.query_app_state.return_value = 1 if stopped else 4
    flow.client.driver.terminate_app.side_effect = lambda package: events.append(("stop", package))
    flow.client.app_activate.side_effect = lambda package: events.append(("open", package))

    def wait(predicate, message, timeout):
        if not predicate():
            raise TimeoutError(message)
        return True

    flow._wait = MagicMock(side_effect=wait)
    if error:
        with pytest.raises((RuntimeError, TimeoutError), match=error):
            AndroidPaymentMixin._android_restart_for_bankcard_wait(flow, "场景", 1)
        flow.client.app_activate.assert_not_called()
    else:
        AndroidPaymentMixin._android_restart_for_bankcard_wait(flow, "场景", 1)
        assert events == [("stop", BUNDLE), ("open", BUNDLE)]
    flow._click_text.assert_not_called()


@pytest.mark.parametrize("screenshot_fails", [False, True])
def test_bankcard_retry_evidence_before_restart_in_report(bankcard_flow, tmp_path, monkeypatch, screenshot_fails):
    from passenger_android_core.main_flow import payment
    flow = bankcard_flow
    monkeypatch.setattr(payment, "__file__", str(tmp_path / "passenger_android_core/main_flow/payment.py"))
    if screenshot_fails:
        flow.client.screenshot.side_effect = RuntimeError("截图断连")
    else:
        flow.client.screenshot.side_effect = lambda path: Path(path).write_bytes(VALID_PNG)
    payment.AndroidPaymentMixin._android_record_bankcard_wait_failure(flow, 1, TimeoutError("表单未出现"))
    report = _report(failed=False)
    cf = _load_conftest(tmp_path, monkeypatch)
    cf._attach_bankcard_wait_evidence(flow, report)
    assert report.failed is False
    if screenshot_fails:
        assert any("截图不可用" in name for name, _ in report.sections)
        assert report.extras == []
    else:
        assert base64.b64decode(report.extras[0]["content"]) == VALID_PNG
        assert "第1次等待失败" in report.extras[0]["name"]


def test_bankcard_retry_evidence_attached_on_successful_call(tmp_path, monkeypatch):
    from types import SimpleNamespace
    cf = _load_conftest(tmp_path, monkeypatch)
    path = tmp_path / "before_restart.png"
    path.write_bytes(VALID_PNG)
    instance = SimpleNamespace(_bankcard_wait_failures=[{
        "attempt": 1, "error": "表单未出现", "screenshot": str(path)}])
    report = _report(failed=False)
    outcome = MagicMock()
    outcome.get_result.return_value = report
    hook = cf.pytest_runtest_makereport(_item(instance), None)
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(outcome)
    assert len(report.extras) == 1
    assert "第1次等待失败" in report.extras[0]["name"]
    assert report.failed is False


def test_bankcard_guard_rejects_observed_unknown_payment(bankcard_flow, monkeypatch):
    from passenger_android_core.main_flow import payment
    flow = bankcard_flow
    flow.client.driver.current_package = BUNDLE
    flow.client.driver.page_source = "<hierarchy/>"
    root = ET.fromstring('<application><node visible="true" label="我們仍然無法確認您的付款"/></application>')
    monkeypatch.setattr(payment, "normalized_tree", lambda *_: root)
    with pytest.raises(RuntimeError, match="付款记录或退款结果待核对"):
        payment.AndroidPaymentMixin._android_payment_guard(flow)
    flow._click_text.assert_not_called()


@pytest.fixture
def web_card_flow(bankcard_flow):
    flow = bankcard_flow
    flow.client.driver.contexts = ["NATIVE_APP", "WEBVIEW_" + BUNDLE]
    flow.client.driver.current_url = "https://test.invalid/checkout/current"
    elements = {}
    for placeholders, identifier, hint in flow.BANKCARD_FIELDS:
        field = MagicMock()
        field.tag_name = "input"
        field.is_displayed.return_value = True
        field.is_enabled.return_value = True
        field.get_attribute.side_effect = lambda name, hint=hint: {"placeholder": hint, "readonly": None}.get(name)
        elements[identifier] = field
    flow.client.driver.find_elements.side_effect = lambda by, identifier: [elements[identifier]] if identifier in elements else []
    return flow, elements


@pytest.mark.parametrize("missing", [None, "cardNo-element", "expiryDate-element", "cardCVV-element", "cardHolderName-element"])
def test_bankcard_dom_requires_all_four_fields(web_card_flow, missing):
    flow, elements = web_card_flow
    if missing:
        elements.pop(missing)
    fields = flow._android_web_card_fields(flow.client.driver)
    assert (fields is not None) == (missing is None)


@pytest.mark.parametrize("attribute", ["placeholder", "readonly", "disabled", "hidden"])
def test_bankcard_dom_rejects_uneditable_fields(web_card_flow, attribute):
    flow, elements = web_card_flow
    field = elements["cardNo-element"]
    if attribute in ("placeholder", "readonly"):
        field.get_attribute.side_effect = lambda name: {"placeholder": "wrong" if attribute == "placeholder" else "卡號", "readonly": "true" if attribute == "readonly" else None}.get(name)
    elif attribute == "disabled":
        field.is_enabled.return_value = False
    else:
        field.is_displayed.return_value = False
    with pytest.raises(RuntimeError, match="不可编辑"):
        flow._android_web_card_fields(flow.client.driver)


def test_bankcard_native_missing_uses_verified_dom(web_card_flow):
    from passenger_android_core.main_flow.payment import AndroidPaymentMixin
    flow, _ = web_card_flow
    flow._android_native_card_field = MagicMock(return_value=[])
    assert AndroidPaymentMixin._android_bankcard_controls_ready(flow) is True
    assert flow._bankcard_use_webview is True
    assert flow._bankcard_webview_url == flow.client.driver.current_url
    flow.client.driver.switch_to.context.assert_any_call("NATIVE_APP")


def test_bankcard_text_without_controls_not_ready(bankcard_flow):
    from passenger_android_core.main_flow.payment import AndroidPaymentMixin
    flow = bankcard_flow
    flow._android_native_card_field = MagicMock(return_value=[])
    flow.client.driver.contexts = ["NATIVE_APP"]
    assert AndroidPaymentMixin._android_bankcard_controls_ready(flow) is False


def test_bankcard_dom_input_roundtrip(web_card_flow):
    from passenger_android_core.main_flow.payment import AndroidPaymentMixin
    flow, elements = web_card_flow
    flow._bankcard_use_webview = True
    flow._bankcard_webview_url = flow.client.driver.current_url
    field = elements["cardNo-element"]
    field.get_attribute.side_effect = lambda name: {"placeholder": "卡號", "value": "test-number", "readonly": None}.get(name)
    AndroidPaymentMixin._fill_payment_field(flow, ["卡號", "卡号", "Card Number"], "test-number")
    field.send_keys.assert_called_once_with("test-number")
    flow._click_text.assert_not_called()
    flow.client.driver.switch_to.context.assert_any_call("NATIVE_APP")


def test_bankcard_dom_page_change_stops(web_card_flow):
    flow, _ = web_card_flow
    flow._bankcard_webview_url = "https://test.invalid/other"
    with pytest.raises(RuntimeError, match="页面已变化"):
        flow._android_web_card_fields(flow.client.driver)


@pytest.fixture
def alipay_flow():
    from passenger_android_core.main_flow.payment import AndroidPaymentMixin

    flow = AndroidPaymentMixin()
    flow.client = MagicMock()
    flow.client.driver.current_package = BUNDLE
    flow.client.driver.query_app_state.return_value = 1
    flow.order_settings = {"packages": {"passenger_hk": BUNDLE}}
    flow.CAR_TYPE = "charter"
    flow._prepayment_submission_started = True
    flow._android_get_all_texts = MagicMock(return_value=["好像有問題！", "我們仍然無法確認您的付款，請聯絡商家。"])
    flow._android_alipay_same_order_paid = MagicMock(return_value=False)
    flow._android_screenshot = MagicMock()
    flow._android_safari_click_by_text = MagicMock()
    flow._android_visual_alipay_pay_now = MagicMock()
    flow._android_wait_and_close_safari_alert = MagicMock()
    flow._android_select_postpaid_channel = MagicMock()
    flow._android_alipay_return_to_app = MagicMock()
    flow._android_back_to_home = MagicMock()

    def wait(predicate, message, timeout):
        if not predicate():
            raise TimeoutError(message)
        return True

    flow._wait = wait
    return flow


@pytest.mark.parametrize("recover_after", [1, 2, 3, None])
def test_alipay_app_unconfirmed_restarts_and_only_checks_same_payment(alipay_flow, recover_after):
    flow = alipay_flow
    driver = flow.client.driver
    flow._android_alipay_same_order_paid.side_effect = lambda tag: (
        recover_after is not None and driver.terminate_app.call_count >= recover_after)
    if recover_after is None:
        with pytest.raises(RuntimeError, match="重启3次仍未确认原交易"):
            flow._android_pay("包车 Alipay", "alipay", stage="submitted")
        with pytest.raises(RuntimeError, match="重启3次仍未确认原交易"):
            flow._android_pay("包车 Alipay", "alipay", stage="submitted")
    else:
        assert flow._android_pay("包车 Alipay", "alipay", stage="submitted") is True
    assert driver.terminate_app.call_args_list == [((BUNDLE,), {})] * (recover_after or 3)
    assert flow.client.app_activate.call_args_list == driver.terminate_app.call_args_list
    assert flow._android_screenshot.call_count == (recover_after or 3)
    assert flow._prepayment_submission_started is True
    flow._android_safari_click_by_text.assert_not_called()
    flow._android_visual_alipay_pay_now.assert_not_called()
    flow._android_select_postpaid_channel.assert_not_called()
    flow._android_back_to_home.assert_not_called()


def test_alipay_unconfirmed_after_pay_now_cannot_click_again(alipay_flow):
    flow = alipay_flow
    flow._android_get_all_texts.side_effect = [["Pay Now"], ["Pay Now"], ["我們仍然無法確認您的付款"]]
    flow._android_safari_click_by_text.return_value = True
    with pytest.raises(RuntimeError, match="重启3次仍未确认原交易"):
        flow._android_pay("包车 Alipay", "alipay", stage="submitted")
    flow._android_safari_click_by_text.assert_called_once_with("Pay Now", 196, 460, allow_fallback=False)
    assert flow._alipay_pay_now_submitted is True
    assert flow.client.driver.terminate_app.call_count == 3


def test_alipay_terminal_failure_does_not_restart_passenger(alipay_flow):
    flow = alipay_flow
    flow._android_get_all_texts.return_value = ["FAILED"]
    with pytest.raises(RuntimeError, match="支付失败、取消或结果冲突"):
        flow._android_pay("包车 Alipay", "alipay", stage="submitted")
    flow.client.driver.terminate_app.assert_not_called()
    flow._android_safari_click_by_text.assert_not_called()


@pytest.mark.parametrize("bound_order", [True, False])
def test_alipay_app_retry_uses_only_verified_current_order(alipay_flow, bound_order):
    from passenger_android_core.main_flow.payment import AndroidPaymentMixin

    flow = alipay_flow
    order_no = "26AB12CD34EF"
    flow.current_order_no = order_no
    flow._api_bound_order_no = order_no if bound_order else None
    flow.driver_api = MagicMock(order_no=order_no)
    flow.driver_api.get_trip_detail.side_effect = lambda order: {
        "order_no": order, "order_status": 1, "pay_status": int(flow.client.driver.terminate_app.called),
    }
    flow._android_alipay_same_order_paid = AndroidPaymentMixin._android_alipay_same_order_paid.__get__(flow)
    if bound_order:
        assert flow._android_pay("包车 Alipay", "alipay", stage="submitted") is True
        assert flow.client.driver.terminate_app.call_count == 1
        assert flow.driver_api.get_trip_detail.call_args_list == [((order_no,), {})] * 2
    else:
        with pytest.raises(RuntimeError, match="重启3次仍未确认原交易"):
            flow._android_pay("包车 Alipay", "alipay", stage="submitted")
        flow.driver_api.get_trip_detail.assert_not_called()
        assert flow.client.driver.terminate_app.call_count == 3
    flow._android_safari_click_by_text.assert_not_called()


def test_chromedriver_local_path_validation(tmp_path):
    from passenger_android_core.JRYG_android_ui import chromedriver_capabilities
    assert chromedriver_capabilities({}) == {}
    with pytest.raises(RuntimeError, match="不存在"):
        chromedriver_capabilities({"chromedriver_executable": str(tmp_path / "missing")})
    path = tmp_path / "driver"
    path.write_text("mock executable")
    assert chromedriver_capabilities({"chromedriver_executable": str(path)}) == {"appium:chromedriverExecutable": str(path)}

