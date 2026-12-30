"""港版 Android 乘客设置：邮箱保存及协议阅读、逐级返回。"""

import xml.etree.ElementTree as ET

from passenger_android_core.JRYG_android_base import AndroidUIBase
from passenger_android_core.JRYG_android_login import AndroidLoginMixin


class TestPassengerSettingsAndroid(AndroidLoginMixin, AndroidUIBase):
    SETTINGS = ("設定", "電子郵箱", "私隱中心", "平台協議及規則")
    PRIVACY_CENTER = ("私隱中心", "私隱政策", "第三方資訊處理協議")
    PLATFORM_RULES = ("平台規則", "平台協議及規則", "平台使用者服務協議", "個人資料保護及私隱政策")
    PRIVACY_TITLE = "個人資料保護及私隱政策"
    PRIVACY_BODY = "在本私隱政策中"
    EMAIL_PAGE = ("電子郵箱", "保存")
    BACK_ID = "backIv"
    TEST_EMAIL = "xxx@xxx.com"

    @staticmethod
    def _label(node):
        return (node.get("text") or node.get("content-desc") or "").strip()

    def _page_root(self):
        driver = self.client.driver
        package = self.order_settings["packages"]["passenger_hk"]
        if driver.current_package != package:
            raise AssertionError("设置用例只能操作前台乘客 App")
        root = ET.fromstring(driver.page_source)
        if driver.current_package != package:
            raise AssertionError("读取设置页面后乘客 App 已离开前台")
        return root

    def _has_labels(self, root, labels):
        return set(labels).issubset(self._label(node) for node in self._login_visible(root))

    def _wait_page(self, labels, *, ready=None, timeout=30):
        def matched():
            root = self._page_root()
            return root if self._has_labels(root, labels) and (ready is None or ready(root)) else None

        return self._wait(matched, f"未到达页面或列表未加载：{labels[0]}", timeout=timeout)

    def _open_settings(self):
        self._login_activate_app()
        root = self._page_root()
        if self._has_labels(root, self.SETTINGS):
            return
        if self._has_labels(root, self.EMAIL_PAGE):
            self._leave_email()
            return
        if self._has_labels(root, self.PRIVACY_CENTER):
            self.client.back()
            self._wait_page(self.SETTINGS)
            return
        if self._has_labels(root, self.PLATFORM_RULES):
            self._back_from_native_page(root)
            self._wait_page(self.SETTINGS)
            return
        page = self.prepare_passenger_app(launch=False)
        if page in ("phone", "code", "mine_unlogged"):
            assert self.login_passenger(launch=False), "乘客账号未完成登录核验"
        page, root = self._login_snapshot()
        if page == "home":
            self._login_native(root, self._login_find(root, texts=("我的",))).click()
            page, root = self._wait(
                lambda: (state if (state := self._login_snapshot())[0] in ("mine", "mine_unlogged") else None),
                "未进入个人中心", timeout=20)
        if page != "mine":
            raise AssertionError(f"设置用例需从已登录的个人中心进入，当前页面：{page}")
        self._login_native(root, self._login_find(root, ids=("iv_setting",))).click()
        self._wait_page(self.SETTINGS)

    def _click_entry(self, root, label, *, web_entry=False):
        web_nodes = {node for webview in root.iter() if webview.get("class") == "android.webkit.WebView"
                     for node in webview.iter()} if web_entry else set()
        matches = [node for node in self._login_visible(root)
                   if self._label(node) == label and node.get("enabled", "true") == "true"
                   and (node in web_nodes if web_entry else node.get("clickable") == "true")]
        if web_entry and len(matches) > 1:
            # WebView 可能同时暴露同名的协议行及其文字节点，保留最内层文字。
            matched = set(matches)
            matches = [node for node in matches
                       if not any(child is not node and child in matched for child in node.iter())]
        if len(matches) != 1:
            raise AssertionError(f"入口不可用或不唯一：{label}")
        self._login_native(root, matches[0]).click()

    def _wait_agreement(self, title, body_marker):
        title_id = self.order_settings["packages"]["passenger_hk"] + ":id/titleTv"

        def loaded():
            root = self._page_root()
            visible = set(self._login_visible(root))
            if not any(node.get("resource-id") == title_id and self._label(node) == title for node in visible):
                return None
            for webview in visible:
                if webview.get("class") != "android.webkit.WebView":
                    continue
                if any(node is not webview and node in visible and body_marker in self._label(node)
                       for node in webview.iter()):
                    return root
            return None

        return self._wait(loaded, f"协议正文未加载：{title}", timeout=30)

    def _back_from_native_page(self, root):
        self._login_native(root, self._login_find(root, ids=(self.BACK_ID,))).click()

    def _verify_agreements(self, entry_label, listing, agreements, *, native_list_back):
        self._open_settings()
        self._click_entry(self._wait_page(self.SETTINGS), entry_label)
        root = self._wait_page(listing)
        for entry, title, body_marker in agreements:
            self._click_entry(root, entry, web_entry=native_list_back)
            detail = self._wait_agreement(title, body_marker)
            self._back_from_native_page(detail)
            root = self._wait_page(listing)
        if native_list_back:
            self._back_from_native_page(root)
        else:
            self.client.back()
        self._wait_page(self.SETTINGS)

    def _email_field(self, root):
        fields = [node for node in self._login_visible(root) if node.get("class") == "android.widget.EditText"]
        if len(fields) != 1:
            raise AssertionError("电子邮箱输入框未唯一识别")
        return fields[0]

    def _open_email(self):
        self._click_entry(self._wait_page(self.SETTINGS), "電子郵箱")
        try:
            return self._wait_page(self.EMAIL_PAGE, timeout=5)
        except TimeoutError:
            root = self._page_root()
            if not self._has_labels(root, self.SETTINGS):
                raise
            self._click_entry(root, "電子郵箱")
            return self._wait_page(self.EMAIL_PAGE)

    def _leave_email(self):
        driver = self.client.driver
        if driver.is_keyboard_shown():
            driver.hide_keyboard()
            self._wait_page(self.EMAIL_PAGE)
        self.client.back()
        self._wait_page(self.SETTINGS)

    def _wait_test_email(self):
        return self._wait_page(self.EMAIL_PAGE, ready=lambda page: self._email_field(page).get("text") == self.TEST_EMAIL)

    def _adb_type(self, text):
        """通过 ADB shell input 向当前焦点控件输入文本（模拟真实按键事件）。"""
        import subprocess
        safe = text.replace(" ", "%s").replace("'", "'\\''")
        udid = self.order_settings["device"]["udid"]
        subprocess.run(
            f"adb -s {udid} shell input text '{safe}'",
            shell=True, check=True, capture_output=True, text=True,
        )

    def _fill_email(self, field_node):
        """用 ADB input 填写邮箱，确保 Flutter 输入框内部状态同步。"""
        if field_node.get("text") == self.TEST_EMAIL:
            return
        import subprocess
        udid = self.order_settings["device"]["udid"]
        for _ in range(2):
            root = self._page_root()
            current = self._email_field(root).get("text", "")
            if current == self.TEST_EMAIL:
                return
            field_el = self._login_native(root, self._email_field(root))
            field_el.click()
            if current:
                for _ in range(len(current) + 5):
                    subprocess.run(
                        f"adb -s {udid} shell input keyevent KEYCODE_DEL",
                        shell=True, check=True, capture_output=True, text=True,
                    )
                for _ in range(len(current) + 5):
                    subprocess.run(
                        f"adb -s {udid} shell input keyevent KEYCODE_FORWARD_DEL",
                        shell=True, check=True, capture_output=True, text=True,
                    )
            self._adb_type(self.TEST_EMAIL)
            root = self._page_root()
            node = self._email_field(root)
            if node.get("text") == self.TEST_EMAIL:
                return
        raise AssertionError(
            f"ADB 输入邮箱后回读不一致：期望 {self.TEST_EMAIL!r}，实际 {node.get('text')!r}"
        )

    def test_email_settings_save_and_read_back(self):
        """在测试账号保存指定邮箱，重新进入页面核验持久化。"""
        self._open_settings()
        root = self._open_email()
        self._fill_email(self._email_field(root))
        self._click_entry(self._wait_test_email(), "保存")
        self._wait_page(self.SETTINGS)
        self._open_email()
        self._wait_test_email()
        self._leave_email()

    def test_privacy_center_agreements_load_and_return(self):
        """依次打开隐私政策、第三方资讯处理协议，分别回列表后再回设置。"""
        self._verify_agreements("私隱中心", self.PRIVACY_CENTER, (
            ("私隱政策", self.PRIVACY_TITLE, self.PRIVACY_BODY),
            ("第三方資訊處理協議", "陽光出行接入第三方SDK情況說明", "為了提供和優化我們的服務"),
        ), native_list_back=False)

    def test_platform_rules_agreements_load_and_return(self):
        """依次打开平台使用者服务协议及隐私政策，逐级返回到设置。"""
        self._verify_agreements("平台協議及規則", self.PLATFORM_RULES, (
            ("平台使用者服務協議", "平台使用者服務協議", "以下簡稱｢您｣或｢使用者｣"),
            (self.PRIVACY_TITLE, self.PRIVACY_TITLE, self.PRIVACY_BODY),
        ), native_list_back=True)
