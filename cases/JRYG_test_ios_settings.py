"""港版 iOS 设置页用例：邮箱保存回读、隐私中心协议阅读、平台协议及规则阅读。

对应 Android 端三条 PASS 用例：
  1. 设置｜电子邮箱保存及回读
  2. 设置｜隐私中心协议阅读及返回
  3. 设置｜平台协议及规则阅读与返回

这三条用例不涉及下单、支付或司机辅助，只验证设置页功能。
用例启动后先确保登录态，再从首页→我的→设置进入设置页执行验证。
"""
import os
import sys
import time

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from ui_framework.JRYG_config import SETTINGS
from ui_framework.JRYG_ios_ui_base import iOSBase

import logging
logger = logging.getLogger("JRYG_HK_ios")


@pytest.mark.skipif(
    SETTINGS["device"].get("platform_name", "Android").upper() == "ANDROID",
    reason="当前配置为 Android 自动化环境，跳过 iOS 测试"
)
class TestIosSettings(iOSBase):
    """iOS 设置页三条功能用例：邮箱、隐私中心、平台协议。

    继承 iOSBase 获得 WDA 连接、Poco 控件树、页面监控等公共能力。
    不继承 TestOrderBase，因为不需要下单/支付/司机辅助。
    """

    # ==================== 公共导航 ====================

    def _ios_open_settings_page(self, tag):
        """从首页进入设置页：启动App→确保登录→首页→底部Tab"我的"→设置入口。

        前提：WDA已连接。返回 True 表示已停留在设置页。
        """
        monitor = self._ios_ensure_monitor()

        # 启动乘客App并清理遮挡
        self._ios_prepare_passenger_app(tag, launch_wait=10, alert_wait=2)

        # 确保已登录
        if not self._ios_ensure_logged_in(tag):
            raise RuntimeError(f"{tag}: 乘客登录失败，无法进入设置页")

        # 登录后确认在首页或个人中心
        page = monitor.inspect()
        if page.state in ("order_active", "order_complete"):
            # 有遗留订单时先回首页
            self._ios_back_to_home(tag)
            page = monitor.inspect()

        # 如果在首页，点击底部"我的"
        if page.state == "home_unlogged" or page.has("想去哪裡", "想去哪裏"):
            logger.info("【%s】从首页点击'我的'进入个人中心", tag)
            monitor.click_text(self.client, "我的", "我的，標籤頁")
            monitor.wait_for("进入个人中心", lambda item: item.state == "mine_logged", timeout=10)

        # 确认在"我的"页
        page = monitor.inspect()
        if page.state != "mine_logged":
            monitor.wait_for("个人中心就绪", lambda item: item.state == "mine_logged", timeout=10)
            page = monitor.inspect()

        assert page.state == "mine_logged", f"{tag}: 未进入个人中心，当前状态={page.state}"

        # 点击"设置"入口（iOS 港版 App 中设置入口是图标按钮，name 为 "slm icon mine setting"）
        logger.info("【%s】点击'设置'入口", tag)
        clicked = monitor.click_text(self.client, "設置", "设置", "設定",
                                     "slm icon mine setting")
        assert clicked, f"{tag}: 未找到设置入口"

        # 等待设置页加载
        monitor.wait_for("设置页加载", lambda item: _is_settings_page(item), timeout=10)
        page = monitor.inspect()
        assert _is_settings_page(page), f"{tag}: 未进入设置页，当前页面文本={page.texts}"
        logger.info("【%s】已进入设置页", tag)
        return True

    def _ios_back_from_settings_to_home(self, tag):
        """从设置页返回首页：设置页无Tab栏，左上角有无名返回图标(x≈0,y≈59)，点击返回我的页。"""
        monitor = self._ios_ensure_monitor()

        # 设置页左上角有一个无 name/label 的 Image 控件作为返回按钮
        # 位置约 x=0, y=59, w=56, h=44，点击其中心
        for attempt in range(5):
            page = monitor.inspect()
            if page.state == "mine_logged":
                break
            if _is_settings_page(page):
                # 方法1：点击左上角无名返回图标
                found_back = False
                for node in page.nodes:
                    if (node.tag == "XCUIElementTypeImage"
                            and float(node.get("x", 999)) < 60
                            and float(node.get("y", 999)) < 80
                            and float(node.get("width", 0)) > 10):
                        bx = float(node.get("x", 0)) + float(node.get("width", 0)) / 2
                        by = float(node.get("y", 0)) + float(node.get("height", 0)) / 2
                        self.client.click(int(bx), int(by))
                        found_back = True
                        break
                if not found_back:
                    # 方法2：点击坐标 (28, 81) 作为备选
                    self.client.click(28, 81)
                time.sleep(1)
            else:
                time.sleep(1)

        page = monitor.inspect()
        if page.state != "mine_logged":
            # 方法3：尝试边缘滑动
            try:
                self.client.swipe(5, 400, 100, 400, 0.3)
                time.sleep(1)
            except Exception:
                pass

        # 从"我的"点击底部"首頁"
        monitor.wait_for("个人中心就绪", lambda item: item.state == "mine_logged", timeout=5)
        monitor.click_text(self.client, "首頁", "主頁", "首页", "首頁，標籤頁", "主頁，標籤頁")
        monitor.wait_for("返回首页", lambda item: item.state == "home_unlogged"
                         or item.has("想去哪裡", "想去哪裏"), timeout=10)

    # ==================== 用例1：电子邮箱保存及回读 ====================

    def _enter_email_settings_page(self, tag, timeout=15):
        """从设置页点击"電子郵箱"入口并等待邮箱管理页加载。

        保存后返回设置页时，点击入口可能首次不生效，因此带重试：
        最多尝试 3 次，每次点击后轮询检测是否已跳转到邮箱管理页。
        """
        monitor = self._ios_ensure_monitor()
        for attempt in range(3):
            logger.info("【%s】点击'電子郵箱'入口（尝试 %d/3）", tag, attempt + 1)
            clicked = monitor.click_text(self.client, "電子郵箱", "邮箱", "电子邮件", "Email")
            if not clicked:
                logger.warning("【%s】未找到电子邮箱入口（尝试 %d/3）", tag, attempt + 1)
                time.sleep(1)
                continue
            # 点击后等待跳转：页面应变为邮箱管理页（有 TextField + 保存按钮）
            try:
                monitor.wait_for("邮箱管理页加载",
                                 lambda item: _is_email_settings_page(item),
                                 timeout=timeout)
                page = monitor.inspect()
                if _is_email_settings_page(page):
                    return page
            except AssertionError:
                # 点击未生效或页面未跳转，重试
                page = monitor.inspect()
                logger.warning("【%s】点击后未进入邮箱管理页，当前 state=%s（尝试 %d/3）",
                               tag, page.state, attempt + 1)
                time.sleep(1)
        # 所有尝试均失败
        page = monitor.inspect()
        raise AssertionError(f"{tag}: 多次点击后仍未进入邮箱管理页，当前页面文本={page.texts}")

    def test_email_save_and_readback(self):
        """设置｜电子邮箱保存及回读。

        从设置页进入电子邮箱管理页，输入测试邮箱保存，
        重新进入邮箱页回读确认存储值一致，最后恢复原始邮箱。
        """
        tag = "ios_settings_email"
        self._ios_open_settings_page(tag)
        monitor = self._ios_ensure_monitor()

        # 第一次进入邮箱管理页（从设置页点击入口）
        page = self._enter_email_settings_page(tag)

        # 读取原始邮箱值
        original_email = _read_email_value(page)
        logger.info("【%s】原始邮箱：%s", tag, original_email or "(空)")

        test_email = "ios_test@example.com"
        try:
            # 清空并输入测试邮箱
            _clear_and_type_email(self, tag, test_email)

            # 点击保存
            logger.info("【%s】点击保存按钮", tag)
            clicked = monitor.click_text(self.client, "保存", "儲存", "Save")
            assert clicked, f"{tag}: 未找到保存按钮"
            time.sleep(2)

            # 等待保存后返回设置页（App 保存成功后自动返回）
            monitor.wait_for("邮箱保存后返回设置页",
                             lambda item: _is_settings_page(item), timeout=10)

            # 重新进入邮箱管理页回读（带重试，防止首次点击不生效）
            logger.info("【%s】重新进入邮箱管理页回读", tag)
            page = self._enter_email_settings_page(tag)
            actual_email = _read_email_value(page)
            logger.info("【%s】回读邮箱：%s", tag, actual_email or "(空)")

            assert actual_email == test_email, (
                f"邮箱保存后回读不一致：expected={test_email!r}, actual={actual_email!r}")
            self._ios_screenshot("settings_email_save_success")
        finally:
            # 恢复原始邮箱：先确认回到设置页，再重新进入邮箱页
            try:
                monitor.wait_for("恢复前确认设置页",
                                 lambda item: _is_settings_page(item), timeout=8)
            except AssertionError:
                pass
            if original_email and original_email != test_email:
                logger.info("【%s】恢复原始邮箱：%s", tag, original_email)
                try:
                    page = self._enter_email_settings_page(tag)
                    _clear_and_type_email(self, tag, original_email)
                    monitor.click_text(self.client, "保存", "儲存", "Save")
                    time.sleep(2)
                except AssertionError as e:
                    logger.warning("【%s】恢复邮箱失败：%s", tag, e)
            elif not original_email:
                # 原始为空，清空邮箱
                logger.info("【%s】恢复原始空邮箱", tag)
                try:
                    page = self._enter_email_settings_page(tag)
                    _clear_and_type_email(self, tag, "")
                    monitor.click_text(self.client, "保存", "儲存", "Save")
                    time.sleep(2)
                except AssertionError as e:
                    logger.warning("【%s】清空邮箱失败：%s", tag, e)

        self._ios_back_from_settings_to_home(tag)

    # ==================== 用例2：隐私中心协议阅读及返回 ====================

    def test_privacy_center_protocol_read_and_back(self):
        """设置｜隐私中心协议阅读及返回。

        从设置页进入"私隱中心"/"隐私中心"，
        确认协议页面已加载（含协议标题/内容文本），
        阅读后点击返回回到设置页。
        """
        tag = "ios_settings_privacy"
        self._ios_open_settings_page(tag)
        monitor = self._ios_ensure_monitor()

        # 点击"隱私中心"/"私隱中心"/"隐私中心"入口
        logger.info("【%s】点击'隱私中心'入口", tag)
        clicked = monitor.click_text(self.client, "隱私中心", "私隱中心", "隐私中心", "Privacy")
        assert clicked, f"{tag}: 设置页未找到隐私中心入口"

        # 等待隐私中心/协议页面加载
        time.sleep(2)
        page = monitor.inspect()
        page_texts = page.texts

        # 验证已进入隐私中心页面（WebView 页面，检查协议文本或 WebView 控件）
        privacy_keywords = ("私隱", "隐私", "協議", "协议", "政策", "條款", "条款",
                            "Privacy", "Policy")
        found = any(kw in text for text in page_texts for kw in privacy_keywords)
        has_webview = page.has("SLMWebView", "WebView") or page.has_type("WebView")
        assert found or has_webview, f"{tag}: 隐私中心页未检测到协议相关内容或WebView，页面文本={page_texts}"
        logger.info("【%s】已确认隐私中心协议页面加载", tag)
        self._ios_screenshot("settings_privacy_center_loaded")

        # 滑动浏览协议内容（只读，不操作任何按钮）
        try:
            self.client.swipe(196, 500, 196, 200, 0.3)
            time.sleep(0.5)
            self.client.swipe(196, 500, 196, 200, 0.3)
            time.sleep(0.5)
        except Exception:
            pass

        # 点击返回回到设置页
        logger.info("【%s】从隐私中心返回设置页", tag)
        for _ in range(5):
            # 先尝试命名返回控件
            clicked = monitor.click_text(self.client, "slm_icon_navi_arrow_left", "navi_arrow_left",
                               "slm base back arrow", "返回", "返回", "Back")
            if not clicked:
                # 备选：点击左上角无名返回图标
                page = monitor.inspect()
                for node in page.nodes:
                    if (node.tag in ("XCUIElementTypeImage", "XCUIElementTypeButton")
                            and float(node.get("x", 999)) < 60
                            and float(node.get("y", 999)) < 80
                            and float(node.get("width", 0)) > 10):
                        bx = float(node.get("x", 0)) + float(node.get("width", 0)) / 2
                        by = float(node.get("y", 0)) + float(node.get("height", 0)) / 2
                        self.client.click(int(bx), int(by))
                        clicked = True
                        break
            time.sleep(1)
            page = monitor.inspect()
            if _is_settings_page(page):
                break

        page = monitor.inspect()
        assert _is_settings_page(page), f"{tag}: 隐私中心返回后未回到设置页"
        logger.info("【%s】隐私中心协议阅读及返回验证通过", tag)
        self._ios_back_from_settings_to_home(tag)

    # ==================== 用例3：平台协议及规则阅读与返回 ====================

    def test_platform_protocol_read_and_back(self):
        """设置｜平台协议及规则阅读与返回。

        从设置页进入"平台協議及規則"/"平台协议及规则"，
        确认协议页面已加载，阅读后点击返回回到设置页。
        """
        tag = "ios_settings_platform_protocol"
        self._ios_open_settings_page(tag)
        monitor = self._ios_ensure_monitor()

        # 点击"平台協議及規則"/"平台协议及规则"入口
        logger.info("【%s】点击'平台協議及規則'入口", tag)
        clicked = monitor.click_text(self.client, "平台協議及規則", "平台协议及规则",
                                     "協議及規則", "协议及规则", "Platform")
        assert clicked, f"{tag}: 设置页未找到平台协议及规则入口"

        # 等待协议页面加载
        time.sleep(2)
        page = monitor.inspect()
        page_texts = page.texts

        # 验证已进入协议页面（WebView 页面，检查 SLMWebView 或协议相关文本）
        protocol_keywords = ("協議", "协议", "規則", "规则", "條款", "条款", "平台",
                             "Policy", "Terms", "Rules")
        found = any(kw in text for text in page_texts for kw in protocol_keywords)
        # WebView 协议页可能只在控件树中显示 SLMWebView，文本为空
        has_webview = page.has("SLMWebView", "WebView") or page.has_type("WebView")
        assert found or has_webview, f"{tag}: 平台协议页未检测到协议相关内容或WebView，页面文本={page_texts}"
        logger.info("【%s】已确认平台协议及规则页面加载", tag)
        self._ios_screenshot("settings_platform_protocol_loaded")

        # 滑动浏览协议内容（只读，不操作任何按钮）
        try:
            self.client.swipe(196, 500, 196, 200, 0.3)
            time.sleep(0.5)
            self.client.swipe(196, 500, 196, 200, 0.3)
            time.sleep(0.5)
        except Exception:
            pass

        # 点击返回回到设置页
        logger.info("【%s】从平台协议返回设置页", tag)
        for _ in range(3):
            monitor.click_text(self.client, "slm_icon_navi_arrow_left", "navi_arrow_left",
                               "slm base back arrow", "返回", "返回", "Back")
            time.sleep(0.5)
            page = monitor.inspect()
            if _is_settings_page(page):
                break

        page = monitor.inspect()
        assert _is_settings_page(page), f"{tag}: 平台协议返回后未回到设置页"
        logger.info("【%s】平台协议及规则阅读与返回验证通过", tag)
        self._ios_back_from_settings_to_home(tag)


