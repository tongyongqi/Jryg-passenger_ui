"""香港 Android 订单适配：组合公共模块，业务编排继续继承 Android。

只覆盖原生设备、滑块及付款页同单校验，最终支付状态仍由共享司机流程核验。
"""

import os
import re
import time
import xml.etree.ElementTree as ET
from decimal import Decimal

from passenger_android_core.JRYG_android_base import AndroidUIBase, BASE_DIR
from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import resolve_runtime
from passenger_android_core.JRYG_android_passenger import AndroidPassengerMixin
from passenger_android_core.main_flow.payment import AndroidPaymentMixin
from passenger_android_core.JRYG_driver_ui import (
    ACTION_LABELS, LOG, DriverUIFlow, center, find_label, is_history_list, node_text,
    parser, read_fixed_fare, read_order_no, rect, visible_nodes,
)
from passenger_android_core.main_flow.order_flow import TestOrderBase


def read_android_fixed_fare(root):
    """按原生账单区域合读金额与HKD；缺失、多值、异币或输入框均停止。"""
    nodes = visible_nodes(root)
    prefix = "com.sunlightmobility.driver:id/"
    resources = ("cl_fixed_price", "tv_fixed_price_title", "ll_fixed_price_amount",
                 "tv_fixed_price_amount", "tv_fixed_price_unit")
    if not any(node.get("resource-id") == prefix + resource for node in nodes for resource in resources):
        return read_fixed_fare(root)
    if not {"確認賬單", "確認收款"}.issubset({node_text(node) for node in nodes}):
        raise RuntimeError("Android包车固定价账单尚未就绪，禁止确认收款")
    if any(node.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField") for node in nodes):
        raise RuntimeError("Android包车固定车费出现输入框，禁止提交")
    fields = {}
    for resource in resources:
        matches = [node for node in nodes if node.get("resource-id") == prefix + resource]
        if len(matches) != 1:
            raise RuntimeError(f"Android包车车费区域缺失或不唯一：{resource}")
        fields[resource] = matches[0]
    section = fields["cl_fixed_price"]
    row = fields["ll_fixed_price_amount"]
    if (fields["tv_fixed_price_title"] not in list(section.iter()) or row not in list(section.iter())
            or fields["tv_fixed_price_amount"] not in list(row.iter())
            or fields["tv_fixed_price_unit"] not in list(row.iter())):
        raise RuntimeError("Android金额与币种不属于同一固定车费区域，禁止提交")
    title, number, unit = (fields[key] for key in ("tv_fixed_price_title", "tv_fixed_price_amount", "tv_fixed_price_unit"))
    if any(node.tag != "XCUIElementTypeStaticText" for node in (title, number, unit)):
        raise RuntimeError("Android固定车费不是只读文本，禁止提交")
    if node_text(title).strip() != "車費" or node_text(unit).strip() != "HKD":
        raise RuntimeError("Android固定车费标题或币种不符，禁止确认收款")
    value = node_text(number).strip()
    if re.fullmatch(r"\d+(?:\.\d{1,2})?", value) is None:
        raise RuntimeError("Android固定车费金额无效，禁止确认收款")
    return Decimal(value)


def read_android_passenger_car_numbers(root):
    """只拼接同一车牌行的区域字母与号码，不从页面其他位置猜测前缀。"""
    nodes = visible_nodes(root)
    numbers = [node for node in nodes
               if node.get("resource-id", "").split("/")[-1] == "tv_car_number"]
    if len(numbers) > 1:
        raise RuntimeError("Android乘客页车牌号码控件不唯一，停止司机身份核验")
    parents = {child: parent for parent in root.iter() for child in parent}
    cars = set()
    for number in numbers:
        parent = parents.get(number)
        siblings = list(parent) if parent is not None else []
        areas = [node for node in siblings if node in nodes
                 and node.get("resource-id", "").split("/")[-1] == "tv_car_area"]
        if len(areas) > 1:
            raise RuntimeError("Android乘客页车牌前缀不唯一，停止司机身份核验")
        prefix = re.sub(r"\s+", "", node_text(areas[0])).upper() if areas else ""
        suffix = re.sub(r"\s+", "", node_text(number)).upper()
        if areas and re.fullmatch(r"[A-Z]", prefix) is None:
            raise RuntimeError("Android乘客页车牌前缀无效，停止司机身份核验")
        plate = prefix + suffix
        if re.fullmatch(r"[A-Z]{1,2}\d{1,4}", plate) is None:
            raise RuntimeError("Android乘客页完整车牌格式无效，停止司机身份核验")
        cars.add(plate)
    return cars


class AndroidDriverUIFlow(DriverUIFlow):
    """共享司机状态机的Android原生动作适配，不使用司机业务接口。

    不管执行到哪个阶段，如果设备熄屏，唤醒后继续执行，不中断测试。
    """

    def root(self, read_deadline=None):
        """读取页面前先检测 Android 设备熄屏并唤醒，不管执行到哪个阶段。"""
        udid = getattr(self.client, "_udid", None) or getattr(self.client, "udid", None)
        if udid:
            from passenger_android_core.JRYG_android_device_guard import ensure_unlocked as _ensure_unlocked
            _ensure_unlocked(udid)
        return super().root(read_deadline)

    def detect_phase(self, root):
        """先用共享识别规则；未知页按真实Android滑块补识别出发阶段、登录页。"""
        phase = super().detect_phase(root)
        if phase != "unknown":
            return phase
        target = find_label(root, ("已出發", "已出发"))
        if target is not None and any(
            node.get("resource-id", "").split("/")[-1] in ("ll_drag_view", "drag_view", "sb_drag")
            and target in list(node.iter()) for node in visible_nodes(root)
        ):
            return "departure"
        texts = {node_text(node) for node in visible_nodes(root)}
        # Android 司机登录页文本与 Android 不同，需要单独匹配
        if texts.intersection({
            "登錄/註冊", "登录/注册",
            "立即註冊，開始接單賺錢", "立即注册，开始接单赚钱",
            "歡迎登錄/註冊陽光車主", "欢迎登录/注册阳光车主",
            "同意並登錄", "同意并登录",
        }):
            return "login"
        if "請輸入驗證碼" in texts or "请输入验证码" in texts:
            return "code"
        return phase

    def back_from_paid_detail(self, root):
        """确认详情具有唯一订单号后返回；已支付前置由调用方核验。"""
        read_order_no(root)
        self.client.back()

    def wait_for_entry_page(self):
        """确认安卓历史列表后只返回一次；未知页面不盲目返回，不执行订单动作。"""
        deadline = min(self.deadline, time.monotonic() + self.args.step_timeout)
        returned = False
        prefix = "com.sunlightmobility.driver:id/"
        while time.monotonic() < deadline:
            root = self.root()
            phase = self.detect_phase(root)
            self._check_device_availability(phase)
            nodes = visible_nodes(root)
            titles = [node for node in nodes if node.get("resource-id") == prefix + "tv_bar_title"]
            native_history = False
            if any(node_text(node).strip() == "我的行程" for node in titles):
                if len(titles) != 1:
                    raise RuntimeError("Android行程列表标题不唯一，停止返回")
                lists = [node for node in nodes if node.get("resource-id") == prefix + "rl_order_list"]
                if len(lists) > 1:
                    raise RuntimeError("Android行程列表不唯一，停止返回")
                ids = {node.get("resource-id") for node in nodes}
                native_history = bool(lists) or {prefix + "tv_order_time", prefix + "tv_order_status"}.issubset(ids)
            if native_history or is_history_list(root):
                if not returned:
                    returned = True
                    try:
                        self.client.back()
                    except Exception as exc:
                        raise RuntimeError("Android历史列表返回响应未确认，禁止重复返回") from exc
                    LOG.info("Android已确认我的行程列表，单次原生返回听单首页；未出车、接单或收款")
            elif phase != "unknown":
                return root, phase
            time.sleep(self.args.interval)
        self.snapshot("driver_entry_navigation_timeout")
        raise TimeoutError("Android司机准备页恢复超时：原生历史列表返回未确认或仍为未知页；未重复返回或推进订单")

    def _open_bound_history_order(self):
        """按本次绑定号打开我的行程卡片，不点第一条收入通知或按金额/时间猜单。"""
        prefix = "com.sunlightmobility.driver:id/"
        pages = 0
        previous = None
        while time.monotonic() < self.deadline:
            root = self.root()
            nodes = visible_nodes(root)
            titles = [node for node in nodes if node.get("resource-id") == prefix + "tv_bar_title"]
            if not titles:
                self._check_device_availability(self.detect_phase(root))
                time.sleep(self.args.interval)
                continue
            if len(titles) != 1 or node_text(titles[0]).strip() != "我的行程":
                raise RuntimeError("Android当前不是司机行程列表，禁止点击其他订单")
            lists = [node for node in nodes if node.get("resource-id") == prefix + "rl_order_list"]
            if not lists:
                time.sleep(self.args.interval)
                continue
            if len(lists) != 1:
                raise RuntimeError("Android司机行程列表不唯一，停止同订单核验")
            identifiers = [node for node in visible_nodes(lists[0])
                           if node.get("resource-id") == prefix + "tv_order_id"]
            matches = [node for node in identifiers if node_text(node).strip() == self.order_no]
            if len(matches) > 1:
                raise RuntimeError("Android本次订单记录不唯一，禁止点击")
            if matches:
                selector = (f"//*[@resource-id='{prefix}rl_order_list']"
                            f"//*[@resource-id='{prefix}tv_order_id' and @text='{self.order_no}']"
                            "/ancestor::*[@clickable='true'][1]")
                cards = self.client.driver.find_elements("xpath", selector)
                if len(cards) != 1 or not cards[0].is_displayed() or not cards[0].is_enabled():
                    raise RuntimeError("Android本次订单卡片缺失或不唯一，停止核验")
                ids = cards[0].find_elements("xpath", f".//*[@resource-id='{prefix}tv_order_id']")
                if len(ids) != 1 or ids[0].text != self.order_no:
                    raise RuntimeError("Android订单卡片已改变，禁止打开其他订单")
                if time.monotonic() >= self.deadline:
                    raise TimeoutError("Android同订单核验总超时，未点击详情")
                cards[0].click()
                LOG.info("Android已按绑定订单号打开行程详情：%s", self.order_no)
                return
            signature = tuple(node_text(node).strip() for node in identifiers)
            if not signature or signature == previous or pages >= 10:
                time.sleep(self.args.interval)
                continue
            x, y, width, height = rect(lists[0])
            if width <= 0 or height <= 120:
                raise RuntimeError("Android行程列表范围无效，停止核验")
            self.client.swipe(round(x + width / 2), round(y + height * 0.8),
                              round(x + width / 2), round(y + height * 0.25), duration=0.5)
            previous = signature
            pages += 1
            time.sleep(self.args.interval)
        raise TimeoutError(f"Android行程列表未找到本次订单 {self.order_no}；不重付、不接其他订单")

    def bind_existing_history_order(self, order_no):
        """从司机首页按乘客唯一订单号绑定遗留订单，不点通知、金额相同单或列表首单。"""
        if (not isinstance(order_no, str) or re.fullmatch(r"[A-Z0-9]{12}", order_no) is None
                or not any(char.isdigit() for char in order_no) or not any(char.isalpha() for char in order_no)):
            raise ValueError("Android遗留订单号无效，禁止打开历史订单")
        if order_no in self.completed_before_run:
            raise RuntimeError("Android遗留订单已处理，禁止重复绑定或付款")
        self.deadline = time.monotonic() + self.args.payment_timeout
        self._activate_driver_app()
        root, phase = self.wait_for({"online", "offer", "offline", "unpaid", "complete"})
        self.order_no = order_no
        self.awaiting_new_order = False
        if phase in ("unpaid", "complete"):
            read_order_no(root, expected=order_no)
        else:
            if phase == "offline":
                self.act(root, ACTION_LABELS["offline"])
                root, phase = self.wait_for({"online", "offer"})
            self.act(root, ("我的行程",))
            self._open_bound_history_order()
            root, phase = self.wait_for({"unpaid", "complete"})
            read_order_no(root, expected=order_no)
        self.resume_phase = self.last_phase = phase
        LOG.info("Android司机已按乘客唯一订单号绑定遗留订单：%s，阶段=%s", order_no, phase)
        return phase

    def wait_completed(self):
        """静态未支付页返回后，按绑定订单号打开行程详情，最终仍须同单已完成且已支付。"""
        if (not isinstance(self.order_no, str) or re.fullmatch(r"[A-Z0-9]{12}", self.order_no) is None
                or not any(c.isdigit() for c in self.order_no) or not any(c.isalpha() for c in self.order_no)):
            raise RuntimeError("缺少本次绑定订单号，不能用任意已支付订单代替核验")
        if self.awaiting_new_order or self.order_no in self.completed_before_run:
            raise RuntimeError("本次订单未绑定或属于启动前旧订单，不能判定通过")
        LOG.info("Android开始同订单到账核验，绑定订单=%s", self.order_no)
        self.deadline = time.monotonic() + self.args.payment_timeout
        self._activate_driver_app()
        root, phase = self.wait_for({"unpaid", "complete"})
        read_order_no(root, excluded=self.completed_before_run, expected=self.order_no)
        if phase == "unpaid":
            if find_label(root, ("返回首頁",)) is not None:
                self.act(root, ("返回首頁",))
                self.wait_for({"online", "offer", "offline"})
                root = self.root()
                if self.detect_phase(root) not in ("online", "offer", "offline"):
                    raise RuntimeError("Android司机未回到首页，禁止点击历史详情或新订单")
                self.act(root, ("我的行程",))
                self._open_bound_history_order()
            while time.monotonic() < self.deadline:
                root = self.root()
                phase = self.detect_phase(root)
                if phase in ("unpaid", "complete"):
                    read_order_no(root, excluded=self.completed_before_run, expected=self.order_no)
                    if phase == "complete":
                        break
                else:
                    self._check_device_availability(phase)
                time.sleep(self.args.interval)
            else:
                raise TimeoutError("Android本次订单详情未确认已完成且已支付；不重付或重复提交账单")
        self.last_phase = "complete"
        self.snapshot("completed_paid")
        LOG.info("Android司机同订单详情已确认已完成且已支付：%s", self.order_no)

    def dismiss_keyboard(self):
        """委托Android客户端收键盘，不用司机按钮附近的坐标兜底。"""
        self.client.dismiss_keyboard()

    def submit_bill(self, root):
        """先付车型（包车/网约车）只读核对两次后单次滑动确认收款；打表仍委托原流程。"""
        if self.args.car_type not in ("charter", "online"):
            return super().submit_bill(root)
        fare = None
        for current in (root, None):
            current = self.root() if current is None else current
            texts = {node_text(node) for node in visible_nodes(current)}
            if texts.intersection({"現金", "現金支付", "现金", "现金支付"}) and self.args.payment != "cash":
                raise RuntimeError("页面显示现金支付，但未指定cash，停止账单提交")
            if self.args.payment == "cash" and not self.args.cash_collected:
                raise RuntimeError("现金收款需确认实际已收款，再传入--cash-collected")
            value = read_android_fixed_fare(current)
            if self.args.fare is not None and value != Decimal(self.args.fare):
                raise RuntimeError("包车固定车费与显式预期金额不符，禁止确认收款")
            if self.args.surcharge is not None and Decimal(self.args.surcharge) != 0:
                raise RuntimeError("包车固定价账单不能添加非零附加费或修改车费")
            if fare is not None and value != fare:
                raise RuntimeError("包车固定车费在提交前发生变化，禁止确认收款")
            fare = value
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError("Android确认收款前已超时，未滑动或提交")
        self.bill_total = fare
        LOG.info("Android包车固定车费已核对：%s HKD；单次滑动确认收款，不修改金额", fare)
        try:
            self.act(current, ACTION_LABELS["bill"])
        except Exception as exc:
            raise RuntimeError("Android确认收款滑动响应未确认，禁止重复提交账单") from exc
        self.wait_for({"unpaid", "complete"})

    def fill(self, root, placeholder, value):
        """在输入框中填入指定值。"""
        target = self.field(root, placeholder)
        resource = target.get("resource-id")
        if not resource:
            raise RuntimeError("Android司机输入框缺少原生资源标识，停止输入")
        field = self.client(resourceId=resource).unique()
        deadline = time.monotonic() + self.args.step_timeout
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        if time.monotonic() >= deadline:
            raise TimeoutError("Android司机输入已超时，未提交")
        field.set_text(str(value))
        while time.monotonic() < deadline:
            current = self.client(resourceId=resource).unique()
            if current.native.id != field.native.id:
                raise RuntimeError("Android司机输入框已变化，禁止提交")
            if current.native.text == str(value):
                return
            time.sleep(0.2)
        raise TimeoutError("Android司机输入回读未确认，禁止提交")

    def enter_tail(self, root):
        """输入手机号尾号。"""
        if not re.fullmatch(r"\d{4}", self.args.tail or ""):
            raise RuntimeError("Android乘客尾号必须显式配置四位数字")
        fields = [node for node in visible_nodes(root)
                  if node.tag == "XCUIElementTypeTextField" and node.get("enabled") != "false"]
        if len(fields) != 1 or not fields[0].get("resource-id"):
            raise RuntimeError("Android乘客尾号输入框缺失或不唯一")
        field = self.client(resourceId=fields[0].get("resource-id")).unique()
        field.set_text(self.args.tail)
        if field.native.text != self.args.tail:
            raise RuntimeError("Android乘客尾号回读不一致，禁止验证")
        self.dismiss_keyboard()
        root = self.root()
        if self.detect_phase(root) == "tail":
            self.act(root, ("確認", "确认", "驗證", "验证"))
        self.wait_for({"destination"})

    def login(self, root):
        """Android司机端登录：处理协议弹窗→输入手机号→勾选协议→点击下一步→等验证码。"""
        if not self.args.mobile:
            raise RuntimeError("Android司机未登录，请传入 --mobile 或先手工登录")
        from passenger_android_core.JRYG_driver_ui import find_label, center, visible_nodes, node_text

        # 1. 先处理可能出现的协议弹窗（「同意並登錄」按钮）
        agreement_btn = find_label(root, ("同意並登錄", "同意并登录"))
        if agreement_btn is not None:
            LOG.info("检测到协议弹窗，点击「同意並登錄」")
            self.client.click(*center(agreement_btn))
            time.sleep(2)
            root = self.root()

        # 2. 首页可能显示「登錄/註冊」按钮，需要先点击进入登录输入页
        login_btn = find_label(root, ("登錄/註冊", "登录/注册", "立即註冊，開始接單賺錢", "立即注册，开始接单赚钱", "登錄", "登录"))
        if login_btn is not None:
            LOG.info("点击登录按钮进入登录输入页")
            self.client.click(*center(login_btn))
            time.sleep(2)
            root = self.root()

        # 3. 输入手机号（使用 WDA TextField，与 Android 一致）
        phone_fields = [node for node in visible_nodes(root)
                        if node.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField")
                        and node.get("enabled") != "false"]
        if not phone_fields:
            raise RuntimeError("Android司机登录页未找到输入框")
        phone_field = phone_fields[0]
        current_value = phone_field.get("value", "")
        if current_value != str(self.args.mobile):
            LOG.info("输入手机号")
            placeholder = phone_field.get("placeholderValue", "請輸入手機號碼")
            self.fill(root, placeholder, self.args.mobile)
            root = self.root()
        else:
            LOG.info("手机号已输入，跳过")

        # 4. 勾选协议复选框（如果有）
        try:
            checkboxes = [node for node in visible_nodes(root)
                          if node.get("resource-id", "").endswith("cb_agreement")]
            for cb in checkboxes:
                self.client.click(*center(cb))
                LOG.info("已勾选协议复选框")
                break
        except Exception:
            pass

        # 5. 点击下一步
        root = self.root()
        btn = find_label(root, ("下一步", "登錄", "登录", "獲取驗證碼", "获取验证码"))
        if btn is not None:
            LOG.info("点击下一步")
            self.client.click(*center(btn))
        else:
            raise RuntimeError("Android司机登录页未找到下一步按钮")

        root, phase = self.wait_for({"code", "offline", "online", "pickup"})
        if phase == "code":
            self.enter_code(root)

    def enter_code(self, root):
        """输入验证码。"""
        if not re.fullmatch(r"\d{6}", self.args.code or ""):
            raise RuntimeError("Android司机UI验证码必须显式配置六位数字")
        fields = self.client(className="android.widget.EditText").find_elements()
        if len(fields) == 1:
            fields[0].set_text(self.args.code)
        elif len(fields) == 6:
            fields.sort(key=lambda field: (field.bounds.y, field.bounds.x))
            for field, digit in zip(fields, self.args.code):
                field.set_text(digit)
        elif not fields:
            region = self.client(resourceId="com.sunlightmobility.driver:id/verify_code")
            region.click()
            for digit in self.args.code:
                self.client.driver.press_keycode(7 + int(digit))
        else:
            raise RuntimeError("Android司机验证码输入区域不唯一，禁止输入")
        self.wait_for({"offline", "online", "pickup"})

    def _check_action_context(self, root, labels, *, submitting=False):
        """供绑定目标订单的流程在实际动作边界核验身份与单次提交。"""

    def act(self, root, labels):
        """识别唯一真实滑块轨道及滑块后滑动；无轨道只允许明确按钮点击。"""
        self._check_action_context(root, labels)
        target = find_label(root, labels)
        if target is None:
            raise RuntimeError(f"Android 找不到司机操作：{labels}")
        tracks = [node for node in visible_nodes(root)
                  if node.get("resource-id", "").split("/")[-1] in ("ll_drag_view", "drag_view", "sb_drag")
                  and target in list(node.iter())]
        if not tracks:
            from passenger_android_core.JRYG_driver_ui import ACTION_LABELS
            if labels in tuple(ACTION_LABELS[phase] for phase in ("departure", "pickup", "onboard", "destination", "bill")) and target.tag not in ("XCUIElementTypeButton", "android.widget.Button", "android.widget.TextView"):
                raise RuntimeError("Android 司机滑块未定位，禁止盲点动作文字")
            self._check_action_context(root, labels, submitting=True)
            self.client.click(*center(target))
            return
        if len(tracks) != 1:
            raise RuntimeError("Android 司机滑块不唯一，停止操作")
        track = tracks[0]
        x, y, width, height = rect(track)
        thumbs = [node for node in visible_nodes(track) if node.tag in ("XCUIElementTypeImage", "android.widget.ImageView")
                  and 0 < rect(node)[2] < width / 3 and center(node)[0] < x + width / 3]
        screen_width, screen_height = self.client.window_size()
        if len(thumbs) != 1 or width < screen_width * 0.4 or height > screen_height * 0.25:
            # 页面可能在读取后发生过渡变化（动画、布局调整），重新读取一次再判断
            import time as _time
            _time.sleep(0.5)
            root = self.root()
            target = find_label(root, labels)
            if target is None:
                raise RuntimeError(f"Android 重读页面后找不到司机操作：{labels}")
            tracks = [node for node in visible_nodes(root)
                      if node.get("resource-id", "").split("/")[-1] in ("ll_drag_view", "drag_view", "sb_drag")
                      and target in list(node.iter())]
            if not tracks or len(tracks) != 1:
                raise RuntimeError("Android 真实滑块/轨道无法明确识别，停止滑动")
            track = tracks[0]
            x, y, width, height = rect(track)
            thumbs = [node for node in visible_nodes(track) if node.tag in ("XCUIElementTypeImage", "android.widget.ImageView")
                      and 0 < rect(node)[2] < width / 3 and center(node)[0] < x + width / 3]
            if len(thumbs) != 1 or width < screen_width * 0.4 or height > screen_height * 0.25:
                raise RuntimeError("Android 真实滑块/轨道无法明确识别，停止滑动")
        self._check_action_context(root, labels, submitting=True)
        sx, sy = center(thumbs[0])
        self.client.driver.execute_script("mobile: dragGesture", {
            "startX": sx, "startY": sy, "endX": round(x + width - 6), "endY": sy,
            "speed": max(1, round((x + width - 6 - sx) / 0.8)),
        })


class AndroidOrderMixin(AndroidPassengerMixin, AndroidPaymentMixin, AndroidUIBase):
    """组合乘客、支付及设备实现，供动态生成的共享订单用例继承。"""

    DRIVER_REQUIRED = True

    @classmethod
    def setup_class(cls):
        """在设备连接前拒绝未支持渠道，随后执行公共设备生命周期。"""
        if cls.PAYMENT not in ("cash", "epayment", "bankcard", "alipay"):
            raise ValueError("当前香港 Android 默认场景不支持该支付方式，禁止连接设备及下单")
        super().setup_class()

    def _resolve_driver_runtime(self):
        """用本用例合并后的Android配置解析司机设备和单/双设备模式。"""
        return resolve_runtime(self.order_settings)

    def _driver_parser(self):
        """复用参数解析器并将司机报告输出定位到Android项目根。"""
        result = parser(wda_url=self._resolve_driver_runtime().wda_url)
        result.set_defaults(report_dir=str(BASE_DIR / "report/driver_ui"))
        return result

    def _create_driver_flow(self, args):
        """复用已建司机设备客户端，避免同一设备重复创建Appium会话。"""
        return AndroidDriverUIFlow(args, client=self.clients[self.driver_runtime.udid])

    @staticmethod
    def _normalized_driver_identity(value):
        """统一司机手机号和乘客页车牌字段，仅保留大写字母与数字。"""
        return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())

    def _expected_driver_assignment(self):
        """校验当前司机登录配置与乘客页身份映射，禁止配置不一致时下单。"""
        validation = self.order_settings.get("order_validation") or {}
        driver = self.order_settings.get("driver") or {}
        expected_phone = self._normalized_driver_identity(validation.get("expected_driver_phone"))
        active_phone = self._normalized_driver_identity(
            os.environ.get("HK_DRIVER_UI_MOBILE") or driver.get("mobile") or "11018251")
        expected_car = self._normalized_driver_identity(validation.get("expected_driver_car_number"))
        expected_name = (validation.get("expected_driver_name") or "").strip()
        if not expected_phone or not expected_car:
            raise RuntimeError("未配置目标司机手机号与乘客页车牌映射，禁止下单")
        if active_phone != expected_phone:
            raise RuntimeError(
                f"当前司机登录手机号{active_phone or '空'}与目标司机{expected_phone}不一致，禁止下单")
        return expected_phone, expected_car, expected_name

    def _driver_assignment_attempt_limit(self):
        """Android错配订单最多处理配置次数，防止无限预付或无限下单。"""
        maximum = (self.order_settings.get("order_validation") or {}).get("max_attempts", 5)
        if not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 1:
            raise ValueError("目标司机下单次数上限必须为正整数")
        return maximum

    def _passenger_assigned_driver(self, *, allow_cached=True):
        """读取乘客端已接单司机身份；支持原生控件 id 与文本回退两种模式。

        乘客端从司机端切回后可能被系统回收到首页（订单详情页 Activity 被销毁），
        此时读取到的页面为下单页而非订单详情页。如果之前已缓存过司机信息
        （下单成功时读取），则返回缓存值避免因页面丢失而误判。
        """
        self._assert_passenger_foreground()
        root = ET.fromstring(self.client.source())
        nodes = visible_nodes(root)
        all_texts = {node_text(node).strip() for node in nodes if node_text(node).strip()}

        statuses = {
            node_text(node).strip() for node in nodes
            if node.get("resource-id", "").split("/")[-1] == "tv_status_name"
            and node_text(node).strip()
        }
        cars = read_android_passenger_car_numbers(root)

        # 原生控件缺失时，从文本中回退识别
        if not statuses:
            for t in all_texts:
                if any(k in t for k in ("司機正在", "正在趕來", "正在前往", "服務中", "服务中")):
                    statuses.add(t)
                    break
        if not cars:
            for t in all_texts:
                if re.fullmatch(r"[A-Z]{1,2}\d{1,4}", t):
                    cars.add(t)

        driver_names = {node_text(node).strip() for node in nodes
                        if node.get("resource-id", "").split("/")[-1] == "tv_driver_name"
                        and node_text(node).strip()}
        if not driver_names:
            driver_names = {text for text in all_texts
                            if re.fullmatch(r"[A-Za-z\u4e00-\u9fff]+(?:師傅|师傅)", text)}

        LOG.info(
            "_passenger_assigned_driver debug: statuses=%s cars=%s driver_names=%s all_texts_sample=%s",
            statuses, cars, driver_names, list(all_texts)[:20]
        )

        if len(statuses) != 1 or len(cars) != 1:
            # 页面丢失回退：如果之前已缓存司机信息（下单成功时），使用缓存
            cached = getattr(self, "_cached_assigned_driver", None)
            if allow_cached and cached:
                LOG.info(
                    "_passenger_assigned_driver: 页面未显示接单司机，"
                    "使用下单成功时缓存的司机信息：%s", cached
                )
                return cached
            return None
        result = {"status": next(iter(statuses)), "car_number": next(iter(cars))}
        if len(driver_names) == 1:
            result["driver_name"] = next(iter(driver_names))
        # 缓存司机信息，供后续切回乘客端时回退使用
        self._cached_assigned_driver = result
        return result

    def _pickup_driver_matches(self, root):
        """无单号时只接受同一乘客页面的原生接驾状态、姓名和完整车牌。"""
        nodes = visible_nodes(root)

        def values(field):
            return [node_text(node).strip() for node in nodes
                    if node.get("resource-id") == E.PASSENGER_BUNDLE_ID + ":id/" + field]

        statuses = values("tv_status_name")
        if len(statuses) != 1 or not statuses[0].endswith(("司機正在趕來接您", "司机正在赶来接您")):
            return False
        blockers = (*E.ORDER_CANCELLED_KEYWORDS, *E.PAYMENT_UNCONFIRMED_KEYWORDS)
        if any(word in text for text in map(node_text, nodes) for word in blockers):
            return False
        _, car, name = self._expected_driver_assignment()
        return (bool(name) and values("tv_driver_name") == [name]
                and read_android_passenger_car_numbers(root) == {car})

    def _assigned_driver_matches(self, tag):
        """当前页面车牌及姓名均与目标配置一致才算匹配，不把任意接单司机认作测试司机。"""
        _, expected_car, expected_name = self._expected_driver_assignment()
        timeout = (self.order_settings.get("order_validation") or {}).get("state_timeout", 30)
        identity = self._wait(
            lambda: self._passenger_assigned_driver(allow_cached=False),
            "Android乘客订单页未出现唯一司机状态和车牌，禁止切换司机端",
            timeout=timeout,
        )
        self.assigned_driver_identity = identity
        actual_car = self._normalized_driver_identity(identity["car_number"])
        actual_name = identity.get("driver_name", "").strip()
        matched = actual_car == expected_car and (not expected_name or actual_name == expected_name)
        LOG.info(
            "【%s】司机核验：实际=%s/%s，目标=%s/%s，匹配=%s",
            tag, actual_car, actual_name or "未读取", expected_car, expected_name or "未配置", matched,
        )
        return matched

    def _cancel_mismatched_driver_order(self, tag, attempt, maximum):
        """乘客端被非目标司机接单时，取消当前订单以便上层重新下单。"""
        LOG.warning("【%s】第%s/%s次订单被非目标司机接单，开始取消当前订单", tag, attempt, maximum)
        self._android_screenshot(f"JRYG_mismatch_before_cancel_{attempt}.png")
        # 点击乘客端"取消訂單"按钮
        cancel_clicked = False
        for label in ("取消訂單", "取消订单"):
            btn = self.client(text=label)
            if btn.exists:
                btn.click()
                cancel_clicked = True
                LOG.info("【%s】已点击取消订单按钮", tag)
                break
        if not cancel_clicked:
            raise RuntimeError(f"{tag}: 被非目标司机接单但未找到取消订单按钮，无法自动取消")
        time.sleep(2)
        # 处理取消确认弹框（可能有多个）
        self._android_dismiss_dialogs(
            ["不用車了", "不用车了", "確認取消", "确认取消", "確定", "确定", "好"],
            tag=tag, max_rounds=3, wait_after=2)
        # 检测"取消次数已达上限"提示，出现则切换乘客账号
        texts = self._android_get_all_texts(self.client)
        if any("取消次數已達上限" in t or "取消次数已达上限" in t for t in texts):
            LOG.warning("【%s】乘客端取消次数已达上限，切换新手机号重新登录", tag)
            # 先点确定关闭提示
            for label in ("確定", "确定", "好"):
                btn = self.client(text=label)
                if btn.exists:
                    btn.click()
                    time.sleep(1)
                    break
            self._passenger_switch_account(tag)
            # 重置呼叫提交标记，允许重新下单
            self._call_submission_started = False
            self._prepayment_submission_started = False
            LOG.info("【%s】已切换新账号，准备重新下单", tag)
            return
        # 等待返回首页
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            self._assert_passenger_foreground()
            texts = self._android_get_all_texts(self.client)
            if self.client(resourceId="com.sunlightmobility.client:id/tv_start_address").exists:
                LOG.info("【%s】取消订单成功，已返回首页", tag)
                break
            time.sleep(1)
        else:
            self._android_screenshot(f"JRYG_mismatch_after_cancel_{attempt}.png")
            raise RuntimeError(f"{tag}: 取消订单后未返回首页，无法重新下单")
        # 重新激活乘客 App 确保干净首页状态，避免过渡弹窗遮挡搜索入口
        passenger_pkg = self.order_settings["packages"]["passenger_hk"]
        self.client.home()
        time.sleep(1)
        self.client.app_activate(passenger_pkg)
        time.sleep(3)
        # 清理可能出现的弹窗
        self._android_dismiss_dialogs(
            ["知道了", "我知道了", "確定", "确定", "好", "OK"],
            tag=tag, max_rounds=2, wait_after=1)
        LOG.info("【%s】乘客 App 已重新激活，准备重新下单", tag)
        # 重置呼叫提交标记，允许重新下单
        self._call_submission_started = False
        self._prepayment_submission_started = False

    def _android_handle_unfinished_order_popup(self, tag):
        """明确旧单阻断时打开详情，完成旧单后才允许继续本次呼叫。"""
        from passenger_android_core.JRYG_alipay_result import BROWSER_PACKAGES

        if getattr(self, "_prepayment_submission_started", False):
            raise RuntimeError("已提交预付，停止，不重新下单付款")
        package = self.client.driver.current_package
        if package in BROWSER_PACKAGES:
            raise RuntimeError("浏览器付款状态未确认，停止处理未完成订单")
        if package != E.PASSENGER_BUNDLE_ID:
            self._login_activate_app()

        def popup_ready():
            self._assert_passenger_foreground()
            texts = self._android_get_all_texts(self.client)
            return (any("未完成" in text and ("訂單" in text or "订单" in text) for text in texts)
                    and any(text.strip() in ("去完成", "去處理", "去处理") for text in texts))

        self._wait(popup_ready, "未确认乘客端未完成订单弹窗和处理入口，停止呼叫", timeout=8)
        rejected_call = bool(getattr(self, "_call_submission_started", False))
        if rejected_call:
            if (getattr(self, "current_order_no", None) or getattr(self, "_api_bound_order_no", None)
                    or getattr(self, "_blocking_order_recovered_for_call", False)):
                raise RuntimeError("本次已绑定订单或已处理一次旧单阻断，禁止重复恢复或呼叫")
            self._blocked_call_has_no_new_order = True
        LOG.info("【%s】检测到未完成订单弹窗，点击去完成", tag)
        if not self._android_click_dialog_button(
                ["去完成", "去處理", "去处理"], tag=tag, wait_after=3):
            raise RuntimeError("未完成订单入口未确认，停止，不自动支付")
        self._wait(lambda: any(keyword in text for text in self._android_get_all_texts(self.client)
                              for keyword in (*E.ORDER_FINISHED_LABELS, "確認支付", "确认支付", "取消訂單")),
                   "未完成订单详情未加载，停止，不自动支付", timeout=10)
        completed_before = set(getattr(self, "_completed_orders_before_run", set()))
        result = self._clear_waiting_order(tag)
        if result == "ongoing_order":
            self._android_finish_blocking_order(tag)
        if not set(getattr(self, "_completed_orders_before_run", set())) - completed_before:
            raise RuntimeError("旧单详情跳转后尚无新增完成且已支付证据，停止，不重新呼叫")
        if not self._passenger_home_without_order(self._passenger_root()):
            raise RuntimeError("遗留订单处理后未确认无阻断首页，禁止重新呼叫")
        if rejected_call:
            self._call_submission_started = False
            self._blocked_call_has_no_new_order = False
            self._blocking_order_recovered_for_call = True
            self._android_charter_notice_acknowledged = False
            LOG.info("【%s】旧单已完成且已支付，本次呼叫因旧单被拒绝，允许重新准备新订单", tag)
            return "blocking_order_completed"
        return None

    def _android_return_terminal_home(self, reason):
        self._assert_passenger_foreground()
        self.client.driver.back()

        self._wait(lambda: self._passenger_home_without_order(self._passenger_root()),
                   f"{reason}单次返回后未确认无阻断首页，禁止重新下单或支付", timeout=10)

    def _clear_waiting_order(self, tag):
        """优先核验旧完单与付款、取消终态，不把订单编号当作待支付证据。"""
        texts = self._android_get_all_texts(self.client)
        if any(keyword in text for text in texts for keyword in E.PAYMENT_UNCONFIRMED_KEYWORDS):
            raise RuntimeError(f"{tag}: 付款记录或退款结果待核对，保留现场，禁止重下单或支付")
        if any(text.strip() in E.ORDER_FINISHED_LABELS for text in texts):
            if (getattr(self, "_prepayment_submission_started", False)
                    or (getattr(self, "_call_submission_started", False)
                        and not getattr(self, "_blocked_call_has_no_new_order", False))):
                raise RuntimeError("本场景已提交订单，禁止把当前完单当作旧单清理")
            nodes = visible_nodes(self._passenger_root())
            statuses = [node for node in nodes if node.get("resource-id", "").split("/")[-1] == "tv_status_name"]
            order_labels = [node_text(node) for node in nodes
                            if node.get("resource-id", "").split("/")[-1] == "tv_order_no"]
            orders = {match for text in order_labels for match in re.findall(r"\b[A-Z0-9]{12}\b", text)}
            if (len(statuses) != 1 or node_text(statuses[0]).strip() not in E.ORDER_FINISHED_LABELS
                    or len(order_labels) != 1 or len(orders) != 1):
                raise RuntimeError("旧完单页面状态或订单号缺失、不唯一，停止，不流转或付款")
            order_no = orders.pop()
            trip = self._driver_api_login(tag).get_trip_detail(order_no)
            if (not isinstance(trip, dict) or trip.get("order_no") != order_no or trip.get("order_status") != 8
                    or trip.get("pay_status") not in (0, 1) or type(trip.get("order_status")) is not int
                    or type(trip.get("pay_status")) is not int):
                raise RuntimeError("旧订单尚未确认完成及支付状态，停止，不重放订单或付款")
            if trip["pay_status"] == 0:
                LOG.info("【%s】旧订单 %s 行程已结束但未支付，进入同单支付清理，不重放司机动作", tag, order_no)
                return "ongoing_order"
            before = set(getattr(self, "_completed_orders_before_run", set()))
            before.add(order_no)
            self._completed_orders_before_run = before
            LOG.info("【%s】旧订单 %s 已完成且已支付，仅返回首页，不重放司机动作或付款", tag, order_no)
            self._android_return_terminal_home("旧完单")
            return None
        if any(keyword in text for text in texts for keyword in E.ORDER_CANCELLED_KEYWORDS):
            # 项目暂无已验证的取消单账务查询。取消文案不能证明未扣款或已退款。
            raise RuntimeError(f"{tag}: 遗留订单显示已取消或超时，但未核验未扣款或退款到账，禁止创建新单")
        # 检测到"未完成订单"弹窗
        if any("未完成" in text and ("訂單" in text or "订单" in text) for text in texts):
            LOG.info("【%s】检测到未完成订单弹窗", tag)
            return "ongoing_order"
        # 检测到进行中订单详情页
        if any("取消訂單" in text or "取消订单" in text for text in texts):
            LOG.info("【%s】检测到进行中订单详情页", tag)
            return "ongoing_order"
        # 检测到支付/费用页（也属于进行中订单）
        blocked = ("確認支付", "确认支付", "費用明細", "费用明细", "訂單編號", "订单编号",
                   "確認賬單中", "确认账单中", "等待司機確認賬單", "等待司机确认账单",
                   *E.PREPAID_ORDER_CONFIRMED_KEYWORDS, "正在為您呼叫", "正在为您呼叫")
        if any(keyword in text for text in texts for keyword in blocked):
            LOG.info("【%s】检测到待支付/费用页", tag)
            return "ongoing_order"
        return None

    def _ui_cleanup_ongoing_order(self, tag):
        """识别并保留旧单现场，再由阶段 0 统一验证同单终态。"""
        from passenger_android_core.JRYG_alipay_visual import BROWSER_PACKAGES

        if self.client.driver.current_package in BROWSER_PACKAGES:
            raise RuntimeError("乘客设备停在浏览器，旧订单付款状态待核对，禁止自动离开或创建新单")
        self._login_activate_app()
        page, _ = self._login_snapshot()
        if page in ("privacy", "permission_intro", "permission", "guide", "advertisement"):
            self.prepare_passenger_app(tag, launch=False)
        elif page in ("permission_unknown", "obstruction"):
            raise RuntimeError("乘客页存在未识别遮挡，禁止创建新单")
        texts = self._android_get_all_texts(self.client)
        if any(keyword in text for text in texts for keyword in
               (*E.PAYMENT_UNCONFIRMED_KEYWORDS, *E.ORDER_CANCELLED_KEYWORDS)):
            return self._clear_waiting_order(tag)
        if self._android_is_login_page() and not self.ensure_passenger_login(tag):
            raise RuntimeError("安卓乘客登录未核验，未处理遗留订单")
        texts = self._android_get_all_texts(self.client)
        if any(keyword in text for text in texts for keyword in
               (*E.PAYMENT_UNCONFIRMED_KEYWORDS, *E.ORDER_CANCELLED_KEYWORDS)):
            return self._clear_waiting_order(tag)
        if any(text.strip() in ("溫馨提示", "温馨提示") for text in texts):
            self._android_dismiss_charter_order_notice(tag)
        texts = self._android_get_all_texts(self.client)
        if any("未完成" in text and ("訂單" in text or "订单" in text) for text in texts):
            return self._android_handle_unfinished_order_popup(tag)
        if not self._is_passenger_home(self._passenger_root()):
            if any("付款處理中" in text or "付款处理中" in text for text in texts):
                self._wait(lambda: not any("付款處理中" in t or "付款处理中" in t
                                           for t in self._android_get_all_texts(self.client)),
                           "旧订单仍在付款处理中，禁止重新下单或付款", timeout=45)
            result = self._clear_waiting_order(tag)
            if result is not None:
                return result
            if not self._is_passenger_home(self._passenger_root()):
                LOG.info("【%s】乘客不在首页（page=%s），未发现旧单详情，返回首页", tag, page)
                self._android_back_to_home(tag)
        if self._android_open_home_order_card(tag):
            self._android_dismiss_charter_order_notice(tag)
        return self._clear_waiting_order(tag)

    def _android_finish_blocking_order(self, tag):
        """完成详情中明确的遗留未支付单，到账及首页均确认后才清除旧单作用域。"""
        if (getattr(self, "_prepayment_submission_started", False)
                or (getattr(self, "_call_submission_started", False)
                    and not getattr(self, "_blocked_call_has_no_new_order", False))):
            raise RuntimeError("遗留订单清理不能覆盖本次已提交呼叫或预付，停止")
        if self._driver_use_ui():
            raise RuntimeError("遗留未支付订单自动清理需要已配置的司机 API 同单核验，停止")
        try:
            root = self._passenger_root()
            nodes = visible_nodes(root)
            prefix = E.PASSENGER_BUNDLE_ID + ":id/"
            statuses = [node_text(node).strip() for node in nodes if node.get("resource-id") == prefix + "tv_status_name"]
            labels = [node_text(node) for node in nodes if node.get("resource-id") == prefix + "tv_order_no"]
            orders = {match for text in labels for match in re.findall(r"\b[A-Z0-9]{12}\b", text)
                      if any(char.isdigit() for char in match) and any(char.isalpha() for char in match)}
        except Exception as exc:
            raise RuntimeError("遗留订单原生详情未确认，停止，不猜测订单或付款") from exc
        if len(statuses) != 1 or statuses[0] not in E.ORDER_FINISHED_LABELS or len(labels) != 1 or len(orders) != 1:
            raise RuntimeError("遗留订单尚未唯一确认行程结束及订单号，停止，不盲目流转或付款")
        order_no = orders.pop()
        if any(getattr(self, name, None) not in (None, "", order_no) for name in ("current_order_no", "_api_bound_order_no")):
            raise RuntimeError("遗留订单与本次绑定订单冲突，停止")
        api = self._driver_api_login(tag)
        if api.order_no not in (None, "", order_no):
            raise RuntimeError("遗留订单与司机绑定订单冲突，停止")
        trip = api.get_trip_detail(order_no)
        if (not isinstance(trip, dict) or trip.get("order_no") != order_no
                or type(trip.get("order_status")) is not int or trip["order_status"] != 8
                or type(trip.get("pay_status")) is not int or trip["pay_status"] not in (0, 1)):
            raise RuntimeError("遗留订单完成或支付状态未确认，停止，不重复付款")
        scene = self.CAR_TYPE, self.PAYMENT, self.FINAL_PAYMENT
        channel = self.final_payment if self.final_payment in ("bankcard", "alipay") else "alipay"
        try:
            if trip["pay_status"] == 0:
                if (statuses[0] not in ("打錶的士行程結束", "打表的士行程结束")
                        or order_no in getattr(self, "_completed_orders_before_run", set())):
                    raise RuntimeError("遗留未支付订单未确认为打表后付或与已完成记录冲突，停止")
                if (getattr(self, "_postpaid_submission_started", False)
                        or order_no in getattr(self, "_blocking_order_payment_attempted", set())):
                    raise RuntimeError("遗留订单付款已经提交或结果未知，停止，不重复付款")
                self._postpaid_bill_amount(root, order_no)
                self.CAR_TYPE, self.PAYMENT, self.FINAL_PAYMENT = "meter", "epayment", channel
                self.current_order_no = self._api_bound_order_no = api.order_no = order_no
                self._android_wait_current_payment(tag)
                attempts = set(getattr(self, "_blocking_order_payment_attempted", set()))
                attempts.add(order_no)
                self._blocking_order_payment_attempted = attempts
                LOG.info("【%s】遗留订单 %s 已确认行程结束且未付，使用 %s 完成同单支付，不重放接单或账单", tag, order_no, channel)
                if self._android_complete_payment(tag) is not True:
                    raise RuntimeError("遗留订单渠道付款提交未确认，停止，不重复付款")
            timeout = (self.order_settings.get("order_validation") or {}).get("completion_timeout", 90)
            proof = api.wait_completed(order_no, timeout=timeout)
            if (not isinstance(proof, dict) or proof.get("order_no") != order_no
                    or type(proof.get("order_status")) is not int or proof["order_status"] != 8
                    or type(proof.get("pay_status")) is not int or proof["pay_status"] != 1):
                raise RuntimeError("遗留订单同单到账证据无效，停止，不重新下单")
            root = self._passenger_root()
            if not self._is_passenger_home(root):
                self._android_return_terminal_home("遗留订单付款完成")
            if not self._passenger_home_without_order(self._passenger_root()):
                raise RuntimeError("遗留订单已付但尚未确认无阻断首页，停止，不重新下单")
            before = set(getattr(self, "_completed_orders_before_run", set()))
            before.add(order_no)
            self._completed_orders_before_run = before
            self._blocking_order_completion_evidence = [*getattr(self, "_blocking_order_completion_evidence", []), proof]
            self.current_order_no = self._api_bound_order_no = None
            api.order_no = ""
            for name in ("_api_status_data", "_api_submitted_bill", "_postpaid_submission_started",
                         "_postpaid_navigation_started", "_alipay_submission_scope", "_alipay_expected_amount",
                         "_alipay_pay_now_submitted", "_alipay_browser_panel_dismissed", "_alipay_return_attempted",
                         "_alipay_success_pending", "_alipay_browser_seen", "_alipay_payment_page_left",
                         "_alipay_next_visual_probe", "_cached_assigned_driver",
                         "_android_home_order_entry_opened"):
                self.__dict__.pop(name, None)
            LOG.info("【%s】遗留订单 %s 已完成且已支付并返回首页；仅记录旧单清理，不计入本次场景通过", tag, order_no)
            return True
        except Exception as exc:
            raise RuntimeError("遗留订单支付或到账未确认，保留同单及提交标记，不重复付款或重新下单") from exc
        finally:
            self.CAR_TYPE, self.PAYMENT, self.FINAL_PAYMENT = scene

    def _android_wait_current_payment(self, tag):
        """共享金额等待后核验付款页订单号唯一且与司机相同，尚不表示已付款。"""
        super()._android_wait_current_payment(tag)
        texts = self._android_get_all_texts(self.client)
        orders = {match for text in texts for match in re.findall(r"\b[A-Z0-9]{12}\b", text)
                  if any(char.isdigit() for char in match) and any(char.isalpha() for char in match)}
        driver = self.driver_ui if self._driver_use_ui() else self.driver_api
        if not driver.order_no or orders != {driver.order_no}:
            raise RuntimeError("Android 乘客付款页订单号缺失、非唯一或与司机不一致，禁止付款")
        LOG.info("【%s】Android乘客付款页与司机绑定同单：%s；尚未提交渠道付款", tag, driver.order_no)


class AndroidOrderBase(AndroidOrderMixin, TestOrderBase):
    """安卓独立场景公共编排，必须完成行程并核验同订单已支付。"""

    __test__ = False
    pytestmark = []

    def _run_order_flow(self):
        """执行订单流程。"""
        if os.environ.get("HK_DRIVER_UI_STOP_AFTER", "submitted") != "submitted":
            raise RuntimeError("安卓完整场景不允许仅接单模式，未执行下单或支付")
        super().test_order_flow()
        from passenger_android_core.JRYG_run_main_android import has_verified_completed_order
        if not has_verified_completed_order(self):
            raise AssertionError("安卓当前场景未通过同订单已完成且已支付核验")
