"""
港版 iOS 乘客 UI 与司机接口/UI 辅助流转 —— 参数化基类
==============================================================================
所有车型+支付方式的组合用例继承本基类，只需设置类属性：
  CAR_TYPE  : 车型（"meter"=打錶的士 / "charter"=包車價的士）
  PAYMENT   : 支付方式（"cash" / "epayment" / "alipay" / "bankcard"）

流程：
  阶段 0（辅助）：接口模式仅登录查遗留单；UI 后端沿用原出车准备
  阶段 1（UI）  ：乘客端处理遗留订单与未支付状态
  阶段 2（UI）  ：配置起终点、车型、支付方式 → 确认呼叫与下单
  阶段 3（辅助）：下单成功后接口出车与位置上报 → 接单 → 查看车牌和名称 → 流转并确认账单
  阶段 4（UI）  ：乘客实际支付 → 查询本次订单完成且已支付

注意：
  1. 接口模式不比对固定司机身份或乘客尾号，不依赖司机页面提示。
  2. 详情不强制回传订单号，但明确返回其他订单仍停止；不重复下单或付款。
  3. 兼容 UI 后端；测试车费与附加费沿用 driver 配置。
==============================================================================
"""

import os
import re
import sys
import time

import pytest
import wda

# 公共订单编排集中在ui_framework，cases只定义场景参数；上一级为项目根。
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# 导入港版 iOS 自动化配置（设备信息、目录路径等）
from ui_framework.JRYG_config import SETTINGS
# 导入统一日志记录器，全流程日志输出
from ui_framework.JRYG_logger import logger
# 导入 iOS 自动化公共基类，提供设备连接、地址搜索、车型选择、支付等通用操作
from ui_framework.JRYG_ios_ui_base import iOSBase
# 导入 UI 元素定位常量（XPath、关键词、坐标、测试数据）
from ui_framework import JRYG_ios_ui_elements as E
from ui_framework.JRYG_driver_runtime import resolve_runtime
from ui_framework.JRYG_driver_ui import DriverUIFlow, PHASE_NAMES, parser as driver_parser


class PassengerPageStateError(RuntimeError):
    """乘客真机登录或页面状态未确认，无法证明无遗留订单，不允许整例重试。"""


class PassengerExistingOrderError(RuntimeError):
    """批次发现已有订单，保留现场，不擅自取消、接续或付款。"""


# ==================== 车型/支付方式映射 ====================
# 车型标识 → 中文标签映射，用于日志输出
CAR_TYPE_LABELS = {
    "meter": "打錶的士",       # 按表计费
    "charter": "包車價的士",   # 固定一口价，先付後乘
}

# 支付方式标识 → 中文标签映射，用于日志输出
PAYMENT_LABELS = {
    "cash": "現金",            # 司机端确认收款后无需 App 端支付
    "epayment": "電子支付",    # 订单结束后走信用卡/扣帳卡支付流程
    "alipay": "Alipay HK",    # 订单结束后走 Safari AlipayHK 支付流程
    "bankcard": "信用卡/扣帳卡", # 银行卡表单 + 3DS OTP 验证流程
}