# ==================== 页面识别辅助函数 ====================

def _is_settings_page(page):
    """判断当前页面是否为设置页。"""
    settings_keywords = ("設置", "设置", "設定", "郵箱", "邮箱", "電子郵箱",
                         "私隱中心", "隐私中心", "平台協議及規則", "平台协议及规则",
                         "退出登錄", "安全", "語言")
    return any(kw in text for text in page.texts for kw in settings_keywords)


def _is_email_settings_page(page):
    """判断当前页面是否为邮箱管理页（有输入框 + 保存按钮）。"""
    texts = page.texts
    has_email = any(kw in text for text in texts
                    for kw in ("郵箱", "邮箱", "電子郵箱", "Email", "电子邮件"))
    has_save = any(kw in text for text in texts for kw in ("保存", "儲存", "Save"))
    has_input = page.has_type("TextField")
    return has_email and has_save and has_input


def _read_email_value(page):
    """从邮箱管理页读取当前邮箱输入框的值。"""
    for node in page.nodes:
        if node.tag == "XCUIElementTypeTextField" and node.get("visible") == "true":
            value = node.get("value") or node.get("label") or ""
            return value.strip()
    return ""


def _clear_and_type_email(test_instance, tag, email):
    """清空邮箱输入框并输入新值。用 Poco 的 clear_text/set_text 方式（与项目其他 iOS 输入一致）。"""
    monitor = test_instance._ios_ensure_monitor()
    page = monitor.inspect()

    # 找到 TextField
    text_field = None
    for node in page.nodes:
        if node.tag == "XCUIElementTypeTextField" and node.get("visible") == "true":
            text_field = node
            break

    assert text_field is not None, f"{tag}: 邮箱管理页未找到输入框"

    # 用 Airtest client 的 xpath 定位 TextField（与项目其他 iOS 输入一致）
    elements = test_instance.client(xpath='//XCUIElementTypeTextField').find_elements()
    if not elements:
        raise AssertionError(f"{tag}: 邮箱输入框未找到")
    field = elements[0]

    # 点击输入框激活
    x = float(text_field.get("x", 0)) + float(text_field.get("width", 0)) / 2
    y = float(text_field.get("y", 0)) + float(text_field.get("height", 0)) / 2
    test_instance.client.click(int(x), int(y))
    time.sleep(0.5)

    # 清空已有内容
    try:
        field.clear_text()
    except Exception:
        pass
    time.sleep(0.3)

    # 输入新邮箱
    if email:
        logger.info("【%s】输入邮箱：%s", tag, email)
        try:
            field.set_text(email)
        except Exception:
            try:
                from airtest.core.api import text as airtest_text
                airtest_text(email)
            except Exception:
                test_instance.client.type(email)
    time.sleep(0.5)


if __name__ == "__main__":
    from JRYG_run_main import run_tests
    sys.exit(run_tests(["--case", str(os.path.abspath(__file__)), *sys.argv[1:]]))
