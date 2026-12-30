"""Android 公共支付步骤；银行卡、OTP、Alipay 不重复提交。

共用渠道入口来自Android，设备定位由Android实现；渠道提交不能替代司机同单到账。
"""

from contextlib import contextmanager
from pathlib import Path
import re
import time
import xml.etree.ElementTree as ET

from passenger_android_core.JRYG_android_ui import AndroidElement, normalized_tree
from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_shared_payment import AlipayPaymentTapUncertainError, HKAndroidPaymentMixin
from passenger_android_core.JRYG_android_ui_base import AndroidBase
from passenger_android_core.JRYG_logger import logger


class AndroidOTPNotReadyError(RuntimeError):
    """OTP页面切换或键盘重排暂未就绪，只允许只读等待。"""


class AndroidPaymentMixin(HKAndroidPaymentMixin):
    """适配Android卡表单与支付宝页面，保留共享入口的预付/后付区分。"""

    def _android_select_postpaid_channel(self, tag, payment):
        """后付费用页选择指定渠道并确认，不适用于预付确认并呼叫。"""
        texts = self._android_get_all_texts(self.client)
        joined = "".join(texts)
        non_empty = [t for t in texts if t.strip()]
        logger.info(f"【{tag}】支付页文本数量={len(non_empty)}, 内容={non_empty[:10]}")
        # 如果已经在 Alipay 支付页（沙箱 WebView），跳过渠道选择
        # WebView 页面 uiautomator 能读到的文本很少
        if len(non_empty) <= 6 and ("loading" in joined.lower()
                or "simulation" in joined.lower() or "wallet" in joined.lower()
                or "Pay Now" in joined):
            logger.info(f"【{tag}】已在Alipay沙箱支付页，跳过渠道选择")
            return
        # 费用页支付方式可能在下方，向上滑动卡片露出支付选项
        label = "Alipay HK" if payment == "alipay" else "信用卡或扣帳卡"
        texts = self._android_get_all_texts(self.client)
        if not any(label in t for t in texts):
            logger.info(f"【{tag}】支付方式未显示，向上滑动卡片")
            w, h = self.client.window_size()
            self.client.swipe(w // 2, int(h * 0.65), w // 2, int(h * 0.30), 0.5)
            time.sleep(2)
        if payment == "bankcard":
            self._click_text(E.BANKCARD_KEYWORDS)
            time.sleep(2)
        elif not any(text.strip() == "Alipay HK" for text in self._android_get_all_texts(self.client)):
            raise RuntimeError("后付默认 Alipay HK 渠道未确认，禁止付款")
        self._click_text(["確認支付", "确认支付"])

    def _android_cvv_field(self):
        """获取CVV输入框控件。"""
        return self._android_labelled_card_field(["CVV"])

    def _android_labelled_card_field(self, placeholders):
        """浮动标签导致hint清空时按同父标签定位，禁止按输入框顺序猜测。"""
        labels = {
            ("CVV",): ("CVV", "CVV 碼", "CVV码", "CVV Code"),
            ("卡號", "卡号", "Card Number"): ("卡號", "卡号", "Card Number"),
            ("月 / 年", "月/年", "MM/YY", "Expiry"): ("有效期", "Expiry", "Expiry Date"),
            ("持卡人姓名", "Name"): ("持卡人姓名", "Name", "Cardholder Name"),
        }.get(tuple(placeholders))
        if labels is None:
            return []
        root = self._android_payment_guard()
        texts = {node.get("text") or node.get("content-desc") or "" for node in root.iter()}
        if not any(keyword in text for keyword in E.BANK_PAGE_KEYWORDS for text in texts):
            raise RuntimeError(f"Android {placeholders[0]}当前不是信用卡表单，禁止填写")
        condition = " or ".join(f"@text='{label}'" for label in labels)
        locator = (
            "//*[@class='android.webkit.WebView']//*[@class='android.widget.TextView' and "
            f"({condition})]"
            "/parent::*[count(*[@class='android.widget.EditText'])=1]/*[@class='android.widget.EditText']"
        )
        fields = self.client.driver.find_elements("xpath", locator)
        if not fields:
            return []
        if (len(fields) != 1 or not fields[0].is_displayed() or not fields[0].is_enabled()
                or fields[0].get_attribute("class") != "android.widget.EditText"):
            raise RuntimeError(f"Android {placeholders[0]}同容器输入框不唯一或不可用，禁止填写")
        return [AndroidElement(self.client, fields[0])]

    BANKCARD_FIELDS = (
        (("卡號", "卡号", "Card Number"), "cardNo-element", "卡號"),
        (("月 / 年", "月/年", "MM/YY", "Expiry"), "expiryDate-element", "月 / 年"),
        (("CVV",), "cardCVV-element", "CVV 碼"),
        (("持卡人姓名", "Name"), "cardHolderName-element", "持卡人姓名"),
    )

    def _android_native_card_field(self, placeholders):
        fields = self.client(className="android.widget.EditText").find_elements()
        matched = [field for field in fields if any(
            placeholder.lower() in (field.label + " " + (field.native.get_attribute("hint") or "")).lower()
            for placeholder in placeholders)]
        return matched or self._android_labelled_card_field(placeholders)

    @contextmanager
    def _android_bankcard_web_context(self):
        self._android_payment_guard()
        driver = self.client.driver
        context = "WEBVIEW_" + self.order_settings["packages"]["passenger_hk"]
        if context not in driver.contexts:
            raise RuntimeError("Android 银行卡WebView上下文缺失，禁止输入")
        try:
            driver.switch_to.context(context)
            yield driver
        finally:
            driver.switch_to.context("NATIVE_APP")

    def _android_web_card_fields(self, driver):
        expected_url = getattr(self, "_bankcard_webview_url", None)
        if expected_url and driver.current_url != expected_url:
            raise RuntimeError("Android 银行卡支付页面已变化，禁止复用其他支付页")
        result = {}
        for placeholders, identifier, hint in self.BANKCARD_FIELDS:
            fields = driver.find_elements("id", identifier)
            if not fields:
                return None
            if (len(fields) != 1 or fields[0].tag_name.lower() != "input"
                    or fields[0].get_attribute("placeholder") != hint
                    or not fields[0].is_displayed() or not fields[0].is_enabled()
                    or fields[0].get_attribute("readonly") in ("true", "readonly")):
                raise RuntimeError("Android 银行卡DOM输入框不唯一或不可编辑，禁止填写")
            result[placeholders] = fields[0]
        return result

    def _android_bankcard_controls_ready(self):
        native = [self._android_native_card_field(list(placeholders))
                  for placeholders, _, _ in self.BANKCARD_FIELDS]
        if all(len(fields) == 1 and fields[0].native.is_displayed() and fields[0].native.is_enabled()
               for fields in native):
            self._bankcard_use_webview = False
            return True
        if any(len(fields) > 1 for fields in native):
            raise RuntimeError("Android 银行卡原生输入框不唯一，禁止填写")
        context = "WEBVIEW_" + self.order_settings["packages"]["passenger_hk"]
        if context not in self.client.driver.contexts:
            return False
        with self._android_bankcard_web_context() as driver:
            fields = self._android_web_card_fields(driver)
            if fields is None:
                return False
            self._bankcard_webview_url = driver.current_url
            self._bankcard_use_webview = True
            logger.info("银行卡四个DOM字段已唯一核验，使用WebView输入，不改变支付提交次数")
            return True

    def _fill_payment_field(self, placeholders, value):
        """按唯一原生或已核实DOM字段填写，回读实际值，不输出付款数据。"""
        if getattr(self, "_bankcard_use_webview", False):
            with self._android_bankcard_web_context() as driver:
                fields = self._android_web_card_fields(driver)
                if fields is None or tuple(placeholders) not in fields:
                    raise RuntimeError("Android 银行卡DOM字段已变化，禁止填写或提交")
                field = fields[tuple(placeholders)]
                field.clear()
                field.send_keys(value)
                actual = re.sub(r"[\s/]+", "", field.get_attribute("value") or "")
                if actual != re.sub(r"[\s/]+", "", value):
                    raise RuntimeError("Android 银行卡DOM输入回读不一致，禁止提交")
            self.client.dismiss_keyboard()
            return
        fields = self._wait(lambda: self._android_native_card_field(placeholders),
                            f"Android 支付输入框未定位：{placeholders}", timeout=15)
        if len(fields) != 1:
            raise RuntimeError("Android 支付输入框不唯一，禁止填写及提交")
        fields[0].set_text(value)
        self.client.dismiss_keyboard()

    def _android_record_bankcard_wait_failure(self, attempt, exc):
        """重启前保存每次等待失败现场，取证异常不覆盖原失败。"""
        record = {"attempt": attempt, "error": str(exc)}
        records = list(getattr(self, "_bankcard_wait_failures", []))
        records.append(record)
        self._bankcard_wait_failures = records
        try:
            directory = Path(__file__).resolve().parents[2] / "report/diagnostics"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"bankcard_wait_{time.time_ns()}_{attempt}.png"
            self.client.screenshot(str(path))
            record["screenshot"] = str(path)
        except Exception as evidence_exc:
            record["screenshot_error"] = type(evidence_exc).__name__
            logger.warning("银行卡表单第%s次等待失败截图不可用：%s", attempt, type(evidence_exc).__name__)

    def _android_restart_for_bankcard_wait(self, tag, retry):
        """只终止并重新打开已配置的乘客App，不重建会话或点击付款。"""
        logger.warning("【%s】银行卡表单重试%s/2：关闭并重新打开乘客App，不重新下单或点击支付", tag, retry)
        self._android_restart_passenger_for_payment()

    def _android_wait_bankcard_form(self, tag):
        """首次等待及额外两次重启检测；付款结果未知时不得再次提交。"""
        message = "Android 银行卡表单未出现"
        self._bankcard_payment_uncertain = False

        def ready():
            texts = self._android_get_all_texts(self.client)
            uncertain = (*E.PAYMENT_UNCONFIRMED_KEYWORDS, "我們仍然無法確認您的付款")
            if any(keyword in text for text in texts for keyword in uncertain):
                self._bankcard_payment_uncertain = True
                retry_allowed = getattr(self, "_can_retry_unconfirmed_prepayment", None)
                if callable(retry_allowed) and retry_allowed():
                    raise RuntimeError("预付页面显示付款记录或退款结果待核对")
                return False
            if not any(keyword in text for text in texts for keyword in E.BANK_PAGE_KEYWORDS):
                return False
            if self._bankcard_payment_uncertain:
                raise RuntimeError("Android 本单曾出现付款结果未知，重启后仍须核对付款记录，禁止再次提交")
            self._android_payment_guard()
            return self._android_bankcard_controls_ready()

        for attempt in range(1, 4):
            try:
                return self._wait(ready, message, timeout=15)
            except TimeoutError as exc:
                if str(exc) != message:
                    raise
                self._android_record_bankcard_wait_failure(attempt, exc)
                if attempt == 3:
                    detail = "；页面曾提示付款结果未知，须核对付款记录" if self._bankcard_payment_uncertain else ""
                    raise TimeoutError(f"{message}：首次等待及2次App重启重试均未恢复{detail}，未重复提交支付") from exc
                self._android_restart_for_bankcard_wait(tag, attempt)

    def _android_fill_bank_card_form(self, tag):
        """表单未出现时最多重启重试两次；卡表单和OTP仍只提交一次。"""
        self._android_wait_bankcard_form(tag)
        for placeholders, value in (
            (["卡號", "卡号", "Card Number"], E.TEST_CARD_NUMBER),
            (["月 / 年", "月/年", "MM/YY", "Expiry"], E.TEST_CARD_EXPIRY),
            (["CVV"], E.TEST_CARD_CVV), (["持卡人姓名", "Name"], E.TEST_CARD_HOLDER),
        ):
            self._fill_payment_field(placeholders, value)
        def pay_ready():
            """pay_ready方法。"""
            self._android_payment_guard()
            return self.client(textContains="請支付").exists
        self._wait(pay_ready, "Android卡表单收键盘后支付按钮5秒内未就绪，未提交付款", timeout=5)
        try:
            self._click_text(["請支付"])
        except Exception as exc:
            raise RuntimeError("Android卡支付点击响应未确认，禁止重复提交付款") from exc
        self._android_handle_otp_page(tag)
        return True

    _android_otp_value_confirmed = staticmethod(AndroidBase._android_otp_value_confirmed)

    @staticmethod
    def _android_otp_form(root, *, require_button=True):
        """输入阶段允许验证按钮被键盘遮挡，提交阶段必须有唯一可见验证按钮。"""
        def visible(node):
            """判断节点是否可见。"""
            bounds = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", node.get("bounds", ""))
            if not bounds or node.get("displayed", "true") != "true":
                return False
            x1, y1, x2, y2 = map(int, bounds.groups())
            return x2 > x1 and y2 > y1

        fields = [node for node in root.iter() if "EditText" in node.get("class", node.tag) and visible(node)]
        if not fields:
            raise AndroidOTPNotReadyError("Android OTP输入框暂未展示")
        if len(fields) != 1 or fields[0].get("enabled") != "true":
            raise RuntimeError("Android OTP输入框缺失、不唯一或不可输入")
        parents = {child: parent for parent in root.iter() for child in parent}
        form = parents.get(fields[0])
        titles = {"Sandbox Test Page", "One-Time Password (OTP)"}
        while form is not None:
            texts = {node.get("text") or node.get("content-desc") or "" for node in form.iter()}
            if titles.issubset(texts):
                break
            form = parents.get(form)
        if form is None:
            raise AndroidOTPNotReadyError("Android OTP同表单沙箱标题暂未就绪")
        ancestor = form
        while ancestor is not None and not ancestor.get("class", ancestor.tag).endswith("WebView"):
            ancestor = parents.get(ancestor)
        if ancestor is None:
            raise RuntimeError("Android OTP不在已确认WebView表单内")
        buttons = [node for node in form.iter()
                   if (node.get("text") or node.get("content-desc")) == "Verify & Proceed"]
        if len(buttons) > 1:
            raise RuntimeError("Android OTP同表单验证按钮不唯一")
        if require_button and (not buttons or not visible(buttons[0])):
            raise AndroidOTPNotReadyError("Android OTP同表单验证按钮暂未可见")

        field_path = "//*[@class='android.webkit.WebView']//*[@class='android.widget.EditText' and @hint='e.g. 123456']"
        button_path = (
            "//*[@class='android.webkit.WebView']//*[@class='android.widget.Button' and "
            "(@text='Verify & Proceed' or @content-desc='Verify & Proceed')]"
        )
        return field_path, button_path if buttons else None, "e.g. 123456"

    def _android_payment_guard(self, *, allow_browser=False, tolerate_loading=False):
        """检查支付前台、系统弹窗及失败文案；不会授权、切换应用或点击业务控件。"""
        package = self.client.driver.current_package
        allowed = {self.order_settings["packages"]["passenger_hk"]}
        if allow_browser:
            allowed.update({"com.android.chrome", "com.android.browser"})
        if package not in allowed:
            raise RuntimeError("Android 支付App不在前台，停止，不重复提交")
        try:
            source = self.client.driver.page_source
            root = normalized_tree(source, package)
        except Exception:
            if tolerate_loading:
                return None
            raise RuntimeError("Android 支付控件树读取失败，不重复提交") from None
        if any(node.tag == "XCUIElementTypeAlert" and node.get("visible") == "true" for node in root.iter()):
            raise RuntimeError("Android 支付页面存在弹窗，停止，不重复提交")
        texts = [node.get("label", "") for node in root.iter()
                 if node.get("visible") == "true" and node.tag != "XCUIElementTypeTextField" and node.get("label")]
        uncertain = (*E.PAYMENT_UNCONFIRMED_KEYWORDS, "我們仍然無法確認您的付款")
        if any(keyword in text for text in texts for keyword in uncertain):
            raise RuntimeError("Android 付款记录或退款结果待核对，停止，不重复提交")
        failures = ("Payment Failed", "Incorrect OTP", "Authentication Failed",
                    "支付失敗", "支付失败", "驗證失敗", "验证失败")
        if any(re.search(r"\b(?:FAILED|FAILURE|UNSUCCESSFUL|CANCELLED)\b", text, re.I)
               or any(keyword in text for keyword in failures) for text in texts):
            raise RuntimeError("Android UI 支付失败，禁止重复提交")
        return ET.fromstring(source)

    def _android_otp_controls(self, previous=None, *, require_button=False, root=None):
        """获取OTP输入框和按钮控件。"""
        root = root if root is not None else self._android_payment_guard()
        field_path, button_path, placeholder = self._android_otp_form(
            root, require_button=require_button or previous is None)
        fields = self.client.driver.find_elements("xpath", field_path)
        if not fields:
            raise AndroidOTPNotReadyError("Android OTP真实输入控件暂未就绪")
        if len(fields) != 1 or not fields[0].is_enabled():
            raise RuntimeError("Android OTP真实输入控件不唯一或不可用")
        if not fields[0].is_displayed():
            raise AndroidOTPNotReadyError("Android OTP真实输入控件暂未可见")
        field = fields[0]
        if field.get_attribute("hint") != placeholder:
            raise RuntimeError("Android OTP输入框精确占位标识不符")
        if previous is not None and field.id != previous.id:
            raise RuntimeError("Android OTP输入控件已变化，禁止重新输入或提交")
        button = None
        if require_button:
            buttons = self.client.driver.find_elements("xpath", button_path)
            if (len(buttons) != 1 or not buttons[0].is_displayed() or not buttons[0].is_enabled()
                    or (buttons[0].text or buttons[0].get_attribute("content-desc")) != "Verify & Proceed"):
                raise RuntimeError("Android OTP精确验证按钮不唯一或不可用")
            button = buttons[0]
        return field, button, placeholder

    def _android_wait_otp_ready(self, tag):
        """等待OTP输入框就绪。"""
        def ready():
            """判断条件是否满足。"""
            root = self._android_payment_guard(tolerate_loading=True)
            if root is None:
                return False
            try:
                return self._android_otp_controls(root=root)
            except Exception:
                return False
        logger.info("【%s】Android只读等待同表单唯一可用OTP框，最多30秒", tag)
        return self._wait(ready, f"{tag}: Android OTP框30秒内未就绪，未清空、输入或提交", timeout=30)

    def _android_wait_otp_value(self, field, expected, tag, *, clearing=False):
        """等待OTP输入框值匹配预期。"""
        def confirmed():
            """判断OTP是否已确认。"""
            try:
                _, _, placeholder = self._android_otp_controls(field)
                value = field.text
            except AndroidOTPNotReadyError:
                return False
            except Exception as exc:
                raise RuntimeError(f"{tag}: Android OTP目标控件或回读异常，不提交验证") from exc
            if clearing:
                return value in ("", placeholder)
            return self._android_otp_value_confirmed(value, expected, placeholder)
        self._wait(confirmed, f"{tag}: Android OTP回读未确认，禁止提交验证", timeout=5)

    def _android_wait_same_otp_controls(self, field, tag, *, require_button=False):
        """等待同单OTP控件就绪。"""
        timeout = 15 if require_button else 5
        def ready():
            """判断条件是否满足。"""
            try:
                return self._android_otp_controls(field, require_button=require_button)
            except AndroidOTPNotReadyError:
                return False
            except RuntimeError:
                return False
        return self._wait(ready, f"{tag}: Android OTP页面重排{timeout}秒内未就绪，未继续操作", timeout=timeout)

    def _android_handle_otp_page(self, tag):
        """与Android相同门禁：就绪→同元素清空回读→输入回读→复核→单次提交。"""
        field, _, placeholder = self._android_wait_otp_ready(tag)
        code = E.OTP_DEFAULT_CODE
        if not isinstance(code, str) or not code.strip() or code == placeholder:
            raise RuntimeError("Android OTP配置无效，禁止输入或提交")
        try:
            field.click()
        except Exception as exc:
            raise RuntimeError(f"{tag}: Android OTP聚焦响应未确认，未清空、输入或提交") from exc
        self._android_wait_same_otp_controls(field, tag)
        try:
            field.clear()
        except Exception as exc:
            raise RuntimeError(f"{tag}: Android OTP清空失败，未输入或提交") from exc
        self._android_wait_otp_value(field, None, tag, clearing=True)
        logger.info("【%s】Android OTP清空回读通过（内容不记录）", tag)
        try:
            field.send_keys(code)
        except Exception:
            raise RuntimeError(f"{tag}: Android OTP输入响应未确认，不重复输入或提交") from None
        self._android_wait_otp_value(field, code, tag)
        logger.info("【%s】Android OTP实际值回读一致（内容不记录）", tag)
        try:
            self.client.dismiss_keyboard()
            _, button, _ = self._android_wait_same_otp_controls(field, tag, require_button=True)
            if not self._android_otp_value_confirmed(field.text, code, placeholder):
                raise RuntimeError("OTP提交前输入已变化")
        except Exception as exc:
            raise RuntimeError(f"{tag}: Android OTP提交前核验失败，禁止提交") from exc
        try:
            button.click()
        except Exception:
            raise RuntimeError(f"{tag}: Android 验证点击已发出但响应未确认，不重复提交") from None
        logger.info("【%s】Android OTP提交前核验通过，单次点击Verify & Proceed", tag)
        self._wait_payment_exit(E.OTP_PAGE_KEYWORDS, require_success=False)

    def _wait_payment_exit(self, page_keywords, require_success):
        """要求显式成功或按参数允许退出原支付页，失败文案始终优先拒绝。"""
        def finished():
            """区分失败、SUCCESS及页面退出；空页面不能当作支付步骤完成。"""
            root = self._android_payment_guard(allow_browser=True, tolerate_loading=True)
            if root is None:
                return False
            texts = [node.get("text") or node.get("content-desc") or "" for node in root.iter()
                     if node.get("displayed", "true") == "true" and "EditText" not in node.get("class", node.tag)]
            texts = [text for text in texts if text.strip()]
            failure = ("FAILED", "FAILURE", "UNSUCCESSFUL", "CANCELLED", "Payment Failed",
                       "Incorrect OTP", "Authentication Failed", "支付失敗", "支付失败", "驗證失敗", "验证失败")
            if any(re.search(r"\b(?:FAILED|FAILURE|UNSUCCESSFUL|CANCELLED)\b", text, re.I)
                   or any(keyword in text for keyword in failure[4:]) for text in texts):
                raise RuntimeError("Android UI 支付失败，禁止重复提交")
            if any(re.search(r"\bSUCCESS\b", text, re.I) or "交易成功" in text for text in texts):
                return True
            if any(keyword in text for text in texts for keyword in ("查詢結果中", "查询结果中")):
                return False
            if any(node.get("resource-id", "").endswith(":id/tip_loading")
                   and node.get("displayed", "true") == "true" for node in root.iter()):
                return False
            return bool(texts) and not require_success and not any(
                keyword in text for text in texts for keyword in page_keywords)
        self._wait(finished, "Android 支付结果未确认，禁止冒充通过", timeout=45)
        self._click_text(["打開", "打开"], exact=True, required=False)

    def _android_visual_alipay_pay_now(self, tag, deadline):
        from passenger_android_core.JRYG_alipay_visual import click_bound_pay_now

        return click_bound_pay_now(self, tag, deadline)

    def _android_alipay_bound_order(self):
        """接受已提交后付或预付场景的当前订单，要求乘客、调度及司机会话一致。"""
        postpaid = (self.CAR_TYPE == "meter"
                    and getattr(self, "_postpaid_submission_started", False) is True)
        prepaid = (self.CAR_TYPE in ("charter", "online")
                   and getattr(self, "_prepayment_submission_started", False) is True)
        if not postpaid and not prepaid:
            return None
        order_no = getattr(self, "current_order_no", None)
        api = getattr(self, "driver_api", None)
        if (not isinstance(order_no, str) or not re.fullmatch(r"[A-Z0-9]{12}", order_no)
                or not re.search(r"[A-Z]", order_no) or not re.search(r"[0-9]", order_no)
                or order_no != getattr(self, "_api_bound_order_no", None)
                or order_no != getattr(api, "order_no", None)
                or order_no in getattr(self, "_completed_orders_before_run", set())):
            return None
        return order_no

    def _android_alipay_same_order_paid(self, tag):
        """复用已登录司机会话查询tripDetail；不找历史单、不登录或提交收款。

        预付场景（包车/网约车经济型）：支付成功后订单状态尚未到达 completed(8)，
        只要 pay_status==1 即可确认支付完成。
        后付场景（打表）：仍要求 order_status==8 且 pay_status==1。
        """
        order_no = self._android_alipay_bound_order()
        if not order_no:
            return False
        try:
            detail = self.driver_api.get_trip_detail(order_no)
        except Exception:
            logger.warning("【%s】Alipay同订单只读查询暂未确认，保留提交标记，不重复付款", tag)
            return False
        if not (isinstance(detail, dict) and detail.get("order_no") == order_no
                and type(detail.get("pay_status")) is int and detail["pay_status"] == 1):
            return False
        if self.CAR_TYPE in ("charter", "online"):
            logger.info("【%s】预付场景同单到账确认：pay_status==1，order_status=%s",
                        tag, detail.get("order_status"))
            return True
        return type(detail.get("order_status")) is int and detail["order_status"] == 8

    def _android_alipay_return_to_app(self, tag, *, allow_unconfirmed=False):
        """渠道成功后返回App；结果未知时仅允许可靠绑定单返回继续只读核验。"""
        from passenger_android_core.JRYG_alipay_result import BROWSER_PACKAGES

        if allow_unconfirmed:
            # 后付需要绑定订单才允许返回；预付已提交支付时允许返回等待下单结果
            prepaid_submitted = (self.CAR_TYPE in ("charter", "online")
                                 and getattr(self, "_prepayment_submission_started", False) is True)
            if not prepaid_submitted and not self._android_alipay_bound_order():
                return False
        driver = self.client.driver
        if driver.current_package == E.PASSENGER_BUNDLE_ID:
            return True
        if driver.current_package not in BROWSER_PACKAGES:
            return False
        texts = self._android_get_all_texts(self.client)
        for label in ("打開", "打开"):
            if any(text.strip() == label for text in texts):
                if self._android_open_passenger_dialog(label) is True:
                    self._wait(lambda: driver.current_package == E.PASSENGER_BUNDLE_ID,
                               "Alipay返回乘客App未确认，停止，不重复支付", timeout=10)
                    return True
        self.client.app_activate(E.PASSENGER_BUNDLE_ID)
        self._wait(lambda: driver.current_package == E.PASSENGER_BUNDLE_ID,
                   "Alipay切回乘客App未确认，停止，不重复支付", timeout=10)
        logger.info("【%s】已返回乘客App；仅继续结果查询，不点击支付或重新下单", tag)
        return True

    def _android_open_passenger_dialog(self, label):
        """标题确认返回乘客App，按原生确认按钮ID排除同文案子节点。"""
        driver = self.client.driver
        package = driver.current_package
        if package not in ("com.vivo.browser", "com.android.chrome", "com.android.browser"):
            return None
        root = ET.fromstring(driver.page_source)
        nodes = self._login_visible(root)
        titles = [node for node in nodes if node.get("resource-id", "").split("/")[-1] == "alertTitle"]
        if not titles:
            return None
        texts = [(node.get("text") or node.get("content-desc") or "") for node in titles]
        if len(titles) != 1 or not any(name in texts[0] for name in ("陽光出行", "阳光出行")):
            raise RuntimeError("Android打开应用弹窗目标不符，禁止点击")
        buttons = [node for node in nodes if node.get("resource-id") == "android:id/button1"]
        if (len(buttons) != 1 or buttons[0].get("class", buttons[0].tag) != "android.widget.Button"
                or (buttons[0].get("text") or buttons[0].get("content-desc")) != label
                or buttons[0].get("enabled") != "true"):
            raise RuntimeError("Android返回乘客App的确认按钮缺失、不唯一或不可用")
        elements = self.client(resourceId="android:id/button1").find_elements()
        if (len(elements) != 1 or elements[0].label != label
                or elements[0].native.get_attribute("class") != "android.widget.Button"):
            raise RuntimeError("Android返回App弹窗已改变，禁止点击")
        try:
            elements[0].click()
        except Exception as exc:
            raise RuntimeError("Android返回App点击响应未确认，禁止重复点击或支付") from exc
        logger.info("Android已单次点击返回乘客App的原生确认按钮")
        return True

    def _android_safari_click_by_text(self, text_kw, fallback_x, fallback_y, exact=False, allow_fallback=True):
        """兼容共享浏览器接口，只点击原生唯一控件，任何场景均不使用Android兜底坐标。"""
        if text_kw in ("打開", "打开") and exact:
            handled = self._android_open_passenger_dialog(text_kw)
            if handled is not None:
                return handled
        if text_kw == "Pay Now":
            exact = True
        try:
            if text_kw == "Pay Now":
                root = self.client.source(format="xml")
                if "XCUIElementTypeAlert" in root:
                    return False
            elements = self.client(**{"text" if exact else "textContains": text_kw}).find_elements()
        except Exception:
            elements = []
        if len(elements) > 1:
            raise RuntimeError("Android 支付控件不唯一，禁止点击")
        if elements:
            try:
                elements[0].click()
                return True
            except Exception as exc:
                if text_kw == "Pay Now":
                    raise AlipayPaymentTapUncertainError("Pay Now点击已发出，禁止重复提交") from exc
                return False
        # UiSelector 定位失败时，遍历 page_source XML 按 text 属性匹配可点击 Button 节点
        if not elements and text_kw == "Pay Now":
            return self._android_click_pay_now_from_xml(text_kw)
        return False

    def _android_click_pay_now_from_xml(self, text_kw):
        """WebView 内 UiSelector 可能定位不到 Button，直接解析 page_source XML 匹配按钮 bounds 点击。"""
        try:
            source = self.client.driver.page_source
            root = ET.fromstring(source)
        except Exception:
            logger.warning("【Pay Now XML兜底】page_source 解析失败")
            return False
        # 收集所有 text 精确匹配且 clickable=true 的节点
        matches = []
        visible_texts = []
        for node in root.iter():
            txt = (node.get("text") or "").strip()
            if not txt:
                continue
            if node.get("displayed", "true") == "true":
                visible_texts.append(txt)
            if txt == text_kw and node.get("clickable") == "true" and node.get("displayed", "true") == "true":
                bounds_str = node.get("bounds", "")
                m = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_str)
                if m:
                    x1, y1, x2, y2 = map(int, m.groups())
                    if x2 > x1 and y2 > y1:
                        matches.append((node, x1, y1, x2, y2))
        if not matches:
            logger.warning("【Pay Now XML兜底】页面未找到可点击的 '%s' 按钮；可见文本: %s",
                           text_kw, visible_texts[:20])
            return False
        if len(matches) > 1:
            logger.error("【Pay Now XML兜底】找到 %d 个 '%s' 按钮，禁止点击；可见文本: %s",
                         len(matches), text_kw, visible_texts[:20])
            raise RuntimeError("Android 支付控件不唯一，禁止点击")
        _, x1, y1, x2, y2 = matches[0]
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        logger.info("【Pay Now XML兜底】UiSelector 未定位到按钮，从 XML bounds 点击 (%d,%d)", cx, cy)
        try:
            self.client.driver.tap([(cx, cy)])
        except Exception as exc:
            raise AlipayPaymentTapUncertainError("Pay Now XML兜底点击已发出，禁止重复提交") from exc
        return True