class TestOrderBase(iOSBase):
    """参数化乘客 UI 下单与司机接口/UI 辅助流转基类。

    子类设置 CAR_TYPE 和 PAYMENT；电子支付后付可用 FINAL_PAYMENT 选择渠道，无需重写流程。
    本基类不直接执行（__test__ = False），由子类继承后设置参数。
    """

    __test__ = False  # pytest 不收集基类本身，由子类继承后设置参数执行

    # ==================== 子类必须覆盖的类属性 ====================
    CAR_TYPE = ""   # 车型标识："meter"=打錶的士 / "charter"=包車價的士
    PAYMENT = ""    # 下单方式："cash" / "epayment" / "alipay" / "bankcard"
    FINAL_PAYMENT = ""  # 可选后付渠道："bankcard" / "alipay"；留空保持原用例行为。

    @property
    def order_settings(self):
        """提供本平台订单配置；Android子类覆盖以复用同一业务编排。"""
        return SETTINGS

    def _resolve_driver_runtime(self):
        """根据订单配置解析司机设备模式，不连接设备或读取司机接口会话。"""
        return resolve_runtime(self.order_settings)

    def _driver_parser(self):
        """提供司机参数解析器供统一校验费用及时限，平台子类可替换默认值。"""
        from ui_framework.JRYG_driver_runtime import driver_api_enabled
        return driver_parser(wda_url="") if driver_api_enabled(self.order_settings) else driver_parser()

    def _create_driver_flow(self, args):
        """创建司机辅助后端；乘客下单和支付始终使用 UI。"""
        from ui_framework.JRYG_driver_runtime import driver_api_enabled
        if driver_api_enabled(self.order_settings):
            from ui_framework.JRYG_driver_api import DriverAPIFlow
            return DriverAPIFlow(args)
        return DriverUIFlow(args)

    @property
    def final_payment(self):
        """解析后付渠道但不改下单PAYMENT；非法配置在任何UI订单动作前拒绝。"""
        if self.FINAL_PAYMENT:
            if self.CAR_TYPE != "meter" or self.PAYMENT != "epayment" or self.FINAL_PAYMENT not in ("bankcard", "alipay"):
                raise ValueError("FINAL_PAYMENT 仅支持打錶的士電子支付后付的 bankcard 或 alipay 渠道")
            return self.FINAL_PAYMENT
        return "bankcard" if self.PAYMENT == "epayment" else self.PAYMENT

    @classmethod
    def teardown_class(cls):
        """仅释放设备连接，保留司机 App 状态，不自动收车或取消订单。"""
        logger.info("【teardown】保留司机 App 出车状态，不自动收车")
        super().teardown_class()

    # ==================== 主测试方法 ====================

    def test_order_flow(self):
        """乘客 UI 下单 → 司机 UI 接单与滑动 → UI 确认账单与支付。"""
        self.completed_order_no = None
        self.order_resolution = None
        self.new_order_attempted = False
        self.retry_safe = False
        self._app_crashes = []  # 记录流转过程中的崩溃事件
        car_label = CAR_TYPE_LABELS.get(self.CAR_TYPE, self.CAR_TYPE)
        pay_label = PAYMENT_LABELS.get(self.PAYMENT, self.PAYMENT)
        tag = f"{car_label}+{pay_label}"
        channel = self.final_payment
        if self.FINAL_PAYMENT:
            tag += f"+后付{PAYMENT_LABELS[channel]}"

        assert self.CAR_TYPE, f"{tag}: 未设置 CAR_TYPE 类属性"
        assert self.PAYMENT, f"{tag}: 未设置 PAYMENT 类属性"
        stop_after = os.environ.get("HK_DRIVER_UI_STOP_AFTER", "submitted")
        assert stop_after in ("accepted", "submitted"), "HK_DRIVER_UI_STOP_AFTER 只能为 accepted 或 submitted"

        try:
            self._run_order_flow(tag, stop_after, car_label, pay_label)
        except Exception as exc:
            # 在释放接口session之前回查；只做诊断，不恢复付款或把UI失败改成通过。
            self._record_failed_order_resolution(tag)
            # 记录崩溃/异常现场
            self._ios_screenshot(
                f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_exception.png")
            crash_count = len(getattr(self, "_app_crashes", []))
            if crash_count > 0:
                logger.error(f"【{tag}】流程异常（{type(exc).__name__}: {exc}），"
                             f"且流转过程中记录了 {crash_count} 次崩溃事件")
            else:
                logger.error(f"【{tag}】流程异常（{type(exc).__name__}: {exc}）")
            raise
        finally:
            driver = getattr(self, "driver_ui", None)
            if getattr(driver, "backend", None) == "api":
                driver.close()

    def _record_failed_order_resolution(self, tag):
        """失败后的有界只读诊断；没绑定订单或没有API后端时明确记录未知。"""
        driver = getattr(self, "driver_ui", None)
        bound = getattr(driver, "bound_order_no", None)
        if not isinstance(bound, str) or not bound.strip():
            bound = getattr(driver, "order_no", None)
        bound = bound if isinstance(bound, str) and bound.strip() else None
        if not bound and getattr(self, "new_order_attempted", False) is not True:
            return
        self.retry_safe = False
        self.order_resolution = {"order_no": bound, "resolution": "unknown", "source": "unavailable",
                                 "order_status": None, "pay_status": None}
        if getattr(driver, "backend", None) == "api" and bound:
            try:
                snapshot = driver.query_bound_order_status()
                if (isinstance(snapshot, dict) and snapshot.get("order_no") == bound
                        and snapshot.get("resolution") in ("completed_paid", "unresolved", "unknown")
                        and snapshot.get("source") in ("/driverApi/order/tripDetail", "unavailable")):
                    self.order_resolution = {key: snapshot.get(key) for key in self.order_resolution}
            except Exception as exc:
                logger.warning("【%s】只读回查异常（%s），保留原失败，不重付", tag, type(exc).__name__)
        logger.warning("【%s】失败后订单只读诊断：order=%s，resolution=%s；"
                       "不重付、不接续；未确认完成时阻断后续新单", tag, bound,
                       self.order_resolution["resolution"])

    def _run_order_flow(self, tag, stop_after, car_label="", pay_label=""):
        """实际订单流程实现，由 test_order_flow 包裹异常处理后调用。"""
        self._passenger_order_ready = False

        logger.info("=" * 60)
        logger.info("【阶段 0】司机辅助准备：接口模式只登录与查遗留单，下单成功后出车")
        logger.info("=" * 60)
        self._driver_ui_go_online(tag)

        if self.resuming_order:
            logger.info("【%s】接续当前订单，不重设起终点、不确认呼叫、不重新预付", tag)
            if stop_after == "accepted":
                self.driver_ui.snapshot("existing_order_accepted")
                logger.info("【%s】已有订单已接单；仅接单模式保留当前阶段，不推进行程或付款", tag)
                return
            self._ios_ensure_passenger_logged_in(tag)
        else:
            self.retry_safe = True
            # ============================================================
            # 阶段 1：乘客端预清理
            # ============================================================
            logger.info("=" * 60)
            logger.info("【阶段 1】乘客端：检查遗留订单；批次新单模式发现旧单即阻断，不取消或付款")
            logger.info("=" * 60)
            self._ui_cleanup_ongoing_order(tag)

            # ============================================================
            # 阶段 2：UI 下单
            # ============================================================
            logger.info("=" * 60)
            logger.info(f"【阶段 2】UI 下单：{car_label} + {pay_label}")
            logger.info("=" * 60)

            self._ios_configure_addresses(
                tag, E.DEFAULT_START_ADDRESS, E.DEFAULT_END_ADDRESS)
            self._ios_screenshot(f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_01_car_select.png")

            self._ios_select_car_type(tag, car_type=self.CAR_TYPE)
            self._ios_screenshot(f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_02_selected.png")

            # 支付方式选择流程因车型不同：
            # - 打錶的士：选车型 → 在"可選服務"区域选支付方式 → 確認呼叫
            # - 包車價的士：选车型 → 確認呼叫 → 弹出预付页面 → 选支付方式 → 確認支付並呼叫
            if self.CAR_TYPE == "meter":
                logger.info(f"【{tag} 步骤 7】选择{pay_label}支付方式...")
                self._ios_select_payment(tag, payment=self.PAYMENT)
                self.retry_safe = False
                self.new_order_attempted = True
                ordered = self._click_call_and_check_login_then_retry(tag)
            else:
                # 包車價的士：先点击确认呼叫，弹出预付页面后选择支付方式
                self.retry_safe = False
                self.new_order_attempted = True
                ordered = self._charter_click_call_and_select_payment(tag)

            assert ordered, f"{tag} UI 下单失败"
            self._passenger_order_ready = True
            logger.info(f"【{tag}】UI 下单成功")
            self._ios_screenshot(f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_03_order_success.png")

        logger.info("=" * 60)
        logger.info("【阶段 3】司机辅助：接单→到达上车点→接载→到达目的地→确认账单")
        logger.info("=" * 60)
        self._driver_ui_grab_and_flow(tag)
        if stop_after == "accepted":
            self.driver_ui.snapshot("accepted_order")
            logger.info(f"【{tag} 接单调试完成】司机已接单；未滑动后续状态、未提交账单、未支付")
            return
        logger.info(f"【{tag}】司机账单已提交，切回乘客 App 处理支付")
        self.client.app_activate(E.PASSENGER_BUNDLE_ID)

        # ============================================================
        # 阶段 4：App 端订单完成后返回首页
        # ============================================================
        logger.info("=" * 60)
        logger.info("【阶段 4】App 端：订单完成后返回首页")
        logger.info("=" * 60)

        # 等待 App 收到订单完成推送
        time.sleep(5)

        if self.driver_ui.last_phase == "complete":
            logger.info("【%s】司机当前订单已支付，只返回首页并核验同订单，不重复付款", tag)
            self._ios_back_to_home(tag)
        elif self.CAR_TYPE == "meter" and self.PAYMENT != "cash":
            self._ios_wait_current_payment(tag)
            self._ios_complete_payment(tag)
        else:
            logger.info("【%s】包车预付或现金订单不重复发起渠道付款，继续同订单到账核验", tag)
            self._ios_back_to_home(tag)

        try:
            self.driver_ui.wait_completed()
        except Exception:
            self.driver_ui.snapshot("payment_verification_failed")
            raise
        self.completed_order_no = self.driver_ui.order_no
        mode = "已有订单续跑完成" if self.resuming_order else "乘客 UI 与司机辅助流程完成"
        logger.info(f"【{tag} {mode}】订单 {self.driver_ui.order_no} 已完成且已支付")

    # ==================== UI 下单辅助方法 ====================

    def _ios_wait_current_payment(self, tag):
        """等待真实后付页面；就绪后校验API待付、绑定订单及原生费用，超时不跳过付款。"""
        timeout = (self.order_settings.get("order_validation") or {}).get("completion_timeout", 90)
        deadline = time.monotonic() + timeout
        monitor = self._ios_ensure_monitor()
        while time.monotonic() < deadline:
            try:
                page = monitor.inspect(timeout=max(0.1, deadline - time.monotonic()))
            except Exception:
                monitor.capture("current_payment_page_read_failed")
                raise
            if page.root.get("bundleId") != E.PASSENGER_BUNDLE_ID:
                monitor.capture("current_payment_not_foreground")
                raise RuntimeError(f"{tag}: 费用页核验时乘客App不在前台，未发起付款")
            texts = page.texts
            failures = tuple(kw for kw in ("支付失敗", "支付失败", "訂單已取消", "订单已取消")
                             if any(kw in text for text in texts))
            if failures:
                driver_order = getattr(getattr(self, "driver_ui", None), "order_no", None) or "未取得"
                target = monitor.capture("current_payment_failed_or_cancelled")
                logger.error("【%s】费用页命中=%s；司机订单=%s；现场=%s；未发起渠道付款",
                             tag, failures, driver_order, target)
                raise RuntimeError(
                    f"{tag}: 乘客订单支付失败或取消，命中={failures}；司机订单={driver_order}；"
                    "停止操作，未发起渠道付款，请核对现场及两端订单")
            for text in texts:
                if re.search(r"(?:確認支付|确认支付)", text):
                    self._ios_wait_postpaid_control(tag, "確認支付", confirm=True)
                    self._ios_postpaid_guard(tag)
                    self._ios_screenshot("epayment_current_before_payment.png")
                    logger.info("【%s】API本单待付、原生订单及费用核验通过，允许继续选择渠道", tag)
                    return
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        monitor.capture("current_payment_page_timeout")
        raise TimeoutError(f"{tag}: 未等到确认支付页面，不跳过支付")

    def _ios_click_confirm_call(self, tag):
        """乘客确认呼叫只执行乘客 UI，不读取或验证司机 App token。"""
        return super()._ios_click_confirm_call(tag)

    def _ios_click_confirm_pay(self, tag):
        """乘客确认支付不以司机接口会话为前置，司机接单在下单成功之后。"""
        return super()._ios_click_confirm_pay(tag)

    def _charter_click_call_and_select_payment(self, tag):
        """包車價的士下单流程：点击确认呼叫 → 预付页面选支付方式 → 确认支付并呼叫。

        包車價的士点击"確認呼叫"后弹出预付车费页面（收银台），
        在该页面选择支付方式（Alipay HK / 信用卡或扣帳卡）后，
        点击"確認支付並呼叫"后先调用submitted阶段的公共渠道支付，再等待下单结果。
        银行卡保留表单未出现的兼容行为；Alipay需确认SUCCESS并返回App，均不提前回首页。
        下单成功不等于司机行程已完成或同订单最终到账。

        :param tag: 日志标签。
        :return: True 表示下单成功，False 表示下单失败。
        """
        for attempt in range(E.ESTIMATE_CALL_MAX_ATTEMPTS):
            logger.info("【%s 步骤 7】确认呼叫（%s/%s），等待预付页面", tag, attempt + 1, E.ESTIMATE_CALL_MAX_ATTEMPTS)
            if attempt == 0:
                self._ios_click_confirm_call(tag)
            else:
                self._ios_click_refreshed_estimate_call(tag, self.CAR_TYPE)
            time.sleep(3)
            page_texts = self._ios_get_all_texts(self.client)
            if any(kw in text for text in page_texts for kw in E.CASHIER_PAGE_KEYWORDS):
                break
            if any(kw in text for text in page_texts for kw in E.ESTIMATE_UPDATED_KEYWORDS):
                result = "estimate_updated"
            else:
                result = self._ios_wait_order_result(tag, max_checks=15)
            if result == "success":
                return True
            if result == "cashier":
                break
            # 检测到"未完成訂單"弹窗 → 处理遗留订单后重试呼叫
            if result == "ongoing_order":
                logger.warning(f"【{tag}】检测到'未完成訂單'弹窗，先核验新单保护；批次模式不点击去完成、不接续或付款")
                self._ios_handle_unfinished_order_popup(tag)
                if attempt + 1 < E.ESTIMATE_CALL_MAX_ATTEMPTS:
                    # 回首页重新配置起终点、选车型
                    self.client.home()
                    time.sleep(1)
                    self.client.session(E.PASSENGER_BUNDLE_ID)
                    time.sleep(2)
                    self._ios_re_setup_from_current_page(
                        tag, E.DEFAULT_START_ADDRESS, E.DEFAULT_END_ADDRESS)
                    continue
                logger.error("【%s】'未完成訂單'处理后呼叫已达%d次上限，未重复支付", tag, E.ESTIMATE_CALL_MAX_ATTEMPTS)
                return False
            if result != "estimate_updated":
                logger.warning("【%s】未进入预付页面，下单结果：%s；不盲目重试呼叫", tag, result)
                return False
            if attempt + 1 >= E.ESTIMATE_CALL_MAX_ATTEMPTS:
                self._ios_screenshot("JRYG_ios_estimate_retry_exhausted.png")
                logger.error("【%s】预估重复更新，呼叫已达3次上限，未重复支付", tag)
                return False
            state = self._ios_reselect_refreshed_estimate(tag, self.CAR_TYPE)
            if state == "success":
                return True
            if state == "cashier":
                break

        # 步骤 8：在预付页面选择支付方式
        pay_label = PAYMENT_LABELS.get(self.PAYMENT, self.PAYMENT)
        logger.info(f"【{tag} 步骤 8】预付页面选择{pay_label}支付方式...")
        self._ios_select_payment(tag, payment=self.PAYMENT)
        self._ios_screenshot(f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_03_payment_selected.png")

        # 步骤 9：点击"確認支付並呼叫"
        logger.info(f"【{tag} 步骤 9】点击确认支付并呼叫...")
        self._ios_click_confirm_pay(tag)

        # 已确认的预付先完成渠道支付，再等待下单；不得重复确认或提前回首页。
        if self.PAYMENT == "bankcard":
            filled = self._ios_pay(tag, payment="bankcard", stage="submitted")
            if filled:
                logger.info(f"【{tag} 步骤 10】已填写银行卡信息并提交支付")
            else:
                logger.info(f"【{tag} 步骤 10】未检测到银行卡填写页面，继续等待下单结果")
        elif self.PAYMENT == "alipay":
            self._ios_pay(tag, payment="alipay", stage="submitted")
            logger.info(f"【{tag} 步骤 10】Alipay HK页面显示支付成功，继续等待创建订单与最终到账核验")

        # 等待下单结果
        if self._ios_is_login_page():
            logger.warning(f"【{tag}】确认支付后跳到登录页，登录态可能失效")
            return False

        logger.info(f"【{tag}】确认支付后等待下单结果...")
        result = self._ios_wait_order_result(tag, max_checks=15)
        if result == "success":
            return True

        # 确认支付后仍出现"未完成訂單"弹窗 → 处理后返回失败，由上层决定是否重试
        if result == "ongoing_order":
            logger.warning(f"【{tag}】确认支付后仍检测到'未完成訂單'弹窗，处理遗留订单...")
            self._ios_handle_unfinished_order_popup(tag)
            return False

        logger.warning(f"【{tag}】确认支付后下单未成功: {result}")
        return False

    def _click_call_and_check_login_then_retry(self, tag):
        """点击确认呼叫后检测登录态，未登录则登录后重新下单。

        - 检测"距离太近"提示 → 自动切换备选终点重试
        - 检测登录态失效 → UI 登录后重试
        - 检测"未完成訂單"弹窗 → 处理遗留订单后重试

        :param tag: 日志标签。
        :return: True 表示下单成功，False 表示下单失败。
        """
        max_retry = E.ESTIMATE_CALL_MAX_ATTEMPTS
        # 备选终点列表（距离太近时依次切换）
        fallback_ends = list(E.FALLBACK_END_ADDRESSES)
        fallback_idx = 0  # 当前使用的备选终点索引
        current_end = E.DEFAULT_END_ADDRESS
        refreshed_estimate = False

        for attempt in range(max_retry):
            attempt_label = "首次" if attempt == 0 else f"重试({attempt})"
            logger.info(f"【{tag} 步骤 8】{attempt_label}点击确认呼叫（终点={current_end}）...")
            if refreshed_estimate:
                self._ios_click_refreshed_estimate_call(tag, self.CAR_TYPE)
                refreshed_estimate = False
            else:
                self._ios_click_confirm_call(tag)
            time.sleep(8)

            if self._ios_is_login_page():
                logger.warning(
                    f"【{tag}】{attempt_label}点击确认呼叫后跳到登录页，"
                    f"App 登录态已失效，执行 UI 登录...")
                self._ios_screenshot(
                    f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_login_page_{attempt}.png")
                login_ok = self._ios_ui_login(tag=tag)

                if not login_ok:
                    logger.error(f"【{tag}】UI 登录失败，停止，不重复呼叫或发送验证码")
                    return False

                if attempt < max_retry - 1:
                    logger.info(f"【{tag}】登录成功，从当前页面重新走下单流程...")
                    self._ios_re_setup_from_current_page(
                        tag, E.DEFAULT_START_ADDRESS, current_end)
                    continue
                else:
                    logger.error(f"【{tag}】已达最大重试次数，仍跳到登录页")
                    return False
            else:
                logger.info(f"【{tag}】点击确认呼叫后未跳到登录页，等待下单结果...")
                result = self._ios_wait_order_result(tag, max_checks=15)

                if result == "success":
                    return True
                if result == "estimate_updated":
                    if attempt + 1 >= max_retry:
                        self._ios_screenshot("JRYG_ios_estimate_retry_exhausted.png")
                        logger.error("【%s】预估重复更新，已达呼叫上限，不切换终点或重复支付", tag)
                        return False
                    state = self._ios_reselect_refreshed_estimate(tag, self.CAR_TYPE)
                    if state == "success":
                        return True
                    if state != "ready":
                        return False
                    self._ios_select_payment(tag, payment=self.PAYMENT)
                    refreshed_estimate = True
                    continue
                if result == "cashier":
                    logger.error("【%s】打表下单意外进入收银台，停止，不重新呼叫", tag)
                    return False

                # 遗留未完成订单 → 处理后重新下单
                if result == "ongoing_order":
                    logger.warning(f"【{tag}】检测到'未完成訂單'弹窗，先核验新单保护；批次模式不点击去完成、不接续或付款")
                    self._ios_handle_unfinished_order_popup(tag)
                    if attempt < max_retry - 1:
                        self._ios_re_setup_from_current_page(
                            tag, E.DEFAULT_START_ADDRESS, current_end)
                        continue

                # 距离太近 → 切换备选终点重试
                if result == "too_close":
                    if fallback_idx < len(fallback_ends):
                        current_end = fallback_ends[fallback_idx]
                        fallback_idx += 1
                        logger.warning(
                            f"【{tag}】距离太近，切换终点为: {current_end}")
                        self._ios_re_setup_from_current_page(
                            tag, E.DEFAULT_START_ADDRESS, current_end)
                        continue
                    else:
                        logger.error(
                            f"【{tag}】所有备选终点均距离太近，无法下单")
                        return False

                # 检测"未完成訂單"弹窗
                page_texts = self._ios_get_all_texts(self.client)
                if any(("未完成" in t and ("訂單" in t or "订单" in t))
                       for t in page_texts):
                    logger.warning(f"【{tag}】检测到'未完成訂單'弹窗，先核验新单保护；批次模式不点击去完成、不接续或付款")
                    self._ios_handle_unfinished_order_popup(tag)
                    if attempt < max_retry - 1:
                        self._ios_re_setup_from_current_page(
                            tag, E.DEFAULT_START_ADDRESS, current_end)
                        continue

                if self._ios_is_login_page() and attempt < max_retry - 1:
                    logger.warning(
                        f"【{tag}】下单失败且页面在登录页，执行 UI 登录后重试...")
                    if not self._ios_ui_login(tag=tag):
                        return False
                    time.sleep(3)
                    self._ios_re_setup_from_current_page(
                        tag, E.DEFAULT_START_ADDRESS, current_end)
                    continue

                # 超时无结果 → 尝试切换终点重试一次
                if result == "timeout" and attempt < max_retry - 1:
                    if fallback_idx < len(fallback_ends):
                        current_end = fallback_ends[fallback_idx]
                        fallback_idx += 1
                        logger.warning(
                            f"【{tag}】下单超时无结果，切换终点为: {current_end} 重试")
                        self._ios_re_setup_from_current_page(
                            tag, E.DEFAULT_START_ADDRESS, current_end)
                        continue

                page_texts = self._ios_get_all_texts(self.client)
                logger.warning(f"【{tag}】下单失败({result})，页面文本: {page_texts[:300]}")
                return False

        logger.error(f"【{tag}】达到最大重试次数 {max_retry}，下单失败")
        return False

    def _ios_handle_unfinished_order_popup(self, tag):
        """处理"您還有未完成的訂單"提示弹窗。

        - 点击"去完成" → 跳转到订单页面
        - 等待接单页 → 取消订单
        - 行程结束/支付页 → 完成支付 → 返回首页
        """
        self._guard_existing_order_retry()
        go_clicked = False
        # 点击"去完成"/"去處理"按钮
        go_clicked = self._ios_click_dialog_button(
            ["去完成", "去處理", "去处理"], tag=tag, fallback_coord=(259, 482), wait_after=2)

        if not go_clicked:
            # 点击"稍後"/"關閉"关闭弹窗
            if self._ios_click_dialog_button(
                    ["稍後", "稍后", "關閉", "关闭"], tag=tag, wait_after=2):
                return
            go_clicked = True  # 坐标已点击，继续

        # 等待页面加载完成（最多 10 秒），检测页面类型
        texts = []
        for load_wait in range(10):
            time.sleep(1)
            texts = self._ios_get_all_texts(self.client)
            # 页面加载完成标志：出现关键词或文本数量 > 3
            if any(kw in t for t in texts for kw in
                   ["取消訂單", "行程結束", "行程结束", "確認支付", "費用明細",
                    "訂單編號", "想去哪裡", "主頁"]) or len(texts) > 3:
                break
        logger.info(f"【{tag}】点击'去完成'后页面文本: {texts[:200]}")

        # 情况 A：等待接单页 → 取消订单
        if any("取消訂單" in t for t in texts):
            logger.info(f"【{tag}】跳转到进行中订单页，取消订单...")
            # 点击"取消訂單"
            self._ios_click_dialog_button(
                ["取消訂單", "取消订单"], tag=tag, wait_after=3)
            # 点击取消确认按钮
            self._ios_click_dialog_button(
                self.CANCEL_CONFIRM_KEYWORDS, tag=tag, wait_after=3)
            time.sleep(3)
            logger.info(f"【{tag}】遗留订单取消完成")

        # 情况 B：行程结束/支付页 → 完成支付 → 返回首页
        elif any("行程結束" in t or "行程结束" in t or
                 "確認支付" in t or "費用明細" in t or "訂單編號" in t
                 for t in texts):
            logger.info(f"【{tag}】跳转到行程结束/支付页，开始支付流程...")
            self._ios_complete_payment(tag)

        else:
            logger.warning(f"【{tag}】点击'去完成'后未识别页面类型")

    def _ios_complete_payment(self, tag):
        """正常后付及遗留订单均委托公共支付入口；现金保持原返回首页行为。"""
        if self.final_payment == "cash":
            return self._ios_back_to_home(tag)
        return self._ios_pay(tag, payment=self.final_payment)

    def _ios_re_setup_from_current_page(self, tag, start_addr, end_addr):
        """登录成功后从当前页面重新配置起终点、选车型、选支付。"""
        start_addr = self._ios_start_address(start_addr)
        monitor = self._ios_ensure_monitor()
        state = monitor.inspect().state
        logger.info(f"【{tag}】登录后当前页面状态: {state}，不重启 App，直接配置起终点")

        if state == "activity_popup":
            monitor.dismiss_activity_popup(self.client)
            time.sleep(1)
            state = monitor.inspect().state

        if state == "privacy_agreement":
            monitor.click_text(self.client, "同意")
            time.sleep(1)
            state = monitor.inspect().state

        if state in ("home_unlogged", "home_logged"):
            search_entry = self.poco(textMatches=".*想去哪.*|.*您從哪裡出發.*|.*搜索.*")
            if search_entry.exists():
                search_entry.click()
                time.sleep(1)
            else:
                self.client.click(196, 120)
                time.sleep(1)

        self._ios_configure_addresses(tag, start_addr, end_addr)
        time.sleep(1)

        self._ios_select_car_type(tag, car_type=self.CAR_TYPE)
        self._ios_select_payment(tag, payment=self.PAYMENT)

    def _guard_existing_order_retry(self):
        """未明确绑定旧单及付款状态时一律保留现场，不盲选、取消或接续付款。"""
        self.retry_safe = False
        driver = getattr(self, "driver_ui", None)
        if getattr(self, "new_order_attempted", False) is True or isinstance(getattr(driver, "order_no", None), str):
            raise PassengerExistingOrderError("当前已尝试或绑定本次新订单，不作为旧单清理，不重复付款或呼叫")
        if getattr(self, "batch_retry", False):
            raise PassengerExistingOrderError("重试检测到遗留订单，停止当前用例，不自动取消、接续或重复付款")
        if getattr(self, "batch_new_order_only", False):
            raise PassengerExistingOrderError("批次检测到乘客已有订单，停止当前用例，不自动取消、接续、重新下单或付款")
        raise PassengerExistingOrderError("旧单唯一绑定、付款尝试及到账证据未确认，停止，不盲选首单或自动取消付款")

    def _ui_cleanup_ongoing_order(self, tag):
        """UI 方式取消遗留的进行中订单，并在需要时执行 UI 登录。

        拉起 App 后依次处理：
        1. 系统弹窗 + 隐私协议 + 引导页 + 广告弹窗
        2. 情况 1：在等待接单页 → 点击取消訂單 → 确认取消 → 回首页
        3. 情况 1b：检测到"未完成訂單"弹窗 → 去完成/取消/关闭
        4. 情况 2：检测到登录页 → 执行 UI 登录
        """
        # 共用启动遮挡清理，遗留订单取消和登录判断仍留在本编排中。
        if getattr(self, "batch_retry", False):
            logger.info("【%s】失败重试：WDA已就绪，重新打开乘客App后执行当前用例", tag)
        self._ios_prepare_passenger_app(tag, launch_wait=8, alert_wait=1)
        if not self._ios_ensure_logged_in(tag=tag):
            self.retry_safe = False
            raise PassengerPageStateError("乘客真机登录或页面状态未确认；无法证明无遗留订单，停止处理和下单，不整例重试")

        page_texts = self._ios_get_all_texts(self.client)
        logger.info(f"【{tag}】预清理: 当前页面文本: {page_texts[:200]}")
        waiting = any(keyword in text for text in page_texts for keyword in (
            "正在為您呼叫車輛", "正在为您呼叫车辆", "正在為您叫車", "正在为您叫车", "附近車輛較少", "附近车辆较少"))
        waiting_controls = any(keyword in text for text in page_texts for keyword in (
            "取消訂單", "取消订单", "預計很快會有司機為您接單", "预计很快会有司机为您接单"))
        if waiting and waiting_controls:
            self._guard_existing_order_retry()
        if any(text.strip() in ("確認支付", "确认支付", "費用明細", "费用明细", "行程結束", "行程结束")
               for text in page_texts):
            self._guard_existing_order_retry()

        # 情况 1：等待接单页 → 取消订单
        if any("取消訂單" in t for t in page_texts):
            self._guard_existing_order_retry()
            logger.info(f"【{tag}】预清理: 检测到进行中订单，正在取消...")
            # 点击"取消訂單"按钮
            if not self._ios_click_dialog_button(
                    ["取消訂單", "取消订单"], tag=tag, log_prefix="预清理", wait_after=3):
                logger.warning(f"【{tag}】预清理: 未找到取消订单按钮")

            confirm_texts = self._ios_get_all_texts(self.client)
            logger.info(f"【{tag}】预清理: 取消后弹窗文本: {confirm_texts[:200]}")

            # 点击取消确认按钮（不用車了/確認取消/確定 等）
            confirmed = self._ios_click_dialog_button(
                self.CANCEL_CONFIRM_KEYWORDS, tag=tag, log_prefix="预清理", wait_after=3)
            if not confirmed:
                logger.warning(f"【{tag}】预清理: 未找到取消确认按钮，可能已直接取消")

            time.sleep(2)
            self._ios_screenshot(f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_00_cleanup.png")
            logger.info(f"【{tag}】预清理: 订单取消完成")

            # 取消后关闭可能连续弹出的确认弹窗
            self._ios_dismiss_dialogs(
                ["確定", "确定", "好", "OK", "我知道了"], tag=tag, max_rounds=3, wait_after=1)

            # 强制回首页
            self.client.home()
            time.sleep(1)
            self.client.session(E.PASSENGER_BUNDLE_ID)
            time.sleep(1)

            # 验证已返回首页
            for back_wait in range(10):
                page_texts = self._ios_get_all_texts(self.client)
                if any(kw in t for t in page_texts for kw in ["想去哪裡", "想去哪里", "主頁"]):
                    logger.info(f"【{tag}】预清理: 取消后已返回首页 ({back_wait*0.5+0.5:.0f}s)")
                    break
                # 再尝试关闭弹窗
                self._ios_click_dialog_button(
                    ["確定", "确定", "好", "OK"], tag=tag, wait_after=0.5)
                time.sleep(0.5)
        else:
            logger.info(f"【{tag}】预清理: 不在等待接单页")

        # 情况 1b：检测"未完成訂單"提示弹窗 → 点"去完成"处理遗留订单
        page_texts = self._ios_get_all_texts(self.client)
        if any(("未完成" in t and "訂單" in t) or ("未完成" in t and "订单" in t)
               for t in page_texts):
            self._guard_existing_order_retry()
            logger.info(f"【{tag}】预清理: 检测到'未完成訂單'提示弹窗，调用统一处理")
            self._ios_handle_unfinished_order_popup(tag)
            time.sleep(2)

        # 情况 1c：首页"您有N筆訂單進行中"入口卡片 → 进入详情页取消遗留订单
        page_texts = self._ios_get_all_texts(self.client)
        if any("筆訂單進行中" in t or "笔订单进行中" in t for t in page_texts):
            self._guard_existing_order_retry()
            logger.info(f"【{tag}】预清理: 检测到首页遗留订单入口卡片，进入详情处理...")
            self._ios_click_dialog_button(
                ["筆訂單進行中", "笔订单进行中"], tag=tag, log_prefix="预清理", wait_after=3)
            detail_texts = self._ios_get_all_texts(self.client)
            if any("取消訂單" in t for t in detail_texts):
                self._guard_existing_order_retry()
                logger.info(f"【{tag}】预清理: 详情页检测到进行中订单，正在取消...")
                self._ios_click_dialog_button(
                    ["取消訂單", "取消订单"], tag=tag, log_prefix="预清理", wait_after=3)
                self._ios_click_dialog_button(
                    self.CANCEL_CONFIRM_KEYWORDS, tag=tag, log_prefix="预清理", wait_after=3)
                self._ios_dismiss_dialogs(
                    ["確定", "确定", "好", "OK", "我知道了"], tag=tag, max_rounds=3, wait_after=1)
                self.client.home()
                time.sleep(1)
                self.client.session(E.PASSENGER_BUNDLE_ID)
                time.sleep(1)
            else:
                logger.info(f"【{tag}】预清理: 详情页无可取消订单文案，跳过处理")

        logger.info("【%s】预清理完成，保持乘客App前台，继续起终点配置", tag)

    def _ios_ensure_passenger_logged_in(self, tag):
        """续跑时复用真机App登录态；未知页面或读取失败不触发登录。"""
        self.client.app_activate(E.PASSENGER_BUNDLE_ID)
        time.sleep(3)
        if not self._ios_ensure_logged_in(tag=tag):
            raise RuntimeError(f"{tag}: 无法确认乘客真机登录状态，保留当前页面，不重新登录或推进订单")

    def _ios_verify_passenger_order_page(self, tag, phase, order_no):
        """切换到乘客端核验订单详情页状态是否符合预期。

        在司机接口流转的每个阶段后调用，检查乘客端页面是否正确反映了
        司机当前的服务状态，是否存在错误提示或异常页面。

        特殊场景处理：
        - 出现弹窗（系统弹窗/广告/活动弹窗）→ 自动关闭后重新核验
        - App 崩溃（前台不是乘客 App）→ 记录并重新拉起
        - 服务端错误提示 → 记录并标记

        :param tag: 用例标签
        :param phase: 当前流转阶段名称（如"出发接乘客"）
        :param order_no: 订单号
        """
        # 切换到乘客端
        try:
            self.client.app_activate(E.PASSENGER_BUNDLE_ID)
            time.sleep(2)  # 等待 App 切换和页面刷新
        except Exception as exc:
            logger.warning(f"【{tag}】切换乘客端失败（{phase}）: {exc}")
            return

        # === 崩溃检测：检查乘客 App 是否在前台 ===
        try:
            app_info = self.client.http.get("/wda/activeAppInfo", timeout=5).value
            current_bundle = app_info.get("bundleId") if isinstance(app_info, dict) else None
            if current_bundle != E.PASSENGER_BUNDLE_ID:
                logger.error(f"【{tag}】[{phase}] 乘客App不在前台（当前: {current_bundle}），"
                             f"可能已崩溃或被系统杀死，尝试重新拉起")
                self._ios_screenshot(
                    f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_{phase}_crash.png")
                # 记录崩溃事件
                self._record_app_crash(tag, phase, order_no,
                                       f"乘客App不在前台，当前bundle={current_bundle}")
                # 重新拉起 App
                try:
                    self.client.app_activate(E.PASSENGER_BUNDLE_ID)
                    time.sleep(3)
                except Exception:
                    logger.error(f"【{tag}】[{phase}] 重新拉起乘客App失败")
                    return
        except Exception:
            pass  # activeAppInfo 不可用时不阻断

        # === 弹窗检测与关闭 ===
        self._ios_dismiss_popups_during_flow(tag, phase)

        # 读取乘客端当前页面文本和状态
        page_texts = self._ios_get_all_texts(self.client)
        from ui_framework.JRYG_page_monitor import IOSPage
        try:
            source = self.client.source(format="xml")
            page = IOSPage(source)
            page_state = page.state
        except Exception:
            page_state = "unknown"

        logger.info(f"【{tag}】[{phase}] 乘客端页面状态: {page_state}")
        logger.info(f"【{tag}】[{phase}] 页面文本: {page_texts[:300]}")

        # 截图记录当前页面状态
        self._ios_screenshot(
            f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_{phase}.png")

        # 核验页面状态是否符合预期
        expected_states = (
            "order_active",      # 订单进行中（司机正在赶来/已到达/行程中）
            "order_complete",    # 行程结束
            "payment_failed",    # 支付失败（后付场景可能出现）
            "route_selected",    # 路线选择页（确认账单后可能短暂出现）
            "home_unlogged",     # 订单完成后回到首页
        )

        if page_state == "unknown":
            logger.warning(f"【{tag}】[{phase}] 乘客端页面状态未知，"
                          f"可能页面正在加载或存在异常，请检查截图")
        elif page_state == "order_cancelled":
            logger.error(f"【{tag}】[{phase}] 乘客端显示订单已取消！"
                         f"订单 {order_no} 可能在流转过程中被取消")
        elif page_state not in expected_states:
            logger.warning(f"【{tag}】[{phase}] 乘客端页面状态 {page_state} "
                          f"不在预期范围内 {expected_states}")

        # 检查页面文本中是否有错误提示关键词
        error_keywords = ["系統錯誤", "系统错误", "網絡異常", "网络异常",
                         "請重試", "请重试", "加載失敗", "加载失败",
                         "訂單不存在", "订单不存在", "無法獲取", "无法获取"]
        for text in page_texts:
            for kw in error_keywords:
                if kw in text:
                    logger.error(f"【{tag}】[{phase}] 乘客端页面检测到错误提示: "
                                 f"'{kw}' (完整文本: '{text}')")
                    break

    def _ios_dismiss_popups_during_flow(self, tag, phase):
        """在订单流转过程中检测并关闭弹窗。

        处理订单详情页可能出现的各种弹窗：
        - 系统权限弹窗（Alert）
        - 活动弹窗/广告弹窗
        - 网络异常提示弹窗
        - 其他非业务弹窗

        :param tag: 用例标签
        :param phase: 当前流转阶段名称
        """
        # 1. 系统权限弹窗
        try:
            self.client.alert.accept()
        except Exception:
            pass

        # 2. 隐私协议弹窗
        try:
            self._ios_dismiss_privacy_agreement()
        except Exception:
            pass

        # 3. 活动弹窗/广告弹窗（最多3轮）
        try:
            monitor = self._ios_ensure_monitor()
            for _ in range(3):
                page = monitor.inspect()
                if page.state != "activity_popup":
                    break
                logger.info(f"【{tag}】[{phase}] 检测到活动弹窗，尝试关闭...")
                monitor.dismiss_activity_popup(self.client)
                time.sleep(1)
        except Exception:
            pass

        # 4. 通用弹窗关闭（確定/好/OK/知道了/關閉/关闭 等）
        dismiss_keywords = ["確定", "确定", "好", "OK", "知道了", "我知道了",
                           "關閉", "关闭", "知道了", "明白了", "知道了"]
        try:
            self._ios_dismiss_dialogs(
                dismiss_keywords, tag=tag, max_rounds=2, wait_after=1)
        except Exception:
            pass

    def _record_app_crash(self, tag, phase, order_no, detail):
        """记录 App 崩溃事件到实例属性，供批次结果收集时使用。

        :param tag: 用例标签
        :param phase: 当前流转阶段名称
        :param order_no: 订单号
        :param detail: 崩溃详情描述
        """
        crashes = getattr(self, "_app_crashes", [])
        crashes.append({
            "tag": tag,
            "phase": phase,
            "order_no": order_no,
            "detail": detail,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        self._app_crashes = crashes
        # 标记为非安全重试（崩溃后不应整例重试，避免重复下单）
        self.retry_safe = False

    # ==================== 司机辅助方法 ====================

    def _ios_view_driver_info(self, tag):
        monitor = self._ios_ensure_monitor()
        limits = self.order_settings.get("order_validation") or {}
        notice_attempted = False

        def recover_departure_notice(current):
            nonlocal notice_attempted
            if notice_attempted or current.departure_notice_button is None:
                return
            fresh = monitor.inspect()
            button = fresh.departure_notice_button
            if button is None:
                return
            notice_attempted = True
            self.client.click(int(float(button.get("x")) + float(button.get("width")) / 2),
                              int(float(button.get("y")) + float(button.get("height")) / 2))
            logger.info("【%s】已单次确认接单行程提示，重新读取可见司机车牌和名称", tag)

        page = monitor.wait_for("乘客订单页展示司机车牌和名称", lambda current: bool(current.driver_info),
                                timeout=limits.get("state_timeout", 30), recover=recover_departure_notice)
        self.displayed_driver_info = page.driver_info
        logger.info("【%s】乘客页面已展示司机车牌和名称，不比对固定司机身份", tag)

    def _driver_ui_go_online(self, tag):
        """仅未完成订单续跑；启动前已完成订单退回听单后新下单，不能冒充本次结果。"""
        from types import SimpleNamespace
        from ui_framework.JRYG_driver_runtime import driver_api_enabled
        if driver_api_enabled(self.order_settings):
            self.driver_runtime = SimpleNamespace(wda_url="")
        else:
            self.driver_runtime = self._resolve_driver_runtime()
        args = self._driver_parser().parse_args(["--wda-url", self.driver_runtime.wda_url, "--stop-after", "online"])
        self.driver_ui = self._create_driver_flow(args)
        if getattr(self.driver_ui, "backend", None) == "api":
            self.resuming_order = self.driver_ui.prepare()
            logger.info("【%s】司机接口已登录并检查遗留单，尚未出车；先完成乘客 UI 下单", tag)
        else:
            self.resuming_order = self.driver_ui.ensure_online(resume_existing=not getattr(self, "batch_new_order_only", False))
        if self.resuming_order:
            logger.info("【%s】检测到已有订单，当前阶段：%s；跳过乘客清理和重复下单", tag,
                        PHASE_NAMES[self.driver_ui.last_phase])
        else:
            logger.info(f"【{tag}】司机辅助已就绪，继续乘客 UI 下单")

    def _driver_ui_grab_and_flow(self, tag):
        """通过已选择的司机后端接单、流转并提交账单；乘客支付保持 UI。"""
        settings = self.order_settings.get("driver") or {}
        stop_after = os.environ.get("HK_DRIVER_UI_STOP_AFTER", "submitted")
        limits = self.order_settings.get("order_validation") or {}
        args = ["--wda-url", self.driver_runtime.wda_url, "--stop-after", stop_after,
                "--timeout", str(limits.get("total_timeout", 900)),
                "--step-timeout", str(limits.get("state_timeout", 30)),
                "--dispatch-timeout", str(limits.get("dispatch_timeout", 90)),
                "--payment-timeout", str(limits.get("completion_timeout", 90)),
                "--car-type", self.CAR_TYPE,
                "--surcharge", "0" if self.PAYMENT == "cash" else str(os.environ.get("HK_OTHER_AMOUNT", settings.get("surcharge", "0"))),
                "--payment", "cash" if self.PAYMENT == "cash" else "online"]
        if self.CAR_TYPE == "meter":
            # 打表：司机输入车费5元，附加费0元
            fare = "5" if self.PAYMENT == "cash" else str(os.environ.get("HK_ORDER_AMOUNT", settings.get("fare", "5")))
            args.extend(["--fare", fare])
        # 包车：不传 --fare，不输入金额，不校验金额
        api_mode = getattr(self.driver_ui, "backend", None) == "api"
        tail = os.environ.get("HK_DRIVER_PASSENGER_TAIL") or settings.get("passenger_tail")
        if tail and not api_mode:
            if not str(tail).isdigit() or len(str(tail)) != 4:
                raise RuntimeError("请配置四位乘客测试尾号")
            args.extend(["--tail", str(tail)])
        if self.PAYMENT == "cash":
            args.append("--cash-collected")
            logger.info("【%s】现金测试用例：车费5 HKD、附加费0 HKD；回读核对后滑动确认收款，无需额外环境开关", tag)
        self.driver_ui.args = self._driver_parser().parse_args(args)
        try:
            if api_mode:
                if not getattr(self, "_passenger_order_ready", False):
                    raise RuntimeError("乘客 UI 尚未确认下单成功，禁止司机出车")
                logger.info("【%s】乘客 UI 已下单成功，现在司机接口出车并启动蟹洞位置上报", tag)
                self.driver_ui.ensure_online()
                self.driver_ui.run(on_accepted=lambda: self._ios_view_driver_info(tag))
            else:
                self.driver_ui.run()
        except Exception:
            self.driver_ui.snapshot("failed_order_flow")
            raise
        expected = ("departure", "pickup") if stop_after == "accepted" else ("unpaid", "complete")
        assert self.driver_ui.last_phase in expected, f"{tag}: 司机 UI 未确认接单或账单提交成功"
        if self.driver_ui.last_phase == "unpaid":
            logger.info("【%s】司机已提交账单，订单=%s；保留未支付现场后交还乘客，不重提账单",
                        tag, self.driver_ui.order_no)
            self.driver_ui.snapshot("bill_submitted_unpaid_before_passenger_payment")
