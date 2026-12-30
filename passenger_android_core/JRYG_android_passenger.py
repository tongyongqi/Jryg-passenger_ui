"""Android 乘客公共步骤：启动、弹窗、登录、起终点及车型/支付选择。"""

import re
import time
import warnings
from decimal import Decimal
import xml.etree.ElementTree as ET

from .JRYG_android_login import AndroidLoginMixin
from .JRYG_driver_ui import rect, visible_nodes
from . import JRYG_android_ui_elements as E
from .JRYG_android_ui_base import AndroidBase
from .JRYG_logger import logger


class AndroidPassengerMixin(AndroidLoginMixin):
    """提供共享订单接口对应的Android乘客操作，_android前缀用于接口兼容。"""

    LOGIN_PHONE = AndroidBase.LOGIN_PHONE
    LOGIN_CODE = AndroidBase.LOGIN_CODE

    def _passenger_root(self):
        """获取乘客端页面树根节点。"""
        self._assert_passenger_foreground()
        root = ET.fromstring(self.client.source(format="xml"))
        if root.get("bundleId") != E.PASSENGER_BUNDLE_ID:
            raise AssertionError("Android 页面树不是乘客App，停止操作")
        return root

    @staticmethod
    def _charter_order_notice_button(root):
        """仅识别同一弹窗内的包车路线须知及唯一确认按钮。"""
        nodes = list(visible_nodes(root))
        prefix = E.PASSENGER_BUNDLE_ID + ":id/"
        titles = [node for node in nodes if node.get("resource-id") == prefix + "title"
                  and node.get("label", "").strip() in ("溫馨提示", "温馨提示")]
        if not titles:
            return None
        parents = {child: parent for parent in root.iter() for child in parent}
        contents = [node for node in nodes if node.get("resource-id") == prefix + "content"]
        buttons = [node for node in nodes if node.get("resource-id") == prefix + "positive_btn"]
        if len(titles) != 1 or len(contents) != 1 or len(buttons) != 1:
            raise RuntimeError("接单提示弹窗控件缺失或不唯一，停止，不盲点确认")
        title, content, button = titles[0], contents[0], buttons[0]
        detail = content.get("label", "")
        required_fragments = ("指定路線行駛", "中途落車")
        optional_fragments = ("隧道費等額外收費",)
        if (parents.get(title) is None or parents.get(title) is not parents.get(content)
                or parents.get(title) is not parents.get(button)
                or not all(fragment in detail for fragment in required_fragments)
                or button.get("label", "").strip() != "我知道了"
                or button.get("enabled") != "true"):
            raise RuntimeError("接单后存在非预期提示，停止，不盲点确认")
        return button

    def _android_dismiss_charter_order_notice(self, tag):
        """单次关闭已识别的用车须知，回读确认消失，不提交呼叫或支付。"""
        button = self._charter_order_notice_button(self._passenger_root())
        if button is None:
            return False
        if getattr(self, "_android_charter_notice_acknowledged", False):
            raise RuntimeError("包车用车须知已确认过但仍遮挡，停止，不重复点击")
        for attempt in range(3):
            if attempt:
                time.sleep(0.5)
                button = self._charter_order_notice_button(self._passenger_root())
                if button is None:
                    return False
            candidates = self.client(resourceId=button.get("resource-id"), text="我知道了").find_elements()
            if len(candidates) != 1:
                raise RuntimeError("包车用车须知确认按钮不唯一，停止")
            bounds = candidates[0].bounds
            native_rect = tuple(float(getattr(bounds, key)) for key in ("x", "y", "width", "height"))
            current = self._charter_order_notice_button(self._passenger_root())
            if current is not None and rect(current) == rect(button) == native_rect:
                break
            logger.info("【%s】包车须知位置未稳定，仅回读等待，不点击：tree=%s native=%s", tag, rect(button), native_rect)
        else:
            raise RuntimeError("包车用车须知按钮位置已变化，三次回读未稳定，禁止点击旧控件")
        self._assert_passenger_foreground()
        self._android_charter_notice_acknowledged = True
        candidates[0].click()
        self._wait(lambda: self._charter_order_notice_button(self._passenger_root()) is None,
                   "包车用车须知单次确认后未消失，停止，不重复点击", timeout=10)
        logger.info("【%s】已单次关闭包车用车须知，继续司机身份核验", tag)
        return True

    @staticmethod
    def _home_single_order_card(root, expected_names):
        """同一卡片内的数量和目的地是两段文案，不是两个订单入口。"""
        if not AndroidPassengerMixin._is_passenger_home(root):
            return None
        nodes = list(visible_nodes(root))
        prefix = E.PASSENGER_BUNDLE_ID + ":id/"
        cards = [node for node in nodes if node.get("resource-id") == prefix + "rl_order_layout"]
        tips = [node for node in nodes if node.get("resource-id") == prefix + "tv_tip_text"]
        destinations = [node for node in nodes if node.get("resource-id") == prefix + "tv_tip_text_tip"]
        if not cards and not tips and not destinations:
            return None
        if len(cards) != 1 or len(tips) != 1 or len(destinations) != 1:
            raise RuntimeError("首页进行中订单卡片缺失或不唯一，停止，不按页面文字数量猜测")
        card, tip, destination = cards[0], tips[0], destinations[0]
        parents = {child: parent for parent in root.iter() for child in parent}
        count = re.fullmatch(r"您有\s*(\d+)\s*[筆笔][訂订][單单][進进]行中", tip.get("label", "").strip())
        if (parents.get(tip) is not card or parents.get(destination) is not card
                or count is None or int(count.group(1)) != 1
                or card.get("enabled") != "true" or card.get("clickable") != "true"):
            raise RuntimeError("首页订单卡片非唯一单笔或不可操作，停止，不盲选订单")
        label = destination.get("label", "").strip()
        if not label.startswith("去往") or not any(label[2:].strip() == name for name in expected_names):
            raise RuntimeError("首页进行中订单目的地与本场景不一致，停止，不打开其他订单")
        return card

    def _android_open_home_order_card(self, tag):
        expected = (self.order_settings.get("order_validation") or {}).get("end_names") or [E.DEFAULT_END_ADDRESS]
        card = self._home_single_order_card(self._passenger_root(), expected)
        if card is None:
            return False
        if getattr(self, "_android_home_order_entry_opened", False):
            raise RuntimeError("首页订单卡片已点击过但详情未确认，停止，不重复点击")
        candidates = self.client(resourceId=card.get("resource-id")).find_elements()
        if len(candidates) != 1:
            raise RuntimeError("首页订单原生卡片不唯一，停止")
        bounds = candidates[0].bounds
        if tuple(float(getattr(bounds, key)) for key in ("x", "y", "width", "height")) != rect(card):
            raise RuntimeError("首页订单卡片位置变化，禁止点击旧控件")
        current = self._home_single_order_card(self._passenger_root(), expected)
        if current is None or rect(current) != rect(card):
            raise RuntimeError("首页订单卡片已变化，禁止点击旧控件")
        self._assert_passenger_foreground()
        self._android_home_order_entry_opened = True
        candidates[0].click()
        self._wait(lambda: not self._is_passenger_home(self._passenger_root()),
                   "首页订单卡片单次点击后未进入详情，停止，不重复点击", timeout=10)
        logger.info("【%s】首页单笔进行中订单卡片已单次打开，继续核验同单司机身份", tag)
        return True

    @staticmethod
    def _postpaid_bill_amount(root, order_no):
        """乘客同单原生费用与确认支付金额必须唯一、有效且一致。"""
        prefix = E.PASSENGER_BUNDLE_ID + ":id/"
        nodes = list(visible_nodes(root))
        fields = {}
        for name in ("tv_order_no", "tv_status_name", "tv_fee", "tv_pay"):
            matches = [node for node in nodes if node.get("resource-id") == prefix + name]
            if len(matches) != 1:
                raise RuntimeError("乘客同单费用页控件缺失或不唯一，禁止付款")
            fields[name] = matches[0]
        orders = re.findall(r"\b[A-Z0-9]{12}\b", fields["tv_order_no"].get("label", ""))
        if not order_no or orders != [order_no]:
            raise RuntimeError("乘客待支付详情订单号与绑定订单不一致，禁止付款")
        if (fields["tv_status_name"].get("label", "").strip() not in E.ORDER_FINISHED_LABELS
                or fields["tv_pay"].get("enabled") != "true"):
            raise RuntimeError("乘客订单未确认行程结束或支付按钮不可用，禁止付款")
        fee = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*HKD\s*", fields["tv_fee"].get("label", ""))
        pay = re.fullmatch(r"(?:確認支付|确认支付)\s*([0-9]+(?:\.[0-9]+)?)\s*HKD",
                           fields["tv_pay"].get("label", "").strip())
        if fee is None or pay is None or Decimal(fee[1]) <= 0 or Decimal(fee[1]) != Decimal(pay[1]):
            raise RuntimeError("乘客真实账单金额无效或与确认支付金额不一致，禁止付款")
        return Decimal(fee[1])

    @staticmethod
    def _is_passenger_history(root):
        nodes = list(visible_nodes(root))
        prefix = E.PASSENGER_BUNDLE_ID + ":id/"
        return (sum(node.get("resource-id") == prefix + "toolbar_layout"
                    and node.get("label") == "我的行程" for node in nodes) == 1
                and sum(node.get("resource-id") == prefix + "recycler_view" for node in nodes) == 1)

    @staticmethod
    def _passenger_unpaid_history_card(root, end_names):
        if not AndroidPassengerMixin._is_passenger_history(root):
            raise RuntimeError("当前不是乘客我的行程列表，停止")
        prefix = E.PASSENGER_BUNDLE_ID + ":id/"
        nodes = list(visible_nodes(root))
        groups = [node.get("label") for node in nodes if node.get("resource-id") == prefix + "tv_item_group"]
        if not groups or groups[0] != "待支付訂單" or groups.count("待支付訂單") != 1:
            raise RuntimeError("待支付订单分组未确认，禁止盲选列表首单")
        if any(node.get("resource-id") == prefix + "srl_classics_title"
               and node.get("label", "").strip() == "正在刷新..." for node in nodes):
            raise RuntimeError("订单列表仍在刷新，禁止点击旧卡片")
        cards = [node for node in nodes if node.get("resource-id") == prefix + "rl_order_item_layout"
                 and any(child.get("resource-id") == prefix + "tv_type_order"
                         and child.get("label") == "待支付" for child in visible_nodes(node))]
        if len(cards) != 1:
            raise RuntimeError("待支付订单卡片缺失或不唯一，禁止选择其他订单")
        card = cards[0]
        destinations = [child.get("label", "").strip() for child in visible_nodes(card)
                        if child.get("resource-id") == prefix + "tv_guide_city"]
        if len(destinations) != 1 or destinations[0] not in end_names or card.get("enabled") != "true":
            raise RuntimeError("待支付订单目的地不匹配或卡片不可用，停止")
        return card

    def _android_postpaid_click_once(self, key, select):
        root = self._passenger_root()
        node = select(root)
        native = self._login_native(root, node)
        current = select(self._passenger_root())
        if (rect(current) != rect(node) or ET.tostring(current) != ET.tostring(node)
                or tuple(float(native.rect[name]) for name in ("x", "y", "width", "height")) != rect(node)):
            raise RuntimeError("后付导航页面已变化，禁止点击旧控件")
        started = set(getattr(self, "_postpaid_navigation_started", set()))
        if key in started:
            raise RuntimeError("后付入口已经点击，停止，不重复点击")
        started.add(key)
        self._postpaid_navigation_started = started
        self._assert_passenger_foreground()
        native.click()

    def _android_open_current_unpaid_order(self, tag):
        """从我的行程恢复唯一待支付卡片，详情按绑定订单号核验后才允许付款。"""
        order_no = getattr(self, "current_order_no", None)
        if not order_no:
            raise RuntimeError("后付缺少绑定订单号，停止")
        prefix = E.PASSENGER_BUNDLE_ID + ":id/"

        def unique(root, *, resource=None, label=None):
            nodes = [node for node in visible_nodes(root)
                     if (resource is None or node.get("resource-id") == prefix + resource)
                     and (label is None or node.get("label") == label)]
            if len(nodes) != 1 or nodes[0].get("enabled") != "true":
                raise RuntimeError("后付导航控件缺失或不唯一，停止")
            return nodes[0]

        root = self._passenger_root()
        if any(node.get("resource-id") == prefix + "tv_pay" for node in visible_nodes(root)):
            self._postpaid_bill_amount(root, order_no)
            return
        mine = lambda tree: any(node.get("label") == "我的行程" for node in visible_nodes(tree))
        if not self._is_passenger_home(root) and not mine(root):
            self._android_postpaid_click_once("back", lambda tree: unique(tree, resource="iv_arrow_back"))
            self._wait(lambda: self._is_passenger_home(self._passenger_root()) or mine(self._passenger_root()),
                       "行程结束单次返回后未出现首页或我的行程入口", timeout=10)
            root = self._passenger_root()
        if self._is_passenger_home(root):
            self._android_postpaid_click_once("mine", lambda tree: unique(tree, label="我的"))
            self._wait(lambda: mine(self._passenger_root()), "单次打开我的后未出现我的行程入口", timeout=10)
            root = self._passenger_root()
        if not self._is_passenger_history(root):
            self._android_postpaid_click_once("history", lambda tree: unique(tree, label="我的行程"))
            self._wait(lambda: self._is_passenger_history(self._passenger_root()),
                       "单次打开我的行程后未确认列表", timeout=10)
        def unpaid_list_ready():
            current = self._passenger_root()
            if not self._is_passenger_history(current):
                raise RuntimeError("等待订单列表时已离开我的行程，停止，不重开入口")
            nodes = list(visible_nodes(current))
            if any(node.get("resource-id") == prefix + "srl_classics_title"
                   and node.get("label", "").strip() == "正在刷新..." for node in nodes):
                return False
            return (any(node.get("resource-id") == prefix + "tv_item_group"
                        and node.get("label") == "待支付訂單" for node in nodes)
                    and any(node.get("resource-id") == prefix + "rl_order_item_layout" for node in nodes))

        self._wait(unpaid_list_ready, "我的行程未加载待支付订单，停止，不重开卡片或付款", timeout=45)
        end_names = (self.order_settings.get("order_validation") or {}).get("end_names") or [E.DEFAULT_END_ADDRESS]
        self._android_postpaid_click_once("unpaid", lambda tree: self._passenger_unpaid_history_card(tree, end_names))
        self._wait(lambda: any(node.get("resource-id") == prefix + "tv_pay"
                              for node in visible_nodes(self._passenger_root())),
                   "待支付卡片单次打开后未出现费用页，不重复点击", timeout=15)
        self._postpaid_bill_amount(self._passenger_root(), order_no)
        logger.info("【%s】我的行程已恢复绑定订单 %s 的待支付费用页", tag, order_no)

    @staticmethod
    def _native_address_result(root, expected_names, north_point=False, expected_details=()):
        """从地址搜索结果中匹配预期地点。"""
        nodes = list(visible_nodes(root))
        title_ids = ("tv_title", "tv_address_name")
        titles = [node for node in nodes if node.get("resource-id", "").split("/")[-1] in title_ids
                  and node.get("label", "").strip() in expected_names]
        parents = {child: parent for parent in root.iter() for child in parent}
        if expected_details:
            matched = []
            for title in titles:
                container = parents.get(title)
                while container is not None and container is not root:
                    contents = list(visible_nodes(container))
                    row_titles = [node for node in contents if node.get("resource-id", "").split("/")[-1] in title_ids]
                    if len(row_titles) != 1:
                        break
                    details = [node.get("label", "").strip() for node in contents
                               if node.get("resource-id", "").endswith("/tv_address_detail_name")]
                    if len(details) == 1 and details[0] in expected_details:
                        matched.append(title)
                        break
                    if container.get("resource-id", "").endswith("/rl_parent"):
                        break
                    container = parents.get(container)
            titles = matched
        if len(titles) > 1:
            raise AssertionError("Android 目标地址不唯一，禁止选第一条结果")
        if not titles:
            return None
        if not north_point:
            return titles[0]
        parents = {child: parent for parent in root.iter() for child in parent}
        container = parents.get(titles[0])
        while container is not None and container is not root:
            labels = {node.get("label", "").strip() for node in visible_nodes(container)}
            row_titles = [node for node in visible_nodes(container)
                          if node.get("resource-id", "").split("/")[-1] in title_ids]
            if len(row_titles) != 1:
                break
            if E.NORTH_POINT_DISTRICT in labels:
                exits = [node for node in visible_nodes(container)
                         if node.get("label", "").strip() == E.NORTH_POINT_EXIT and node.get("enabled") == "true"]
                if len(exits) > 1:
                    raise AssertionError("北角地铁站出口不唯一，禁止选址")
                if exits:
                    return exits[0]
            if container.get("resource-id", "").endswith("/rl_parent"):
                break
            container = parents.get(container)
        return None

    def _search_address(self, entry_ids, keywords, address, expected_names):
        """搜索阶段临时关闭空闲等待，页面读取、唯一选址后恢复设置。"""
        driver = self.client.driver
        settings = driver.get_settings()
        if "waitForIdleTimeout" not in settings:
            raise RuntimeError("Android搜索空闲等待设置未确认，未选址")
        try:
            driver.update_settings({"waitForIdleTimeout": 0})
            return self._search_address_ready(entry_ids, keywords, address, expected_names)
        finally:
            try:
                driver.update_settings({"waitForIdleTimeout": settings["waitForIdleTimeout"]})
            except Exception:
                warnings.warn("Android搜索后空闲等待恢复失败，请检查Appium会话", RuntimeWarning)

    def _search_address_ready(self, entry_ids, keywords, address, expected_names):
        """回读搜索词并唯一选址；北角必须匹配东区站点内A1出口，不模糊降级。"""
        self._assert_passenger_foreground()
        is_start = bool({"tv_start_address", "reservation_origin"}.intersection(entry_ids))
        north_point = is_start and address.strip() in (*E.NORTH_POINT_STATION_NAMES, E.NORTH_POINT_SEARCH_TEXT)
        for name in entry_ids:
            entries = self.client(resourceId=E.PASSENGER_BUNDLE_ID + ":id/" + name).find_elements()
            if len(entries) > 1:
                raise AssertionError("Android 地址入口不唯一，禁止选址")
            if entries:
                entries[0].click()
                break
        else:
            if is_start:
                raise AssertionError("Android 起点入口未唯一定位，禁止误改落车点")
            self._click_text(keywords)
        field = self._wait(lambda: self.client(resourceId=E.PASSENGER_BUNDLE_ID + ":id/et_search").find_elements(),
                           "Android 地址搜索框未出现")
        if len(field) != 1:
            raise RuntimeError("Android 地址搜索框不唯一")
        search_text = E.NORTH_POINT_SEARCH_TEXT if north_point else address
        self._replace_address_query(search_text, is_start=is_start)
        self._check_address_query(self._passenger_root(), search_text)
        self.client.driver.execute_script("mobile: performEditorAction", {"action": "search"})

        def select_result():
            """选择地址搜索结果。"""
            root = self._passenger_root()
            self._check_address_query(root, search_text)
            details = ()
            if not north_point:
                limits = self.order_settings["order_validation"]
                if is_start and address == E.DEFAULT_START_ADDRESS:
                    details = limits.get("start_details", ())
                elif not is_start and address == E.DEFAULT_END_ADDRESS:
                    details = limits.get("end_details", ())
            return self._native_address_result(root, expected_names, north_point, details)

        logger.info("Android等待唯一地址结果：%s，北角A1校验=%s", address, north_point)
        self._wait(lambda: select_result() is not None, f"搜索结果未匹配目标地址及出口：{address}")
        result = select_result()
        if result is None:
            raise AssertionError("Android 地址结果已变化，禁止点击旧坐标")
        raw_label = result.get("label", "")
        if not raw_label.strip():
            raise AssertionError("Android 地址结果缺少有效文字，禁止选址")
        query = {"text": raw_label}
        resource_id = result.get("resource-id", "")
        if resource_id:
            query["resourceId"] = resource_id
        candidates = self.client(**query).find_elements()
        matching = []
        for candidate in candidates:
            bounds = candidate.bounds
            if tuple(float(getattr(bounds, key)) for key in ("x", "y", "width", "height")) == rect(result):
                matching.append(candidate)
        if len(matching) != 1:
            raise AssertionError("Android 目标地址行的原生控件缺失、位置变化或不唯一，禁止点击")
        current = select_result()
        if (current is None or current.get("resource-id", "") != resource_id
                or current.get("label", "") != raw_label or rect(current) != rect(result)):
            raise AssertionError("Android 地址详情或位置已变化，禁止点击旧结果")
        logger.info("Android地址及出口候选已确认，单次点击原生控件：%s", raw_label.strip())
        self._assert_passenger_foreground()
        matching[0].click()
        self._wait(self._address_search_closed,
                   "Android 选址后未离开搜索页，停止下单", timeout=10)
        self._assert_passenger_foreground()
        if is_start:
            self._wait_selected_origin(expected_names, north_point)
        logger.info("Android地址选择已返回；%s：%s", "实际起点已核验" if is_start else "终点待路线核验", address)

    def _replace_address_query(self, value, *, is_start):
        """确认搜索页后重新定位输入框；单次写入，控件失效时保留原异常。"""
        root = self._passenger_root()
        resource_id = E.PASSENGER_BUNDLE_ID + ":id/et_search"
        fields = [node for node in visible_nodes(root)
                  if node.get("resource-id") == resource_id]
        if len(fields) != 1 or fields[0].get("enabled") != "true":
            raise AssertionError("Android 地址搜索页已变化或输入框不可用，停止输入")
        if is_start:
            self._assert_origin_search_mode(root)
        self._assert_passenger_foreground()
        candidates = self.client(resourceId=resource_id).find_elements()
        if len(candidates) != 1:
            raise AssertionError("Android 最新地址搜索框缺失或不唯一，停止输入")
        field = candidates[0].native
        if "EditText" not in (field.get_attribute("class") or "") or not field.is_enabled():
            raise AssertionError("Android 最新地址搜索控件不是可用原生输入框，停止输入")
        self.client.driver.execute_script(
            "mobile: replaceElementValue", {"elementId": field.id, "text": value})

    def _address_search_closed(self):
        """仅在乘客 App 前台确认搜索页关闭，其他 App 的控件缺失不算选址成功。"""
        self._assert_passenger_foreground()
        closed = not self.client(resourceId=E.PASSENGER_BUNDLE_ID + ":id/et_search").exists
        self._assert_passenger_foreground()
        return closed

    @staticmethod
    def _assert_origin_search_mode(root):
        fields = [node for node in visible_nodes(root)
                  if node.get("resource-id") == E.PASSENGER_BUNDLE_ID + ":id/et_search"]
        hints = [node.get("placeholderValue", "").strip() for node in fields]
        accepted = (E.NORTH_POINT_START_PLACEHOLDER, "您从哪里出发",
                    "請輸入您的出發點", "请输入您的出发点")
        if len(fields) != 1 or hints[0] not in accepted or fields[0].get("enabled") != "true":
            raise AssertionError(f"Android 当前搜索框未确认是起点模式，实际提示={hints}，禁止误改终点")
        logger.info("Android起点搜索模式已确认：%s", hints[0])

    @staticmethod
    def _check_address_query(root, expected):
        """校验地址查询结果。"""
        fields = [node for node in visible_nodes(root)
                  if node.get("resource-id", "").endswith("/et_search")]
        if len(fields) != 1 or fields[0].get("value") != expected:
            raise AssertionError("Android 搜索词回读不一致或输入框已变化，禁止选址")

    @staticmethod
    def _address_matches(actual, names, north_point=False):
        def normalize(value):
            return re.sub(r"\s+", "", value).translate(str.maketrans(
                {"铁": "鐵", "学": "學", "园": "園", "（": "(", "）": ")"}))
        accepted = [f"{name} {E.NORTH_POINT_EXIT}" for name in names] if north_point else names
        return normalize(actual) in {normalize(name) for name in accepted}

    def _wait_selected_origin(self, expected_names, north_point=False):
        actual = []
        def selected():
            nonlocal actual
            root = self._passenger_root()
            actual = [node.get("label", "").strip() for node in visible_nodes(root)
                      if node.get("resource-id", "").split("/")[-1] in ("tv_start_address", "reservation_origin")]
            return len(actual) == 1 and self._address_matches(actual[0], expected_names, north_point)
        try:
            self._wait(selected, "Android 实际起点未更新为目标地址", timeout=10)
        except TimeoutError as exc:
            self._android_screenshot("JRYG_android_start_not_applied.png")
            raise AssertionError(f"Android 起点选择未生效，实际起点={actual}，停止设置终点及下单") from exc
        logger.info("Android首页实际起点已确认：%s", actual[0])

    def _android_configure_addresses(self, tag, start, end):
        """按起点→终点设置路线，使用默认/预约地名别名并等待确认呼叫页。

        定位失败（显示"正在獲取上車地點"或"當前城市暫未開通服務"）时，
        仍直接点击起点输入框搜索香港地址，不等待定位恢复。
        """
        self._android_call_route_key = None
        self._android_retry_estimate_quote = None
        # 检测定位异常状态并记录日志
        home_texts = self._android_get_all_texts(self.client)
        home_joined = "".join(home_texts)
        if any(kw in home_joined for kw in ("正在獲取上車地點", "正在获取上车地点", "當前城市暫未開通服務", "当前城市暂未开通服务")):
            logger.info(f"【{tag}】首页定位异常（%s），直接点击起点输入框搜索地址，不等待定位", 
                        "正在獲取上車地點" if "獲取" in home_joined or "获取" in home_joined else "城市未开通服务")
        limits = self.order_settings["order_validation"]
        booking_names = {"铜锣湾": ["銅鑼灣", "铜锣湾"], E.BOOKING_START_ADDRESS: ["銅鑼灣(地鐵站)", "銅鑼灣地鐵站", "铜锣湾地铁站"]}
        start_names = limits["start_names"] if start == E.DEFAULT_START_ADDRESS else booking_names.get(start, [start])
        end_names = limits["end_names"] if end == E.DEFAULT_END_ADDRESS else [end]
        self._search_address(["tv_start_address"], ["起點", "您從哪"], start, start_names)
        self._search_address(["tv_destination", "rl_destination_layout"], ["想要去哪", "想去哪"], end, end_names)
        def route_ready():
            root = self._passenger_root()
            labels = [node.get("label", "") for node in visible_nodes(root)]
            if any(keyword in label for label in labels for keyword in ("此城市暫無服務", "此城市暂无服务")):
                raise AssertionError("Android 当前路线所在城市无服务，禁止确认呼叫")
            return self.client(textContains="確認呼叫").exists
        self._wait(route_ready, "Android 路线页未就绪")
        self._android_call_route_key = None
        route = self._android_estimate_route_identity(self._passenger_root())
        north_point = start.strip() in (*E.NORTH_POINT_STATION_NAMES, E.NORTH_POINT_SEARCH_TEXT)
        if (route is None or not self._address_matches(route[0], start_names, north_point)
                or not self._address_matches(route[1], end_names)):
            raise AssertionError(f"Android 路线实际起终点不一致或无法唯一识别：{route}，未确认呼叫")
        self._android_call_route_key = route
        self._android_retry_estimate_quote = None

    def _android_estimate_route_identity(self, root):
        """校验询价页起终点路线。"""
        def address(resource_names):
            """提取地址资源名。"""
            values = [node.get("label", "").strip() for node in visible_nodes(root)
                      if node.get("resource-id", "").split("/")[-1] in resource_names]
            return values[0] if len(values) == 1 and values[0] else None
        start = address(("tv_start_address",))
        end = address(("tv_destination",))
        if start and end:
            return start, end
        nodes = list(visible_nodes(root))
        if any(node.get("resource-id", "").split("/")[-1] in ("tv_start_address", "tv_destination") for node in nodes):
            return None
        if root.get("bundleId") != E.PASSENGER_BUNDLE_ID:
            return None
        calls = [node for node in nodes if node.get("label") in ("確認呼叫", "确认呼叫") and node.get("enabled") == "true"]
        cars = [node for node in nodes if node.get("resource-id", "").endswith("/tv_car_type_name")]
        if len(calls) != 1 or not cars or any(node.tag == "XCUIElementTypeAlert" for node in nodes):
            return None
        _, height = self.client.window_size()
        map_bottom = min(rect(node)[1] for node in cars) / height
        if not 0.2 < map_bottom < 0.9:
            return None
        from .JRYG_route_ocr import current_map_route
        route = current_map_route(self.client, map_bottom)
        logger.info("Android实时地图OCR路线核验：%s", route)
        return route

    def _android_estimate_quote(self, root, car_type):
        """在询价页选择指定车型。"""
        if root.get("bundleId") != E.PASSENGER_BUNDLE_ID:
            return None
        nodes = list(visible_nodes(root))
        blocked = (*E.ESTIMATE_UPDATED_KEYWORDS, *E.CASHIER_PAGE_KEYWORDS,
                   *E.ORDER_SUCCESS_KEYWORDS, *E.ORDER_PROCESSING_KEYWORDS, *E.ORDER_FAIL_KEYWORDS)
        if any(node.tag == "XCUIElementTypeAlert" or any(
                keyword in node.get("label", "") for keyword in blocked) for node in nodes):
            return None
        calls = [node for node in nodes if node.get("label") in ("確認呼叫", "确认呼叫")
                 and node.get("enabled") == "true"]
        label = E.CHARTER_CAR_LABEL if car_type == "charter" else E.METER_CAR_LABEL
        cars = [node for node in nodes if node.get("label") == label and node.get("enabled") == "true"]
        if len(calls) != 1 or len(cars) != 1:
            return None
        parents = {child: parent for parent in root.iter() for child in parent}
        container = parents.get(cars[0])
        quote = None
        while container is not None and container is not root:
            texts = {node.get("label", "").strip() for node in visible_nodes(container)}
            if (E.CHARTER_CAR_LABEL in texts and E.METER_CAR_LABEL in texts):
                break
            if car_type == "charter":
                prices = [match.group(1) for text in texts for match in
                          [re.fullmatch(r"包車價\s*([0-9]+(?:\.[0-9]{1,2})?)\s*HKD", text)] if match]
                if len(prices) == 1 and Decimal(prices[0]) > 0:
                    quote = format(Decimal(prices[0]).normalize(), "f")
            elif "打錶計價" in texts:
                quote = "打錶計價"
            if quote is not None:
                break
            container = parents.get(container)
        route = self._android_estimate_route_identity(root)
        return (route, quote) if route is not None and quote is not None else None

    _android_reselect_refreshed_estimate = AndroidBase._android_reselect_refreshed_estimate
    _android_click_refreshed_estimate_call = AndroidBase._android_click_refreshed_estimate_call

    def _android_click_estimate_car(self, car_type):
        """点击询价页车型卡片。"""
        self._assert_passenger_foreground()
        self._android_select_car_type("estimate_refresh", car_type)

    def _android_click_estimate_call(self):
        """点击询价页确认呼叫按钮。"""
        self._assert_passenger_foreground()
        self._click_text(["確認呼叫", "确认呼叫"], exact=True)

    def prepare_passenger_route(self, tag="passenger", start=None, end=None, *, verify_login=False):
        """已核验会话可复用同路线估价页；其他状态仍通过登录及首页选址。"""
        if (getattr(self, "_call_submission_started", False)
                or getattr(self, "_prepayment_submission_started", False)
                or getattr(self, "_postpaid_submission_started", False)
                or getattr(self, "current_order_no", None)
                or getattr(self, "_api_bound_order_no", None)):
            raise RuntimeError("安卓本次已提交或绑定订单，禁止准备新路线、重下单或付款")
        start, end = start or E.DEFAULT_START_ADDRESS, end or E.DEFAULT_END_ADDRESS
        self._android_call_route_key = None
        self._android_retry_estimate_quote = None
        if getattr(self, "_android_login_driver", None) is self.client.driver:
            result = self.login_passenger(tag, target="current")
            if not result:
                raise RuntimeError("安卓当前会话登录未核验，未继续设置路线")
            page, native_root = self._login_snapshot()
            if page == "route":
                nodes = self._login_visible(native_root)
                ids = {node.get("resource-id", "").split("/")[-1] for node in nodes}
                if {"rv_car_list", "btn_call", "iv_arrow_back"}.issubset(ids):
                    root = self._passenger_root()
                    calls = [node for node in visible_nodes(root) if node.get("resource-id", "").endswith("/btn_call")
                             and node.get("label") in ("確認呼叫", "确认呼叫") and node.get("enabled") == "true"]
                    if len(calls) != 1 or any(node.tag == "XCUIElementTypeAlert" or any(
                            text in node.get("label", "") for text in ("此城市暫無服務", "此城市暂无服务"))
                            for node in visible_nodes(root)):
                        raise RuntimeError("安卓当前估价页呼叫控件或服务状态未确认，未复用或提交呼叫")
                    route = self._android_estimate_route_identity(root)
                    limits = self.order_settings["order_validation"]
                    booking_names = {"铜锣湾": ["銅鑼灣", "铜锣湾"],
                                     E.BOOKING_START_ADDRESS: ["銅鑼灣(地鐵站)", "銅鑼灣地鐵站", "铜锣湾地铁站"]}
                    start_names = limits["start_names"] if start == E.DEFAULT_START_ADDRESS else booking_names.get(start, [start])
                    end_names = limits["end_names"] if end == E.DEFAULT_END_ADDRESS else [end]
                    north_point = start.strip() in (*E.NORTH_POINT_STATION_NAMES, E.NORTH_POINT_SEARCH_TEXT)
                    if route is None:
                        raise RuntimeError("安卓当前估价页路线无法唯一核验，未复用或提交呼叫")
                    if (self._address_matches(route[0], start_names, north_point)
                            and self._address_matches(route[1], end_names)):
                        confirmed_page, _ = self._login_snapshot()
                        if confirmed_page != "route" or self._android_login_driver is not self.client.driver:
                            raise RuntimeError("安卓估价页或登录会话已变化，未复用或提交呼叫")
                        self._android_call_route_key = route
                        logger.info("【%s】当前会话已核验且估价路线一致，复用路线页；车型和支付仍按本次场景重新核验", tag)
                        return
        if not self.ensure_passenger_login(tag):
            raise RuntimeError("安卓登录未核验，未继续设置路线")
        self._android_configure_addresses(tag, start, end)

    def _android_launch_setup_and_addresses(self, tag, start, end):
        """共享订单入口委托统一路线准备，避免在订单类复制Android启动步骤。"""
        self.prepare_passenger_route(tag, start, end, verify_login=True)

    def _android_re_setup_from_current_page(self, tag, start, end):
        """从当前页面重新设置路线、车型和下单支付方式，不重启设备会话。"""
        self._android_configure_addresses(tag, start, end)
        self._android_select_car_type(tag, self.CAR_TYPE)
        self._android_select_payment(tag, self.PAYMENT)

    def _android_select_car_type(self, tag, car_type):
        """精确选择打表、包车或网约车经济型车型，场景标识合法性由上层用例配置负责。"""
        labels = {
            "meter": E.METER_CAR_LABEL,
            "charter": E.CHARTER_CAR_LABEL,
            "online": E.ONLINE_CAR_LABEL,
        }
        label = labels.get(car_type)
        if label is None:
            raise ValueError(f"不支持的车型标识: {car_type}")
        self._click_text([label], exact=True)

    def _android_select_meter_payment(self, tag, payment):
        """打表下单仅选择现金/电子支付，Alipay和银行卡仍在行程后按final_payment选择。"""
        if payment not in ("cash", "epayment", "alipay", "bankcard"):
            raise ValueError("Android打表下单支付方式不支持")
        prefix = E.PASSENGER_BUNDLE_ID + ":id/"
        mode = "cash" if payment == "cash" else "epayment"
        labels = ("現金支付", "現金") if mode == "cash" else ("電子支付",)

        def selected():
            """selected方法。"""
            nodes = [n for n in visible_nodes(self._passenger_root())
                     if n.get("resource-id") == prefix + "tv_pay_mode"]
            if len(nodes) > 1:
                raise RuntimeError("Android打表下单支付方式说明不唯一，禁止呼叫")
            return bool(nodes) and any("已選擇" + label in nodes[0].get("label", "") for label in labels)

        if selected():
            logger.info("【%s】Android打表本次已选择%s，后付渠道=%s；不重复点击", tag, labels[0], payment)
            return
        entries = self.client(resourceId=prefix + "tv_pay_mode").find_elements()
        if len(entries) != 1:
            raise RuntimeError("Android打表支付方式入口缺失或不唯一，禁止呼叫")
        entries[0].click()
        self._wait(lambda: self.client(text="請選擇本單支付方式").exists,
                   "Android打表支付方式面板未就绪，未呼叫", timeout=10)
        options = self.client(resourceId=prefix + "tv_payment_name").find_elements()
        targets = [option for option in options if option.label in labels]
        if len(targets) != 1:
            raise RuntimeError("Android打表现金/电子支付选项缺失或不唯一，禁止选择渠道描述或呼叫")
        targets[0].click()
        confirm = self.client(resourceId=prefix + "btn_confirm").find_elements()
        if len(confirm) != 1 or confirm[0].label != "確認選擇":
            raise RuntimeError("Android打表支付方式确认按钮不唯一或不符，禁止呼叫")
        confirm[0].click()
        self._wait(selected, "Android打表支付方式确认后未回读到本次已选择，禁止呼叫", timeout=10)
        logger.info("【%s】Android打表下单%s已回读确认，行程后支付渠道=%s", tag, labels[0], payment)

    def _android_select_payment(self, tag, payment):
        """选择下单付款方式，已选中不重复点击；打开可选服务后须确认选择。

        电子支付下单与行程结束后的银行卡/Alipay渠道选择是不同步骤。
        """
        if getattr(self, "CAR_TYPE", None) == "meter":
            return self._android_select_meter_payment(tag, payment)
        keywords = {"cash": E.CASH_KEYWORDS, "epayment": E.EPAYMENT_KEYWORDS,
                    "bankcard": E.BANKCARD_KEYWORDS, "alipay": E.ALIPAY_KEYWORDS}[payment]
        opened = self._click_text(["可選服務"], required=False)
        texts = self._android_get_all_texts(self.client)
        if not any("已選擇" in text and any(keyword in text for keyword in keywords) for text in texts):
            self._click_text(keywords)
        if opened:
            self._wait(lambda: self.client(text="確認選擇").exists, "Android 支付面板缺少確認選擇")
            self._click_text(["確認選擇"], exact=True)

    def _android_click_confirm_call(self, tag):
        """只点击一次确认呼叫，后续登录、预付或下单结果由订单编排处理。

        「確認呼叫」不可见时先尝试关闭「網絡信號異常」弹窗再重试一次，
        避免取价请求网络抖动导致的弹窗遮挡使整单失败。
        """
        try:
            self._click_text(["確認呼叫"], exact=True)
        except RuntimeError:
            if not self._android_dismiss_network_error(tag=tag):
                raise
            self._click_text(["確認呼叫"], exact=True)

    def _android_click_confirm_pay(self, tag):
        """预付收银台只点击一次确认支付并呼叫，不等同于行程结束后付款。"""
        try:
            self._click_text(["確認支付並呼叫"])
        except RuntimeError:
            if not self._android_dismiss_network_error(tag=tag):
                raise
            self._click_text(["確認支付並呼叫"])

    _android_wait_order_result = AndroidBase._android_wait_order_result

    def _android_back_to_home(self, tag):
        """激活乘客App并最多八轮返回首页，以首页底栏判定；不在此核验到账。"""
        self.client.app_activate(E.PASSENGER_BUNDLE_ID)
        for _ in range(8):
            root = self._passenger_root()
            if self._is_passenger_home(root):
                return True
            if not self._click_text(["返回首頁", "主頁", "首页"], exact=True, required=False):
                prefix = E.PASSENGER_BUNDLE_ID + ":id/"
                tabs = self.client(resourceId=prefix + "item_tab_icon_layout").find_elements()
                if tabs:
                    tabs[0].click()
                else:
                    arrows = self.client(resourceId=prefix + "iv_arrow_back").find_elements()
                    if len(arrows) == 1:
                        arrows[0].click()
                    else:
                        self._assert_passenger_foreground()
                        self.client.back()
            time.sleep(2)
        if self._is_passenger_home(self._passenger_root()):
            return True
        raise TimeoutError("Android 乘客未返回首页")

