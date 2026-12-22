"""Android 公共设备生命周期和 UI 操作；不包含测试方法或订单提交。

兼容方法名沿用共享Android接口，实际动作均由AndroidClient执行，不连接WDA。
不管执行到哪个阶段，如果设备熄屏，需要唤醒后继续执行，不能直接判断为错误。
"""

from pathlib import Path
import logging
import time
import xml.etree.ElementTree as ET

from .JRYG_shared import shared_settings
from .JRYG_appium_server import AppiumServerLease
from .JRYG_android_ui import AndroidClient, resolve_runtime
from .JRYG_android_device_guard import (
    DeviceUnlockError, ensure_unlocked as _ensure_android_unlocked,
    ensure_mac_awake, mac_prevent_sleep, mac_stop_prevent_sleep,
)
from .JRYG_driver_ui import visible_nodes

BASE_DIR = Path(__file__).resolve().parents[1]
logger = logging.getLogger("JRYG_HK_android")


class AndroidUIBase:
    """按需连接乘客及司机设备，提供定位、等待和失败传播的公共基础能力。

    不管执行到哪个阶段，如果设备熄屏，自动唤醒后继续执行，不中断测试。
    Mac 电脑锁屏也检测并尝试点亮显示器，不输入电脑密码。
    """

    DRIVER_REQUIRED = False

    @property
    def order_settings(self):
        """向共享订单编排提供已合并Android设备参数的配置。"""
        return self.android_settings

    @classmethod
    def setup_class(cls):
        """建立必要设备会话；双设备端口冲突或连接失败时释放已建会话。

        连接前先检测 Mac 和 Android 设备熄屏状态，唤醒后继续。
        """
        # Mac 防休眠
        ensure_mac_awake()
        cls.android_settings = shared_settings()
        cls.clients = {}
        cls._client_ports = {}  # udid -> system_port 映射，用于崩溃恢复
        cls._appium_server = AppiumServerLease()
        try:
            udid = cls.android_settings["device"]["udid"]
            port = cls.android_settings["device"].get("system_port", 8201)
            packages = (cls.android_settings["packages"]["passenger_hk"],)
            if cls.DRIVER_REQUIRED:
                runtime = resolve_runtime(cls.android_settings)
                if runtime.shared_device:
                    packages += ("com.sunlightmobility.driver",)
                driver_port = cls.android_settings["driver"].get("system_port", port + 1)
                if not runtime.shared_device and driver_port == port:
                    raise RuntimeError("双设备不能共用 Appium system_port")
            cls._appium_server.acquire(cls.android_settings["device"])
            # 连接前检测 Android 设备熄屏并唤醒
            _ensure_android_unlocked(udid)
            cls.clients[udid] = AndroidClient.connect(cls.android_settings, udid, port, packages=packages)
            cls._client_ports[udid] = port
            if cls.DRIVER_REQUIRED and not runtime.shared_device:
                _ensure_android_unlocked(runtime.udid)
                cls.clients[runtime.udid] = AndroidClient.connect(
                    cls.android_settings, runtime.udid, driver_port,
                    packages=("com.sunlightmobility.driver",))
                cls._client_ports[runtime.udid] = driver_port
            cls.client = cls.clients[udid]
        except BaseException:
            cls._release_clients()
            cls._release_appium_server()
            mac_stop_prevent_sleep()
            raise

    @classmethod
    def _release_clients(cls):
        """先清空引用再逐个释放会话，单个退出异常不阻断剩余资源清理。"""
        clients = list(getattr(cls, "clients", {}).values())
        cls.clients = {}
        cls.client = None
        for client in clients:
            try:
                client.quit()
            except Exception:
                pass

    @classmethod
    def _release_appium_server(cls):
        server = getattr(cls, "_appium_server", None)
        cls._appium_server = None
        if server is not None:
            try:
                server.close()
            except Exception as exc:
                import logging
                logging.getLogger("JRYG_HK_android").warning(
                    "[Appium] 服务清理异常：%s", type(exc).__name__)

    @classmethod
    def teardown_class(cls):
        """结束时释放设备连接、本次 Appium 和 Mac 防休眠，不重试业务操作。"""
        cls._release_clients()
        cls._release_appium_server()
        mac_stop_prevent_sleep()

    def _ensure_devices_awake(self):
        """检测并唤醒所有已连接的 Android 设备和 Mac，不管执行到哪个阶段。

        熄屏时唤醒后继续执行，不中断测试，不直接判定为错误。
        同时检测 UiAutomator2 会话健康，崩溃时自动重建。
        """
        ensure_mac_awake()
        for udid, client in list(getattr(self, "clients", {}).items()):
            try:
                _ensure_android_unlocked(udid)
            except DeviceUnlockError as exc:
                # 不直接判定为错误，记录后等待手动解锁
                import logging
                logging.getLogger("JRYG_HK_android").warning(
                    "[熄屏检查] 设备 %s 唤醒失败：%s；等待手动解锁", udid, exc
                )
            # 检测 UiAutomator2 会话是否崩溃，崩溃时自动重建
            try:
                if hasattr(client, "is_session_alive") and not client.is_session_alive():
                    import logging
                    logging.getLogger("JRYG_HK_android").warning(
                        "[会话检查] 设备 %s 的 UiAutomator2 会话已崩溃，尝试自动重建", udid)
                    settings = getattr(self, "android_settings", None)
                    if settings is not None:
                        system_port = self._client_system_port(udid)
                        client.restart_session(
                            settings, udid, system_port)
                    else:
                        logging.getLogger("JRYG_HK_android").error(
                            "[会话检查] 无法重建会话：缺少 android_settings")
            except Exception as exc:
                import logging
                logging.getLogger("JRYG_HK_android").warning(
                    "[会话检查] 设备 %s 会话健康检测异常：%s", udid, exc)

    def _client_system_port(self, udid):
        """获取客户端对应的 system_port。"""
        # 从 clients 字典的端口映射中查找，默认 8201
        ports = getattr(self, "_client_ports", {})
        return ports.get(udid, 8201)

    def _android_get_all_texts(self, client):
        """读取指定Android客户端规范化页面树中的可见label。

        读取前先检测设备熄屏并唤醒，不管执行到哪个阶段都唤醒后继续。
        """
        self._ensure_devices_awake()
        root = ET.fromstring(client.source())
        return [node.get("label", "") for node in visible_nodes(root) if node.get("label")]

    def _android_screenshot(self, name):
        """截图写入Android项目screenshots目录；name由调用方指定。

        截图前先检测设备熄屏并唤醒，不管执行到哪个阶段都唤醒后继续。
        """
        self._ensure_devices_awake()
        directory = BASE_DIR / "screenshots"
        try:
            directory.mkdir(exist_ok=True)
        except FileExistsError:
            pass
        self.client.screenshot(str(directory / name))

    def _wait(self, predicate, message, timeout=30):
        """轮询谓词到超时，返回真值；谓词异常直接传播，不掩盖页面失败。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(1)
        raise TimeoutError(message)

    def _click_text(self, keywords, *, exact=False, required=True, client=None):
        """依候选文案顺序定位并点击；必选控件缺失抛错，选择器负责唯一性。"""
        client = client or self.client
        for keyword in keywords:
            selector = client(**{"text" if exact else "textContains": keyword})
            if selector.exists:
                selector.click()
                return True
        if required:
            raise RuntimeError(f"Android 未找到 UI 控件：{keywords}")
        return False

    def _android_click_dialog_button(self, keywords, *, tag="", fallback_coord=None, wait_after=0, **kwargs):
        """精确点击可选弹窗按钮；兼容fallback_coord参数但不执行坐标兜底。"""
        clicked = self._click_text(keywords, exact=True, required=False)
        if clicked:
            time.sleep(wait_after)
        return clicked

    def _android_dismiss_dialogs(self, keywords, *, tag="", max_rounds=3, wait_after=1):
        """最多处理指定轮数弹窗，首次未命中即结束，不无限重试。"""
        for _ in range(max_rounds):
            if not self._android_click_dialog_button(keywords, wait_after=wait_after):
                break

    def _android_dismiss_network_error(self, *, tag="", max_rounds=3, wait_after=2):
        """关闭乘客App的「網絡信號異常」弹窗，返回是否命中并处理。

        该弹窗由App在取价/下单请求网络抖动时弹出，会遮挡「確認呼叫」等按钮，
        导致控件定位失败。此处只做关闭，不重试已提交的业务动作。
        """
        from . import JRYG_android_ui_elements as E
        for _ in range(max_rounds):
            texts = self._android_get_all_texts(self.client)
            if not any(any(kw in text for kw in E.NETWORK_ERROR_KEYWORDS) for text in texts):
                return False
            logger.warning(f"【{tag}】检测到网络异常弹窗，点击关闭后继续")
            if not self._android_click_dialog_button(
                    E.NETWORK_ERROR_BUTTON_KEYWORDS, tag=tag, wait_after=wait_after):
                # 找不到确认按钮时尝试点击弹窗主体以外的返回兜底
                logger.warning(f"【{tag}】网络异常弹窗缺少确认按钮，尝试返回键关闭")
                try:
                    self.client.back()
                except Exception as exc:
                    logger.warning(f"【{tag}】网络异常弹窗返回键关闭失败: {exc}")
                time.sleep(wait_after)
        return True

    def _assert_passenger_foreground(self):
        """核对当前包名是配置的乘客App，否则停止以防误触司机或第三方App。"""
        package = self.order_settings["packages"]["passenger_hk"]
        foreground = self.client.driver.current_package
        if foreground != package:
            raise RuntimeError(
                f"Android 乘客 App 不在前台，当前包={foreground}，预期包={package}；"
                "停止操作，不自动切回或点击其他 App")
