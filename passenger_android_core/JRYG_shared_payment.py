"""香港Android乘客UI共用支付：后付渠道选择、银行卡/OTP、Alipay HK及返回App。

仅操作当前Android客户端，不登录司机接口、不提交司机账单。支付步骤提交不代表
订单到账；调用方仍需核验订单支付状态。预付已打开支付页时不重复确认或返回首页。
订单用例经_android_complete_payment委托_android_pay，包车预付通过submitted阶段复用；
公共启动和地址设置不在支付模块内执行，避免付款阶段重新启动或重新下单。
"""

import re
import time

from .JRYG_logger import logger


class AlipayPaymentTapUncertainError(RuntimeError):
    """付款点击已发出但响应异常，调用方只能等待结果，不能再次提交。"""


class HKAndroidPaymentMixin:
    """由AndroidBase继承，所有香港Android用例共享同一支付入口。"""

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

    def _android_wait_and_click_alipay_pay_now(self, tag, wait_seconds=90):
        """空WebView也先探测成功结果；弹窗清理分段等待，付款仅提交一次。"""
        deadline = time.monotonic() + wait_seconds
        logger.info(f"【{tag}】等待Alipay HK支付页加载，最多{wait_seconds}秒，不重复确认支付")
        while time.monotonic() < deadline:
            self._android_alipay_payment_page_left(tag)
            result = self._android_alipay_result(tag, deadline)
            if result[0] in ("success", "pending_success"):
                return result
            if self._android_alipay_payment_page_left(tag):
                return None
            if getattr(self, "_alipay_pay_now_submitted", False):
                return None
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

    def _android_complete_alipay_payment(self, tag, *, return_home=True):
        """渠道多源确认或同单只读兜底；返回App不等于已支付，不重新提交。"""
        self._alipay_next_visual_probe = 0
        self._alipay_return_attempted = False
        scope = (getattr(self, "current_order_no", None), return_home)
        if getattr(self, "_alipay_submission_scope", None) != scope:
            self._alipay_pay_now_submitted = False
            self._alipay_browser_panel_dismissed = False
            self._alipay_success_pending = False
            self._alipay_browser_seen = False
            self._alipay_payment_page_left = False
            self._alipay_submission_scope = scope
        result = self._android_wait_and_click_alipay_pay_now(tag)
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
            time.sleep(min(2, max(0, deadline - time.monotonic())))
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

