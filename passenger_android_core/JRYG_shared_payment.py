"""香港Android乘客UI共用支付：后付渠道选择、银行卡/OTP、Alipay HK及返回App。

仅操作当前Android客户端，不登录司机接口、不提交司机账单。支付步骤提交不代表
订单到账；调用方仍需核验订单支付状态。预付已打开支付页时不重复确认或返回首页。
订单用例经_android_complete_payment委托_android_pay，包车预付通过submitted阶段复用；
公共启动和地址设置不在支付模块内执行，避免付款阶段重新启动或重新下单。
"""

import re
import shlex
import subprocess
import time
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

from .JRYG_android_device_guard import dismiss_system_overlays
from .JRYG_logger import logger


class AlipayPaymentTapUncertainError(RuntimeError):
    """付款点击已发出但响应异常，调用方只能等待结果，不能再次提交。"""


class AlipayPageStuckError(TimeoutError):
    """Alipay 沙箱一直在加载，尚未点击 Pay Now。"""


class AlipayAppPaymentUnconfirmedError(RuntimeError):
    """乘客 App 显示付款结果未知；只能重启 App 并查询原交易。"""


class HKAndroidPaymentMixin:
    """由AndroidBase继承，所有香港Android用例共享同一支付入口。"""

    ALIPAY_APP_UNCONFIRMED_LABELS = ("我們仍然無法確認您的付款", "我们仍然无法确认您的付款")
    ALIPAY_APP_RESTART_LIMIT = 3

    def _android_pay(self, tag, payment, *, stage="postpaid"):
        """共用入口：payment 为 bankcard/alipay；stage 为 postpaid/submitted。

        postpaid：当前费用页选择渠道、确认支付、完成渠道步骤、返回首页。
        submitted：调用方已确认预付并打开渠道页，只执行渠道步骤，不重复确认、
        不返回首页，保留原银行卡表单是否出现的返回值供下单流程判断。
        不读取或改写下单PAYMENT，不操作司机页面，最终到账由订单调用方核验。
        """
        if payment not in ("bankcard", "alipay"):
            raise ValueError(f"{tag}: 共用支付只支持bankcard或alipay")
        if stage not in ("postpaid", "submitted"):
            raise ValueError(f"{tag}: 支付阶段只能为postpaid或submitted")
        if stage == "postpaid":
            if payment == "alipay":
                from .JRYG_alipay_result import payment_amount

                self._alipay_expected_amount = payment_amount(self._android_get_all_texts(self.client))
            self._android_select_postpaid_channel(tag, payment)
        if payment == "bankcard":
            submitted = self._android_fill_bank_card_form(tag)
            if stage == "submitted":
                return submitted
            if not submitted:
                raise RuntimeError(f"{tag}: 银行卡表单未提交，停止流程，不记录支付成功")
            logger.info(f"【{tag}】银行卡及3DS步骤已提交，最终到账待司机同订单核验")
            self._android_back_to_home(tag)
        elif stage == "submitted":
            self._android_complete_alipay_payment(tag, return_home=False)
        else:
            self._android_complete_alipay_payment(tag)
        return True

    def _android_select_postpaid_channel(self, tag, payment):
        """仅用于后付费用页，不能替代下单可选服务或预付确认支付并呼叫。"""
        label = "信用卡或扣帳卡" if payment == "bankcard" else "Alipay HK"
        texts = self._android_get_all_texts(self.client)
        if not any(label in text for text in texts):
            raise RuntimeError(f"{tag}: 未找到{label}支付选项，禁止选择其他方式代替")
        pay_opt = self.client(textContains=label)
        exists = pay_opt.exists
        if not (exists() if callable(exists) else exists):
            pattern = ".*信用卡.*|.*扣帳卡.*" if payment == "bankcard" else ".*Alipay HK.*"
            pay_opt = self.poco(textMatches=pattern)
            exists = pay_opt.exists
        if not (exists() if callable(exists) else exists):
            raise RuntimeError(f"{tag}: {label}支付控件不可用，停止支付")
        pay_opt.click()
        logger.info(f"【{tag}】已选择'{label}'")
        time.sleep(2)
        pay_btn = self.poco(textMatches=".*確認支付.*|.*确认支付.*")
        if pay_btn.exists():
            pay_btn.click()
        else:
            pay_wda = self.client(textContains="確認支付")
            if pay_wda.exists:
                pay_wda.click()
            else:
                self.client.click(196, 789)
        time.sleep(5)

    def _android_alipay_result(self, tag, deadline):
        """优先识别失败；多源页面结果未知时只查询明确绑定的同单支付终态。"""
        from .JRYG_alipay_result import read_page_result

        try:
            texts = self._android_get_all_texts(self.client)
        except Exception:
            texts = []
        now = time.monotonic()
        use_visual = now >= getattr(self, "_alipay_next_visual_probe", 0)
        bound_order = getattr(self, "_android_alipay_bound_order", None)
        status, source = read_page_result(
            self.client, texts, deadline=deadline, use_visual=use_visual,
            expected_amount=getattr(self, "_alipay_expected_amount", None),
            expected_order=bound_order() if callable(bound_order) else None)
        if use_visual:
            self._alipay_next_visual_probe = time.monotonic() + 10
        if status == "failure":
            self._android_screenshot("alipay_payment_failed.png")
            raise RuntimeError(f"{tag}: Alipay HK支付失败、取消或结果冲突，停止流程")
        if self._alipay_app_payment_unconfirmed(texts):
            raise AlipayAppPaymentUnconfirmedError(f"{tag}: 乘客App提示無法確認您的付款，只核对原交易")
        if status == "pending_success":
            if not getattr(self, "_alipay_success_pending", False):
                logger.info("【%s】浏览器蒙层下发现成功候选，暂不判通过；只查询同单到账，不再点击付款", tag)
            self._alipay_success_pending = True
        elif status == "unknown" and getattr(self, "_alipay_success_pending", False):
            status, source = "pending_success", "ocr_underlay"
        query = getattr(self, "_android_alipay_same_order_paid", None)
        if status in ("unknown", "pending_success") and time.monotonic() < deadline and callable(query):
            if query(tag) is True:
                status, source = "success", "same_order_api"
        if status == "success":
            logger.info("【%s】Alipay支付结果已确认，证据来源=%s；不重复付款，最终同单核验保持不变", tag, source)
        return status, source

    def _alipay_app_payment_unconfirmed(self, texts):
        from .JRYG_android_ui_elements import PASSENGER_BUNDLE_ID

        return (any(label in text for text in texts for label in self.ALIPAY_APP_UNCONFIRMED_LABELS)
                and self.client.driver.current_package == PASSENGER_BUNDLE_ID)

    def _android_restart_passenger_for_payment(self):
        package = self.order_settings["packages"]["passenger_hk"]
        driver = self.client.driver
        if driver.current_package != package:
            raise RuntimeError("支付重试前乘客App不在前台，禁止终止其他App")
        driver.terminate_app(package)
        self._wait(lambda: driver.query_app_state(package) == 1,
                   "Android 乘客App未确认停止，禁止继续重试", timeout=5)
        self.client.app_activate(package)
        self._wait(lambda: driver.current_package == package,
                   "Android 乘客App重启后未回到前台", timeout=15)

    def _android_recheck_alipay_after_app_error(self, tag):
        """只重启乘客 App、只读核验已绑定的原订单；保留所有支付提交标记。"""
        def same_order_paid():
            return self._android_alipay_same_order_paid(tag) is True

        if same_order_paid():
            return
        limit = self.ALIPAY_APP_RESTART_LIMIT
        wait_message = "Alipay HK 原订单支付未确认"
        while self._alipay_app_restart_count < limit:
            self._alipay_app_restart_count += 1
            retry = self._alipay_app_restart_count
            try:
                self._android_screenshot(f"alipay_app_unconfirmed_{time.time_ns()}_{retry}.png")
            except Exception as exc:
                logger.warning("【%s】Alipay HK 重启前截图失败：%s", tag, type(exc).__name__)
            logger.warning("【%s】Alipay HK 付款结果未知，重启乘客App %s/%s，只核对原交易，不重复付款",
                           tag, retry, limit)
            self._android_restart_passenger_for_payment()
            try:
                self._wait(same_order_paid, wait_message, timeout=15)
                return
            except TimeoutError as exc:
                if str(exc) != wait_message:
                    raise
        raise AlipayAppPaymentUnconfirmedError(f"{tag}: Alipay HK 重启{limit}次仍未确认原交易，停止，不重复付款")

    def _android_alipay_payment_page_left(self, tag):
        """绑定后付单从浏览器回 App 后只查询，不在 App 中找 Pay Now 或重开支付。"""
        from .JRYG_alipay_result import BROWSER_PACKAGES
        from .JRYG_android_ui_elements import PASSENGER_BUNDLE_ID

        package = self.client.driver.current_package
        if package in BROWSER_PACKAGES:
            self._alipay_browser_seen = True
        bound_order = getattr(self, "_android_alipay_bound_order", None)
        if (package == PASSENGER_BUNDLE_ID and getattr(self, "_alipay_browser_seen", False)
                and callable(bound_order) and bound_order()):
            if not getattr(self, "_alipay_payment_page_left", False):
                logger.warning("【%s】已离开浏览器回到乘客App，支付尚未确认；只查询同单结果，不找Pay Now或再次付款", tag)
            self._alipay_payment_page_left = True
        return getattr(self, "_alipay_payment_page_left", False) is True

    def _alipay_page_is_loading(self):
        """由前台浏览器中的沙箱标题和加载文案共同确认。"""
        from .JRYG_alipay_result import BROWSER_PACKAGES

        driver = self.client.driver
        package = driver.current_package
        if package not in BROWSER_PACKAGES:
            return False
        texts = {text.strip().lower() for text in self._android_get_all_texts(self.client)}
        return (driver.current_package == package and "simulation-wallet" in texts
                and bool(texts.intersection({"loading...", "loading…", "loading"}))
                and not any(marker in text for text in texts
                            for marker in ("pay now", "success", "hkd", "hdk", "order amount", "return to merchant")))

    @staticmethod
    def _alipay_sandbox_url(value):
        """仅接受带唯一支付 code 的 Alipay HK 沙箱 HTTPS 链接。"""
        if not re.fullmatch(r"https://psp\.ac\.alipay\.com/page/simulation-wallet/acwallet/"
                            r"alipayconnectcode\.html\?[A-Za-z0-9_=&-]+", value):
            return None
        try:
            params = parse_qs(urlsplit(value).query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return None
        if (set(params) not in ({"code", "pspName"}, {"code", "pspName", "loadMode"})
                or params.get("pspName") != ["ALIPAY_HK"] or params.get("loadMode", ["2"]) != ["2"]
                or len(params.get("code", ())) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]+", params["code"][0])):
            return None
        return value

    def _read_alipay_sandbox_url(self, package):
        """从浏览器地址栏读取同一链接；vivo 只显示标题时仅展开地址栏，不导航。"""
        driver = self.client.driver
        address_bar_ids = {
            "com.vivo.browser": {"url_text2"},
            "com.android.chrome": {"url_bar"},
        }.get(package, set())

        def address_url(*, editing=False):
            if driver.current_package != package:
                return None
            root = ET.fromstring(driver.page_source)
            candidates = set()
            for node in root.iter():
                owner, _, name = node.get("resource-id", "").partition(":id/")
                if (owner != package or node.get("package") != package
                        or node.get("displayed", "true") != "true"):
                    continue
                focused_editor = (editing and name == "edit" and node.get("class") == "android.widget.EditText"
                                  and node.get("focused") == "true")
                if name in address_bar_ids or focused_editor:
                    value = node.get("text", "").strip()
                    if value.startswith("https://"):
                        candidates.add(value)
                if editing and name == "search_header_flutter":
                    # vivo 当前页卡片是标题和链接两行，不能使用下方的搜索历史。
                    for card in node.iter():
                        lines = card.get("content-desc", "").splitlines()
                        if (card.get("package") == package and card.get("displayed", "true") == "true"
                                and len(lines) == 2 and lines[0] == "simulation-wallet"):
                            candidates.add(lines[1].strip())
            if len(candidates) == 1 and driver.current_package == package:
                return self._alipay_sandbox_url(candidates.pop())
            return None

        url = address_url()
        if url or package != "com.vivo.browser" or driver.current_package != package:
            return url
        bars = self.client(resourceId=package + ":id/address_txt_area_container_rl").find_elements()
        if len(bars) != 1 or driver.current_package != package:
            return None
        bars[0].click()
        return self._wait(lambda: address_url(editing=True), "未读到完整的 Alipay 沙箱链接", timeout=5)

    def _reopen_stuck_alipay_page(self, tag):
        """只关闭当前沙箱浏览器并重开原链接，不改订单和付款提交标记。"""
        driver = self.client.driver
        package = driver.current_package
        self._android_screenshot("alipay_page_stuck_before_close.png")
        if (getattr(self, "_alipay_pay_now_submitted", False)
                or getattr(self, "_alipay_success_pending", False)
                or getattr(self, "_alipay_payment_page_left", False)
                or not self._alipay_page_is_loading() or driver.current_package != package):
            raise AlipayPageStuckError(f"{tag}: 沙箱页面已变化或付款结果待核对，停止，不重开")
        try:
            url = self._read_alipay_sandbox_url(package)
        except (TimeoutError, ET.ParseError):
            url = None
        if not url or driver.current_package != package:
            raise AlipayPageStuckError(f"{tag}: 无法确认原沙箱链接，停止，不重新下单或提交支付")
        udid = self.android_settings["device"]["udid"]
        intent = shlex.join(["am", "start", "-W", "-S", "-a", "android.intent.action.VIEW",
                             "-c", "android.intent.category.BROWSABLE", "-d", url, "-p", package])
        logger.info("【%s】关闭当前浏览器并重开原 Alipay 沙箱链接一次，不重新下单或确认支付", tag)
        try:
            result = subprocess.run(["adb", "-s", udid, "shell", intent],
                                    capture_output=True, text=True, check=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            raise AlipayPageStuckError(f"{tag}: 重开原沙箱页面失败，停止，不重新下单或确认支付") from None
        if "Status: ok" not in result.stdout or driver.current_package != package:
            raise AlipayPageStuckError(f"{tag}: 重开原沙箱页面未确认，停止，不重新下单或确认支付")
        self._alipay_browser_panel_dismissed = False
        self._alipay_next_visual_probe = 0

    def _android_wait_and_click_alipay_pay_now(self, tag, wait_seconds=90):
        """先查结果，加载持续至少 30 秒时单独报错，且仅提交一次付款。"""
        deadline = time.monotonic() + wait_seconds
        loading_since = None
        logger.info(f"【{tag}】等待Alipay HK支付页加载，最多{wait_seconds}秒，不重复确认支付")
        while time.monotonic() < deadline:
            settings = (getattr(self, "android_settings", None) or
                        getattr(self, "order_settings", None) or {})
            udid = (settings.get("device") or {}).get("udid")
            if udid and dismiss_system_overlays(udid):
                loading_since = None
            self._android_alipay_payment_page_left(tag)
            result = self._android_alipay_result(tag, deadline)
            if result[0] in ("success", "pending_success"):
                return result
            if self._android_alipay_payment_page_left(tag):
                return None
            if getattr(self, "_alipay_pay_now_submitted", False):
                return None
            if self._alipay_page_is_loading():
                if loading_since is None:
                    loading_since = time.monotonic()
                    logger.info("【%s】Alipay 沙箱页正在加载，等待 Pay Now", tag)
                elif time.monotonic() - loading_since >= 30:
                    raise AlipayPageStuckError(f"{tag}: Alipay 沙箱页loading超过30秒，未点击付款")
            else:
                loading_since = None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            alert_ready = True
            try:
                self._android_wait_and_close_safari_alert(tag, wait_seconds=min(12, remaining))
            except TimeoutError:
                alert_ready = False
            if time.monotonic() >= deadline:
                break
            self._android_alipay_payment_page_left(tag)
            result = self._android_alipay_result(tag, deadline)
            if result[0] in ("success", "pending_success"):
                return result
            if self._android_alipay_payment_page_left(tag):
                return None
            self._alipay_pay_now_submitted = True
            try:
                if alert_ready and self._android_safari_click_by_text("Pay Now", 196, 460, allow_fallback=False):
                    return None
                visual_click = getattr(self, "_android_visual_alipay_pay_now", None)
                if callable(visual_click) and visual_click(tag, deadline) is True:
                    return None
                self._alipay_pay_now_submitted = False
                if getattr(self, "_alipay_success_pending", False):
                    return "pending_success", "ocr_underlay"
            except AlipayPaymentTapUncertainError:
                logger.warning(f"【{tag}】Pay Now点击已发出但响应未确认，仅查询结果，不重复点击")
                return None
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        self._android_screenshot("alipay_page_load_timeout.png")
        raise TimeoutError(f"{tag}: 等待Alipay HK Pay Now超时（{wait_seconds}秒），未点击付款")

    def _prepaid_order_confirmed_in_app(self, tag):
        """预付场景：浏览器跳回乘客App后，用App内"已下单"文案确认支付通道成功。

        Alipay HK 沙箱支付成功会自动跳回商户App并触发下单请求，只有支付通道成功
        才会出现「正在為您叫車」。页面同时出现支付失败/订单取消文案时不算成功。
        此处只读页面，不点击任何按钮、不重复提交支付。
        """
        from .JRYG_android_ui_elements import (
            PASSENGER_BUNDLE_ID, PREPAID_ORDER_CONFIRMED_KEYWORDS,
            ORDER_FAIL_KEYWORDS, PAYMENT_UNCONFIRMED_KEYWORDS,
        )

        # 仅预付车型适用：后付行程时App停留在费用明细页，不会出现叫车文案
        if getattr(self, "CAR_TYPE", None) not in ("charter", "online"):
            return False
        if not getattr(self, "_prepayment_submission_started", False):
            return False
        if self.client.driver.current_package != PASSENGER_BUNDLE_ID:
            return False
        try:
            texts = self._android_get_all_texts(self.client)
        except Exception:
            return False
        if any(kw in text for text in texts for kw in ORDER_FAIL_KEYWORDS):
            return False
        if self._alipay_app_payment_unconfirmed(texts):
            raise AlipayAppPaymentUnconfirmedError(f"{tag}: 乘客App提示無法確認您的付款，只核对原交易")
        if any(kw in text for text in texts for kw in PAYMENT_UNCONFIRMED_KEYWORDS):
            return False
        if not any(kw in text for text in texts for kw in PREPAID_ORDER_CONFIRMED_KEYWORDS):
            return False
        logger.info("【%s】已跳回乘客App并显示已下单文案，判定Alipay预付支付通道成功；不重复付款", tag)
        return True

    def _android_wait_for_alipay_success(self, tag):
        """完成当前渠道步骤；沙箱卡住时最多重开原链接一次。"""
        try:
            result = self._android_wait_and_click_alipay_pay_now(tag)
        except AlipayPageStuckError:
            if getattr(self, "_alipay_reopen_attempted", False):
                raise
            self._alipay_reopen_attempted = True
            self._reopen_stuck_alipay_page(tag)
            try:
                result = self._android_wait_and_click_alipay_pay_now(tag)
            except AlipayPageStuckError as exc:
                self._android_screenshot("alipay_page_load_timeout.png")
                raise AlipayPageStuckError(f"{tag}: 重开原沙箱页面后仍在加载，停止，未重复提交") from exc
        deadline = time.monotonic() + 90
        while not result or result[0] != "success":
            if time.monotonic() >= deadline:
                self._android_screenshot("alipay_payment_unconfirmed.png")
                raise TimeoutError(f"{tag}: Alipay HK支付未确认SUCCESS或同单已支付，停止，不重复付款")
            result = self._android_alipay_result(tag, deadline)
            if result[0] == "success":
                break
            return_app = getattr(self, "_android_alipay_return_to_app", None)
            if not self._alipay_return_attempted and callable(return_app):
                self._alipay_return_attempted = return_app(tag, allow_unconfirmed=True) is True
            if not self._android_alipay_payment_page_left(tag):
                try:
                    self._android_wait_and_close_safari_alert(tag, wait_seconds=min(12, max(0, deadline - time.monotonic())))
                except TimeoutError:
                    pass
            # Alipay沙箱支付成功会自动跳回商户App并触发下单，此时页面读不到SUCCESS，
            # 改用乘客App的"已下单"文案作为支付通道成功证据（仅预付场景）。
            if self._prepaid_order_confirmed_in_app(tag):
                result = ("success", "prepaid_app_order")
                break
            time.sleep(min(2, max(0, deadline - time.monotonic())))

    def _android_complete_alipay_payment(self, tag, *, return_home=True):
        """核验支付结果；乘客App报错后只重启并核对原交易，不重新付款。"""
        self._alipay_next_visual_probe = 0
        self._alipay_return_attempted = False
        scope = (getattr(self, "current_order_no", None), return_home)
        if getattr(self, "_alipay_submission_scope", None) != scope:
            self._alipay_pay_now_submitted = False
            self._alipay_browser_panel_dismissed = False
            self._alipay_success_pending = False
            self._alipay_browser_seen = False
            self._alipay_payment_page_left = False
            self._alipay_reopen_attempted = False
            self._alipay_app_recheck_required = False
            self._alipay_app_restart_count = 0
            self._alipay_submission_scope = scope
        if not self._alipay_app_recheck_required:
            try:
                self._android_wait_for_alipay_success(tag)
            except AlipayAppPaymentUnconfirmedError:
                retry_allowed = getattr(self, "_can_retry_unconfirmed_prepayment", None)
                if not return_home and callable(retry_allowed) and retry_allowed():
                    raise
                self._alipay_app_recheck_required = True
        if self._alipay_app_recheck_required:
            self._android_recheck_alipay_after_app_error(tag)
            if return_home:
                self._android_back_to_home(tag)
            return
        return_app = getattr(self, "_android_alipay_return_to_app", None)
        if callable(return_app) and return_app(tag) is True:
            if return_home:
                self._android_back_to_home(tag)
            return
        time.sleep(2)
        for _ in range(3):
            texts = self._android_get_all_texts(self.client)
            if not any("打開" in t or "打开" in t for t in texts):
                break
            open_label = "打開" if any("打開" in t for t in texts) else "打开"
            self._android_safari_click_by_text(open_label, 336, 429, exact=True)
            logger.info(f"【{tag}】已点击'{open_label}'返回 App")
            time.sleep(3)
        texts = self._android_get_all_texts(self.client)
        if any("Return to Merchant" in t for t in texts):
            self._android_safari_click_by_text("Return to Merchant", 196, 385)
            time.sleep(3)
            texts = self._android_get_all_texts(self.client)
            if any("打開" in t or "打开" in t for t in texts):
                open_label = "打開" if any("打開" in t for t in texts) else "打开"
                self._android_safari_click_by_text(open_label, 336, 429, exact=True)
                time.sleep(5)
        if return_home:
            self._android_back_to_home(tag)

    def _android_wait_and_close_safari_alert(self, tag, wait_seconds=12):
        """每次识别网址无效弹窗后动态点好，连续3秒无弹窗才允许继续支付。

        弹窗次数不固定；按调用方预算等待，默认12秒，付款前共用90秒加载预算。
        好按钮暂未加载则继续等待；页面读取为空不视为已消失，不盲点付款。
        返回值仅表示是否关闭过弹窗，超过预算仍未稳定消失才抛错。
        """
        alert_kw = ("打不开", "网址无效", "無法連接", "Safari浏览器打不开")
        deadline = time.monotonic() + wait_seconds
        clear_since = None
        closed = False
        next_log = time.monotonic() + 10
        while time.monotonic() < deadline:
            texts = self._android_get_all_texts(self.client)
            if any(any(k in t for k in alert_kw) for t in texts):
                clear_since = None
                if self._android_safari_click_by_text("好", 338, 440, exact=True, allow_fallback=False):
                    logger.info(f"【{tag}】已动态坐标点击 Safari 弹窗'好'")
                    closed = True
            elif texts:
                if clear_since is None:
                    clear_since = time.monotonic()
                if time.monotonic() - clear_since >= 3:
                    return closed
            else:
                clear_since = None
            if time.monotonic() >= next_log:
                logger.info(f"【{tag}】等待Safari页面加载或弹窗清理，剩余{max(0, deadline - time.monotonic()):.0f}秒")
                next_log = time.monotonic() + 10
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
        raise TimeoutError(f"{tag}: Safari页面未加载或弹窗未稳定消失，停止支付")

