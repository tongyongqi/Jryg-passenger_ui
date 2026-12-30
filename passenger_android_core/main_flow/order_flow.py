"""
港版 Android 双端全 UI 下单与司机订单流转 —— 参数化基类
==============================================================================
所有车型+支付方式的组合用例继承本基类，只需设置类属性：
  CAR_TYPE  : 车型（"meter"=打錶的士 / "charter"=包車價的士）
  PAYMENT   : 支付方式（"cash" / "epayment" / "alipay" / "bankcard"）

流程：
  阶段 0（UI）  ：打开已登录司机 App → 点击出车，不检查司机接口 token
  阶段 1（UI）  ：乘客端预清理 —— 取消遗留的进行中订单 / 处理未支付订单
  阶段 2（UI）  ：拉起乘客 App → 配置起终点 → 选择车型 → 选择支付方式
               → 确认呼叫 → 检测登录态 → 未登录则登录后重新下单 → 等待下单成功
  阶段 3（UI）  ：切回司机 App → 接单 → 滑动到达/接载/结束 → 填写并确认账单
  阶段 4（UI）  ：切乘客 App 实际支付 → 切司机 App 核验完成且已支付

注意：
  1. 不调用司机业务接口，不读取 token，不创建 Socket 或模拟行驶轨迹。
  2. 默认同设备顺序切换；双设备可配置 HK_DRIVER_WDA_URL，派单与定位由司机 App 维护。
  3. 测试车费/附加费在 driver 配置中指定，尾号校验及现金收款需显式确认。
==============================================================================
"""

import os
import re
import sys
import time

import pytest

# 公共订单编排集中在ui_framework，cases只定义场景参数；上一级为项目根。
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# 导入港版 Android 自动化配置（设备信息、目录路径等）
from passenger_android_core.JRYG_config import SETTINGS
# 导入统一日志记录器，全流程日志输出
from passenger_android_core.JRYG_logger import logger
# 导入 Android 自动化公共基类，提供设备连接、地址搜索、车型选择、支付等通用操作
from passenger_android_core.JRYG_android_ui_base import AndroidBase
# 导入 UI 元素定位常量（XPath、关键词、坐标、测试数据）
from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import resolve_runtime
from passenger_android_core.JRYG_driver_ui import DriverUIFlow, PHASE_NAMES, node_text, visible_nodes, parser as driver_parser
from passenger_android_core.driver_api.JRYG_driver_api_flow import DriverWriteUnconfirmed


# ==================== 车型/支付方式映射 ====================
# 车型标识 → 中文标签映射，用于日志输出
CAR_TYPE_LABELS = {
    "meter": "打錶的士",       # 按表计费
    "charter": "包車價的士",   # 固定一口价，先付後乘
    "online": "網約車經濟型",   # 网约车经济型，平台计费一口价，先付後乘
}

# 支付方式标识 → 中文标签映射，用于日志输出
PAYMENT_LABELS = {
    "cash": "現金",            # 司机端确认收款后无需 App 端支付
    "epayment": "電子支付",    # 订单结束后走信用卡/扣帳卡支付流程
    "alipay": "Alipay HK",    # 订单结束后走 Safari AlipayHK 支付流程
    "bankcard": "信用卡/扣帳卡", # 银行卡表单 + 3DS OTP 验证流程
}


