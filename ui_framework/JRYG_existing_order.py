"""旧单恢复：只读发现、显式单单授权、独立支付上下文；不操作新单绑定。"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import time
import xml.etree.ElementTree as ET

from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID
from ui_framework.JRYG_logger import logger
from ui_framework.JRYG_ios_payment import (
    payment_amount, payment_node_available, payment_node_bounds, payment_node_xpath,
    postpaid_native_evidence,
)


class ExistingOrderRecoveryError(RuntimeError):
    """证据不足时保留旧单，不取消、不重付、不允许新单继续。"""


REFUSAL_MESSAGES = (
    "您還有未完成的訂單，請處理後再下單。", "您还有未完成的订单，请处理后再下单。",
)
PAYMENT_ATTEMPT_FLAGS = (
    "_new_prepayment_attempted", "_bank_form_attempted", "_bank_submit_attempted",
    "_bank_otp_input_attempted", "_bank_otp_verify_attempted", "_postpaid_channel_attempted",
    "_postpaid_confirm_attempted", "_alipay_pay_now_attempted", "_alipay_success_candidate",
)


def payment_was_attempted(ui):
    return any(getattr(ui, flag, False) is True for flag in PAYMENT_ATTEMPT_FLAGS)


def _text(node):
    values = {node.get(key, "").strip() for key in ("label", "name") if node.get(key, "").strip()}
    if len(values) != 1:
        return ""
    return values.pop()


def native_nodes(root, *, allow_alert=False):
    if root.get("bundleId") != PASSENGER_BUNDLE_ID:
        raise ExistingOrderRecoveryError("旧单核验必须在乘客原生页面")
    parents = {child: parent for parent in root.iter() for child in parent}
    nodes = [n for n in root.iter() if payment_node_available(n, parents)]
    if any(n.tag == "XCUIElementTypeWebView" or (not allow_alert and n.tag == "XCUIElementTypeAlert") for n in nodes):
        raise ExistingOrderRecoveryError("旧单页面含网页或遮挡弹窗，不核验付款")
    return nodes, parents


def refusal_button(root):
    """明确拒绝下单提示中的唯一原生按钮，不采用关键词/坐标兜底。"""
    nodes, parents = native_nodes(root, allow_alert=True)
    messages = [n for n in nodes if n.tag == "XCUIElementTypeStaticText" and _text(n) in REFUSAL_MESSAGES]
    buttons = [n for n in nodes if n.tag == "XCUIElementTypeButton" and _text(n) in ("去完成", "去處理", "去处理")]
    if len(messages) != 1 or len(buttons) != 1:
        raise ExistingOrderRecoveryError("未确认唯一未完成订单拒绝弹窗及去完成按钮")
    container = parents.get(messages[0])
    while container is not None and container.tag not in ("XCUIElementTypeWindow", "XCUIElementTypeApplication"):
        if buttons[0] in set(container.iter()):
            if payment_node_bounds(buttons[0]) is None:
                break
            return buttons[0]
        container = parents.get(container)
    raise ExistingOrderRecoveryError("去完成按钮未与拒绝提示绑定，不使用坐标点击")


def order_identity(root):
    nodes, parents = native_nodes(root)
    pattern = r"(?:訂單編號|订单编号|訂單號|订单号)\s*[:：]?\s*([A-Za-z0-9-]+)"
    references = []
    for node in nodes:
        if node.tag != "XCUIElementTypeStaticText":
            continue
        text = _text(node)
        match = re.fullmatch(pattern, text)
        if match:
            references.append(match.group(1))
        elif text.rstrip(" :：") in ("訂單編號", "订单编号", "訂單號", "订单号"):
            siblings = list(parents[node])
            index = siblings.index(node) + 1
            if index < len(siblings):
                value = siblings[index]
                if value in nodes and value.tag == "XCUIElementTypeStaticText" and re.fullmatch(r"[A-Za-z0-9-]+", _text(value)):
                    references.append(_text(value))
    if len(references) != 1:
        raise ExistingOrderRecoveryError("旧单编号缺失或不唯一，不选首单")
    return references[0]


@dataclass(frozen=True)
class NativeChannelList:
    """可选/已选渠道只是当前UI状态，不代表下单时的原支付方式。"""
    available: tuple
    selected: str


def has_native_channel_list(root):
    """只判定布局标记；一旦存在列表必须完整核验，不能因原方式已知跳过。"""
    markers = {"slm_icon_finish_pay_select", "slm_main_select_cicle_no_select", "八達通"}
    return any(node.get(key, "") in markers for node in root.iter() for key in ("label", "name"))


def native_channel_list(root):
    """解析同一原生面板各渠道行及互斥图标，包含八达通但不授权其付款。"""
    nodes, parents = native_nodes(root)
    labels = {"Alipay HK": "alipay", "信用卡或扣帳卡": "bankcard", "八達通": "octopus"}
    selected_icon, unselected_icon = "slm_icon_finish_pay_select", "slm_main_select_cicle_no_select"
    rows = {}
    for node in nodes:
        if node.tag not in ("XCUIElementTypeStaticText", "XCUIElementTypeButton"):
            continue
        values = {node.get(key, "").strip() for key in ("label", "name")}
        if not values.intersection(labels):
            continue
        row = parents.get(node)
        siblings = list(row) if row is not None else []
        if (len(siblings) == 2 and siblings[1] is node
                and siblings[0].tag == "XCUIElementTypeStaticText"
                and _text(siblings[0]).rstrip(" :：") in ("支付方式", "付款方式")
                and "selected" not in node.attrib):
            continue  # 明确的原方式键值行不是可点击的渠道选项。
        text = _text(node)
        if text not in labels or labels[text] in rows:
            raise ExistingOrderRecoveryError("原生支付渠道名称冲突或不唯一")
        if row is None or row.tag != "XCUIElementTypeOther":
            raise ExistingOrderRecoveryError("原生支付渠道未绑定独立行")
        rows[labels[text]] = (node, row)
    if not {"alipay", "bankcard"}.issubset(rows):
        raise ExistingOrderRecoveryError("原生支付渠道列表缺失或不可用")
    containers = [row for _, row in rows.values()]
    panels = {parents.get(row) for row in containers}
    if len(set(containers)) != len(containers) or len(panels) != 1 or None in panels:
        raise ExistingOrderRecoveryError("原生支付渠道不在同一面板的独立行")
    panel = next(iter(panels))
    for child in panel:
        if child not in containers and any(n in nodes and n.tag in (
                "XCUIElementTypeStaticText", "XCUIElementTypeButton", "XCUIElementTypeImage") for n in child.iter()):
            raise ExistingOrderRecoveryError("原生支付渠道面板包含未识别的选项，不付款")
    # 未知渠道/无标签的选择图标不能被忽略，否则会把多选误判为单选。
    known_icons = []
    selected = []
    for channel, (node, row) in rows.items():
        icons = [n for n in row if n.tag == "XCUIElementTypeImage" and any(
            n.get(key, "") in (selected_icon, unselected_icon) for key in ("label", "name"))]
        if len(icons) != 1 or icons[0] not in nodes or _text(icons[0]) not in (selected_icon, unselected_icon):
            raise ExistingOrderRecoveryError("原生支付渠道图标缺失、隐藏或冲突")
        chosen = _text(icons[0]) == selected_icon
        if (("selected" in node.attrib and node.get("selected") != str(chosen).lower())
                or (node.get("value") in ("0", "1") and (node.get("value") == "1") != chosen)):
            raise ExistingOrderRecoveryError("原生支付渠道显式状态与图标冲突")
        known_icons.append(icons[0])
        if chosen:
            selected.append(channel)
    panel_icons = [n for n in panel.iter() if n in nodes and n.tag == "XCUIElementTypeImage" and any(
        n.get(key, "") in (selected_icon, unselected_icon) for key in ("label", "name"))]
    if set(panel_icons) != set(known_icons) or len(selected) != 1:
        raise ExistingOrderRecoveryError("原生支付渠道包含未知行或未唯一选中")
    return NativeChannelList(tuple(sorted(rows)), selected[0])


VEHICLE_LABELS = {
    "meter": ("打錶的士", "打表的士"), "charter": ("包車價的士", "包车价的士"),
    "online": ("經濟型", "经济型", "優選型", "舒適型", "商務型", "豪華型", "網約車經濟型"),
}


def _inside(inner, outer, tolerance=0):
    if inner is None or outer is None:
        return False
    x, y, w, h = inner
    ox, oy, ow, oh = outer
    return (w > 0 and h > 0 and ow > 0 and oh > 0 and ox - tolerance <= x and oy - tolerance <= y
            and x + w <= ox + ow + tolerance and y + h <= oy + oh + tolerance)


def _read_order_card_badge(root, badge, nodes, parents):
    """仅读取真实WDA订单卡片的隐藏车型badge，不改变节点可见性或任何点击权限。"""
    def reject():
        raise ExistingOrderRecoveryError("旧单车型badge可见性异常且卡片结构/几何证据不足，不付款")

    inner = parents.get(badge)
    outer = parents.get(inner)
    card = parents.get(outer)
    if inner is None or outer is None or card is None:
        reject()
    if (inner.tag != "XCUIElementTypeOther" or outer.tag != "XCUIElementTypeOther"
            or list(inner) != [badge] or list(outer) != [inner]
            or card.tag != "XCUIElementTypeOther" or len(card) != 3 or card[1] is not outer):
        reject()
    status, _, order_row = list(card)
    if (status.tag != "XCUIElementTypeStaticText" or status not in nodes
            or _text(status) not in ("行程結束", "行程结束") or order_row not in nodes
            or order_row.tag != "XCUIElementTypeOther"):
        reject()
    if any(n.get("enabled") != "true" or n.get("visible") != "false" for n in (badge, inner, outer)):
        reject()
    order_no = order_identity(root)
    references = [n for n in order_row.iter() if n in nodes and n.tag == "XCUIElementTypeStaticText"
                  and re.fullmatch(r"(?:訂單編號|订单编号|訂單號|订单号)\s*[:：]?\s*" + re.escape(order_no), _text(n))]
    if len(references) != 1:
        reject()
    attributes = {references[0].get(k, "").strip() for k in ("label", "name", "value") if references[0].get(k, "").strip()}
    if attributes != {_text(references[0])}:
        reject()
    # 必须仍处于本次采集的原生订单标题卡片，不接受隐藏祖先/其他页的缓存文案。
    ancestor = card
    masks = []
    while ancestor is not None:
        if ancestor.get("visible") != "true" or ancestor.get("enabled") != "true":
            reject()
        if ancestor.tag in ("XCUIElementTypeWebView", "XCUIElementTypeAlert", "XCUIElementTypeCell"):
            reject()
        if ancestor.get("name") == "slm_icon_order_service_top_masker" and ancestor.tag == "XCUIElementTypeImage":
            masks.append(ancestor)
        if ancestor.tag in ("XCUIElementTypeWindow", "XCUIElementTypeScrollView", "XCUIElementTypeApplication"):
            if not _inside(payment_node_bounds(card), payment_node_bounds(ancestor)):
                reject()
        ancestor = parents.get(ancestor)
    if len(masks) != 1 or not _inside(payment_node_bounds(card), payment_node_bounds(masks[0])):
        reject()
    ib, ob, bb = (payment_node_bounds(n) for n in (inner, outer, badge))
    cb, sb, rb = (payment_node_bounds(n) for n in (card, status, order_row))
    if (ib is None or ib != ob or bb is None or cb is None or sb is None or rb is None
            or not (0 < ib[2] <= 140 and 0 < ib[3] <= 32) or cb[3] > 140
            or not all(_inside(bounds, cb) for bounds in (ib, bb, sb, rb))
            or not _inside(ib, sb) or not _inside(bb, ib, tolerance=1)
            or rb[1] < max(ib[1] + ib[3], sb[1] + sb[3])):
        reject()
    # 文本上下各超出容器1坐标单位是两次真实快照一致的特征；不放宽其他结构。
    return _text(badge)


def _order_vehicle(root, nodes, parents):
    labels = {label: kind for kind, values in VEHICLE_LABELS.items() for label in values}
    candidates = [n for n in root.iter("XCUIElementTypeStaticText") if any(
        n.get(k, "").strip() in labels for k in ("label", "name", "value"))]
    if len(candidates) != 1:
        raise ExistingOrderRecoveryError("旧单车型缺失或候选不唯一，不按车型集合折叠重复控件")
    node = candidates[0]
    values = {node.get(k, "").strip() for k in ("label", "name", "value") if node.get(k, "").strip()}
    if len(values) != 1 or _text(node) not in labels:
        raise ExistingOrderRecoveryError("旧单车型字段属性冲突，不付款")
    if node not in nodes:
        _read_order_card_badge(root, node, nodes, parents)
    return labels[_text(node)]


def order_profile(root):
    """返回车型和明确的原支付方式；列表布局无原字段时返回None，绝不以勾选项补齐。"""
    nodes, parents = native_nodes(root)
    car = _order_vehicle(root, nodes, parents)
    modes = []
    mapping = {"Alipay HK": "alipay", "信用卡或扣帳卡": "bankcard", "信用卡/扣帳卡": "bankcard",
               "電子支付": "epayment", "电子支付": "epayment", "現金": "cash", "现金": "cash"}
    for node in nodes:
        if node.tag != "XCUIElementTypeStaticText":
            continue
        text = _text(node)
        values = {node.get(key, "").strip() for key in ("label", "name", "value") if node.get(key, "").strip()}
        is_field = any(re.match(r"^(?:支付方式|付款方式)(?:\s*[:：]|\s*$)", value) for value in values)
        if is_field and (not text or any(value != text for value in values)):
            raise ExistingOrderRecoveryError("旧单原支付方式字段属性冲突，不得降级为未知方式")
        match = re.fullmatch(r"(?:支付方式|付款方式)\s*[:：]\s*(.+)", text)
        value = match.group(1) if match else None
        field_label = text.rstrip(" :：") in ("支付方式", "付款方式")
        if field_label:
            # 只接受独立键值行，不能将“支付方式”标题后的第一项渠道认成原方式。
            siblings = list(parents[node])
            if (len(siblings) == 2 and siblings[0] is node and siblings[1] in nodes
                    and siblings[1].tag == "XCUIElementTypeStaticText"
                    and "selected" not in siblings[1].attrib):
                value = _text(siblings[1])
                attributes = {siblings[1].get(key, "").strip() for key in ("label", "name", "value")
                              if siblings[1].get(key, "").strip()}
                if attributes != {value}:
                    raise ExistingOrderRecoveryError("旧单原支付方式键值属性冲突，不付款")
        if value is not None or field_label:
            modes.append(mapping.get(value))
    if len(modes) > 1 or (modes and modes[0] is None):
        raise ExistingOrderRecoveryError("旧单原支付方式冲突/无法识别；不能套用本次用例配置")
    if not modes or has_native_channel_list(root):
        native_channel_list(root)  # 有原字段也校验全部渠道，不代表原方式为epayment或选中渠道。
    return car, modes[0] if modes else None


def validate_channel_list_payment(root, authorized_channel, expected_available, *, require_selected=False):
    """未知原方式的列表付款须保持授权渠道可用；选择结果只用于提交前校验。"""
    channels = native_channel_list(root)
    if channels.available != expected_available or authorized_channel not in channels.available:
        raise ExistingOrderRecoveryError("旧单支付渠道列表变化或授权渠道不可用，不付款")
    # 当前通用付款实现仅支持两种电子渠道的切换；八达通只读识别，不隐式切换。
    if channels.selected not in ("alipay", "bankcard"):
        raise ExistingOrderRecoveryError("当前选中不支持自动恢复的渠道，只读核验，不自动切换")
    if require_selected and channels.selected != authorized_channel:
        raise ExistingOrderRecoveryError("旧单提交前未选中授权渠道，不付款")
    return channels


def validate_recovery_payment_context(ui, root, channel, *, require_selected=False):
    """原方式用于身份稳定性，授权目标用于选择渠道；两者不可互相回填。"""
    expected = ui._existing_order_profile
    if order_profile(root) != expected:
        raise ExistingOrderRecoveryError("旧单车型或原支付方式变化，不付款")
    if expected[1] is not None and expected[1] not in (channel, "epayment"):
        raise ExistingOrderRecoveryError("旧单原支付方式与付款目标不符，不付款")
    available = getattr(ui, "_existing_order_available_channels", None)
    if expected[1] is None or has_native_channel_list(root) or isinstance(available, tuple):
        authorized = getattr(ui, "_existing_order_authorized_channel", None)
        if authorized != channel or not isinstance(available, tuple):
            raise ExistingOrderRecoveryError("列表布局的旧单缺少独立渠道授权，不付款")
        validate_channel_list_payment(root, authorized, available, require_selected=require_selected)


class RecoveryAttemptLedger:
    """订单维度的独占标记：提交前落盘，异常/跨进程重跑也不删除或重付。"""

    def __init__(self, directory, scope, order_no):
        key = hashlib.sha256((scope + "\0" + order_no).encode()).hexdigest()
        self.path = Path(directory) / (key + ".json")
        self.order_no = order_no

    def attempted(self):
        return self.path.exists()

    def claim(self, payment, amount):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.path.open("x", encoding="utf-8") as handle:
                json.dump({"order_no": self.order_no, "payment": payment, "amount": str(amount),
                           "status": "attempted", "created_at": time.time()}, handle)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError:
            raise ExistingOrderRecoveryError("旧单付款已尝试，只允许查询到账，不重付") from None


class ExistingOrderRecovery:
    def __init__(self, owner, directory):
        self.owner = owner
        self.directory = directory
        self._snapshots = []

    def _source(self, stage):
        source = self.owner._ios_get_source_xml()
        if isinstance(source, str):
            self._snapshots.append((stage, source))
            self._snapshots = self._snapshots[-3:]
        return source

    def _save_failure(self, exc):
        """留存参与判断的原始XML而非再次读取已变化的页面；采集失败不覆盖业务异常。"""
        if not self._snapshots:
            return
        try:
            folder = Path(self.directory).parent / "diagnostics" / ("existing_order_" + str(time.time_ns()))
            folder.mkdir(parents=True, mode=0o700)
            sources = []
            for i, (stage, source) in enumerate(self._snapshots):
                path = folder / f"{i}_{stage}.xml"
                with os.fdopen(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
                    handle.write(source)
                sources.append(path.name)
            metadata = {"error_type": type(exc).__name__, "reason": str(exc), "source_files": sources,
                        "screenshot_phase": "after_failure", "screenshot_saved": False}
            try:
                picture = folder / "after_failure.png"
                self.owner.client.screenshot(str(picture))
                metadata["screenshot_saved"] = picture.is_file()
            except Exception as screenshot_error:
                metadata["screenshot_error"] = type(screenshot_error).__name__
            (folder / "failure.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
            self.owner.existing_order_diagnostics = str(folder)
            logger.warning("旧单解析/核验失败现场已保存（原始XML＋结构化原因）：%s", folder)
        except Exception as evidence_error:
            logger.warning("旧单现场留存失败（%s）；保留原异常，不重试业务操作", type(evidence_error).__name__)

    def navigate(self):
        owner = self.owner
        if getattr(owner, "_existing_order_navigation_attempted", False) is True:
            raise ExistingOrderRecoveryError("去完成已尝试，不重复点击")
        root = ET.fromstring(self._source("popup"))
        button = refusal_button(root)
        xpath = payment_node_xpath(root, button)
        controls = owner.client(xpath=xpath).find_elements()
        fresh = ET.fromstring(self._source("popup_recheck"))
        target = refusal_button(fresh)
        if (payment_node_xpath(fresh, target) != xpath or payment_node_bounds(target) != payment_node_bounds(button)
                or len(controls) != 1 or not controls[0].displayed or not controls[0].enabled):
            raise ExistingOrderRecoveryError("去完成实时按钮变化，不点击")
        owner._existing_order_navigation_attempted = True
        try:
            controls[0].tap()
        except Exception:
            raise ExistingOrderRecoveryError("去完成响应未知，只保留现场，不重复点击") from None
        owner._existing_order_refusal_verified = True

    def _context(self, order_no):
        from ui_framework.JRYG_driver_api import DriverAPIFlow
        from ui_framework.JRYG_ios_ui_base import iOSBase

        original = getattr(self.owner, "driver_ui", None)
        if (getattr(original, "backend", None) != "api" or getattr(original, "order_no", None)
                or getattr(original, "bound_order_no", None) or getattr(original, "awaiting_new_order", False)):
            raise ExistingOrderRecoveryError("已有新单绑定或非API后端，不能将旧单接入新单流程")
        # 独立绑定与付款标记，仅共享设备、只读查询所需会话，不修改原driver/api.order_no。
        driver = DriverAPIFlow(original.args, api=original.api)
        driver.order_no = driver.bound_order_no = order_no
        driver.require_returned_order_no = True
        ui = iOSBase()
        ui.client = self.owner.client
        ui.poco = getattr(self.owner, "poco", None)
        ui.driver_ui = driver
        ui.passenger_order_no = ui._postpaid_bound_order = order_no
        return ui

    def recover(self, tag, *, from_popup):
        self._snapshots = []
        try:
            return self._recover(tag, from_popup=from_popup)
        except Exception as exc:
            self._save_failure(exc)
            raise

    def _recover(self, tag, *, from_popup):
        owner = self.owner
        if from_popup:
            self.navigate()
        # 只读等待详情，绝不把列表中的第一笔当旧单。
        root = None
        for _ in range(10):
            try:
                candidate = ET.fromstring(self._source("detail"))
                order_no = order_identity(candidate)
            except (ET.ParseError, ExistingOrderRecoveryError):
                time.sleep(0.5)
                continue
            root = candidate
            break
        if root is None:
            raise ExistingOrderRecoveryError("去完成后未获得唯一原生旧订单编号")
        ui = self._context(order_no)
        driver = ui.driver_ui
        ledger = RecoveryAttemptLedger(self.directory, str(driver.api.base_url), order_no)
        snapshot = driver.query_bound_order_status()
        owner.existing_order_resolution = snapshot
        if snapshot.get("resolution") != "completed_paid":
            # 未决付款、未知状态及活动单仅查询，不重放旧单动作。
            if (payment_was_attempted(owner) or ledger.attempted()
                    or snapshot.get("resolution") == "unknown"):
                raise ExistingOrderRecoveryError("旧单状态/既往付款结果未确认，只读查询后停止，不重付")
            if not (type(snapshot.get("order_status")) is int and snapshot["order_status"] == 8
                    and type(snapshot.get("pay_status")) is int and snapshot["pay_status"] == 0):
                raise ExistingOrderRecoveryError("旧单仍在等待接单/服务中；未授权取消或司机接续，保留现场")
            car_type, mode = order_profile(root)
            channels = native_channel_list(root) if mode is None or has_native_channel_list(root) else None
            owner.existing_order_payment_evidence = {
                "order_no": order_no, "car_type": car_type, "original_payment_mode": mode,
                "original_payment_source": "unavailable" if mode is None else "native_detail_field",
                "available_channels": list(channels.available) if channels else None,
                "selected_channel": channels.selected if channels else None,
            }
            logger.info("【%s】旧单支付证据：车型=%s，原支付方式=%s，当前选中渠道=%s；选择态不是原方式或付款授权",
                        tag, car_type, mode or "unknown", channels.selected if channels else "未读取")
            policy = (owner.order_settings.get("existing_order_recovery") or {})
            if not isinstance(policy, dict):
                raise ExistingOrderRecoveryError("旧单恢复授权配置必须按订单明确设置")
            channel = policy.get("payment")
            if (policy.get("order_no") != order_no or policy.get("allow_payment") is not True
                    or policy.get("no_pending_payment") is not True or policy.get("car_type") != car_type
                    or channel not in ("bankcard", "alipay")):
                raise ExistingOrderRecoveryError("旧单待付：需existing_order_recovery按订单号、真实车型、渠道和金额显式授权，并确认无未决付款")
            if mode is None:
                if policy.get("allow_channel_selection") is not True:
                    raise ExistingOrderRecoveryError("已识别原生渠道列表，但旧单原支付方式未知；需显式授权allow_channel_selection，不能把当前勾选渠道当成原方式")
                validate_channel_list_payment(root, channel, channels.available)
            elif mode not in (channel, "epayment"):
                raise ExistingOrderRecoveryError("授权渠道与旧单明确原支付方式不符；列表选择授权不能覆盖原方式")
            if car_type != "meter":
                raise ExistingOrderRecoveryError("预付旧单不按后付重新收款，需核对原支付结果")
            if channel == "bankcard":
                raise ExistingOrderRecoveryError("旧单银行卡渠道缺少订单关联证据，仅核验不自动付款；不影响本次新单银行卡流程")
            # 核验金额并再查同单待付；复用现有支付前全部保护。
            evidence = postpaid_native_evidence(root, order_no, policy.get("amount"))
            if payment_amount(policy.get("amount")) != evidence["amount"]:
                raise ExistingOrderRecoveryError("旧单授权金额不一致，不付款")
            ui._postpaid_amount = evidence["amount"]
            ui._existing_order_profile = (car_type, mode)
            if channels is not None:
                ui._existing_order_authorized_channel = channel
                ui._existing_order_available_channels = channels.available
            fresh = ET.fromstring(self._source("detail_recheck"))
            if order_identity(fresh) != order_no or order_profile(fresh) != (car_type, mode):
                raise ExistingOrderRecoveryError("旧单身份、车型或原支付方式已变化，不付款")
            if channels is not None:
                validate_channel_list_payment(fresh, channel, channels.available)
            ui._ios_postpaid_guard(tag, root=fresh)
            ledger.claim(channel, evidence["amount"])
            ui._ios_pay(tag, payment=channel)
            # 提交后仅有界查询同单到账，不再执行任何付款动作。
            for _ in range(5):
                snapshot = driver.query_bound_order_status()
                owner.existing_order_resolution = snapshot
                if snapshot.get("resolution") == "completed_paid":
                    break
                time.sleep(1)
        if snapshot.get("resolution") != "completed_paid":
            raise ExistingOrderRecoveryError("旧单付款结果未确认，保留尝试记录，不重付、不开始新单")
        # 只有完整同单8/1证据才可隔离旧单；不生成新单的completion_verification。
        if (snapshot.get("order_no") != order_no or snapshot.get("source") != "/driverApi/order/tripDetail"
                or type(snapshot.get("order_status")) is not int or snapshot["order_status"] != 8
                or type(snapshot.get("pay_status")) is not int or snapshot["pay_status"] != 1):
            raise ExistingOrderRecoveryError("旧单终态证据不完整")
        owner.driver_ui.completed_before_run.add(order_no)
        # 原实例已有付款尝试时不能因旧单已付就抹掉本次预付的不确定性。
        if payment_was_attempted(owner):
            raise ExistingOrderRecoveryError("旧单已付，但本次已有付款尝试待核对；不重新呼叫")
        if getattr(owner, "new_order_attempted", False) and not (from_popup and getattr(owner, "_existing_order_refusal_verified", False)):
            raise ExistingOrderRecoveryError("本次创建结果未确认，旧单已付不等于可以重新下单")
        if ui._ios_back_to_home(tag) is not True:
            raise ExistingOrderRecoveryError("旧单已解决但未核验回到首页，不继续新单")
        return order_no
