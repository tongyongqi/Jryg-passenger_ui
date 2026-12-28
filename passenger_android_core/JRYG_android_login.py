"""安卓乘客启动与登录状态机，所有登录入口复用同一流程。"""

from dataclasses import dataclass
import os
import random
import re
import time
import warnings
import xml.etree.ElementTree as ET

from . import JRYG_android_ui_elements as E
from .JRYG_android_device_guard import dismiss_system_overlays
from .JRYG_logger import logger


@dataclass(frozen=True)
class AndroidLoginResult:
    """安卓乘客登录结果数据类，记录核验状态、当前页面及本次是否完成认证。"""
    verified: bool
    page: str
    authenticated_now: bool = False

    def __bool__(self):
        """登录核验通过时返回True。"""
        return self.verified


class AndroidLoginMixin:
    """安卓乘客端登录混入类，提供登录页面快照、状态分类及登录状态机流程。"""
    PRIVACY_TITLES = ("使用者協議與私隱政策", "使用者隐私协议政策", "使用者隱私協議政策",
                      "用户协议与隐私政策", "用戶協議與私隱政策")
    LOGIN_LABELS = ("登錄/註冊", "登录/注册", "登入/註冊")
    HOME_LABELS = ("主頁", "首頁", "首页")
    PERMISSION_PACKAGES = ("com.android.permissioncontroller", "com.google.android.permissioncontroller")
    PERMISSION_BUTTONS = ("permission_allow_foreground_only_button", "permission_allow_one_time_button",
                          "permission_allow_button", "permission_allow_selected_button")

    @staticmethod
    def _login_visible(root):
        """递归遍历页面树，返回所有可见且面积有效的节点列表。"""
        result = []

        def visit(node, parent_visible=True):
            """访问节点时收集可见且面积有效的子节点。"""
            bounds = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", node.get("bounds", ""))
            area = bounds and int(bounds[3]) > int(bounds[1]) and int(bounds[4]) > int(bounds[2])
            visible = parent_visible and node.get("displayed", "true") != "false"
            if visible and area:
                result.append(node)
            for child in node:
                visit(child, visible)

        visit(root)
        return result

    @staticmethod
    def _is_passenger_home(root):
        """仅按实测底栏三项及当前首页动画样式识别，不依赖起终点。"""
        from .JRYG_android_ui import normalized_tree
        from .JRYG_driver_ui import rect

        if root.tag == "hierarchy":
            root = normalized_tree(ET.tostring(root, encoding="unicode"), E.PASSENGER_BUNDLE_ID)
        nodes = []

        def visit(node, parent_visible=True):
            visible = parent_visible and node.get("visible") == "true" and node.get("enabled", "true") == "true"
            if visible:
                nodes.append(node)
            for child in node:
                visit(child, visible)

        visit(root)
        prefix = E.PASSENGER_BUNDLE_ID + ":id/"
        bars = [node for node in nodes if node.get("resource-id") == prefix + "home_tab_bar"]
        if len(bars) != 1:
            return False
        bar = bars[0]
        bx, by, bw, bh = rect(bar)
        regions = [rect(node) for node in nodes if rect(node)[2] > 0 and rect(node)[3] > 0]
        if not regions or bw <= 0 or bh <= 0:
            return False
        top = min(region[1] for region in regions)
        bottom = max(region[1] + region[3] for region in regions)
        if by <= (top + bottom) / 2:
            return False
        tabs = list(bar)
        if len(tabs) != 3 or any(tab not in nodes or tab.get("clickable") != "true" for tab in tabs):
            return False
        last_right = bx
        for tab in tabs:
            x, y, width, height = rect(tab)
            if (width <= 0 or height <= 0 or x < last_right or x < bx or x + width > bx + bw
                    or y < by or y + height > by + bh):
                return False
            last_right = x + width
        home = [node for node in tabs[0].iter() if node in nodes
                and node.get("resource-id") == prefix + "lottie_view_home" and rect(node)[2] > 0 and rect(node)[3] > 0]
        labels = [[(node.get("label") or "").strip() for node in tab.iter() if node in nodes
                   and node.get("resource-id") == prefix + "txt_name"] for tab in tabs]
        return len(home) == 1 and labels == [[], ["優惠券"], ["我的"]]

    def _login_dismiss_system_overlays(self):
        udid = (self.order_settings.get("device") or {}).get("udid")
        if udid:
            dismiss_system_overlays(udid)

    def _login_snapshot(self):
        """截取登录页快照，校验前台包并返回页面分类结果与页面树根节点。"""
        self._login_dismiss_system_overlays()
        driver = self.client.driver
        package = driver.current_package
        expected = self.order_settings["packages"]["passenger_hk"]
        if package != expected and package not in self.PERMISSION_PACKAGES:
            raise RuntimeError("安卓登录前台不是乘客App或已识别权限页，停止操作")
        try:
            root = ET.fromstring(driver.page_source)
        except Exception as exc:
            from selenium.common.exceptions import TimeoutException, WebDriverException
            from urllib3.exceptions import MaxRetryError, ReadTimeoutError
            transport_timeout = isinstance(exc, (TimeoutException, MaxRetryError, ReadTimeoutError, TimeoutError))
            proxy_timeout = isinstance(exc, WebDriverException) and any(
                text in str(exc).lower() for text in ("timeout of", "timed out", "read timeout"))
            if not transport_timeout and not proxy_timeout:
                raise
            self._android_login_driver = None
            self._android_login_mobile = None
            raise RuntimeError(
                f"安卓乘客页面树读取超时，前台包={package}；"
                "Appium/UiAutomator2未及时返回页面，未重复读页、发送验证码、取消或提交订单") from exc
        return self._login_classify(root, package), root

    def _login_classify(self, root, package, activity=""):
        """根据可见节点和控件ID分类当前登录页状态，返回状态字符串。"""
        nodes = self._login_visible(root)
        texts = {node.get("text") or node.get("content-desc") or "" for node in nodes}
        ids = {node.get("resource-id", "").split("/")[-1] for node in nodes}
        if any(keyword in text for text in texts for keyword in E.PAYMENT_UNCONFIRMED_KEYWORDS):
            return "payment_unconfirmed"
        if any(node.get("resource-id", "").split(":")[0] in self.PERMISSION_PACKAGES
               and node.get("resource-id", "").split("/")[-1] in self.PERMISSION_BUTTONS for node in nodes):
            return "permission"
        if package in self.PERMISSION_PACKAGES:
            return "permission_unknown"
        if "tv_button_agree" in ids and texts.intersection(self.PRIVACY_TITLES):
            return "privacy"
        if {"tv_title", "tv_confirm"}.issubset(ids) and "去授權" in texts and any(
                "我們需要獲取以下權限" in text or "我们需要获取以下权限" in text for text in texts):
            return "permission_intro"
        if "et_search" in ids and "back" in ids:
            return "address_search"
        if "phone_num" in ids:
            return "phone"
        if "verify_code" in ids or "VerificationCode" in activity:
            return "code"
        status = [node for node in nodes if node.get("resource-id", "").split("/")[-1] == "tv_status_name"
                  and (node.get("text") or node.get("content-desc") or "").strip().endswith(("行程結束", "行程结束"))]
        orders = {value for node in nodes if node.get("resource-id", "").split("/")[-1] == "tv_order_no"
                  for value in re.findall(r"\b[A-Z0-9]{12}\b", node.get("text") or node.get("content-desc") or "")
                  if any(char.isdigit() for char in value) and any(char.isalpha() for char in value)}
        pay = [node for node in nodes if node.get("resource-id", "").split("/")[-1] == "tv_pay"
               and (node.get("text") or node.get("content-desc") or "").strip().startswith(("確認支付", "确认支付"))]
        backs = [node for node in nodes if node.get("resource-id", "").split("/")[-1] == "iv_arrow_back"]
        cancelled = texts.intersection({"取消訂單", "取消订单"})
        if len(status) == len(orders) == len(pay) == len(backs) == 1 and not cancelled:
            return "terminal_unpaid"
        cancelled_status = [node for node in nodes
                            if node.get("resource-id") == E.PASSENGER_BUNDLE_ID + ":id/tv_status_name"
                            and (node.get("text") or node.get("content-desc") or "").strip()
                            in ("訂單已取消", "订单已取消")]
        order_labels = [node for node in nodes
                        if node.get("resource-id") == E.PASSENGER_BUNDLE_ID + ":id/tv_order_no"]
        if len(cancelled_status) == len(order_labels) == len(orders) == len(backs) == 1 and not pay and not cancelled:
            return "terminal_cancelled"
        if any(any(keyword in text for keyword in ("確認支付", "确认支付", "費用明細", "费用明细",
                                                   "取消訂單", "取消订单", "未完成訂單", "未完成订单",
                                                   "Verify & Proceed", "Pay Now",
                                                   "確認賬單中", "确认账单中",
                                                   "等待司機確認賬單", "等待司机确认账单")) for text in texts):
            return "business"
        if ("我的行程" in texts or "我的行程" in " ".join(texts)) and any(
                label in texts for label in ("聯繫客服", "联系客服", "《私隱政策》", "私隱政策")):
            return "mine_unlogged" if texts.intersection(self.LOGIN_LABELS) else "mine"
        if self._login_ad_close(root) is not None:
            return "advertisement"
        if any("ViewPager" in node.get("class", "") for node in nodes):
            return "obstruction"
        if texts.intersection(("Got It", "立即體驗", "立即体验")):
            return "guide"
        if texts.intersection(("確認呼叫", "确认呼叫")) and (
                "tv_start_address" in ids or {"rv_car_list", "btn_call", "iv_arrow_back"}.issubset(ids)):
            return "route"
        if package == E.PASSENGER_BUNDLE_ID and self._is_passenger_home(root):
            return "home"
        if any("取消次數已達上限" in text or "取消次数已达上限" in text for text in texts):
            return "cancel_limit_dialog"
        if texts.intersection(("安全專線", "安全专线", "安全中心")) and "返回" in texts:
            return "safety_hotline"
        if texts.intersection(self.LOGIN_LABELS):
            return "mine_unlogged"
        return "unknown"

    def _login_ad_close(self, root):
        """识别登录页广告关闭按钮，返回可点击的关闭节点或None。"""
        nodes = self._login_visible(root)
        identified = [node for node in nodes if node.get("resource-id", "").split("/")[-1]
                      in ("iv_cancel", "iv_close") and node.get("clickable") == "true"]
        pagers = [node for node in nodes if "ViewPager" in node.get("class", "")]
        if len(identified) == 1 and pagers:
            return identified[0]
        if len(pagers) != 1:
            return None
        parents = {child: parent for parent in root.iter() for child in parent}
        container = parents.get(pagers[0])
        if container is None:
            return None
        candidates = [node for node in self._login_visible(container)
                      if node.get("class", "").endswith("ImageView") and node.get("clickable") == "true"
                      and not node.get("text") and not node.get("content-desc")]
        if len(candidates) != 1 or candidates[0] in list(pagers[0].iter()):
            return None
        pager_bounds = list(map(int, re.findall(r"-?\d+", pagers[0].get("bounds", ""))))
        close_bounds = list(map(int, re.findall(r"-?\d+", candidates[0].get("bounds", ""))))
        if len(pager_bounds) != 4 or len(close_bounds) != 4 or close_bounds[1] < pager_bounds[3]:
            return None
        return candidates[0]

    def _login_native(self, root, node):
        """根据页面树节点定位对应的原生WebElement并校验一致性。"""
        parents = {child: parent for parent in root.iter() for child in parent}
        parts = []
        target = node
        while node is not root:
            parent = parents[node]
            parts.append(f"/*[{list(parent).index(node) + 1}]")
            node = parent
        path = "/*" + "".join(reversed(parts))
        matches = self.client.driver.find_elements("xpath", path)
        if len(matches) != 1 or not matches[0].is_displayed() or not matches[0].is_enabled():
            raise RuntimeError("安卓登录控件缺失、不唯一或不可操作")
        native = matches[0]
        for key in ("resource-id", "class", "text", "content-desc"):
            if target.get(key) and native.get_attribute(key) != target.get(key):
                raise RuntimeError("安卓登录页面已变化，禁止点击旧控件")
        return native

    def _login_find(self, root, *, ids=(), texts=()):
        """在登录页中按控件ID或文案查找唯一匹配的节点。"""
        package = self.order_settings["packages"]["passenger_hk"]
        nodes = [node for node in self._login_visible(root) if node.get("enabled", "true") != "false"]
        matches = [node for node in nodes if node.get("resource-id") in {package + ":id/" + name for name in ids}]
        if not matches:
            matches = [node for node in nodes if (node.get("text") or node.get("content-desc")) in texts]
        if len(matches) != 1:
            raise RuntimeError("安卓登录所需控件未唯一识别，停止自动流转")
        return matches[0]

    def _login_startup_action(self, page, root):
        """处理启动后的遮挡页面（隐私协议、权限、引导、广告），执行对应点击。"""
        if page == "privacy":
            self._login_native(root, self._login_find(root, ids=("tv_button_agree",))).click()
        elif page == "permission_intro":
            self._login_native(root, self._login_find(root, ids=("tv_confirm",), texts=("去授權",))).click()
        elif page == "permission":
            nodes = self._login_visible(root)
            for name in self.PERMISSION_BUTTONS:
                matches = [node for node in nodes if node.get("resource-id", "").split(":")[0]
                           in self.PERMISSION_PACKAGES and node.get("resource-id", "").split("/")[-1] == name]
                if len(matches) == 1:
                    self._login_native(root, matches[0]).click()
                    return
            raise RuntimeError("安卓系统权限允许按钮无法唯一识别")
        elif page == "guide":
            self._login_native(root, self._login_find(root, texts=("Got It", "立即體驗", "立即体验"))).click()
        elif page == "advertisement":
            self._login_native(root, self._login_ad_close(root)).click()
        else:
            raise RuntimeError("安卓启动遮挡无法识别，未盲点或返回")

    def _login_activate_app(self):
        """激活乘客App到前台，超时未切换则抛出异常。"""
        package = self.order_settings["packages"]["passenger_hk"]
        driver = self.client.driver
        config = self.order_settings.get("login") or {}
        timeout = config.get("launch_timeout", 30)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("安卓乘客启动launch_timeout必须为正数")
        self._login_dismiss_system_overlays()
        if driver.current_package == package:
            return
        self.client.app_activate(package)
        deadline = time.monotonic() + timeout
        foreground = None
        while time.monotonic() < deadline:
            self._login_dismiss_system_overlays()
            foreground = driver.current_package
            if foreground == package or foreground in self.PERMISSION_PACKAGES:
                return
            time.sleep(0.5)
        raise TimeoutError(
            f"安卓乘客App在{timeout}秒内未切到前台，当前包={foreground}；"
            "未读取其他App页面、点击控件或发送验证码")

    def prepare_passenger_app(self, tag="passenger", *, launch=True, timeout=30):
        """准备乘客App，自动处理启动遮挡页并确保到达首页或业务页。"""
        if launch:
            self._login_activate_app()
        deadline = time.monotonic() + timeout
        acted = set()
        while time.monotonic() < deadline:
            page, root = self._login_snapshot()
            if page in ("privacy", "permission_intro", "permission", "guide", "advertisement"):
                key = (page, ET.tostring(root))
                if key not in acted:
                    acted.add(key)
                    self._login_startup_action(page, root)
            elif page in ("permission_unknown", "obstruction"):
                raise RuntimeError("安卓启动存在未识别权限或遮挡，停止自动流转")
            elif page == "unknown":
                # 检测 USB 连接弹窗
                visible_texts = [n.get("text") or n.get("content-desc") or ""
                                 for n in self._login_visible(root)
                                 if (n.get("text") or n.get("content-desc") or "").strip()]
                if any("USB" in v for v in visible_texts):
                    udid = (self.order_settings.get("device") or {}).get("udid", "")
                    if udid:
                        try:
                            from .JRYG_android_device_guard import dismiss_usb_dialog
                            if dismiss_usb_dialog(udid):
                                continue
                        except Exception:
                            pass
                        # dismiss_usb_dialog 返回 False（mCurrentFocus 不匹配 USB 弹窗包名），
                        # 但页面文本确实包含 USB 弹窗，直接用返回键关闭
                        import subprocess as _sp
                        try:
                            _sp.run(["adb", "-s", udid, "shell", "input", "keyevent", "4"],
                                    capture_output=True, timeout=5)
                            time.sleep(1)
                            continue
                        except Exception:
                            pass
                time.sleep(0.5)
            else:
                return page
        raise TimeoutError("安卓启动页面未就绪，未执行登录或订单操作")

    def _login_credentials(self):
        """从环境变量和配置获取并校验登录手机号与验证码。"""
        config = self.order_settings.get("login") or {}
        mobile = os.environ.get("HK_PASSENGER_MOBILE") or config.get("mobile") or self.LOGIN_PHONE
        code = os.environ.get("HK_PASSENGER_UI_CODE") or config.get("code") or self.LOGIN_CODE
        if config.get("country_code", "852") != "852":
            raise RuntimeError("当前安卓香港登录仅支持+852区号，未自动切换区号")
        length = config.get("mobile_length", 8)
        if isinstance(length, bool) or not isinstance(length, int) or length not in (8, 11):
            raise RuntimeError("香港手机号长度必须为8位，测试账号需显式配置为11位")
        if not isinstance(mobile, str) or not re.fullmatch(rf"[0-9]{{{length}}}", mobile):
            raise RuntimeError(f"香港乘客登录手机号必须是{length}位数字，未截断号码")
        if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
            raise RuntimeError("香港乘客登录验证码必须是6位数字")
        return mobile, code

    def _login_replace_text(self, field, value):
        """只向已确认原生输入框整段写入一次，临时关闭空闲等待并恢复。"""
        driver = self.client.driver
        if driver.current_package != self.order_settings["packages"]["passenger_hk"]:
            raise RuntimeError("安卓登录输入前台已变化，未输入")
        if "EditText" not in field.get_attribute("class"):
            raise RuntimeError("安卓登录目标不是原生输入框，未输入")
        if re.sub(r"\s+", "", field.text or "") == value:
            return
        settings = driver.get_settings()
        if "waitForIdleTimeout" not in settings:
            raise RuntimeError("UiAutomator2空闲等待设置未确认，未输入")
        original = settings["waitForIdleTimeout"]
        try:
            driver.update_settings({"waitForIdleTimeout": 0})
            driver.execute_script("mobile: replaceElementValue", {"elementId": field.id, "text": value})
        finally:
            try:
                driver.update_settings({"waitForIdleTimeout": original})
            except Exception:
                warnings.warn("安卓登录输入后空闲等待设置恢复失败，请检查Appium会话", RuntimeWarning)

    def _login_submit_phone(self, root):
        """在登录页填入手机号、勾选协议并点击获取验证码按钮。"""
        mobile, _ = self._login_credentials()
        field = self._login_native(root, self._login_find(root, ids=("phone_num",)))
        self._login_replace_text(field, mobile)
        if re.sub(r"\s+", "", field.text or "") != mobile:
            raise RuntimeError("安卓手机号回读未确认，未取得验证码")
        self.client.dismiss_keyboard()
        _, root = self._login_snapshot()
        agree = self._login_native(root, self._login_find(root, ids=("agree_img",)))
        if agree.get_attribute("checked") != "true" and agree.get_attribute("selected") != "true":
            agree.click()
        _, root = self._login_snapshot()
        button = self._login_find(root, ids=("rl_next",), texts=("取得驗證碼", "获取验证码", "取得驗証碼"))
        self._login_native(root, button).click()

    def _login_submit_code(self, root):
        """在验证码页填入或逐位输入验证码。"""
        _, code = self._login_credentials()
        nodes = self._login_visible(root)
        region = [node for node in nodes if node.get("resource-id") ==
                  self.order_settings["packages"]["passenger_hk"] + ":id/verify_code"]
        fields = [node for node in nodes if "EditText" in node.get("class", "")]
        if region:
            if len(region) != 1:
                raise RuntimeError("安卓验证码输入区域不唯一")
            fields = [node for node in fields if node in list(region[0].iter())]
        if len(fields) == 1:
            field = self._login_native(root, fields[0])
            self._login_replace_text(field, code)
        elif not fields and len(region) == 1:
            self._login_native(root, region[0]).click()
            for digit in code:
                self.client.driver.press_keycode(7 + int(digit))
        else:
            raise RuntimeError("安卓验证码输入框无法唯一定位，未输入验证码")

    def _login_verify_account(self, root):
        """校验个人中心是否处于已登录态，不校验具体手机号。"""
        account_id = self.order_settings["packages"]["passenger_hk"] + ":id/tv_mine_name"
        for node in self._login_visible(root):
            if node.get("resource-id") == account_id:
                text = (node.get("text") or node.get("content-desc") or "").strip()
                if text and any(char.isdigit() for char in text):
                    return True
        # tv_mine_name 未找到或无数字内容，尝试从页面文本中识别已登录态
        texts = {(node.get("text") or node.get("content-desc") or "").strip()
                 for node in self._login_visible(root)}
        if any(re.search(r"[*•]*\d", t) for t in texts if len(t) <= 20):
            return True
        return False

    def login_passenger(self, tag="passenger", *, launch=True, target="home", timeout=None):
        """打开App并按当前页流转，成功核验账号后回首页或保留当前业务页。"""
        if target not in ("home", "current"):
            raise ValueError("安卓登录target只能是home或current")
        config = self.order_settings.get("login") or {}
        budget = config.get("timeout", 90) if timeout is None else timeout
        if not isinstance(budget, (int, float)) or isinstance(budget, bool) or budget <= 0:
            raise ValueError("安卓登录timeout必须为正数")
        if launch:
            self._login_activate_app()
        deadline = time.monotonic() + budget
        verified = getattr(self, "_android_login_driver", None) is self.client.driver
        authenticated = False
        submitted = set()
        acted = set()
        entry_page = None
        estimate_return_deadline = None
        while time.monotonic() < deadline:
            page, root = self._login_snapshot()
            if page == "payment_unconfirmed":
                raise RuntimeError("安卓付款记录或退款结果待核对，停止登录准备，不关闭、不重新选择或支付")
            if estimate_return_deadline is not None:
                if time.monotonic() >= estimate_return_deadline:
                    raise TimeoutError("安卓车型估价页单次返回10秒内未确认，未重复返回或提交呼叫")
                if page in ("route", "unknown"):
                    time.sleep(min(0.5, max(0, estimate_return_deadline - time.monotonic())))
                    continue
                if page not in ("home", "address_search"):
                    raise RuntimeError("安卓车型估价页返回后出现非预期页面，未继续点击、呼叫或支付")
                estimate_return_deadline = None
            if entry_page is None and page not in ("privacy", "permission_intro", "permission", "guide", "advertisement", "unknown"):
                entry_page = page
            if page in ("phone", "code", "mine_unlogged"):
                verified = False
                self._android_login_driver = None
            if page in ("home", "route", "business", "terminal_unpaid") and verified:
                if target == "current" or page == "home":
                    return AndroidLoginResult(True, page, authenticated)
            if page == "terminal_cancelled":
                if target != "home" or getattr(self, "_call_submission_started", False) or getattr(
                        self, "_prepayment_submission_started", False):
                    raise RuntimeError("安卓当前已取消订单不可作为首页，本次提交或退款需核对，不重下单或支付")
                if ("terminal_cancelled_back",) in acted:
                    raise RuntimeError("安卓已取消详情页单次返回未确认，未重复返回、下单或支付")
                acted.add(("terminal_cancelled_back",))
                self._login_native(root, self._login_find(root, ids=("iv_arrow_back",))).click()
                time.sleep(0.5)
                continue
            if page == "terminal_unpaid" and target == "home":
                if ("terminal_unpaid_back",) in acted:
                    raise RuntimeError("安卓遗留未支付页单次返回未确认，未重复返回、取消或支付")
                acted.add(("terminal_unpaid_back",))
                back = self._login_find(root, ids=("iv_arrow_back",))
                self._login_native(root, back).click()
                time.sleep(0.5)
                continue
            if page == "route" and target == "home":
                ids = {node.get("resource-id", "").split("/")[-1] for node in self._login_visible(root)}
                if {"rv_car_list", "btn_call", "iv_arrow_back"}.issubset(ids):
                    if (getattr(self, "_call_submission_started", False)
                            or getattr(self, "_prepayment_submission_started", False)):
                        raise RuntimeError("安卓已提交呼叫或预付，禁止返回估价页重下单或支付")
                    if ("native_estimate_back",) in acted:
                        raise RuntimeError("安卓车型估价页已返回一次，禁止重复返回或提交呼叫")
                    back = self._login_native(root, self._login_find(root, ids=("iv_arrow_back",)))
                    acted.add(("native_estimate_back",))
                    estimate_return_deadline = min(deadline, time.monotonic() + 10)
                    back.click()
                    time.sleep(min(0.5, max(0, estimate_return_deadline - time.monotonic())))
                    continue
            if page in ("business", "route", "terminal_unpaid"):
                raise RuntimeError("安卓当前为订单或路线页且无法安全完成登录核验，未取消、重新呼叫或支付")
            if page in ("obstruction", "permission_unknown"):
                raise RuntimeError("安卓登录存在未识别遮挡，停止自动流转")
            if page == "cancel_limit_dialog":
                if (getattr(self, "_call_submission_started", False)
                        or getattr(self, "_prepayment_submission_started", False)):
                    raise RuntimeError("已提交呼叫或预付后出现取消上限，禁止清除提交标记或切换账号重下单")
                # 取消次数已达上限提示，点击确定关闭弹窗
                try:
                    btn = self._login_find(root, texts=("確定", "确定"))
                    self._login_native(root, btn).click()
                except RuntimeError:
                    btn = self.client(text="確定")
                    if btn.exists:
                        btn.click()
                time.sleep(2)
                # 生成新手机号并退出当前账号重新登录
                new_mobile = "110" + "".join(str(random.randint(0, 9)) for _ in range(5))
                config = self.order_settings.get("login") or {}
                config["mobile"] = new_mobile
                config["mobile_length"] = 8
                config["account_mask_mode"] = "length_preserving"
                self.order_settings["login"] = config
                print(f"【{tag}】取消次数已达上限，切换新手机号：{new_mobile}")
                # 重置登录状态，强制走退出登录→重新登录流程
                self._android_login_driver = None
                verified = False
                authenticated = False
                submitted.clear()
                acted.clear()
                # 重置呼叫提交标记，允许重新下单
                self._call_submission_started = False
                self._prepayment_submission_started = False
                # 进入mine页面退出登录
                page2, root2 = self._login_snapshot()
                # 如果在route页面（选车型），先返回首页
                if page2 == "route":
                    self.client.driver.back()
                    time.sleep(1)
                    page2, root2 = self._login_snapshot()
                if page2 == "home":
                    self._login_native(root2, self._login_find(root2, texts=("我的",))).click()
                    time.sleep(2)
                    page2, root2 = self._login_snapshot()
                if page2 == "mine":
                    # 点击齿轮设置入口
                    setting_node = self._login_find(root2, ids=("iv_setting",), texts=("設置", "设置", "設定", "⚙"))
                    self._login_native(root2, setting_node).click()
                    time.sleep(2)
                    # 点击底部退出登录
                    _, sroot = self._login_snapshot()
                    logout_node = self._login_find(sroot, texts=("退出登錄", "退出登录", "登出"))
                    self._login_native(sroot, logout_node).click()
                    time.sleep(1)
                    # 确认退出弹框
                    _, croot = self._login_snapshot()
                    confirm_node = self._login_find(croot, texts=("確定", "确定", "確認", "确认", "好", "OK"))
                    if confirm_node is not None:
                        self._login_native(croot, confirm_node).click()
                    time.sleep(3)
                continue
            key = (page, authenticated, ET.tostring(root))
            if page == "unknown":
                visible = [n.get("text") or n.get("content-desc") or ""
                           for n in self._login_visible(root)
                           if (n.get("text") or n.get("content-desc") or "").strip()]
                try:
                    current_pkg = self.client.driver.current_package
                except Exception:
                    current_pkg = "unknown"
                logger.info("【%s】登录页状态=unknown，可见文本=%s，package=%s",
                            tag, visible[:10], current_pkg)
                # 检测 USB 连接弹窗（vivo VivoUsbDialog），特征文本包含"USB 已连接"
                if any("USB" in v for v in visible) and current_pkg == "com.sunlightmobility.client":
                    udid = (self.order_settings.get("device") or {}).get("udid", "")
                    if udid:
                        try:
                            from .JRYG_android_device_guard import dismiss_usb_dialog
                            if dismiss_usb_dialog(udid):
                                continue
                        except Exception:
                            pass
                        # dismiss_usb_dialog 返回 False（mCurrentFocus 不匹配 USB 弹窗包名），
                        # 但页面文本确实包含 USB 弹窗，直接用返回键关闭
                        import subprocess as _sp
                        try:
                            _sp.run(["adb", "-s", udid, "shell", "input", "keyevent", "4"],
                                    capture_output=True, timeout=5)
                            time.sleep(1)
                            continue
                        except Exception:
                            pass
                time.sleep(0.5)
                continue
            if key in acted:
                time.sleep(0.5)
                continue
            acted.add(key)
            if page in ("privacy", "permission_intro", "permission", "guide", "advertisement"):
                self._login_startup_action(page, root)
            elif page == "safety_hotline":
                back = self._login_find(root, texts=("返回",))
                self._login_native(root, back).click()
            elif page == "address_search":
                self._login_native(root, self._login_find(root, ids=("back",))).click()
            elif page == "home":
                self._login_native(root, self._login_find(root, texts=("我的",))).click()
            elif page == "mine_unlogged":
                self._login_native(root, self._login_find(root, texts=self.LOGIN_LABELS)).click()
            elif page == "mine":
                if not self._login_verify_account(root):
                    raise RuntimeError("安卓个人中心未检测到已登录账号信息")
                verified = True
                self._android_login_driver = self.client.driver
                if target == "current" and entry_page == "mine":
                    return AndroidLoginResult(True, page, authenticated)
                self._login_native(root, self._login_find(root, texts=self.HOME_LABELS)).click()
            elif page in ("phone", "code"):
                if page not in submitted:
                    submitted.add(page)
                    try:
                        if page == "phone":
                            self._login_submit_phone(root)
                        else:
                            self._login_submit_code(root)
                            authenticated = True
                    except Exception as exc:
                        raise RuntimeError("安卓登录输入或提交未确认，不重复发送验证码或重复输入") from exc
            time.sleep(0.5)
        raise TimeoutError(f"安卓登录{budget}秒内未完成账号及目标页面核验，未继续订单流程")

    def ensure_passenger_login(self, tag="passenger"):
        """确保乘客已登录，成功返回True，失败返回False。"""
        return bool(self.login_passenger(tag))

    def _passenger_switch_account(self, tag="passenger"):
        """退出当前账号并使用新手机号重新登录。

        流程：我的 → 齿轮(⚙️)设置 → 底部退出登录 → 确认弹框 → 登录流程。
        手机号格式：110 + 5位随机数字（共8位）。
        """
        # 生成新手机号：110 + 5位随机数字
        new_mobile = "110" + "".join(str(random.randint(0, 9)) for _ in range(5))
        config = self.order_settings.get("login") or {}
        config["mobile"] = new_mobile
        config["mobile_length"] = 8
        config["account_mask_mode"] = "length_preserving"
        self.order_settings["login"] = config
        print(f"【{tag}】切换乘客账号，新手机号：{new_mobile}")

        # 先关闭可能存在的弹窗，确保在首页
        self._login_activate_app()
        time.sleep(2)
        # 清理可能存在的弹窗（只点"確定"，避免"好"匹配多个控件）
        for label in ("確定", "确定"):
            btn = self.client(text=label)
            if btn.exists:
                btn.click()
                time.sleep(1)
                break

        page, root = self._login_snapshot()
        if page == "cancel_limit_dialog":
            # 还有关闭次数弹窗，先关掉
            try:
                btn = self._login_find(root, texts=("確定", "确定"))
                self._login_native(root, btn).click()
            except RuntimeError:
                btn = self.client(text="確定")
                if btn.exists:
                    btn.click()
            time.sleep(2)
            page, root = self._login_snapshot()

        # 如果在route页面（选车型），先返回首页
        if page == "route":
            self.client.driver.back()
            time.sleep(1)
            page, root = self._login_snapshot()

        if page == "home":
            self._login_native(root, self._login_find(root, texts=("我的",))).click()
            time.sleep(2)
            page, root = self._login_snapshot()

        if page != "mine":
            # 尝试用home键回首页再进mine
            self.client.home()
            time.sleep(1)
            self._login_activate_app()
            time.sleep(3)
            page, root = self._login_snapshot()
            if page == "home":
                self._login_native(root, self._login_find(root, texts=("我的",))).click()
                time.sleep(2)
                page, root = self._login_snapshot()

        if page != "mine":
            raise RuntimeError(f"安卓切换账号失败：当前页面不是'我的'，实际={page}")

        # 点击右上角齿轮(⚙️)设置入口
        setting_node = self._login_find(root, ids=("iv_setting",), texts=("設置", "设置", "設定", "⚙"))
        self._login_native(root, setting_node).click()
        time.sleep(2)

        # 在设置页点击底部"退出登錄"
        _, sroot = self._login_snapshot()
        logout_node = self._login_find(sroot, texts=("退出登錄", "退出登录", "登出"))
        self._login_native(sroot, logout_node).click()
        time.sleep(1)

        # 确认退出弹框
        _, croot = self._login_snapshot()
        confirm_node = self._login_find(croot, texts=("確定", "确定", "確認", "确认", "好", "OK"))
        if confirm_node is not None:
            self._login_native(croot, confirm_node).click()
        time.sleep(3)

        # 重置登录状态，走登录流程
        self._android_login_driver = None
        if not self.login_passenger(tag, launch=True, target="home"):
            raise RuntimeError("安卓切换账号后重新登录失败")

    def _android_is_login_page(self):
        """检测当前是否在乘客登录页；支付渠道返回后短暂等待乘客App恢复前台。"""
        expected = self.order_settings["packages"]["passenger_hk"]
        for _ in range(5):
            try:
                return self._login_snapshot()[0] in ("phone", "code")
            except RuntimeError:
                package = self.client.driver.current_package
                if package != expected and package not in self.PERMISSION_PACKAGES:
                    self.client.app_activate(expected)
                    time.sleep(1)
                    continue
                raise
        return self._login_snapshot()[0] in ("phone", "code")

    def _android_ui_login(self, tag=""):
        """UI登录入口，不重新启动App，登录成功后保留当前业务页。"""
        return bool(self.login_passenger(tag, launch=False, target="current"))

    def _android_ensure_logged_in(self, tag=""):
        """确认已登录状态，不启动App，登录后保留当前业务页。"""
        return bool(self.login_passenger(tag, launch=False, target="current"))

    def _dismiss_passenger_popups(self, max_rounds=3, wait_after=1):
        """关闭乘客端启动弹窗，不启动App，超时内清除遮挡页。"""
        return self.prepare_passenger_app(launch=False, timeout=max(10, max_rounds * (wait_after + 1)))

    def _android_prepare_passenger_app(self, tag, launch_wait=3, alert_wait=1):
        """安卓版准备乘客App，按启动等待和弹窗等待时间设置超时。"""
        return self.prepare_passenger_app(tag, timeout=max(30, launch_wait + alert_wait))