class TestOrderBase(AndroidBase):
    """参数化乘客下单与司机全 UI 接单流转基类。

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
        return driver_parser()

    def _create_driver_flow(self, args):
        """以已解析参数创建司机UI状态机，平台子类可复用既有Android客户端。"""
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

    def _driver_assignment_attempt_limit(self):
        """返回乘客下单后的目标司机匹配次数；默认平台只下单一次。"""
        return 1

    def _wait_passenger_order_detail(self, tag, *, allow_home_recovery=True):
        """等待当前真实司机身份；仅明确允许时恢复首页订单入口。"""
        timeout = (self.order_settings.get("order_validation") or {}).get("state_timeout", 60)
        deadline = time.monotonic() + timeout
        returned_home = False
        opened_entry = False
        while time.monotonic() < deadline:
            self._android_dismiss_charter_order_notice(tag)
            identity = self._passenger_assigned_driver(allow_cached=False)
            if identity:
                logger.info("【%s】乘客端已恢复到已接单订单详情页，继续核验目标司机", tag)
                return
            texts = self._android_get_all_texts(self.client)
            joined = "".join(texts)
            if any(keyword in text for text in texts for keyword in
                   (*E.ORDER_CANCELLED_KEYWORDS, *E.PAYMENT_UNCONFIRMED_KEYWORDS)):
                raise RuntimeError("接单后订单已取消或付款待核对，停止司机流转，不重新下单付款")
            if not allow_home_recovery:
                time.sleep(0.5)
                continue
            if any("未完成" in text and ("訂單" in text or "订单" in text) for text in texts):
                if opened_entry:
                    raise RuntimeError("进行中订单入口已打开但详情未确认，停止，不重复点击")
                opened_entry = True
                if not self._android_click_dialog_button(
                        ["去完成", "去處理", "去处理"], tag=tag, wait_after=3):
                    raise RuntimeError("进行中订单入口未确认，停止司机流转")
                self._android_dismiss_charter_order_notice(tag)
                continue
            if (not returned_home and not self._is_passenger_home(self._passenger_root())
                    and any(keyword in joined for keyword in
                            ("確認呼叫", "确认呼叫", "测试车型", "測試車型"))):
                returned_home = True
                logger.info("【%s】乘客端仍在下单页，单次返回首页恢复订单入口", tag)
                self.client.app_activate(E.PASSENGER_BUNDLE_ID)
                for _ in range(5):
                    self._assert_passenger_foreground()
                    self.client.back()
                    time.sleep(1)
                    self._android_dismiss_charter_order_notice(tag)
                    if self._passenger_assigned_driver(allow_cached=False):
                        return
                    if self._is_passenger_home(self._passenger_root()):
                        break
            if not opened_entry and self._android_open_home_order_card(tag):
                opened_entry = True
                self._android_dismiss_charter_order_notice(tag)
                if self._passenger_assigned_driver(allow_cached=False):
                    return
            time.sleep(0.5)
        raise TimeoutError(f"{tag}: {timeout}秒内未确认已接单司机详情，停止，不推进司机状态或重复付款")

    def _assigned_driver_matches(self, tag):
        """平台钩子：核验乘客端已分配司机；默认平台不执行额外身份匹配。"""
        return True

    def _cancel_mismatched_driver_order(self, tag, attempt, maximum):
        """平台钩子：取消被非目标司机接走的订单；默认平台禁止自动取消。"""
        raise RuntimeError(f"{tag}: 第{attempt}/{maximum}次订单司机不匹配，当前平台不支持安全取消")

    def _stop_preassigned_order(self, tag, status, identity=None):
        """提前被接走的订单仅保留现场；不能作为本测试司机接单成功或倒退流转。"""
        identity = identity or {}
        validation = self.order_settings.get("order_validation") or {}
        actual_car = identity.get("car_number") or "未读取"
        actual_name = identity.get("driver_name") or "未读取"
        expected_car = validation.get("expected_driver_car_number") or "未配置"
        expected_name = validation.get("expected_driver_name") or "未配置"
        order_no = getattr(self, "current_order_no", None) or "未绑定"
        raise RuntimeError(
            f"{tag}: 出车前订单已进入{status}，订单={order_no}，实际车牌={actual_car}、司机={actual_name}，"
            f"配置目标={expected_car}/{expected_name}；未核验本测试司机与同订单归属，"
            "停止出车及流转，不取消、不重下单、不重复付款")

    def _wait_passenger_calling_before_driver_online(self, tag):
        """只读区分呼叫中、已指派、服务中及完单；只有呼叫中才允许新单出车。"""
        timeout = (self.order_settings.get("order_validation") or {}).get("state_timeout", 60)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            texts = self._android_get_all_texts(self.client)
            if any(keyword in text for text in texts for keyword in
                   ("已取消", "叫車失敗", "叫车失败", "呼叫超時", "呼叫超时", "訂單已超時", "订单已超时")):
                raise RuntimeError(f"{tag}: 订单已取消、失败或超时，禁止出车或重复下单付款")
            advanced = next((text for text in texts if any(keyword in text for keyword in
                            ("行程結束", "行程结束", "已完成", "服務中", "服务中", "正在前往",
                             "司機正在", "司机正在", "正在趕來", "正在赶来", "等候乘客",
                             "已接載", "已接载", "費用明細", "费用明细"))), None)
            if advanced:
                identity = self._passenger_assigned_driver(allow_cached=False)
                self._stop_preassigned_order(tag, advanced, identity)
            if any(keyword in text for text in texts for keyword in
                   ("正在為您叫車", "正在为您叫车", "正在為您呼叫", "正在为您呼叫")):
                logger.info("【%s】已确认乘客呼叫中，现在允许司机出车接单", tag)
                return
            time.sleep(1)
        raise RuntimeError(f"{tag}: 未确认乘客进入呼叫中，禁止司机出车或重复下单付款")

    def _read_visible_order_no(self, root=None):
        """只从乘客原生订单编号控件读单号；无控件与控件内容异常不等价。"""
        if root is None:
            root = self._passenger_root()
        prefix = E.PASSENGER_BUNDLE_ID + ":id/tv_order_no"
        labels = [node_text(node) for node in visible_nodes(root)
                  if node.get("resource-id") == prefix]
        if not labels:
            return None
        orders = re.findall(r"\b[A-Z0-9]{12}\b", labels[0]) if len(labels) == 1 else []
        if (len(orders) != 1 or not re.search(r"[A-Z]", orders[0])
                or not re.search(r"[0-9]", orders[0])):
            raise RuntimeError("乘客页面订单编号缺失、无效或不唯一，停止，不猜测订单")
        return orders[0]

    def _bind_passenger_driver_order(self, expected):
        order_no = getattr(self, "current_order_no", None)
        root = self._passenger_root()
        visible_order = self._read_visible_order_no(root)
        if (not order_no or self.driver_api.order_no != order_no
                or visible_order not in (None, order_no) or expected not in (None, order_no)
                or order_no in getattr(self, "_completed_orders_before_run", set())):
            raise RuntimeError("乘客与司机仍未确认同一新订单，禁止推进服务状态或账单")
        if visible_order is None and expected is None:
            if (not self.driver_api.has_auto_assignment(order_no) or not self._pickup_driver_matches(root)
                    or self._read_driver_stage(self.driver_api, order_no)["status"] != "accepted"):
                raise RuntimeError("乘客页无单号，未确认同一新订单的自动指派及接驾身份，禁止推进服务状态或账单")
            logger.info("乘客页未显示单号，已核对接驾状态、姓名、车牌及司机自动指派订单 %s 的接单状态", order_no)
        self._api_bound_order_no = order_no

    def _wait_and_accept_driver_dispatch(self, tag, expected):
        api = self.driver_api
        timeout = (self.order_settings.get("order_validation") or {}).get("dispatch_timeout", 90)
        order_no = api.wait_for_dispatch(max_wait=timeout, expected_order_no=expected,
                                         excluded_order_nos=getattr(self, "_completed_orders_before_run", set()))
        if not order_no:
            reason = (api.last_dispatch_diagnostic or {}).get("outcome")
            raise RuntimeError(f"{tag}: 司机出车后未确认派单（{reason}），停止接单及后续支付")
        try:
            api.accept_order(order_no, allow_grab=expected is not None, require_socket=True)
        except DriverWriteUnconfirmed:
            self._wait_driver_stage(api, order_no, {"accepted"}, "抢单响应未确认")
            api.accept_order(order_no, allow_grab=False, require_socket=True)
        return order_no

    def _place_order_with_expected_driver(self, tag, pay_label):
        """乘客进入呼叫中后司机才出车；提前接单或错配均保留现场并停止。"""
        if (getattr(self, "_call_submission_started", False)
                or getattr(self, "_prepayment_submission_started", False)):
            raise RuntimeError("本场景已提交呼叫或预付，禁止重新准备路线、登录或下单")
        maximum = self._driver_assignment_attempt_limit()
        if not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 1:
            raise ValueError("目标司机下单次数上限必须为正整数")
        for attempt in range(1, maximum + 1):
            logger.info("【%s】目标司机下单尝试：%s/%s", tag, attempt, maximum)
            self._android_launch_setup_and_addresses(
                tag, E.DEFAULT_START_ADDRESS, E.DEFAULT_END_ADDRESS)
            self._android_screenshot(f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_01_car_select.png")

            self._android_select_car_type(tag, car_type=self.CAR_TYPE)
            self._android_screenshot(f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_02_selected.png")

            # 支付方式选择流程因车型不同：
            # - 打錶的士：选车型 → 在"可選服務"区域选支付方式 → 確認呼叫
            # - 包車價的士 / 網約車經濟型：选车型 → 確認呼叫 → 弹出预付页面 → 选支付方式 → 確認支付並呼叫
            if self.CAR_TYPE == "meter":
                logger.info(f"【{tag} 步骤 7】选择{pay_label}支付方式...")
                self._android_select_payment(tag, payment=self.PAYMENT)
                ordered = self._click_call_and_check_login_then_retry(tag)
            else:
                ordered = self._prepaid_click_call_and_select_payment(tag)
            if (ordered == "blocking_order_completed"
                    and getattr(self, "_blocking_order_recovered_for_call", False)
                    and not getattr(self, "_call_submission_started", False)
                    and not getattr(self, "_prepayment_submission_started", False)):
                continue
            if ordered is not True:
                raise RuntimeError(
                    f"{tag}: 下单结果未确认（{ordered}），保留呼叫及预付提交标记；"
                    "停止，不切换账号、重下单或重复付款")

            assert ordered, f"{tag} UI 下单失败"
            logger.info(f"【{tag}】乘客UI已返回订单页，待核对呼叫阶段与接单司机")
            self._android_screenshot(f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_03_order_success.png")
            expected = None
            if not self._driver_use_ui():
                visible_order = self._read_visible_order_no()
                prepaid_order = getattr(self, "_prepaid_expected_order_no", None)
                if visible_order and prepaid_order and visible_order != prepaid_order:
                    raise RuntimeError("乘客叫车页和 Alipay 预付页订单编号不一致，禁止出车或接单")
                expected = visible_order or prepaid_order
                if expected in getattr(self, "_completed_orders_before_run", set()):
                    raise RuntimeError("乘客侧订单编号属于本轮已清理旧单，禁止出车或接单")
                logger.info("【%s】乘客侧关联订单号：%s（尚未确认派单或接单）", tag, expected or "未显示")
            # 下单成功时只读当前页面身份；已有司机接单时不再启动新单出车流程
            identity = None
            try:
                self._cached_assigned_driver = None
                identity = self._passenger_assigned_driver(allow_cached=False)
                if identity:
                    self._cached_assigned_driver = identity
                    logger.info(f"【{tag}】下单成功时已缓存接单司机：{identity}")
            except Exception as exc:
                logger.warning(f"【{tag}】下单成功时缓存司机信息失败：{exc}")
            if identity:
                self._stop_preassigned_order(tag, identity.get("status") or "已指派", identity)
            self._wait_passenger_calling_before_driver_online(tag)
            previous_stop_after = os.environ.get("HK_DRIVER_UI_STOP_AFTER")
            os.environ["HK_DRIVER_UI_STOP_AFTER"] = "accepted"
            try:
                if self._driver_use_ui():
                    self._driver_ui_go_online(tag)
                    self._driver_ui_grab_and_flow(tag)
                else:
                    logger.info("【%s】出车关联：driver_id=%s，car_id=%s，biz_type=%s，expected_order_no=%s",
                                tag, self.driver_api.driver_id or "未读取", self.driver_api.car_id,
                                self.driver_api.biz_type, expected or "未显示")
                    self._driver_api_go_online(tag)
                    self.current_order_no = self._wait_and_accept_driver_dispatch(tag, expected)
            finally:
                if previous_stop_after is None:
                    os.environ.pop("HK_DRIVER_UI_STOP_AFTER", None)
                else:
                    os.environ["HK_DRIVER_UI_STOP_AFTER"] = previous_stop_after
            if self._driver_use_ui():
                self.client.app_activate(E.PASSENGER_BUNDLE_ID)
                time.sleep(10)
                self._wait_passenger_order_detail(tag)
            else:
                self._assert_passenger_foreground()
                logger.info("【%s】司机API已接单，留在当前乘客订单页核验姓名和车牌，不返回首页", tag)
                self._wait_passenger_order_detail(tag, allow_home_recovery=False)
            if self._assigned_driver_matches(tag):
                if not self._driver_use_ui():
                    self._bind_passenger_driver_order(expected)
                logger.info("【%s】乘客端接单司机与当前目标司机一致", tag)
                return

            raise RuntimeError(f"{tag}: 接单司机与目标配置不一致，保留当前订单，禁止取消、重下单或重复付款")
        raise RuntimeError(f"{tag}: 旧单恢复后未在允许次数内完成新订单下单，停止")

    def _require_order_preflight(self, tag):
        """阶段 0 必须结束于无旧单卡片、无付款提示的乘客首页。"""
        result = self._ui_cleanup_ongoing_order(tag)
        if result == "ongoing_order":
            self._cleanup_ongoing_order_via_driver_api(tag)
            if self._android_finish_blocking_order(tag) is not True:
                raise RuntimeError("遗留订单未核验完成及到账，禁止创建新单")
        elif result is not None:
            raise RuntimeError("遗留订单处理结果未知，禁止创建新单")
        if not self._passenger_home_without_order(self._passenger_root()):
            raise RuntimeError("遗留订单清理后未确认无阻断首页，禁止创建新单")
        self._android_home_order_entry_opened = False
        self._android_charter_notice_acknowledged = False
        logger.info("【%s】阶段0已确认乘客首页无旧单阻断", tag)

    def _passenger_home_without_order(self, root):
        if not self._is_passenger_home(root):
            return False
        blocked_ids = {"rl_order_layout", "tv_tip_text", "tv_tip_text_tip", "tv_order_no"}
        blocked_text = (*E.ORDER_CANCELLED_KEYWORDS, *E.PAYMENT_UNCONFIRMED_KEYWORDS,
                        *E.ORDER_FINISHED_LABELS, "未完成", "進行中", "进行中", "確認支付", "确认支付",
                        "取消訂單", "取消订单", "確認賬單中", "确认账单中")
        return not any(node.get("resource-id", "").split("/")[-1] in blocked_ids
                       or any(word in node_text(node) for word in blocked_text)
                       for node in visible_nodes(root))

    # ==================== 主测试方法 ====================

    def test_order_flow(self):
        """乘客 UI 下单 → 司机 UI 接单与滑动 → UI 确认账单与支付。"""
        self.completed_order_no = None
        self._api_completion_evidence = None
        self._api_bound_order_no = None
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

        # ============================================================
        # 阶段 0：乘客端预清理（新单出车延后到呼叫中）
        # ============================================================
        logger.info("=" * 60)
        logger.info("【阶段 0】乘客端：处理遗留订单")
        logger.info("=" * 60)
        self._require_order_preflight(tag)
        if not self._driver_use_ui():
            self._driver_api_login(tag)

        # ============================================================
        # 阶段 1：UI 下单（乘客进入呼叫中后司机出车接单）
        # ============================================================
        logger.info("=" * 60)
        logger.info(f"【阶段 1】UI 下单：{car_label} + {pay_label}")
        logger.info("=" * 60)

        self._place_order_with_expected_driver(tag, pay_label)

        # ============================================================
        # 阶段 3：切司机 App → 接单 → 状态流转 → 填写与确认账单
        # ============================================================
        logger.info("=" * 60)
        if self._driver_use_ui():
            logger.info("【阶段 3】司机 UI：接单→到达上车点→接载→到达目的地→确认账单")
        else:
            logger.info("【阶段 3】司机 API：接单→到达上车点→接载→到达目的地→确认账单")
        logger.info("=" * 60)
        if self._driver_use_ui():
            self._driver_ui_grab_and_flow(tag)
        else:
            if not self._driver_api_grab_and_flow(tag, getattr(self, "current_order_no", None)):
                raise RuntimeError(f"{tag}: 司机订单流转失败，停止后续流程")
        if stop_after == "accepted":
            # 本次只验证下单与接单，保留司机订单页面，不推进行程或支付。
            if self._driver_use_ui():
                self.driver_ui.snapshot("accepted_order")
            logger.info(f"【{tag} 接单调试完成】司机已接单；未滑动后续状态、未提交账单、未支付")
            return
        logger.info(f"【{tag}】司机端账单已提交，切回乘客 App 处理支付")
        self.client.app_activate(E.PASSENGER_BUNDLE_ID)

        # ============================================================
        # 阶段 4：App 端订单完成后返回首页
        # ============================================================
        logger.info("=" * 60)
        logger.info("【阶段 4】App 端：订单完成后返回首页")
        logger.info("=" * 60)

        # 等待 App 收到订单完成推送
        time.sleep(5)

        if not self._driver_use_ui():
            order_no = self.current_order_no
            state = self.driver_api.get_order_status(order_no)
            if state.get("order_no") != order_no or state.get("status") not in ("completed", "unpaid"):
                raise RuntimeError("司机同订单账单终态未确认，停止，不付款或重下单")
            if state["status"] == "unpaid" and self.CAR_TYPE == "meter" and self.final_payment != "cash":
                self._api_status_data = state
                self._android_wait_current_payment(tag)
                if self._android_complete_payment(tag) is not True:
                    raise RuntimeError("后付渠道提交未确认，停止，不重复付款")
            timeout = (self.order_settings.get("order_validation") or {}).get("completion_timeout", 90)
            evidence = self.driver_api.wait_completed(order_no, timeout=timeout)
            self._android_back_to_home(tag)
            self._api_completion_evidence = evidence
            self.completed_order_no = order_no
            logger.info("【%s】API同订单 %s 已完成且已支付，不重复提交已完成动作", tag, order_no)
            return
        elif self.driver_ui.last_phase == "complete":
            logger.info("【%s】司机当前订单已支付，只返回首页并核验同订单，不重复付款", tag)
            self._android_back_to_home(tag)
        elif self.CAR_TYPE == "meter" and self.PAYMENT != "cash":
            # 打表在线支付必须等到真实费用页，不能因推送稍慢跳过付款。
            self._android_wait_current_payment(tag)
            self._android_complete_payment(tag)
        else:
            logger.info("【%s】预付或现金订单不重复发起渠道付款，继续同订单到账核验", tag)
            self._android_back_to_home(tag)

        # 真机顺序：乘客完成支付并回首页 → 切司机 → 返回首页 → 到账详情核验同单。
        try:
            self.driver_ui.wait_completed()
        except Exception:
            self.driver_ui.snapshot("payment_verification_failed")
            raise
        self.completed_order_no = self.driver_ui.order_no
        mode = "已有订单续跑完成" if self.resuming_order else "全 UI 流程完成"
        logger.info(f"【{tag} {mode}】订单 {self.driver_ui.order_no} 已完成且已支付")

    # ==================== UI 下单辅助方法 ====================

    def _android_wait_current_payment(self, tag):
        """等待真实乘客费用页，并核对付款金额等于司机刚提交的车费加附加费。"""
        from decimal import Decimal, InvalidOperation
        settings = self.order_settings.get("driver") or {}
        if self._driver_use_ui():
            expected = self.driver_ui.bill_total
            if expected is None:
                expected = Decimal(str(os.environ.get("HK_ORDER_AMOUNT", settings.get("fare", "5")))) + Decimal(
                    str(os.environ.get("HK_OTHER_AMOUNT", settings.get("surcharge", "0"))))
        else:
            state = self.driver_api.get_order_status(self.current_order_no)
            if state.get("order_no") != self.current_order_no or state.get("status") != "unpaid":
                raise RuntimeError("司机同订单未确认待付，禁止提交付款")
            fee = ((state.get("data") or {}).get("fee_info") or {}).get("driver_order_fee")
            if fee is None:
                raise RuntimeError("司机 API 真实账单金额缺失，禁止使用默认金额付款")
            expected = None
            if fee != "":
                try:
                    expected = Decimal(str(fee))
                except (InvalidOperation, ValueError) as exc:
                    raise RuntimeError("司机 API 真实账单金额格式无效，禁止付款") from exc
                if not expected.is_finite() or expected <= 0:
                    raise RuntimeError("司机 API 真实账单金额无效，禁止付款")
        self._android_open_current_unpaid_order(tag)
        if expected is None:
            expected = self._postpaid_bill_amount(self._passenger_root(), self.current_order_no)
            submitted = getattr(self, "_api_submitted_bill", None)
            if submitted is not None and (submitted["order_no"] != self.current_order_no
                                           or submitted["total"] != expected):
                raise RuntimeError("乘客真实账单与同订单成功提交的司机费用不一致，禁止付款")
            logger.info("【%s】司机服务详情金额为空，使用同单乘客原生费用，不使用默认金额或司机收入", tag)
        timeout = (self.order_settings.get("order_validation") or {}).get("completion_timeout", 90)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            texts = self._android_get_all_texts(self.client)
            if any(kw in t for t in texts for kw in ("支付失敗", "支付失败", "訂單已取消", "订单已取消")):
                raise RuntimeError(f"{tag}: 乘客订单支付失败或取消，停止操作")
            for text in texts:
                match = re.search(r"(?:確認支付|确认支付)\s*([0-9]+(?:\.[0-9]+)?)\s*HKD", text)
                if match:
                    assert Decimal(match.group(1)) == expected, f"{tag}: 付款金额与司机账单不一致，禁止提交"
                    self._android_screenshot("epayment_current_before_payment.png")
                    logger.info("【%s】已确认乘客付款金额 %s HKD", tag, expected)
                    return
            time.sleep(1)
        raise TimeoutError(f"{tag}: 未等到带金额的确认支付页面，不跳过支付")

    def _android_click_confirm_call(self, tag):
        """乘客确认呼叫只执行乘客 UI，不读取或验证司机 App token。"""
        return super()._android_click_confirm_call(tag)

    def _android_click_confirm_pay(self, tag):
        """乘客确认支付不以司机接口会话为前置，司机接单在下单成功之后。"""
        return super()._android_click_confirm_pay(tag)

    def _can_retry_unconfirmed_prepayment(self):
        """仅测试环境的明确预付异常可重下单，超时和单独的退款提示不触发。"""
        api = self.order_settings.get("driver_api") or {}
        if (api.get("base_url", "").rstrip("/") not in ("http://driver-test.sunlightmobility.hk",
                                                        "https://driver-test.sunlightmobility.hk")
                or self.CAR_TYPE not in ("charter", "online")
                or not getattr(self, "_prepayment_submission_started", False)
                or getattr(self, "current_order_no", None) or getattr(self, "_api_bound_order_no", None)
                or self.client.driver.current_package != E.PASSENGER_BUNDLE_ID):
            return False
        texts = self._android_get_all_texts(self.client)
        return any(label in text for text in texts for label in
                   ("仍然無法確認您的付款", "仍然无法确认您的付款", "未能查閱到付款記錄", "未能查阅到付款记录"))

    def _submit_call_once(self, tag):
        """打表与包车共享单次提交标记；点击异常也不清除标记。"""
        if getattr(self, "_call_submission_started", False):
            raise RuntimeError("本场景已发起确认呼叫，必须先只读核对订单，禁止重复提交")
        self._call_submission_started = True
        # 取价/下单网络抖动会弹出「網絡信號異常」，遮挡「確認呼叫」按钮，先关闭再点击
        self._android_dismiss_network_error(tag=tag)
        self._android_click_confirm_call(tag)

    def _submit_prepayment_once(self, tag):
        """预付确认与呼叫分别记录，提交结果未知时不重复确认。"""
        if not getattr(self, "_call_submission_started", False):
            raise RuntimeError("尚未发起本场景呼叫，禁止确认预付")
        if getattr(self, "_prepayment_submission_started", False):
            raise RuntimeError("本场景已发起确认预付，禁止重复提交")
        self._prepayment_submission_started = True
        self._android_click_confirm_pay(tag)

    def _prepaid_click_call_and_select_payment(self, tag):
        """先付车型下单流程：点击确认呼叫 → 预付页面选支付方式 → 确认支付并呼叫。

        包車價的士或網約車經濟型点击"確認呼叫"后弹出预付车费页面（收银台），
        在该页面选择支付方式（Alipay HK / 信用卡或扣帳卡）后，
        点击"確認支付並呼叫"后先调用submitted阶段的公共渠道支付，再等待下单结果。
        银行卡保留表单未出现的兼容行为；Alipay需确认SUCCESS并返回App，均不提前回首页。
        下单成功不等于司机行程已完成或同订单最终到账。

        :param tag: 日志标签。
        :return: True 表示下单成功，False 表示下单失败。
        """
        if self.PAYMENT not in ("bankcard", "alipay"):
            raise ValueError("先付车型仅支持已实现的 bankcard/alipay 渠道")
        pay_label = PAYMENT_LABELS.get(self.PAYMENT, self.PAYMENT)
        max_payment_retries = 3
        for retry in range(max_payment_retries + 1):
            if retry:
                logger.warning("【%s】预付结果未知，重启乘客App重新下单（重试 %s/%s）",
                               tag, retry, max_payment_retries)
                self._android_restart_passenger_for_payment()
                self._wait(lambda: self._passenger_home_without_order(self._passenger_root()),
                           "重启后未确认无阻断首页，禁止重新下单", timeout=20)
                self._prepayment_submission_started = False
                self._call_submission_started = False
                self._bankcard_payment_uncertain = False
                self._alipay_submission_scope = None
                self._prepaid_expected_order_no = None
                self._android_launch_setup_and_addresses(
                    tag, E.DEFAULT_START_ADDRESS, E.DEFAULT_END_ADDRESS)
                self._android_select_car_type(tag, car_type=self.CAR_TYPE)
            self._submit_call_once(tag)
            if self._android_is_login_page():
                raise RuntimeError("先付车型呼叫后进入登录页，结果未知，禁止重新呼叫或预付")
            result = self._android_wait_order_result(tag, max_checks=15)
            if result == "cancel_limit_reached":
                return result
            if result == "ongoing_order" and not retry:
                return self._android_handle_unfinished_order_popup(tag)
            if result != "cashier":
                raise RuntimeError(f"{tag}: 未确认本次预付页面（{result}），停止呼叫和支付")
            # 步骤 8：在预付页面选择支付方式
            logger.info(f"【{tag} 步骤 8】预付页面选择{pay_label}支付方式...")
            self._android_select_payment(tag, payment=self.PAYMENT)
            if self.PAYMENT == "alipay":
                from passenger_android_core.JRYG_alipay_result import payment_amount

                self._alipay_expected_amount = payment_amount(self._android_get_all_texts(self.client))
            self._android_screenshot(f"JRYG_{self.CAR_TYPE}_{self.PAYMENT}_03_payment_selected.png")

            # 步骤 9：点击"確認支付並呼叫"
            logger.info(f"【{tag} 步骤 9】点击确认支付并呼叫...")
            self._submit_prepayment_once(tag)

            try:
                self._android_pay(tag, payment=self.PAYMENT, stage="submitted")
            except (TimeoutError, RuntimeError):
                if not self._can_retry_unconfirmed_prepayment():
                    raise
            else:
                if self._android_is_login_page():
                    raise RuntimeError("确认预付后进入登录页，禁止登录后自动重下单或付款")
                logger.info("【%s 步骤 10】确认支付后等待下单结果...", tag)
                result = self._android_wait_order_result(tag, max_checks=15)
                if result == "success":
                    return True
                if result != "payment_unconfirmed" or not self._can_retry_unconfirmed_prepayment():
                    raise RuntimeError(f"{tag}: 预付后下单结果未确认（{result}），禁止重下单或重复付款")
        raise RuntimeError(f"{tag}: 付款结果未知，已重试{max_payment_retries}次，停止并保留现场")

    def _click_call_and_check_login_then_retry(self, tag):
        """保留调用入口；确认呼叫只提交一次，未核实结果不得重新下单。"""
        self._submit_call_once(tag)
        if self._android_is_login_page():
            raise RuntimeError("呼叫后进入登录页，订单创建结果未核实，禁止登录后自动重放")
        result = self._android_wait_order_result(tag, max_checks=15)
        if result == "success":
            return True
        if result == "cancel_limit_reached":
            return "cancel_limit_reached"
        if result == "ongoing_order":
            return self._android_handle_unfinished_order_popup(tag)
        raise RuntimeError(
            "确认呼叫未获得成功结果（%s），停止并保留现场；禁止换终点、取消或重新呼叫" % result)

    def _android_handle_unfinished_order_popup(self, tag):
        """处理"您還有未完成的訂單"提示弹窗。

        点击"去完成" → 跳转到订单详情页 → 返回 ongoing_order 让上层用司机 API 流转。
        不取消订单。
        """
        # 点击"去完成"/"去處理"按钮
        go_clicked = self._android_click_dialog_button(
            ["去完成", "去處理", "去处理"], tag=tag, fallback_coord=(259, 482), wait_after=2)

        if not go_clicked:
            # 点击"稍後"/"關閉"关闭弹窗后重试
            if self._android_click_dialog_button(
                    ["稍後", "稍后", "關閉", "关闭"], tag=tag, wait_after=2):
                return None

        # 等待订单详情页加载完成（最多 10 秒）
        for load_wait in range(10):
            time.sleep(1)
            texts = self._android_get_all_texts(self.client)
            if any(kw in t for t in texts for kw in
                   ["取消訂單", "行程結束", "行程结束", "確認支付", "費用明細",
                    "訂單編號", "想去哪裡", "主頁"]) or len(texts) > 3:
                break

        joined = "".join(texts)
        logger.info(f"【{tag}】点击'去完成'后页面文本: {texts[:200]}")

        # 不管是订单详情页还是费用页，都返回 ongoing_order 让上层用司机 API 流转
        if any("取消訂單" in t or "取消订单" in t for t in texts):
            logger.info(f"【{tag}】已进入订单详情页，等待司机API流转")
            return "ongoing_order"
        if any("確認支付" in t or "确认支付" in t or "費用明細" in t or "费用明细" in t
               for t in texts):
            logger.info(f"【{tag}】已进入费用页，等待司机API流转后支付")
            return "ongoing_order"
        logger.warning(f"【{tag}】点击'去完成'后未识别页面类型，按进行中订单处理")
        return "ongoing_order"

    def _android_finish_residual_payment(self, tag):
        """完成残留订单支付。

        基于页面实际文本精确判断当前状态，依次推进：
        1. 订单详情页（有"取消訂單"）→ 等待行程结束变为费用页
        2. 费用页（有"確認支付"）→ 滑动露出支付方式 → 选Alipay HK → 点击確認支付
        3. 沙箱支付页（有"Pay Now"）→ 点击Pay Now
        4. 支付完成页（有"打開"或"SUCCESS"）→ 点击打開返回App
        5. 返回App首页（有"想去哪裡"）→ 完成
        """
        deadline = time.monotonic() + 180
        step = "start"
        clicked_confirm = False
        clicked_pay_now = False

        while time.monotonic() < deadline:
            texts = self._android_get_all_texts(self.client)
            joined = "".join(texts)
            if any(keyword in text for text in texts for keyword in E.PAYMENT_UNCONFIRMED_KEYWORDS):
                raise RuntimeError("遗留订单付款记录或退款结果待核对，停止，不重复付款或重新下单")
            if any(keyword in text for text in texts for keyword in E.ORDER_CANCELLED_KEYWORDS):
                raise RuntimeError("遗留订单已取消，停止付款等待，不操作司机或重复付款")

            # 步骤1：订单详情页（有"取消訂單"），等待行程结束
            if not clicked_confirm and any(text.strip() in ("取消訂單", "取消订单") for text in texts):
                if step != "detail":
                    logger.info(f"【{tag}】残留订单在详情页，等待行程结束变为费用页")
                    step = "detail"
                time.sleep(5)
                continue

            # 步骤2：费用页（有"確認支付"），滑动→选支付方式→点击确认支付
            if not clicked_confirm and ("確認支付" in joined or "确认支付" in joined):
                if step != "payment":
                    logger.info(f"【{tag}】残留订单费用页，准备支付")
                    step = "payment"
                # 向上滑动露出支付方式
                if not any("Alipay" in t for t in texts):
                    logger.info(f"【{tag}】向上滑动露出支付方式")
                    w, h = self.client.window_size()
                    self.client.swipe(w // 2, int(h * 0.65), w // 2, int(h * 0.30), 0.5)
                    time.sleep(2)
                    texts = self._android_get_all_texts(self.client)
                # 点击 Alipay HK
                if any("Alipay" in t for t in texts):
                    logger.info(f"【{tag}】点击Alipay HK支付方式")
                    self._click_text(["Alipay HK"])
                    time.sleep(3)
                # 点击Alipay HK后重新读取页面，确认"確認支付"按钮仍然存在再点击
                texts = self._android_get_all_texts(self.client)
                joined = "".join(texts)
                if "確認支付" in joined or "确认支付" in joined:
                    logger.info(f"【{tag}】点击確認支付")
                    self._click_text(["確認支付", "确认支付"], required=False)
                else:
                    # 点击Alipay HK后页面已跳转（可能直接进入沙箱），不点確認支付
                    logger.info(f"【{tag}】点击Alipay HK后页面已跳转，跳过確認支付")
                clicked_confirm = True
                time.sleep(5)
                continue

            # 步骤3：沙箱支付页（有"Pay Now"），点击Pay Now
            if clicked_confirm and not clicked_pay_now and "Pay Now" in joined:
                logger.info(f"【{tag}】沙箱支付页，点击Pay Now")
                self._click_text(["Pay Now"])
                clicked_pay_now = True
                time.sleep(5)
                continue

            # 步骤4：支付完成页（有"打開"或"SUCCESS"），点击打開返回App
            if clicked_pay_now and ("打開" in joined or "打开" in joined or "SUCCESS" in joined):
                logger.info(f"【{tag}】支付完成，点击打開返回App")
                self._click_text(["打開", "打开"], required=False)
                time.sleep(8)
                continue

            # 步骤5：已返回App（首页或订单详情页都算返回）
            if clicked_pay_now and any(kw in joined for kw in (
                    "想去哪裡", "想去哪里", "主頁", "主页",
                    "安全中心", "取消訂單", "取消订单",
                    "聯繫司機", "聯繫客服", "分享行程",
                    "包車價", "打錶", "確認呼叫")):
                logger.info(f"【{tag}】支付完成已返回App")
                return True

            # 沙箱页 loading 状态（文本很少且有loading），等待
            non_empty = [t for t in texts if t.strip()]
            if clicked_confirm and len(non_empty) <= 6 and "loading" in joined.lower():
                logger.info(f"【{tag}】沙箱支付页loading中，等待")
                time.sleep(3)
                continue

            time.sleep(3)

        logger.warning(f"【{tag}】残留订单支付未在180秒内完成，当前step={step}, "
                       f"clicked_confirm={clicked_confirm}, clicked_pay_now={clicked_pay_now}")
        return False

    def _android_complete_payment(self, tag):
        """正常后付及遗留订单均委托公共支付入口；现金保持原返回首页行为。"""
        if self.final_payment == "cash":
            return self._android_back_to_home(tag)
        # 等待支付页面加载（確認支付/費用明細等关键词出现）
        deadline = time.monotonic() + 30
        loaded = False
        while time.monotonic() < deadline:
            texts = self._android_get_all_texts(self.client)
            if any(kw in t for t in texts for kw in ("確認支付", "确认支付", "費用明細", "费用明细", "訂單編號", "订单编号")):
                logger.info(f"【{tag}】支付页面已加载")
                loaded = True
                break
            time.sleep(2)
        if not loaded:
            raise TimeoutError(f"{tag}: 未确认后付费用页，停止，不跳过或重复付款")
        if getattr(self, "_postpaid_submission_started", False):
            raise RuntimeError("本场景已提交后付，禁止重复付款")
        self._postpaid_submission_started = True
        return self._android_pay(tag, payment=self.final_payment)

    def _ui_cleanup_ongoing_order(self, tag):
        raise NotImplementedError("平台必须实现旧单及首页核验，禁止跳过阶段 0")

    def _read_driver_stage(self, api, order_no):
        value = api.get_order_status(order_no)
        if (not isinstance(value, dict) or value.get("order_no") != order_no
                or value.get("status") not in {"accepted", "arrived", "in_trip", "bill_pending", "unpaid", "completed"}):
            raise RuntimeError("司机同订单阶段未确认，停止，不重放订单动作")
        return value

    def _wait_driver_stage(self, api, order_no, expected, reason):
        def ready():
            state = self._read_driver_stage(api, order_no)
            return state if state["status"] in expected else False

        timeout = (self.order_settings.get("order_validation") or {}).get("state_timeout", 60)
        return self._wait(ready, f"{reason}：同单状态始终未确认；停止，不重发", timeout=timeout)

    def _submit_driver_stage_once(self, api, order_no, action, expected, label):
        """响应丢失时仅查询同单阶段；明确拒绝则立即停止。"""
        try:
            result = action(order_no)
        except DriverWriteUnconfirmed:
            logger.warning("【司机 API】%s响应未知，订单 %s 只读核对，不重发", label, order_no)
            return self._wait_driver_stage(api, order_no, expected, f"{label}响应未确认")
        if not isinstance(result, dict) or result.get("code") != 10000:
            raise RuntimeError(f"{label}未返回明确业务成功，停止，不重发")
        return self._wait_driver_stage(api, order_no, expected, f"{label}后")

    def _cleanup_ongoing_order_via_driver_api(self, tag):
        """只处理已确认归属的旧单，任何缺证或歧义均保留现场。"""
        if self._driver_use_ui():
            raise RuntimeError("旧单未终结且没有启用司机 API 同单核验，禁止新单")
        order_no = self._read_visible_order_no()
        api = self._driver_api_login(tag)
        state = self._read_driver_stage(api, order_no) if order_no else None
        terminal = {"unpaid", "completed"}
        if state is None or state["status"] not in terminal:
            serving = api.get_serving_order()
            data = serving.get("data") if isinstance(serving, dict) and serving.get("code") == 10000 else None
            if not isinstance(data, dict):
                raise RuntimeError("司机服务单查询结果未知，不能当作无服务单，禁止取消或创建新单")
            candidates = [data[key] for key in ("order_no", "orderNo") if data.get(key) not in (None, "")]
            if data.get("has_serving_order") is False and not candidates:
                raise RuntimeError("司机明确没有服务单，但乘客旧单未终结，禁止自动取消或创建新单")
            if (not order_no or not candidates or any(candidate != order_no for candidate in candidates)
                    or ("has_serving_order" in data and data["has_serving_order"] is not True)
                    or api.order_no not in (None, "", order_no)):
                raise RuntimeError("乘客旧单与司机当前服务单未唯一对上，禁止流转、取消或创建新单")
            for phase, action, expected, label in (
                    ("accepted", api.arrive_pickup, {"arrived"}, "旧单到达上车点"),
                    ("arrived", api.start_trip, {"in_trip"}, "旧单接载"),
                    ("in_trip", api.arrive_destination, {"bill_pending"}, "旧单到达目的地")):
                if state["status"] == phase:
                    state = self._submit_driver_stage_once(api, order_no, action, expected, label)
            if state["status"] == "bill_pending":
                # 不按本次新单车型或金额猜测旧单账单。
                state = self._submit_driver_stage_once(
                    api, order_no, lambda number: api.submit_bill(number, fare=None, surcharge=None),
                    terminal, "旧单确认账单")
        if state["status"] not in terminal:
            raise RuntimeError("旧单未核验结束，禁止创建新单")

        def terminal_page():
            root = self._passenger_root()
            texts = [node_text(node) for node in visible_nodes(root)]
            if any(word in text for text in texts for word in (*E.PAYMENT_UNCONFIRMED_KEYWORDS, *E.ORDER_CANCELLED_KEYWORDS)):
                raise RuntimeError("旧单付款或退款需核对，禁止创建新单")
            return any(text.strip() in E.ORDER_FINISHED_LABELS for text in texts)

        self._wait(terminal_page, "同单已结束但乘客终态页面未确认，禁止创建新单", timeout=15)
        if self._read_visible_order_no() != order_no:
            raise RuntimeError("乘客终态页面不是原遗留订单，禁止付款或创建新单")
        logger.info("【%s】遗留订单 %s 行程终态已核验，仍须确认到账和首页", tag, order_no)

    # ==================== 司机端辅助方法 ====================

    def _driver_use_ui(self):
        """读取配置 driver.use_ui，默认 true 走 UI 自动化。"""
        driver_cfg = self.order_settings.get("driver") or {}
        return driver_cfg.get("use_ui", True)

    def _driver_api_login(self, tag):
        """付款前仅核验司机登录，成功会话复用，不出车或操作订单。"""
        api = getattr(self, "driver_api", None)
        if api is not None and api.token:
            return api
        from passenger_android_core.driver_api.JRYG_driver_api_flow import DriverApiFlow
        driver_cfg = self.order_settings.get("driver") or {}
        mobile = driver_cfg.get("mobile") or "11018251"
        code = driver_cfg.get("code") or "123456"
        driver_api_cfg = self.order_settings.get("driver_api") or {}
        if api is None:
            api = DriverApiFlow(base_url=driver_api_cfg.get("base_url"),
                                car_id=driver_api_cfg.get("car_id", 0),
                                biz_type=driver_api_cfg.get("biz_type", 1))
        try:
            api.login(mobile, code)
            if not api.token:
                raise RuntimeError("司机登录未获取有效 token")
        except Exception:
            self.driver_api = None
            api.close()
            raise
        self.driver_api = api
        logger.info("【%s】司机 API 登录预检通过，尚未出车或操作订单", tag)
        return api

    def _driver_api_go_online(self, tag):
        """API 模式：复用登录会话，乘客呼叫中才出车听单。"""
        api = self._driver_api_login(tag)
        api.go_online()
        logger.info("【%s】司机 API 已登录并出车听单", tag)

    def _driver_api_grab_and_flow(self, tag, order_no=None):
        """只推进已由双端确认的本轮新订单，不从任意司机服务单回填。"""
        stop_after = os.environ.get("HK_DRIVER_UI_STOP_AFTER", "submitted")
        driver_cfg = self.order_settings.get("driver") or {}
        fare = driver_cfg.get("fare", "5")
        surcharge = driver_cfg.get("surcharge", "0")
        passenger_tail = driver_cfg.get("passenger_tail", "")

        api = getattr(self, "driver_api", None)
        if (not order_no or api is None or api.order_no != order_no
                or getattr(self, "_api_bound_order_no", None) != order_no
                or getattr(self, "current_order_no", None) != order_no):
            raise RuntimeError("缺少乘客与司机双端同单绑定，禁止推进司机服务状态")
        if stop_after == "accepted":
            return True  # 阶段 1 已核对接单，不再重复查询接单或提交 grab。

        state = self._read_driver_stage(api, order_no)
        logger.info("【%s】订单 %s 当前阶段：%s", tag, order_no, state["status"])
        for phase, label, action, expected in (
                ("accepted", "到达上车点", api.arrive_pickup, {"arrived"}),
                ("arrived", "开始行程", api.start_trip, {"in_trip"}),
                ("in_trip", "到达目的地", api.arrive_destination, {"bill_pending"})):
            if state["status"] != phase:
                continue
            state = self._submit_driver_stage_once(api, order_no, action, expected, label)
            if phase == "arrived":
                time.sleep(30)
        if state["status"] == "bill_pending":
            def submit(number):
                if self.CAR_TYPE == "charter":
                    return api.submit_bill(number, fare=None, surcharge=None)
                return api.submit_bill(number, fare=fare, surcharge=surcharge, passenger_tail=passenger_tail)

            state = self._submit_driver_stage_once(api, order_no, submit, {"completed", "unpaid"}, "确认账单")
            if self.CAR_TYPE == "meter":
                from decimal import Decimal
                self._api_submitted_bill = {"order_no": order_no,
                                            "total": Decimal(str(fare)) + Decimal(str(surcharge))}
        self._api_status_data = state
        logger.info("【%s】司机 API 阶段已确认：%s；已完成动作不重放", tag, state["status"])
        return state["status"] in ("completed", "unpaid")

    # ==================== 司机端 UI 辅助方法 ====================

    def _driver_ui_go_online(self, tag, resume_existing=False):
        """准备新订单听单状态；如有进行中订单则记录续跑标记。"""
        self.driver_runtime = self._resolve_driver_runtime()
        _driver_settings = self.order_settings.get("driver") or {}
        _mobile = os.environ.get("HK_DRIVER_UI_MOBILE") or _driver_settings.get("mobile") or "11018251"
        _code = os.environ.get("HK_DRIVER_UI_CODE") or _driver_settings.get("code") or "123456"
        _go_online_args = ["--wda-url", self.driver_runtime.wda_url, "--stop-after", "online",
                           "--mobile", str(_mobile), "--code", str(_code)]
        args = self._driver_parser().parse_args(_go_online_args)
        self.driver_ui = self._create_driver_flow(args)
        self.resuming_order = self.driver_ui.ensure_online(resume_existing=resume_existing)
        if self.resuming_order:
            logger.warning("【%s】司机端存在进行中订单，将续跑当前订单流程", tag)
        else:
            logger.info("【%s】司机 UI 已确认听单，继续乘客下单", tag)

    def _driver_ui_grab_and_flow(self, tag):
        """乘客下单后切回司机，UI 接单、滑动状态并提交测试账单，不请求业务 API。"""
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
        # 司机登录手机号和验证码（未登录时自动登录）
        mobile = os.environ.get("HK_DRIVER_UI_MOBILE") or settings.get("mobile") or "11018251"
        args.extend(["--mobile", str(mobile)])
        code = os.environ.get("HK_DRIVER_UI_CODE") or settings.get("code") or "123456"
        args.extend(["--code", str(code)])
        if self.CAR_TYPE == "meter":
            fare = "5" if self.PAYMENT == "cash" else str(os.environ.get("HK_ORDER_AMOUNT", settings.get("fare", "5")))
            args.extend(["--fare", fare])
        # 包车车费由预付订单固定，只读取司机实际账单，不套用打表的测试金额。
        tail = os.environ.get("HK_DRIVER_PASSENGER_TAIL") or settings.get("passenger_tail")
        if tail:
            if not str(tail).isdigit() or len(str(tail)) != 4:
                raise RuntimeError("请配置四位乘客测试尾号")
            args.extend(["--tail", str(tail)])
        if self.PAYMENT == "cash":
            args.append("--cash-collected")
            logger.info("【%s】现金测试用例：车费5 HKD、附加费0 HKD；回读核对后滑动确认收款，无需额外环境开关", tag)
        self.driver_ui.args = self._driver_parser().parse_args(args)
        try:
            self.driver_ui.run()
        except Exception:
            self.driver_ui.snapshot("failed_order_flow")
            raise
        expected = ("departure", "pickup") if stop_after == "accepted" else ("unpaid", "complete")
        assert self.driver_ui.last_phase in expected, f"{tag}: 司机 UI 未确认接单或账单提交成功"
