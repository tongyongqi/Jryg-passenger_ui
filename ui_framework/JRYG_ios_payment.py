"""香港iOS乘客UI共用支付：后付渠道选择、银行卡/OTP、Alipay HK及返回App。

仅操作当前WDA设备，不登录司机接口、不提交司机账单。支付步骤提交不代表
订单到账；调用方仍需核验订单支付状态。预付已打开支付页时不重复确认或返回首页。
订单用例经_ios_complete_payment委托_ios_pay，包车预付通过submitted阶段复用；
公共启动和地址设置不在支付模块内执行，避免付款阶段重新启动或重新下单。
"""

from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from wda.exceptions import WDAStaleElementReferenceError

from ui_framework.JRYG_config import REPORT_DIR
from ui_framework.JRYG_logger import logger
from ui_framework.JRYG_device_guard import DeviceUnlockError


class AlipayPaymentTapUncertainError(RuntimeError):
    """付款点击已发出但响应异常，调用方只能等待结果，不能再次提交。"""


class PaymentSDKTransitionTimeout(TimeoutError):
    """原生处理/SDK/网页衔接未就绪；未证明付款完成，禁止重新提交。"""


class PaymentResultTimeout(TimeoutError):
    """付款已尝试但结果未确认；只能回查同订单，禁止重付。"""


class BankFieldVerificationError(RuntimeError):
    """仅使用固定拒绝码，避免原生异常或输入内容进入诊断。"""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class BankFieldLabelPendingError(BankFieldVerificationError):
    """浮动标签尚未匹配，仅允许有界只读等待；不重点击或填写。"""


class BankFieldAvailabilityPendingError(BankFieldVerificationError):
    """已填卡号暂时禁用；其余锚点校验已通过，但不得返回可操作字段。"""


class BankFieldForegroundPendingError(BankFieldVerificationError):
    """系统浮层（通知横幅等）临时遮挡导致前台身份抖动；允许有界只读等待。"""


# 前台身份抖动最多允许的只读重读次数；超过即以 foreground_changed 硬失败。
BANK_FOREGROUND_PENDING_MAX_READS = 5


PAYMENT_CONTROL_TYPES = ("XCUIElementTypeButton", "XCUIElementTypeStaticText", "XCUIElementTypeLink")


def payment_label_matches(node, label):
    """仅规范化空白后精确匹配，不接受金额、否定词或其他按钮文案。"""
    return any(" ".join(node.get(key, "").split()) == label for key in ("label", "name"))


def payment_native_nodes(root, bundles, visibility_overrides=None):
    """读取允许应用中的原生可见节点；祖先遮挡、系统弹窗及失败状态拒绝操作。"""
    if root.get("bundleId") not in bundles:
        raise RuntimeError("支付应用不在允许前台，停止操作")
    parents = {child: parent for parent in root.iter() for child in parent}
    overrides = visibility_overrides or set()

    def visible(node):
        while node is not None:
            if node.get("visible") == "false" and node not in overrides:
                return False
            node = parents.get(node)
        return True

    nodes = [node for node in root.iter() if (node.get("visible") == "true" or node in overrides) and visible(node)]
    if any(node.tag.endswith("Alert") or node.get("name") == "SFDialogView" for node in nodes):
        raise RuntimeError("支付页面存在系统弹窗，停止操作")
    texts = [node.get(key, "") for node in nodes for key in ("label", "name", "value")]
    failures = ("支付失敗", "支付失败", "付款失敗", "付款失败", "訂單已取消", "订单已取消",
                "Authentication Failed", "Payment Failed", "Incorrect OTP", "退款", "REFUND", "CANCELLED")
    if any(word.casefold() in text.casefold() for text in texts for word in failures):
        raise RuntimeError("支付页面失败、取消或退款待核对，停止操作")
    return nodes, parents


def payment_node_available(node, parents, visibility_overrides=None):
    if node.get("visible") != "true" or node.get("enabled") != "true":
        return False
    overrides = visibility_overrides or set()
    while node is not None:
        if (node.get("visible") == "false" and node not in overrides) or node.get("enabled") == "false":
            return False
        node = parents.get(node)
    return True


def postpaid_channel_state(root, label):
    """返回唯一原生渠道控件及其状态；有支付图标时校验两行的选中态互斥。"""
    from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

    labels = ("Alipay HK", "信用卡或扣帳卡")
    selected_icon, unselected_icon = "slm_icon_finish_pay_select", "slm_main_select_cicle_no_select"
    if label not in labels:
        raise RuntimeError("后付渠道不允许替代")
    nodes, parents = payment_native_nodes(root, (PASSENGER_BUNDLE_ID,))
    rows = {}
    any_icon = False
    for name in labels:
        matches = [node for node in nodes if node.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeButton")
                   and payment_label_matches(node, name)]
        if len(matches) != 1 or not payment_node_available(matches[0], parents):
            raise RuntimeError("渠道缺失、不唯一或不可用")
        channel = matches[0]
        row = parents.get(channel)
        ancestor = row
        while ancestor is not None:
            if ancestor.tag == "XCUIElementTypeWebView":
                raise RuntimeError("后付渠道不是原生控件，不付款")
            ancestor = parents.get(ancestor)
        explicit = channel.get("selected") == "true" or channel.get("value") == "1"
        icons = [node for node in row if node.tag == "XCUIElementTypeImage" and any(
            payment_label_matches(node, icon) for icon in (selected_icon, unselected_icon))] if row is not None else []
        any_icon = any_icon or bool(icons)
        rows[name] = (channel, row, explicit, icons)
    channel, _, explicit, _ = rows[label]
    if not any_icon:
        return channel, explicit
    if rows[labels[0]][1] is rows[labels[1]][1]:
        raise RuntimeError("后付渠道图标未与各自原生行绑定，不付款")
    states = {}
    for name, (node, row, explicit, icons) in rows.items():
        if (row.tag != "XCUIElementTypeOther" or len(icons) != 1
                or not payment_node_available(icons[0], parents)):
            raise RuntimeError("后付渠道选中图标缺失、不唯一或不可用，不付款")
        chosen = payment_label_matches(icons[0], selected_icon)
        if chosen == payment_label_matches(icons[0], unselected_icon) or (explicit and not chosen):
            raise RuntimeError("后付渠道图标与控件状态冲突，不付款")
        states[name] = chosen
    if sum(states.values()) != 1:
        raise RuntimeError("后付渠道未唯一选中，不付款")
    return channel, states[label]


def payment_node_xpath(root, node):
    """只定位已由语义唯一确认的实时节点，不按输入框序号猜测字段。"""
    parents = {child: parent for parent in root.iter() for child in parent}
    parts = []
    current = node
    while current is not root:
        parent = parents.get(current)
        if parent is None:
            raise RuntimeError("支付控件不属于当前页面")
        siblings = [child for child in parent if child.tag == current.tag]
        parts.append(f"{current.tag}[{siblings.index(current) + 1}]")
        current = parent
    return "/" + root.tag + "/" + "/".join(reversed(parts))


def payment_amount(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise RuntimeError("支付金额类型非法")
    text = str(value).strip()
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", text):
        raise RuntimeError("支付金额非法，不使用默认金额")
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise RuntimeError("支付金额无法解析") from None
    if not amount.is_finite() or amount <= 0:
        raise RuntimeError("支付金额必须有限且大于零")
    return amount


def postpaid_native_evidence(root, bound, bill_amount=None):
    """订单号、结束状态、应付费用及确认金额来自同一原生快照，拒绝网页/旧单。"""
    from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

    nodes, parents = payment_native_nodes(root, (PASSENGER_BUNDLE_ID,))
    native = []
    for node in nodes:
        parent = node
        while parent is not None and parent.tag != "XCUIElementTypeWebView":
            parent = parents.get(parent)
        if parent is None:
            native.append(node)
    ends = [node for node in native if node.tag == "XCUIElementTypeStaticText"
            and any(payment_label_matches(node, text) for text in ("行程結束", "行程结束"))]
    if len(ends) != 1:
        raise RuntimeError("原生行程结束状态缺失或不唯一，不付款")
    references = []
    amounts = []
    confirms = []
    order_label = r"(?:訂單編號|订单编号|訂單號|订单号)"
    fee_label = r"(?:應付金額|应付金额|應付費用|应付费用|總費用|总费用|費用|费用)"
    for node in native:
        values = {node.get(key, "").strip() for key in ("label", "name", "value") if node.get(key)}
        for pattern, result in ((order_label, references), (fee_label, amounts)):
            matches = {match.group(1) for value in values
                       for match in [re.fullmatch(pattern + r"(?:\s*[:：]\s*|\s+|(?=[0-9]))(.+)", value)] if match}
            if any(re.fullmatch(pattern, value) for value in values):
                parent = parents.get(node)
                peers = [child for child in parent if child is not node and child in native] if parent is not None else []
                matches.update(child.get(key, "").strip() for child in peers
                               if child.tag == "XCUIElementTypeStaticText" for key in ("label", "name", "value")
                               if re.fullmatch(r"[A-Za-z0-9-]{6,}" if result is references else r"(?:HKD\s*)?\d+(?:\.\d{1,2})?(?:\s*HKD)?", child.get(key, "").strip()))
            if matches:
                if len(matches) != 1:
                    raise RuntimeError("原生订单号或费用多匹配，不付款")
                result.append(matches.pop())
        if node.tag == "XCUIElementTypeButton":
            if values & {"費用明細", "费用明细"}:
                # 实页费用卡片：独立的「費用明細」按钮与「5HKD」金额文本是同级控件。
                # 不在整页搜金额，也不把确认支付按钮自身的金额当作费用证据。
                card = parents.get(node)
                if (card is not None and card.tag == "XCUIElementTypeOther"
                        and payment_node_available(node, parents)):
                    for peer in card:
                        if peer not in native or peer.tag != "XCUIElementTypeStaticText":
                            continue
                        peer_amounts = {match.group(1) for key in ("label", "name", "value") for match in [
                            re.fullmatch(r"(\d+(?:\.\d{1,2})?)\s*HKD", peer.get(key, "").strip())] if match}
                        if peer_amounts:
                            if len(peer_amounts) != 1 or not payment_node_available(peer, parents):
                                raise RuntimeError("原生费用卡片金额冲突或不可用，不付款")
                            amounts.append(peer_amounts.pop())
            matches = {match.group(1) for value in values for match in [
                re.fullmatch(r"(?:確認支付|确认支付)\s*(?:HKD\s*)?(\d+(?:\.\d{1,2})?)(?:\s*HKD)?", value)] if match}
            if matches:
                if len(matches) != 1:
                    raise RuntimeError("确认支付按钮金额冲突")
                confirms.append((node, payment_amount(matches.pop())))
    if references != [bound]:
        raise RuntimeError("页面订单号缺失、多匹配或不是绑定单，不付款")
    if len(amounts) != 1 or len(confirms) != 1:
        raise RuntimeError("原生应付费用或带金额的支付按钮缺失、不唯一，不付款")
    amount = payment_amount(re.sub(r"\s*HKD\s*", "", amounts[0]))
    button, confirm_amount = confirms[0]
    if amount != confirm_amount:
        raise RuntimeError("页面费用与确认支付金额不一致，不付款")
    if bill_amount not in (None, "") and amount != payment_amount(bill_amount):
        raise RuntimeError("页面费用与同单账单金额不一致，不付款")
    if not payment_node_available(button, parents):
        raise RuntimeError("支付按钮不可用，不付款")
    return {"order_no": bound, "amount": amount, "button": button}


def _alipay_split_confirmation(web, visible, parents, overrides):
    """识别 Safari 确认页中三个相邻标签／值容器，不在全文查找订单号或金额。"""
    labels = ("Order Information", "Order Amount", "Total Amount")

    def available(node):
        return (node in visible and payment_node_available(node, parents, overrides)
                and payment_inside_document_overrides(node, parents, overrides))

    texts = [node for node in web.iter("XCUIElementTypeStaticText") if node in visible]
    if not any(payment_label_matches(node, labels[0]) for node in texts):
        return None
    fields = []
    for label in labels:
        nodes = [node for node in texts if payment_label_matches(node, label)]
        if len(nodes) != 1 or not available(nodes[0]):
            raise RuntimeError("钱包正文分栏标签缺失、不可用或不唯一，不付款")
        fields.append(nodes[0])
    panel = parents.get(fields[0])
    if (panel is None or panel.tag != "XCUIElementTypeOther" or not available(panel)
            or any(parents.get(field) is not panel for field in fields)):
        raise RuntimeError("钱包正文分栏不属于同一确认区域，不付款")
    title = [node for node in panel if node.tag == "XCUIElementTypeStaticText"
             and payment_label_matches(node, "Confirm to pay") and available(node)]
    if len(title) != 1:
        raise RuntimeError("钱包正文缺少唯一确认标题，不付款")

    rows = []
    children = list(panel)
    positions = [children.index(field) for field in fields]
    if positions != sorted(positions):
        raise RuntimeError("钱包正文分栏顺序不符，不付款")
    for row_index, index in enumerate(positions):
        box = children[index + 1] if index + 1 < len(children) else None
        counts = (1,) if row_index == 0 else (1, 2)
        if box is None or box.tag != "XCUIElementTypeOther" or not available(box) or len(box) not in counts:
            raise RuntimeError("钱包正文值容器不符，不付款")
        values = []
        for item in box:
            if item.tag != "XCUIElementTypeStaticText" or not available(item):
                raise RuntimeError("钱包正文分栏值不可用，不付款")
            texts = {value.strip() for key in ("label", "name", "value") if (value := item.get(key, "")).strip()}
            if len(texts) != 1:
                raise RuntimeError("钱包正文分栏值缺失或冲突，不付款")
            values.append(texts.pop())
        if row_index > 0 and len(values) == 1:
            # 真机 Safari 会把「HKD 5.00」合并成一个 StaticText；只接受完整金额字段。
            match = re.fullmatch(r"(HKD)\s+([0-9]+(?:\.[0-9]{1,2})?)", values[0])
            if match is None:
                raise RuntimeError("钱包正文合并金额或币种不符，不付款")
            values = list(match.groups())
        rows.append(values)
    (order,), (currency, amount), (total_currency, total) = rows
    if currency != "HKD" or total_currency != "HKD" or payment_amount(amount) != payment_amount(total):
        raise RuntimeError("钱包正文订单金额与总额或币种不一致，不付款")
    return order, amount


def alipay_bound_document(root, bound, expected_amount):
    """钱包正文同单/金额证据，不读取地址栏，不接受多个订单或歧义金额。"""
    parents = {child: parent for parent in root.iter() for child in parent}
    overrides = safari_document_visibility_overrides(root, parents)
    nodes, _ = payment_native_nodes(root, ("com.apple.mobilesafari", "hk.alipay.wallet"), overrides)
    nodes = {node for node in nodes if payment_node_available(node, parents, overrides)
             and payment_inside_document_overrides(node, parents, overrides)}
    documents = [node for node in nodes if node.tag == "XCUIElementTypeWebView"]
    bodies = [web for web in documents if not any(child.tag == "XCUIElementTypeWebView" for child in list(web.iter())[1:])]
    matches = []
    for web in bodies:
        texts = [text for node in web.iter() if node in nodes and node.tag == "XCUIElementTypeStaticText"
                 for text in {node.get(key, "").strip() for key in ("label", "name", "value") if node.get(key)}]
        orders = [match.group(1) for text in texts for match in [
            re.fullmatch(r"(?:Order (?:No\.?|Number|ID)|訂單編號|订单编号|訂單號|订单号)\s*[:：]?\s*([A-Za-z0-9-]+)", text, re.I)] if match]
        amounts = [match.group(1) for text in texts for match in [
            re.fullmatch(r"(?:Order Amount|Amount|應付金額|应付金额)\s*[:：]?\s*(?:HKD\s*)?(\d+(?:\.\d{1,2})?)(?:\s*HKD)?", text, re.I)] if match]
        split_fields = (_alipay_split_confirmation(web, nodes, parents, overrides)
                        if root.get("bundleId") == "com.apple.mobilesafari" else None)
        if split_fields is not None:
            orders.append(split_fields[0])
            amounts.append(split_fields[1])
        if orders == [bound] and len(amounts) == 1 and payment_amount(amounts[0]) == payment_amount(expected_amount):
            matches.append(web)
        elif orders or amounts:
            raise RuntimeError("钱包正文订单或金额缺失、多匹配、不一致，不接受成功或付款")
    if len(matches) != 1:
        raise RuntimeError("钱包正文缺少唯一绑定订单及金额，不接受视觉成功或付款")
    return matches[0]


BANK_CARD_FIELD_LABELS = (
    ("卡號", "卡号", "Card Number"),
    ("月 / 年", "月/年", "MM/YY", "Expiry", "有效期"),
    ("CVV", "CVV 碼", "CVV码"),
    ("持卡人姓名", "Name"),
)


def bank_labelled(node, labels):
    aliases = {" ".join(label.split()) for label in labels}
    return any(" ".join(node.get(key, "").split()) in aliases
               for key in ("label", "name", "placeholderValue", "value"))


def bank_field_labelled(node, labels, parents):
    if bank_labelled(node, labels):
        return True
    container = parents.get(node)
    if container is None:
        return False
    fields = [child for child in container if child.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField")]
    children = list(container)
    for child in container:
        if child.tag == "XCUIElementTypeOther" and child.get("visible") == "true" and child.get("enabled") == "true":
            children.extend(child)
    prompts = [child for child in children if child.tag == "XCUIElementTypeStaticText"
               and child.get("visible") == "true" and child.get("enabled") == "true" and bank_labelled(child, labels)]
    if len(fields) == 1:
        return len(prompts) == 1
    bounds = payment_node_bounds(node)
    if bounds is None:
        return False
    x, y, w, _ = bounds
    matched = [prompt for prompt in prompts if payment_node_bounds(prompt) is not None
               and abs(payment_node_bounds(prompt)[0] - x) <= 2
               and 0 <= y - payment_node_bounds(prompt)[1] <= 22
               and payment_node_bounds(prompt)[2] <= w]
    return len(matched) == 1 and sum(
        payment_node_bounds(field) is not None
        and abs(payment_node_bounds(matched[0])[0] - payment_node_bounds(field)[0]) <= 2
        and 0 <= payment_node_bounds(field)[1] - payment_node_bounds(matched[0])[1] <= 22
        for field in fields) == 1


def bank_button_amount(node):
    amounts = {payment_amount(match.group(1)) for key in ("label", "name")
               for match in [re.fullmatch(r"(?:請支付|请支付|Pay)\s+(?:HK\$|HKD)\s*(\d+(?:\.\d{1,2})?)",
                                         " ".join(node.get(key, "").split()))] if match}
    if len(amounts) > 1:
        raise RuntimeError("银行卡付款按钮金额属性不一致，不提交")
    return next(iter(amounts), None)


def bank_panel_amount(form, nodes):
    titles = [node for node in form.iter() if node in nodes and node.tag == "XCUIElementTypeStaticText"
              and bank_labelled(node, ("需付總額", "需付总额"))]
    if len(titles) != 1:
        raise RuntimeError("银行卡需付总额标题缺失或不唯一，不提交")
    parents = {child: parent for parent in form.iter() for child in parent}
    panel = parents.get(titles[0])
    siblings = [node for node in panel if node in nodes and node.tag == "XCUIElementTypeStaticText"]
    currencies = [node for node in siblings if bank_labelled(node, ("HK$", "HKD"))]
    amounts = [{payment_amount(node.get(key).strip()) for key in ("label", "name", "value")
                if re.fullmatch(r"\d+(?:\.\d{1,2})?", node.get(key, "").strip())}
               for node in siblings]
    amounts = [values for values in amounts if values]
    if len(currencies) == 1 and len(amounts) == 1 and len(amounts[0]) == 1:
        return next(iter(amounts[0]))
    # 兼容 iOS 27.x WDA 输出：货币标记与金额合并在同一 StaticText（如 "HK$ 19.40"）
    combined = set()
    combined_pattern = re.compile(r"(?:HK[$]|HKD)\s*(\d+(?:\.\d{1,2})?)")
    for node in siblings:
        for key in ("label", "name", "value"):
            match = combined_pattern.fullmatch(" ".join(node.get(key, "").split()))
            if match:
                combined.add(payment_amount(match.group(1)))
    if len(combined) == 1:
        return next(iter(combined))
    raise RuntimeError("银行卡同面板港币金额缺失或不唯一，不提交")


def _holder_titles_scrolled(root, web, nodes, overrides, focus_anchor):
    """仅用于已绑定姓名字段：同一 WebView 内两个原标题一起上移，且仅第一个滚出视口。"""
    if focus_anchor is None:
        return False
    original, original_nodes, original_overrides = focus_anchor
    keyboards = [k for k in root.iter("XCUIElementTypeKeyboard") if k.get("visible") == "true"]
    viewport = payment_node_bounds(web)
    if len(keyboards) != 1 or keyboards[0].get("enabled") != "true":
        return False
    kb = payment_node_bounds(keyboards[0])
    if kb is None or viewport is None or viewport != payment_node_bounds(original):
        return False

    # WebView 外可新增键盘宿主；在表单内按完整相对路径认文档和页脚，不从同尺寸容器中任选。
    if ({payment_node_xpath(original, n) for n in original_overrides}
            != {payment_node_xpath(web, n) for n in overrides}):
        return False
    shifts = []
    for title in ("付款方式", "銀行卡"):
        before, after = ([n for n in form.iter("XCUIElementTypeStaticText") if bank_labelled(n, (title,))]
                         for form in (original, web))
        if len(before) != 1 or len(after) != 1 or before[0] not in original_nodes:
            return False
        a, b = before[0], after[0]
        old, new = payment_node_bounds(a), payment_node_bounds(b)
        if (payment_node_xpath(original, a) != payment_node_xpath(web, b) or b.get("enabled") != "true"
                or old is None or new is None or (old[0], old[2:]) != (new[0], new[2:])):
            return False
        if title == "付款方式":
            if b.get("visible") != "false" or new[1] + new[3] > viewport[1]:
                return False
        elif b not in nodes or new[1] < viewport[1] or new[1] + new[3] > kb[1]:
            return False
        shifts.append(old[1] - new[1])
    return min(shifts) > 0 and abs(shifts[0] - shifts[1]) <= 1


def bank_document_visibility_overrides(root, parents, *, focus_anchor=None):
    """仅兼容真机乘客银行卡面板的全尺寸文档及薄页脚；控件仍须实时复核。"""
    from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

    if root.get("bundleId") != PASSENGER_BUNDLE_ID:
        return set()
    fields = [node for node in root.iter() if node.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField")
              and any(bank_field_labelled(node, labels, parents) for labels in BANK_CARD_FIELD_LABELS)]
    if len(fields) != 4 or any(sum(bank_field_labelled(node, labels, parents) for node in fields) != 1
                               for labels in BANK_CARD_FIELD_LABELS):
        return set()
    web = parents.get(fields[0])
    while web is not None and web.tag != "XCUIElementTypeWebView":
        web = parents.get(web)
    if web is None or not all(node in list(web.iter()) for node in fields):
        return set()
    web_bounds = payment_node_bounds(web)
    nested_webs = [node for node in list(web.iter())[1:] if node.tag == "XCUIElementTypeWebView"]
    if any(payment_node_bounds(node) != web_bounds for node in nested_webs):
        return set()
    all_fields = [node for node in web.iter() if node.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField")]
    if len(all_fields) != 4 or len({parents.get(node) for node in fields}) != 1:
        return set()
    buttons = [node for node in web.iter() if node.tag == "XCUIElementTypeButton" and bank_button_amount(node) is not None]
    if len(buttons) != 1:
        return set()
    button = buttons[0]
    panel = parents.get(fields[0])
    while panel is not None and button not in list(panel.iter()):
        panel = parents.get(panel)
    if panel is None or panel.tag != "XCUIElementTypeOther":
        return set()
    web_bounds, panel_bounds = payment_node_bounds(web), payment_node_bounds(panel)
    if web_bounds is None or panel_bounds is None:
        return set()
    web_count = 0
    ancestor = web
    while ancestor is not None:
        if ancestor.tag == "XCUIElementTypeWebView":
            web_count += 1
            if payment_node_bounds(ancestor) != web_bounds or web_count > 3:
                return set()
        ancestor = parents.get(ancestor)

    def inside(node, container):
        bounds = payment_node_bounds(node)
        if bounds is None:
            return False
        x, y, w, h = bounds
        cx, cy, cw, ch = container
        return cx <= x and cy <= y and x + w <= cx + cw and y + h <= cy + ch

    if not inside(panel, web_bounds) or not all(inside(node, panel_bounds) for node in fields + [button]):
        web_y = web_bounds[1]
        panel_y = panel_bounds[1]
        if panel_y > web_y or not all(inside(node, panel_bounds) for node in fields + [button]):
            return set()
    overrides = set()
    current = panel
    while current is not None and current is not web:
        if current.get("visible") == "false":
            bounds = payment_node_bounds(current)
            wx, wy, ww, wh = web_bounds
            if (current.tag != "XCUIElementTypeOther" or bounds is None
                    or bounds[0] != wx or bounds[2] != ww or bounds[3] < wh
                    or bounds[1] > 0):
                return set()
            overrides.add(current)
        current = parents.get(current)
    footer = parents.get(button)
    if footer is not None and footer.get("visible") == "false":
        bounds = payment_node_bounds(footer)
        px, py, pw, _ = panel_bounds
        if (footer.tag != "XCUIElementTypeOther" or parents.get(footer) is not panel or bounds is None
                or bounds[:3] != (px, py, pw) or bounds[3] > 10
                or [node for node in footer.iter() if node.tag in PAYMENT_CONTROL_TYPES] != [button]):
            return set()
        overrides.add(footer)
    if not overrides or not all(payment_node_available(node, parents, overrides) for node in fields + [button]):
        return set()
    nodes = [node for node in web.iter() if payment_node_available(node, parents, overrides)]
    static_texts = [node for node in nodes if node.tag == "XCUIElementTypeStaticText"]
    field_labels = tuple(label for labels in BANK_CARD_FIELD_LABELS for label in labels)
    page_titles = [n for n in static_texts
                   if not bank_labelled(n, field_labels)
                   and (n.get("label", "") or n.get("name", "") or "").isprintable()
                   and (n.get("label", "") or n.get("name", "") or "").strip()]
    if page_titles and not all(any(bank_labelled(node, (label,)) for node in page_titles)
                               for label in ("付款方式", "銀行卡")):
        if not _holder_titles_scrolled(root, web, nodes, overrides, focus_anchor):
            return set()
    button_amt = bank_button_amount(button)
    if button_amt is not None:
        try:
            panel_amt = bank_panel_amount(web, nodes)
        except RuntimeError:
            panel_amt = None
        if panel_amt is not None and panel_amt != button_amt:
            return set()
    return overrides


def bank_card_context(root):
    parents = {child: parent for parent in root.iter() for child in parent}
    return _bank_card_context(root, bank_document_visibility_overrides(root, parents))


def _bank_card_context(root, overrides):
    from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

    nodes, parents = payment_native_nodes(root, (PASSENGER_BUNDLE_ID, "com.apple.mobilesafari"), overrides)
    webs = [node for node in nodes if node.tag == "XCUIElementTypeWebView"
            and payment_node_available(node, parents)]
    forms = [web for web in webs if any(child in nodes
                                       and child.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField")
                                       and bank_field_labelled(child, BANK_CARD_FIELD_LABELS[0], parents)
                                       for child in web.iter())]
    forms = [web for web in forms if not any(other is not web and other in list(web.iter()) for other in forms)]
    if len(forms) != 1:
        raise RuntimeError("信用卡WebView表单缺失或不唯一，禁止填写")
    return forms[0], nodes, parents


def labelled_bank_field(root, labels):
    form, nodes, parents = bank_card_context(root)
    fields = [node for node in form.iter() if node in nodes
              and node.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField")]
    matched = [node for node in fields if bank_field_labelled(node, labels, parents)]
    overrides = {node for node in nodes if node.get("visible") == "false"}
    if len(matched) != 1 or not payment_node_available(matched[0], parents, overrides):
        raise RuntimeError("银行卡标签对应输入框缺失、多匹配、隐藏或禁用，禁止猜测字段")
    return matched[0]


def bank_window_scope(root):
    """仅以唯一可见银行卡窗口为结构根，窗口外编号不属于字段身份。"""
    parents = {child: parent for parent in root.iter() for child in parent}
    webs = set(root.iter("XCUIElementTypeWebView"))
    windows = [node for node in root.iter("XCUIElementTypeWindow") if webs.intersection(node.iter())]
    if not windows:
        return root
    if (len(windows) != 1 or not payment_node_available(windows[0], parents)
            or not webs.issubset(set(windows[0].iter()))
            or not any(payment_node_available(web, parents) for web in webs)):
        raise BankFieldVerificationError("payment_window_missing_or_ambiguous")
    if payment_node_bounds(windows[0]) is None:
        raise BankFieldVerificationError("payment_window_bounds_invalid")
    return windows[0]


def bank_window_path_key(xpath):
    return re.sub(r"/XCUIElementTypeWindow\[\d+\](?=/)", "/XCUIElementTypeWindow", xpath)


def bank_inert_webview_signature(web, form, parents):
    """仅识别表单之外的隐藏 1x1 空壳；返回结构签名，不将其标记为可见或可操作。"""
    if web is None or form is None:
        return None
    # 内层节点不能单独取得豁免：最外层 WebView 的整条子树也必须为空壳。
    ancestor = parents.get(web)
    while ancestor is not None:
        if ancestor.tag == "XCUIElementTypeWebView":
            web = ancestor
        ancestor = parents.get(ancestor)
    if (web.tag != "XCUIElementTypeWebView"
            or form in web.iter() or web in form.iter()
            or payment_node_bounds(web) != (0, 0, 1, 1)):
        return None
    signature = []
    for node in web.iter():
        bounds = payment_node_bounds(node)
        if (node.tag not in ("XCUIElementTypeWebView", "XCUIElementTypeOther")
                or node.get("visible") != "false" or node.get("enabled") != "true"
                or bounds is None or bounds[:2] != (0, 0)
                or not (0 < bounds[2] <= 10 and 0 < bounds[3] <= 10)
                or any(node.get(key, "").strip() for key in ("label", "name", "value", "placeholderValue"))
                or (node.text or "").strip() or (node.tail or "").strip()):
            return None
        signature.append((node.tag, len(node), bounds))
    return tuple(signature)


def bank_tree_holds_passenger_app(root):
    """页面树内是否仍含乘客 App 节点。

    系统推送横幅属于 SpringBoard 层，会叠加在乘客 App 之上；WDA 在横幅可见时
    返回包含通知层的页面树，根节点 bundleId 变为通知宿主，但树内仍带乘客 App
    节点。此时乘客 App 仍在前台可交互，属瞬时抖动，可有界只读等待恢复。
    """
    from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

    return any(node.get("bundleId") == PASSENGER_BUNDLE_ID for node in root.iter())


def bank_foreground_verification_error(root, anchor_bundle):
    """前台身份不一致时判定是可恢复浮层抖动还是真实切换。

    单看根节点 bundleId 无法区分"通知横幅遮挡"与"用户手动切换 App"：横幅
    出现时 WDA 会返回通知宿主的树。判定依据是树内是否仍含乘客 App 节点——
    含则乘客 App 仍在前台（浮层遮挡，可恢复）；不含则乘客 App 真的离开前台
    （真实切换，立即硬失败）。
    """
    live_bundle = root.get("bundleId")
    if live_bundle == anchor_bundle:
        return None
    if bank_tree_holds_passenger_app(root):
        return BankFieldForegroundPendingError("foreground_changed")
    return BankFieldVerificationError("foreground_changed")


def anchored_bank_field(root, labels, anchor, *, completed_roles=()):
    """沿完整锚点定位；默认严格拒绝禁用，仅已填卡号→月/年可报告只读等待。"""
    form, nodes, _ = bank_card_context(anchor)
    expected_fields = [labelled_bank_field(anchor, role) for role in BANK_CARD_FIELD_LABELS]
    pending = bank_foreground_verification_error(root, anchor.get("bundleId"))
    if pending is not None:
        raise pending
    anchor_scope, live_scope = bank_window_scope(anchor), bank_window_scope(root)
    if anchor_scope.tag != live_scope.tag or payment_node_bounds(anchor_scope) != payment_node_bounds(live_scope):
        raise BankFieldVerificationError("payment_window_bounds_changed")
    # 键盘弹出时页面结构会动态变化（Other 层级增加、隐藏容器 bounds 微变），
    # 需要宽松匹配；键盘不可见时保持严格检查。
    keyboard_visible = any(k.tag == "XCUIElementTypeKeyboard" and k.get("visible") == "true"
                           for k in root.iter("XCUIElementTypeKeyboard"))

    def key(tree, node):
        return bank_window_path_key(payment_node_xpath(tree, node))

    expected = {key(anchor, node): node for node in anchor_scope.iter()}
    current = {key(root, node): node for node in live_scope.iter()}
    current_by_bounds = {}
    for n in live_scope.iter():
        nb = payment_node_bounds(n)
        if nb is not None:
            current_by_bounds.setdefault((n.tag, nb), []).append(n)
    anchor_parents = {child: parent for parent in anchor.iter() for child in parent}
    anchor_overrides = bank_document_visibility_overrides(anchor, anchor_parents)
    root_parents = {child: parent for parent in root.iter() for child in parent}
    focus_anchor = ((form, nodes, anchor_overrides) if tuple(labels) == BANK_CARD_FIELD_LABELS[3] else None)
    root_overrides = bank_document_visibility_overrides(root, root_parents, focus_anchor=focus_anchor)
    overrides = set()
    if root_overrides:
        anchor_list = sorted(anchor_overrides, key=lambda n: -float(n.get("height") or 0))
        root_list = sorted(root_overrides, key=lambda n: -float(n.get("height") or 0))
        anchor_consumed = set()
        for node in anchor_list:
            matched = None
            for live in root_list:
                if id(live) in anchor_consumed:
                    continue
                if live.tag != node.tag or live.get("enabled") != node.get("enabled"):
                    continue
                if live.get("visible") != "false":
                    continue
                if live.get("width") != node.get("width"):
                    continue
                node_h = float(node.get("height") or 0)
                live_h = float(live.get("height") or 0)
                if node_h <= 100:
                    if live_h != node_h:
                        continue
                elif live_h < node_h:
                    continue
                matched = live
                break
            if matched is None:
                raise BankFieldVerificationError("layout_container_changed")
            anchor_consumed.add(id(matched))
            overrides.add(matched)
        overrides.update(root_overrides)
    else:
        for node in anchor_overrides:
            live = current.get(key(anchor, node))
            if live is None:
                node_bounds = payment_node_bounds(node)
                candidates = current_by_bounds.get((node.tag, node_bounds), [])
                # anchor override 一定是 visible=false，优先选择同样 hidden 的候选
                hidden_candidates = [c for c in candidates if c.get("visible") == "false"]
                if len(hidden_candidates) == 1:
                    live = hidden_candidates[0]
                elif len(candidates) == 1:
                    live = candidates[0]
            # 兼容 iOS 27.x：键盘弹出后隐藏容器 y/height 微变，按 tag+width+visible 模糊匹配
            if live is None:
                node_w = node.get("width", "")
                node_h = float(node.get("height") or 0)
                fuzzy = [n for n in live_scope.iter()
                         if n.tag == node.tag and n.get("width") == node_w
                         and n.get("visible") == "false" and n.get("enabled") == node.get("enabled")]
                # 大尺寸覆盖层（height>100）用 width+height 近似匹配
                if node_h > 100:
                    fuzzy = [n for n in fuzzy if abs(float(n.get("height") or 0) - node_h) <= 60]
                # 小尺寸页脚（height<=100）：仅当 height 确实变化时启用模糊匹配
                # （iOS 27.x WDA 可能将 10px→11px），height 不变但 y 变化的视为结构异常
                else:
                    fuzzy = [n for n in fuzzy
                             if float(n.get("height") or 0) != node_h
                             and abs(float(n.get("height") or 0) - node_h) <= 2]
                if len(fuzzy) == 1:
                    live = fuzzy[0]
                elif len(fuzzy) > 1:
                    # 按 ancestor 是否包含按钮缩小候选（anchor override 通常包含付款按钮）
                    anchor_has_button = any(child.tag == "XCUIElementTypeButton" for child in node.iter())
                    if anchor_has_button:
                        with_button = [n for n in fuzzy if any(child.tag == "XCUIElementTypeButton" for child in n.iter())]
                        if len(with_button) == 1:
                            live = with_button[0]
            if live is None or live.tag != node.tag or live.get("enabled") != node.get("enabled"):
                raise BankFieldVerificationError("layout_container_changed")
            if live.get("visible") != "false":
                raise BankFieldVerificationError("hidden_container_visibility_changed")
            if live.get("width") != node.get("width"):
                raise BankFieldVerificationError("hidden_container_bounds_changed")
            node_h = float(node.get("height") or 0)
            live_h = float(live.get("height") or 0)
            if node_h <= 100:
                if abs(live_h - node_h) > 2:
                    raise BankFieldVerificationError("hidden_container_bounds_changed")
            elif live_h < node_h:
                raise BankFieldVerificationError("hidden_container_bounds_changed")
            overrides.add(live)
    parents = {child: parent for parent in root.iter() for child in parent}
    live_form = None
    if root_overrides:
        try:
            live_form, _, _ = _bank_card_context(root, root_overrides)
        except RuntimeError:
            live_form = None
    if live_form is None and keyboard_visible and overrides:
        try:
            live_form, _, _ = _bank_card_context(root, overrides)
        except RuntimeError:
            live_form = None
    if live_form is None:
        live_form = current.get(key(anchor, form))
    if live_form is None or not payment_node_available(live_form, parents):
        raise BankFieldVerificationError("webview_unavailable")
    anchor_webs = [key(anchor, node) for node in anchor_scope.iter("XCUIElementTypeWebView")]
    live_webs = [key(root, node) for node in live_scope.iter("XCUIElementTypeWebView")]
    if len(anchor_webs) != len(live_webs):
        raise BankFieldVerificationError("webview_structure_changed")
    if not root_overrides and not (keyboard_visible and overrides):
        if anchor_webs != live_webs:
            raise BankFieldVerificationError("webview_structure_changed")
    for aw, lw in zip(anchor_webs, live_webs):
        aw_node = expected.get(aw)
        lw_node = current.get(lw)
        # 批量运行可能保留独立隐藏 WebView 空壳。仅当其前后路径、结构均未变化
        # 且不属于当前表单链时免除“必须可见”检查；数量和有效表单校验不放宽。
        inert = bank_inert_webview_signature(aw_node, form, anchor_parents)
        if inert is not None:
            if aw != lw or bank_inert_webview_signature(lw_node, live_form, parents) != inert:
                raise BankFieldVerificationError("background_webview_changed")
            continue
        if lw_node is None or not payment_node_available(lw_node, parents):
            raise BankFieldVerificationError("webview_bounds_or_visibility_changed")
        if payment_node_bounds(lw_node) != payment_node_bounds(aw_node):
            raise BankFieldVerificationError("webview_bounds_or_visibility_changed")
    for node in root.iter():
        if payment_node_available(node, parents, overrides) and (
                node.tag == "XCUIElementTypeAlert" or node.get("name") == "SFDialogView"
                or any(word in node.get(key, "") for key in ("label", "name", "value")
                       for word in ("支付失敗", "支付失败", "Payment Failed"))):
            raise BankFieldVerificationError("dialog_or_payment_failure")
    fields = [node for node in live_form.iter() if node.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField")]
    if len(fields) != 4:
        raise BankFieldVerificationError("field_count_changed")
    selected = None
    pending_roles = []
    disabled_number_pending = False
    viewport = payment_node_bounds(live_form)
    groups = {parents[field] for field in fields if field in parents}
    prompt_nodes = set()
    for group in groups:
        prompt_nodes.update(group)
        for child in group:
            if child.tag == "XCUIElementTypeOther" and payment_node_available(child, parents, overrides):
                prompt_nodes.update(child)
    for role_name, role, original in zip(("number", "expiry", "cvv", "holder"), BANK_CARD_FIELD_LABELS, expected_fields):
        prompts = [node for node in prompt_nodes if node.tag == "XCUIElementTypeStaticText"
                   and payment_node_available(node, parents, overrides) and bank_labelled(node, role)]
        if len(prompts) > 1:
            raise BankFieldVerificationError("field_role_ambiguous_" + role_name)
        matched = [node for node in fields if bank_field_labelled(node, role, parents)]
        if not matched:
            pending_roles.append(role_name)
            continue
        if len(matched) != 1:
            raise BankFieldVerificationError("field_role_ambiguous_" + role_name)
        if root_overrides or (keyboard_visible and overrides):
            anchor_field_key = re.sub(r"/XCUIElementType(?:TextField|SecureTextField)\[\d+\]",
                                      "/XCUIElementTypeTextField",
                                      re.sub(r"/XCUIElementTypeOther\[\d+\](?=/)", "/XCUIElementTypeOther", key(anchor, original)))
            live_field_key = re.sub(r"/XCUIElementType(?:TextField|SecureTextField)\[\d+\]",
                                    "/XCUIElementTypeTextField",
                                    re.sub(r"/XCUIElementTypeOther\[\d+\](?=/)", "/XCUIElementTypeOther", key(root, matched[0])))
            if live_field_key != anchor_field_key:
                raise BankFieldVerificationError("field_path_changed_" + role_name)
        elif key(root, matched[0]) != key(anchor, original):
            raise BankFieldVerificationError("field_path_changed_" + role_name)
        live = matched[0]
        if not payment_node_available(live, parents, overrides):
            # 只分类为 pending，不视为可用：必须是本轮已填卡号自身禁用，
            # 当前正聚焦月/年；隐藏、祖先禁用和其他字段不可用仍立即拒绝。
            if not (role_name == "number" and tuple(labels) == BANK_CARD_FIELD_LABELS[1]
                    and tuple(completed_roles) == ("number",)
                    and live.get("visible") == "true" and live.get("enabled") == "false"):
                raise BankFieldVerificationError("field_unavailable_" + role_name)
            ancestor = parents.get(live)
            while ancestor is not None:
                if (ancestor.get("enabled") == "false"
                        or (ancestor.get("visible") == "false" and ancestor not in overrides)):
                    raise BankFieldVerificationError("field_unavailable_" + role_name)
                ancestor = parents.get(ancestor)
            disabled_number_pending = True
        if tuple(role) == tuple(labels):
            selected = live
    pay = bank_submit_button(anchor)
    live_pay = None
    pay_candidates = [n for n in live_form.iter() if n.tag == "XCUIElementTypeButton"
                      and (bank_button_amount(n) is not None or bank_labelled(n, ("請支付", "请支付", "Pay")))]
    if len(pay_candidates) != 1:
        raise BankFieldVerificationError("payment_button_or_amount_changed")
    if root_overrides or (keyboard_visible and overrides):
        live_pay = pay_candidates[0]
    if live_pay is None:
        live_pay = current.get(key(anchor, pay))
    if live_pay is None or bank_button_amount(live_pay) != bank_button_amount(pay):
        raise BankFieldVerificationError("payment_button_or_amount_changed")
    if pending_roles:
        # 未匹配的字段也必须可用，不能让缺标签隐藏禁用/隐藏字段（含其祖先）。
        if any(not payment_node_available(field, parents, overrides) for field in fields):
            raise BankFieldVerificationError("field_labels_unconfirmed_with_unavailable_field")
        raise BankFieldLabelPendingError("floating_label_pending_" + "_".join(pending_roles))
    bounds = payment_node_bounds(selected) if selected is not None else None
    if bounds is None or viewport is None:
        raise BankFieldVerificationError("field_bounds_invalid")
    x, y, w, h = bounds
    vx, vy, vw, vh = viewport
    if not (vx <= x and vy <= y and x + w <= vx + vw and y + h <= vy + vh):
        raise BankFieldVerificationError("field_outside_webview")
    for keyboard in root.iter("XCUIElementTypeKeyboard"):
        if keyboard.get("visible") == "true":
            kb = payment_node_bounds(keyboard)
            if kb is None or y + h > kb[1]:
                raise BankFieldVerificationError("field_keyboard_obscured")
    if disabled_number_pending:
        # 所有硬约束检查结束后才发出等待信号；禁用期间不返回任何操作控件。
        raise BankFieldAvailabilityPendingError("field_disabled_pending_number")
    return selected


def bank_keyboard_done(root):
    """仅定位真机键盘上方工具栏的完成按钮；布局例外只作用于收键盘，不用于付款。"""
    from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

    keyboards = [node for node in root.iter("XCUIElementTypeKeyboard") if node.get("visible") == "true"]
    if not keyboards:
        return None
    if root.get("bundleId") != PASSENGER_BUNDLE_ID or len(keyboards) != 1:
        raise RuntimeError("银行卡键盘前台或数量未确认")
    payment_native_nodes(root, (PASSENGER_BUNDLE_ID,))
    parents = {child: parent for parent in root.iter() for child in parent}
    kb = payment_node_bounds(keyboards[0])
    if kb is None or keyboards[0].get("enabled") != "true":
        raise RuntimeError("银行卡键盘矩形或可用性未确认")
    x, y, w, h = kb
    screen = payment_node_bounds(root)
    if screen is None or screen[0] != x or screen[2] != w or not 0 <= screen[1] + screen[3] - y - h <= 100:
        raise RuntimeError("银行卡键盘与屏幕区域不匹配")
    keyboard_panel = (x, y - 44, w, screen[1] + screen[3] - y + 44)
    done = []
    for button in root.iter("XCUIElementTypeButton"):
        if not bank_labelled(button, ("完成", "Done")):
            continue
        ancestor = parents.get(button)
        toolbar = None
        valid = True
        overrides = set()
        while ancestor is not None:
            if ancestor.tag == "XCUIElementTypeWebView" or ancestor.get("enabled") == "false":
                valid = False
            if ancestor.tag == "XCUIElementTypeToolbar":
                toolbar = ancestor
            if ancestor.get("visible") == "false":
                bounds = payment_node_bounds(ancestor)
                if (ancestor.tag not in ("XCUIElementTypeOther", "XCUIElementTypeWindow")
                        or bounds not in ((x, y - 44, w, h + 44), keyboard_panel, screen)
                        and not (ancestor.tag == "XCUIElementTypeOther" and bounds is not None
                                 and bounds[0] == x and bounds[2] == w
                                 and bounds[1] >= 0 and bounds[1] + bounds[3] <= screen[1] + screen[3])):
                    valid = False
                overrides.add(ancestor)
            ancestor = parents.get(ancestor)
        bounds = payment_node_bounds(button)
        tb_bounds = payment_node_bounds(toolbar) if toolbar is not None else None
        if (valid and toolbar is not None and tb_bounds is not None
                and tb_bounds[0] == x and tb_bounds[2] == w and tb_bounds[3] == 44
                and tb_bounds[1] < y
                and bounds is not None and x <= bounds[0] and tb_bounds[1] <= bounds[1]
                and bounds[0] + bounds[2] <= x + w and bounds[1] + bounds[3] <= y
                and payment_node_available(button, parents, overrides)):
            done.append(button)
    if len(done) != 1:
        raise RuntimeError("银行卡键盘完成按钮缺失、不唯一或不可用，不猜坐标")
    return done[0]


def bank_submit_button(root):
    if any(node.tag == "XCUIElementTypeKeyboard" and node.get("visible") == "true" for node in root.iter()):
        raise RuntimeError("银行卡键盘仍显示，不提交付款")
    form, nodes, parents = bank_card_context(root)
    if any(node.tag == "XCUIElementTypeKeyboard" for node in nodes):
        raise RuntimeError("银行卡键盘仍显示，不提交付款")
    labels = ("請支付", "请支付", "Pay")
    buttons = [node for node in form.iter() if node in nodes and node.tag == "XCUIElementTypeButton"
               and (any(payment_label_matches(node, label) for label in labels) or bank_button_amount(node) is not None)]
    overrides = {node for node in nodes if node.get("visible") == "false"}
    if len(buttons) != 1 or not payment_node_available(buttons[0], parents, overrides):
        raise RuntimeError("银行卡支付按钮缺失、不唯一或不可用，不提交")
    amount = bank_button_amount(buttons[0])
    if amount is not None and bank_panel_amount(form, nodes) != amount:
        raise RuntimeError("银行卡付款按钮与同面板需付总额不一致，不提交")
    return buttons[0]


def bank_form_diagnostic(source):
    """银行卡诊断仅保留类型、固定字段角色及可见性，不保留输入值、URL或元素ID。"""
    from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

    result = {"state": "read_error", "bundle": "unknown", "webview_count": 0,
              "field_count": 0, "usable_field_count": 0, "visibility_override_count": 0,
              "role_match_counts": [0, 0, 0, 0], "floating_labels": [], "controls": []}
    try:
        root = ET.fromstring(source)
    except (ET.ParseError, TypeError, ValueError):
        return result
    if root.get("bundleId") not in (PASSENGER_BUNDLE_ID, "com.apple.mobilesafari"):
        # 通知横幅等系统浮层叠加在乘客 App 之上时，根 bundleId 变为通知宿主，
        # 但树内仍带乘客 App 节点，属可恢复抖动；否则为真实切换。
        result.update(state="not_ready",
                      bundle="system_overlay" if bank_tree_holds_passenger_app(root) else "untrusted")
        return result
    result.update(state="not_ready", bundle=root.get("bundleId"))
    parents = {child: parent for parent in root.iter() for child in parent}
    fields = [node for node in root.iter() if node.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField")]
    result.update(webview_count=sum(node.tag == "XCUIElementTypeWebView" for node in root.iter()), field_count=len(fields),
                  role_match_counts=[sum(bank_field_labelled(node, labels, parents) for node in fields)
                                     for labels in BANK_CARD_FIELD_LABELS])
    try:
        _, nodes, _ = bank_card_context(root)
        overrides = {node for node in nodes if node.get("visible") == "false"}
        result["visibility_override_count"] = len(overrides)
        result["usable_field_count"] = sum(node in nodes and payment_node_available(node, parents, overrides)
                                           for node in fields)
        for labels in BANK_CARD_FIELD_LABELS:
            labelled_bank_field(root, labels)
        result["state"] = "ready"
    except RuntimeError:
        pass

    def structure(node):
        return {"type": node.tag if node.tag.startswith("XCUIElementType") else "unknown",
                "visible": node.get("visible") if node.get("visible") in ("true", "false") else "unknown",
                "enabled": node.get("enabled") if node.get("enabled") in ("true", "false") else "unknown",
                "bounds": payment_node_bounds(node)}

    for node in root.iter():
        if node.tag == "XCUIElementTypeStaticText":
            roles = [role for role, labels in zip(("number", "expiry", "cvv", "holder"), BANK_CARD_FIELD_LABELS)
                     if bank_labelled(node, labels)]
            if roles:
                result["floating_labels"].append({**structure(node), "field_roles": roles,
                                                  "parent": structure(parents[node]) if node in parents else None})
        if node.tag not in ("XCUIElementTypeWebView", "XCUIElementTypeTextField", "XCUIElementTypeSecureTextField",
                            "XCUIElementTypeButton", "XCUIElementTypeAlert"):
            continue
        control = structure(node)
        control["field_roles"] = [role for role, labels in zip(("number", "expiry", "cvv", "holder"), BANK_CARD_FIELD_LABELS)
                                  if (bank_field_labelled(node, labels, parents) if node in fields else bank_labelled(node, labels))]
        control["ancestors"] = []
        ancestor = parents.get(node)
        while ancestor is not None:
            control["ancestors"].append(structure(ancestor))
            ancestor = parents.get(ancestor)
        result["controls"].append(control)
    return result


def payment_node_bounds(node):
    """点击坐标只来自真实控件；拒绝缺失、非有限数及无面积边界。"""
    try:
        bounds = tuple(float(node.get(key, "")) for key in ("x", "y", "width", "height"))
    except (TypeError, ValueError):
        return None
    if (not all(math.isfinite(value) for value in bounds)
            or not all(-10000 < value < 10000 for value in bounds)
            or bounds[2] <= 0 or bounds[3] <= 0):
        return None
    return bounds


def safari_document_visibility_overrides(app, parents):
    """兼容Safari全WebView文档容器可见性冲突，不豁免实际控件或隐藏WebView。

    只接受已知确认页中与可见WebView矩形完全一致的Other容器；付款按钮
    自身及其余祖先必须可见可用，且按钮完整处于容器/WebView范围内。
    """
    if app.get("bundleId") != "com.apple.mobilesafari":
        return set()

    def path_clear(node, stop, exempt=None):
        while node is not None:
            if (node.get("enabled", "true") != "true"
                    or (node is not exempt and node.get("visible", "true") != "true")):
                return False
            if node is stop:
                return True
            node = parents.get(node)
        return False

    overrides = set()
    for container in app.iter("XCUIElementTypeOther"):
        if container.get("visible") != "false" or container.get("enabled") != "true":
            continue
        bounds = payment_node_bounds(container)
        if bounds is None:
            continue
        web = parents.get(container)
        while web is not None and web.tag != "XCUIElementTypeWebView":
            web = parents.get(web)
        if (web is None or web.get("visible") != "true" or web.get("enabled") != "true"
                or payment_node_bounds(web) != bounds or not path_clear(web, app)):
            continue
        descendants = list(container.iter())
        if not any(payment_label_matches(node, "Confirm to pay") and node.get("visible") == "true"
                   and path_clear(node, app, container) for node in descendants):
            continue
        x, y, width, height = bounds
        for node in descendants:
            target = payment_node_bounds(node)
            if (node.tag not in PAYMENT_CONTROL_TYPES or not payment_label_matches(node, "Pay Now")
                    or node.get("visible") != "true" or node.get("enabled") != "true" or target is None
                    or not path_clear(node, app, container)):
                continue
            tx, ty, tw, th = target
            if x <= tx and y <= ty and tx + tw <= x + width and ty + th <= y + height:
                overrides.add(container)
                break
    return overrides


def payment_inside_document_overrides(node, parents, visibility_overrides):
    """每个实际付款候选必须独立完整处于获豁免文档范围内，不能借同名标签放行。"""
    target = payment_node_bounds(node)
    parent = parents.get(node)
    while parent is not None:
        if parent in visibility_overrides:
            bounds = payment_node_bounds(parent)
            if target is None or bounds is None:
                return False
            x, y, width, height = bounds
            tx, ty, tw, th = target
            if not (x <= tx and y <= ty and tx + tw <= x + width and ty + th <= y + height):
                return False
        parent = parents.get(parent)
    return True


def unique_payment_controls(candidates, parents):
    """去掉嵌套同名标签及同父同矩形的标签镜像；多个实际按钮仍属歧义。"""
    candidates = [node for node in candidates
                  if not (node.tag == "XCUIElementTypeStaticText"
                          and any(other.tag in ("XCUIElementTypeButton", "XCUIElementTypeLink")
                                  and node in list(other.iter())[1:] for other in candidates))]
    result = []
    for node in candidates:
        if node.tag == "XCUIElementTypeStaticText":
            controls = [other for other in candidates
                        if other.tag in ("XCUIElementTypeButton", "XCUIElementTypeLink")
                        and parents.get(node) is parents.get(other)
                        and payment_node_bounds(node) is not None
                        and payment_node_bounds(node) == payment_node_bounds(other)]
            if len(controls) == 1:
                continue
        result.append(node)
    return result


def payment_candidate_diagnostic(app, page, parents, visibility_overrides):
    """仅输出Pay Now结构白名单；不含原始label/name/value、网址、卡信息或令牌。"""
    def structure(node):
        kind = node.tag if node.tag in PAYMENT_CONTROL_TYPES + (
            "XCUIElementTypeApplication", "XCUIElementTypeWindow", "XCUIElementTypeWebView",
            "XCUIElementTypeOther", "XCUIElementTypeScrollView", "XCUIElementTypeAlert") else "other"
        return {"type": kind,
                "visible": node.get("visible") if node.get("visible") in ("true", "false") else "unknown",
                "enabled": node.get("enabled") if node.get("enabled") in ("true", "false") else "unknown",
                "bounds": payment_node_bounds(node)}

    candidates = [node for node in app.iter() if payment_label_matches(node, "Pay Now")]
    controls = []
    for node in candidates[:20]:
        ancestors, parent = [], parents.get(node)
        while parent is not None:
            ancestors.append(parent)
            parent = parents.get(parent)
        reasons = []
        if node.tag not in PAYMENT_CONTROL_TYPES:
            reasons.append("unsupported_type")
        for key, reason in (("visible", "hidden_or_unknown"), ("enabled", "disabled_or_unknown")):
            if node.get(key) != "true":
                reasons.append(reason)
        if any(parent.get("visible", "true") != "true" and parent not in visibility_overrides for parent in ancestors):
            reasons.append("ancestor_hidden")
        if any(parent.get("enabled", "true") != "true" for parent in ancestors):
            reasons.append("ancestor_disabled")
        if payment_node_bounds(node) is None:
            reasons.append("invalid_bounds")
        if not payment_inside_document_overrides(node, parents, visibility_overrides):
            reasons.append("outside_safari_document")
        if page["state"] not in ("web", "sdk"):
            reasons.append("page_not_ready")
        if len(page["pay_nodes"]) > 1:
            reasons.append("ambiguous_controls")
        controls.append({**structure(node), "reasons": reasons,
                         "visibility_overrides": [structure(parent) for parent in ancestors if parent in visibility_overrides],
                         "ancestors": [structure(parent) for parent in ancestors[:20]]})
    return {"state": page["state"], "bundle": page["bundle"], "candidate_count": len(candidates),
            "usable_count": len(page["pay_nodes"]), "visibility_override_count": len(visibility_overrides), "controls": controls}


def payment_path_clear(node, parents, exempt=None):
    """完整祖先链可见可用；只允许调用方明确指定的一个文档容器例外。"""
    while node is not None:
        if (node.get("enabled", "true") != "true"
                or (node is not exempt and node.get("visible", "true") != "true")):
            return False
        node = parents.get(node)
    return True


def safari_known_result_host(app, parents):
    """只读取可见原生Safari地址框，返回布尔值，不保存URL或查询串。"""
    if app.get("bundleId") != "com.apple.mobilesafari":
        return False
    addresses = []
    for node in app.iter("XCUIElementTypeTextField"):
        if (node.get("label") not in ("地址", "Address", "Address and Search", "地址與搜尋", "地址与搜索")
                or node.get("visible") != "true" or node.get("enabled") != "true"
                or not payment_path_clear(node, parents)):
            continue
        ancestor = parents.get(node)
        while ancestor is not None and ancestor.tag != "XCUIElementTypeWebView":
            ancestor = parents.get(ancestor)
        if ancestor is None:
            addresses.append(node)
    if len(addresses) != 1:
        return False
    # 历史WDA地址value携带LRM，仅去掉开头的方向标记，不模糊匹配host。
    value = addresses[0].get("value", "").strip().lstrip("\u200e")
    try:
        parsed = urlsplit(value if "://" in value else "https://" + value)
        return (parsed.scheme == "https" and parsed.hostname == "psp.ac.alipay.com"
                and parsed.username is None and parsed.password is None and parsed.port in (None, 443))
    except ValueError:
        return False


def payment_blocking_state(texts, nodes):
    """普通页面和只读结果文档共用失败/取消/处理判定，避免隐藏文档词表分叉。"""
    if any(re.search(r"\b(?:FAILED|FAILURE|UNSUCCESSFUL|REFUND(?:ED)?)\b|Incorrect OTP|Authentication Error", text, re.I)
           or any(word in text for word in ("支付失敗", "支付失败", "付款失敗", "付款失败", "認證失敗", "认证失败", "退款")) for text in texts):
        return "failed"
    if any(re.search(r"\b(?:CANCELLED|CANCELED)\b", text, re.I)
           or any(word in text for word in ("支付已取消", "付款已取消", "訂單已取消", "订单已取消")) for text in texts):
        return "cancelled"
    if (any(node.tag == "XCUIElementTypeActivityIndicator" for node in nodes)
            or any(re.search(r"\b(?:PROCESSING|LOADING|CHECKING RESULT|PAYMENT IN PROGRESS)\b", text, re.I)
                   or any(word in text for word in ("付款中", "支付中", "正在支付", "正在付款", "處理中", "处理中",
                                                    "載入中", "加载中", "查詢中", "查询中", "正在處理付款", "正在处理付款")) for text in texts)):
        return "native_processing"
    return None


def payment_result_texts(nodes, parents):
    """结果只读正文或原生提示，排除地址栏、导航栏、URL与容器聚合文案。"""
    texts = []
    excluded = {"XCUIElementTypeTextField", "XCUIElementTypeSearchField", "XCUIElementTypeNavigationBar",
                "XCUIElementTypeToolbar", "XCUIElementTypeStatusBar"}
    for node in nodes:
        if node.tag not in ("XCUIElementTypeStaticText", "XCUIElementTypeTextView",
                            "XCUIElementTypeButton", "XCUIElementTypeLink"):
            continue
        ancestor = node
        while ancestor is not None and ancestor.tag not in excluded:
            ancestor = parents.get(ancestor)
        if ancestor is not None:
            continue
        for key in ("label", "name", "value"):
            text = node.get(key, "").strip()
            if text and not re.search(r"(?:https?://|www\.)", text, re.I):
                texts.append(text)
    return list(dict.fromkeys(texts))


def safari_result_document_evidence(app, parents, state, *, return_overlay=False):
    """已知结果页的只读证据兼容，绝不用于任何付款或回跳点击。

    只接受与可见外层WebView同矩形的一个hidden Other文档；原生地址
    必须为指定host，同文档需唯一SUCCESS/Pay to/Order Amount。仅严格
    识别的原生目标App回跳遮罩可使最多两层同矩形内层WebView标记隐藏。
    未知弹框、其他隐藏祖先、按钮残留、失败/取消/处理状态全部拒绝。
    """
    known_host = safari_known_result_host(app, parents)
    evidence = {"nodes": [], "known_host": known_host, "compatible": False, "overlay": False,
                "blocking_state": None}
    if (not known_host or state in ("failed", "cancelled", "native_processing")
            or (state == "dialog" and not return_overlay)):
        return evidence
    has_pay_now = any(payment_label_matches(node, "Pay Now") for node in app.iter())
    documents = []
    for document in app.iter("XCUIElementTypeOther"):
        if document.get("visible") != "false" or document.get("enabled") != "true":
            continue
        bounds = payment_node_bounds(document)
        web = parents.get(document)
        while web is not None and web.tag != "XCUIElementTypeWebView":
            web = parents.get(web)
        if bounds is None or web is None or payment_node_bounds(web) != bounds:
            continue
        web_chain, ancestor = [], web
        while ancestor is not None:
            if ancestor.tag == "XCUIElementTypeWebView":
                web_chain.append(ancestor)
            ancestor = parents.get(ancestor)
        hidden_webs = [node for node in web_chain if node.get("visible") == "false"]
        if (not web_chain or web_chain[-1].get("visible") != "true"
                or any(payment_node_bounds(node) != bounds or node.get("enabled") != "true" for node in web_chain)
                or (hidden_webs and (not return_overlay or len(hidden_webs) > 2))):
            continue
        exemptions = {document, *hidden_webs}

        def result_path_clear(node):
            while node is not None:
                if (node.get("enabled", "true") != "true"
                        or (node not in exemptions and node.get("visible", "true") != "true")):
                    return False
                node = parents.get(node)
            return True

        if not result_path_clear(document):
            continue
        descendants = list(document.iter())
        displayed = [node for node in descendants if node.get("visible") == "true"
                     and node.get("enabled") == "true" and result_path_clear(node)]
        labels = payment_result_texts(displayed, parents)
        blocking = payment_blocking_state(labels, displayed)
        if blocking:
            priority = {None: 0, "native_processing": 1, "cancelled": 2, "failed": 3}
            if priority[blocking] > priority[evidence["blocking_state"]]:
                evidence["blocking_state"] = blocking
            continue
        if has_pay_now or any(node.tag == "XCUIElementTypeAlert" or node.get("name") == "SFDialogView"
                              for node in displayed):
            continue  # 隐藏文档中的负向状态优先；残留付款按钮/未知遮罩绝不兼容成功。
        summary = []
        for label in ("SUCCESS", "Pay to", "Order Amount"):
            candidates = [node for node in displayed if node.tag == "XCUIElementTypeStaticText"
                          and any(node.get(key, "").strip() == label for key in ("label", "name", "value"))]
            if len(candidates) != 1:
                break
            node = candidates[0]
            target = payment_node_bounds(node)
            if target is None:
                break
            x, y, width, height = bounds
            tx, ty, tw, th = target
            if not (x <= tx and y <= ty and tx + tw <= x + width and ty + th <= y + height):
                break
            summary.append(node)
        if len(summary) == 3:
            documents.append((summary, bool(hidden_webs)))
    if len(documents) == 1 and evidence["blocking_state"] is None:
        evidence.update(nodes=documents[0][0], compatible=True, overlay=documents[0][1])
    return evidence


def safari_return_open_controls(bundle, state, dialogs, enabled_nodes):
    """只接受唯一Safari弹框内部明确指向乘客App的打开提示及唯一真实控件。"""
    if bundle != "com.apple.mobilesafari" or state != "dialog" or len(dialogs) != 1:
        return []
    dialog = dialogs[0]
    # SFDialogView可由WDA外层WebView包装，但提示/按钮与弹框之间不得插入Web内容。
    # 任一内嵌WebView都使整个弹框不再具有原生授权资格。
    if any(node.tag == "XCUIElementTypeWebView" for node in dialog.iter()):
        return []
    scoped = [node for node in dialog.iter() if node in enabled_nodes]
    prompts = [" ".join(node.get(key, "").split()) for node in scoped
               if node.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeTextView")
               for key in ("label", "name", "value")]
    quoted_app = r'[“「\"\'](?:陽光出行|阳光出行|Sunlight(?: Mobility)?)[”」\"\']'
    if not any(re.fullmatch(r'(?:要)?在' + quoted_app + r'中(?:打開|打开)(?:此頁|此页)(?:嗎|吗)?[？?]', text)
               or re.fullmatch(r'Open this page in ' + quoted_app + r'\?', text, re.I) for text in prompts):
        return []
    candidates = [node for node in scoped if node.tag in ("XCUIElementTypeButton", "XCUIElementTypeLink")
                  and node.get("visible") == "true" and node.get("enabled") == "true"
                  and any(payment_label_matches(node, label) for label in ("打開", "打开", "Open"))]
    return candidates if len(candidates) == 1 and payment_node_bounds(candidates[0]) is not None else []


def payment_result_diagnostic(app, parents, page, document_evidence):
    """结果/回跳脱敏结构；只保存固定角色及属性，绝无原文、URL或账户字段。"""
    controls = []
    roles = {"SUCCESS": "success", "Pay to": "pay_to", "Order Amount": "order_amount",
             "打开": "return_open", "打開": "return_open", "Open": "return_open",
             "Return to Merchant": "merchant_return"}

    def structure(node):
        kinds = PAYMENT_CONTROL_TYPES + ("XCUIElementTypeOther", "XCUIElementTypeWebView", "XCUIElementTypeTextView",
                                         "XCUIElementTypeTextField", "XCUIElementTypeAlert", "XCUIElementTypeWindow",
                                         "XCUIElementTypeApplication", "XCUIElementTypeScrollView")
        return {"type": node.tag if node.tag in kinds else "other",
                "visible": node.get("visible") if node.get("visible") in ("true", "false") else "unknown",
                "enabled": node.get("enabled") if node.get("enabled") in ("true", "false") else "unknown",
                "bounds": payment_node_bounds(node)}

    for node in app.iter():
        role = next((role for label, role in roles.items()
                     if any(node.get(key, "").strip() == label for key in ("label", "name", "value"))), None)
        if node.get("name") == "SFDialogView" or node.tag == "XCUIElementTypeAlert":
            role = "dialog"
        elif node.tag == "XCUIElementTypeTextView":
            role = "text_view"
        elif node.tag == "XCUIElementTypeTextField":
            role = "text_field"
        if role is None or len(controls) >= 20:
            continue
        ancestors, ancestor = [], parents.get(node)
        while ancestor is not None:
            if len(ancestors) < 30:
                ancestors.append(structure(ancestor))
            ancestor = parents.get(ancestor)
        controls.append({"role": role, **structure(node), "path_clear": payment_path_clear(node, parents),
                         "ancestors": ancestors})
    return {"state": page["state"], "bundle": page["bundle"], "channel_success": page["channel_success"],
            "app_order_ready": page["app_order_ready"], "return_control_count": len(page["return_nodes"]),
            "known_result_host": document_evidence["known_host"],
            "result_document_compatibility": document_evidence["compatible"],
            "result_overlay_compatibility": document_evidence["overlay"], "controls": controls}


def passenger_order_page_ready(bundle, state, nodes, enabled_nodes):
    """自然回跳只认乘客原生订单页组合；不是订单绑定或到账证明，不主动拉起App。"""
    from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

    if (bundle != PASSENGER_BUNDLE_ID or state in ("failed", "cancelled", "dialog", "native_processing")
            or any(node.tag == "XCUIElementTypeWebView" for node in nodes)):
        return False
    texts = {node.get(key, "").strip() for node in enabled_nodes
             if node.tag in PAYMENT_CONTROL_TYPES and node.get("visible") == "true"
             for key in ("label", "name", "value") if node.get(key, "").strip()}
    blocked = ("想去哪", "想去邊", "要去邊", "輸入目的地", "输入目的地", "確認呼叫", "确认呼叫",
               "立即呼叫", "確認支付", "确认支付", "請選擇本單支付方式", "请选择本单支付方式",
               "取得驗證碼", "获取验证码", "請輸入手機號", "请输入手机号", "請輸入驗證碼", "请输入验证码",
               "一口價說明", "一口价说明", "我知道了", "去授權", "去授权", "重新下單", "重新下单",
               "未能查閱到付款記錄", "已取消")
    if any(word in text for word in blocked for text in texts):
        return False
    waiting = any(word in text for word in ("正在為您呼叫車輛", "正在为您呼叫车辆", "正在為您叫車",
                                           "正在为您叫车", "附近車輛較少", "附近车辆较少") for text in texts)
    waiting_controls = bool(texts.intersection(("取消訂單", "取消订单"))) or any(
        word in text for word in ("預計很快會有司機為您接單", "预计很快会有司机为您接单") for text in texts)
    contact = bool(texts.intersection(("聯繫司機", "聯絡司機", "联系司机")))
    active = any(word in text for word in ("司機正在趕來", "司機已到達", "司機已到达", "司机已到达",
                                          "司機已到", "司机已到", "行程中", "行程進行中", "行程进行中") for text in texts)
    complete = bool(texts.intersection(("行程結束", "行程结束", "已完成"))) and any(
        word in text for word in ("訂單編號", "订单编号", "服務完成時間", "服务完成时间") for text in texts)
    return (waiting and waiting_controls) or (contact and active) or complete


def classify_payment_page(source):
    """纯 XML 分类；付款、渠道结果、回跳弹框及原生订单页证据彼此独立。"""
    from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

    result = {"state": "read_error", "texts": [], "pay_nodes": [], "action_nodes": [],
              "alert_nodes": [], "bundle": "", "channel_success": False, "app_order_ready": False,
              "return_open_label": None, "return_nodes": [], "return_action_nodes": [], "result_diagnostic": {
                  "state": "read_error", "bundle": "", "channel_success": False, "app_order_ready": False,
                  "return_control_count": 0, "known_result_host": False, "result_document_compatibility": False,
                  "result_overlay_compatibility": False, "controls": []}, "pay_diagnostic": {
                  "state": "read_error", "bundle": "", "candidate_count": 0, "usable_count": 0, "controls": []}}
    try:
        root = ET.fromstring(source)
    except (ET.ParseError, TypeError, ValueError):
        return result
    app = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    if app is None:
        return result
    bundle = app.get("bundleId", "")
    result.update(state="unknown", bundle=bundle, root=app)
    trusted = {PASSENGER_BUNDLE_ID, "com.apple.mobilesafari", "hk.alipay.wallet"}
    if bundle not in trusted:
        result["pay_diagnostic"].update(state="unknown", bundle="untrusted")
        result["result_diagnostic"].update(state="unknown", bundle="untrusted")
        return result
    nodes, enabled_nodes = [], []
    parents = {child: parent for parent in app.iter() for child in parent}
    visibility_overrides = safari_document_visibility_overrides(app, parents)

    def visit(node, visible=True, enabled=True, in_alert=False):
        visible = visible and (node.get("visible", "true") == "true" or node in visibility_overrides)
        enabled = enabled and node.get("enabled", "true") == "true"
        in_alert = in_alert or node.tag == "XCUIElementTypeAlert" or node.get("name") == "SFDialogView"
        if not visible:
            return
        nodes.append(node)
        if enabled:
            enabled_nodes.append(node)
            if in_alert:
                result["alert_nodes"].append(node)
        for child in node:
            visit(child, visible, enabled, in_alert)

    visit(app)
    texts = payment_result_texts(nodes, parents)
    result["texts"] = texts
    web = any(node.tag == "XCUIElementTypeWebView" for node in nodes)
    sdk = bundle == "hk.alipay.wallet" or any(
        re.search(r"Alipay|Antom", text, re.I) for text in texts)
    context = sdk or any(" ".join(text.split()) == "Pay Now" or "Return to Merchant" in text for text in texts)
    # 结果/原生遮罩优先于页面内残留 Pay Now；不点击失败、取消或处理中页面。
    blocking_state = payment_blocking_state(texts, nodes)
    if blocking_state:
        result["state"] = blocking_state
    elif any(node.tag == "XCUIElementTypeAlert" or node.get("name") == "SFDialogView" for node in nodes):
        result["state"] = "dialog"
    elif any(text in ("支付成功", "付款成功") or (context and re.fullmatch(r"SUCCESS", text, re.I)) for text in texts):
        result["state"] = "success"
    elif context and (web or bundle == "com.apple.mobilesafari"):
        result["state"] = "web"
    elif sdk:
        result["state"] = "sdk"
    result["action_nodes"] = [node for node in enabled_nodes
                              if node.tag in PAYMENT_CONTROL_TYPES
                              and node.get("enabled") == "true" and node.get("visible") == "true"]
    if result["state"] in ("web", "sdk"):
        candidates = [node for node in result["action_nodes"]
                      if payment_label_matches(node, "Pay Now")]
        unique_candidates = unique_payment_controls(candidates, parents)
        if all(payment_inside_document_overrides(node, parents, visibility_overrides) for node in unique_candidates):
            result["pay_nodes"] = unique_candidates
    # Alert仍优先阻断付款，但不能抹去其背后真实可见的渠道结果。
    # 文档可见性兼容仅限Pay Now，不用于结果、回跳弹框或商户返回链接。
    raw_visible_nodes = []
    for node in nodes:
        ancestor = node
        while ancestor is not None and ancestor.get("visible", "true") == "true":
            ancestor = parents.get(ancestor)
        if ancestor is None:
            raw_visible_nodes.append(node)
    raw_enabled_nodes = [node for node in raw_visible_nodes if node in enabled_nodes]
    evidence_nodes = [node for node in raw_enabled_nodes if node not in result["alert_nodes"]]
    result["return_action_nodes"] = [node for node in raw_enabled_nodes
                                     if node.tag in ("XCUIElementTypeButton", "XCUIElementTypeLink")
                                     and node.get("visible") == "true" and node.get("enabled") == "true"]
    evidence_texts = payment_result_texts(evidence_nodes, parents)
    evidence_context = bundle == "hk.alipay.wallet" or any(
        re.search(r"Alipay|Antom", text, re.I) or " ".join(text.split()) in ("Pay Now", "Return to Merchant")
        for text in evidence_texts)
    result["channel_success"] = result["state"] not in ("failed", "cancelled", "native_processing") and any(
        text in ("支付成功", "付款成功") or (evidence_context and re.fullmatch(r"SUCCESS", text, re.I))
        for text in evidence_texts)
    dialogs = [node for node in raw_visible_nodes
               if node.tag == "XCUIElementTypeAlert" or node.get("name") == "SFDialogView"]
    # Alert自身亦可能名为SFDialogView；去掉嵌套的同一弹框容器，不合并多个实际Alert。
    dialogs = [node for node in dialogs if node.tag == "XCUIElementTypeAlert" or not any(
        parent.tag == "XCUIElementTypeAlert" and node in list(parent.iter())[1:] for parent in dialogs)]
    result["return_nodes"] = safari_return_open_controls(bundle, result["state"], dialogs, raw_enabled_nodes)
    if result["return_nodes"]:
        result["return_open_label"] = next(label for label in ("打開", "打开", "Open")
                                           if payment_label_matches(result["return_nodes"][0], label))
    # 原生SFDialogView可处于WDA可见外层WebView包装中，但不在隐藏网页文档内，
    # 且提示/按钮与弹框之间不能有WebView。原始可见路径不能借结果兼容豁免。
    native_return_overlay = bool(result["return_nodes"] and len(dialogs) == 1
                                 and dialogs[0].get("name") == "SFDialogView"
                                 and payment_path_clear(dialogs[0], parents)
                                 and payment_node_bounds(dialogs[0]) is not None)
    document_evidence = safari_result_document_evidence(app, parents, result["state"], return_overlay=native_return_overlay)
    if document_evidence["blocking_state"]:
        result.update(state=document_evidence["blocking_state"], channel_success=False, pay_nodes=[],
                      return_nodes=[], return_open_label=None, return_action_nodes=[])
    if document_evidence["compatible"]:
        result["channel_success"] = True  # 仅正文渠道候选，标题不是同单金额或到账凭据。
        if result["state"] in ("unknown", "web", "sdk"):
            result["state"] = "success"
    result["app_order_ready"] = passenger_order_page_ready(bundle, result["state"], raw_visible_nodes, raw_enabled_nodes)
    result["pay_diagnostic"] = payment_candidate_diagnostic(app, result, parents, visibility_overrides)
    result["result_diagnostic"] = payment_result_diagnostic(app, parents, result, document_evidence)
    return result


class _PassengerHistoryPage:
    """原生行程导航的单张快照。列表状态属于行；详情编号才是订单身份。"""

    def __init__(self, root):
        from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID
        self.root = root
        if root is None or root.get("bundleId") != PASSENGER_BUNDLE_ID:
            raise PaymentResultTimeout("行程核验未停留在乘客 App，不拉起 App 或重付")
        parents = {c: n for n in root.iter() for c in n}
        self.nodes = [n for n in root.iter() if n.get("visible") == "true" and payment_path_clear(n, parents)]
        if any(n.tag.endswith(("WebView", "Alert", "Sheet")) or n.get("name") == "SFDialogView" for n in self.nodes):
            raise PaymentResultTimeout("行程核验遇到网页或弹窗，不操作")
        self.available = [n for n in self.nodes if payment_node_available(n, parents)]
        self.bars = self.matches("NavigationBar", "我的行程")

    def matches(self, kind, *labels):
        return [n for n in self.available if n.tag == "XCUIElementType" + kind
                and any(payment_label_matches(n, label) for label in labels)]

    def home(self):
        return any(self.matches(k, "想去哪裡？", "想去哪裏？", "想去哪裡", "想去哪裏")
                   for k in ("StaticText", "Button"))

    def unique(self, nodes, *, table_alias=False):
        if len(nodes) > 1 and table_alias and len({(n.tag, n.get("label"), payment_node_bounds(n)) for n in nodes}) == 1:
            tables = [n for n in self.available if n.tag == "XCUIElementTypeTable" and all(x in n.iter() for x in nodes)]
            if len(tables) == 1 and payment_node_bounds(nodes[0]) is not None:
                nodes = nodes[:1]  # iOS Table 同一标题的无障碍镜像，位置和容器均须相同。
        if len(nodes) != 1:
            return None
        return nodes[0]

    def completed_rows(self):
        tables = [n for n in self.available if n.tag == "XCUIElementTypeTable"]
        if len(self.bars) != 1 or len(tables) != 1:
            return []
        rows = []
        for cell in tables[0].iter("XCUIElementTypeCell"):
            labels = [n for n in cell.iter() if n in self.available and n.tag == "XCUIElementTypeStaticText"]
            status = self.unique([n for n in labels if payment_label_matches(n, "已完成")])
            if cell in self.available and status is not None and not any(payment_label_matches(n, s) for n in labels
                    for s in ("待支付", "已取消", "進行中", "进行中")):
                rows.append(status)
        return rows

    def ended_order(self):
        if self.bars or not self.matches("StaticText", "行程結束", "行程结束", "已完成"):
            return None
        ids = []
        for n in self.available:
            if n.tag not in PAYMENT_CONTROL_TYPES:
                continue
            values = {n.get(k, "").strip() for k in ("label", "name", "value")}
            if any(re.search(r"待支付|未支付|確認支付|确认支付|已取消|退款|付款失[敗败]", v) for v in values):
                return None
            matches = {m[1] for v in values for m in [re.fullmatch(r"(?:訂單編號|订单编号|訂單號|订单号)[\s:：]+([A-Za-z0-9-]+)", v)] if m}
            if matches:
                ids.extend(matches)
        return ids[0] if len(ids) == 1 else None


class HKIOSPaymentMixin:
    """由iOSBase继承，所有香港iOS用例共享同一支付入口。"""

    def _ios_wait_bank_card_form(self, tag, wait_seconds=45):
        """只读等待完整四字段表单；不刷新、不重启、不确认支付，超时保存脱敏结构。"""
        deadline = time.monotonic() + wait_seconds
        previous = None
        while time.monotonic() < deadline:
            source = self._ios_get_source_xml()
            diagnostic = self._bank_form_diagnostic = bank_form_diagnostic(source)
            signature = (diagnostic["state"], diagnostic["bundle"], diagnostic["field_count"],
                         diagnostic["usable_field_count"], diagnostic["visibility_override_count"])
            if signature != previous:
                logger.info("【%s】银行卡表单阶段=%s，字段候选=%s，可用字段=%s，布局兼容容器=%s；仅只读等待，不重付",
                            tag, diagnostic["state"], diagnostic["field_count"], diagnostic["usable_field_count"],
                            diagnostic["visibility_override_count"])
                previous = signature
            if diagnostic["state"] == "ready":
                return ET.fromstring(source)
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
        self._ios_save_bank_form_diagnostic()
        raise TimeoutError(f"{tag}: 信用卡表单加载或结构核验超时（{wait_seconds}秒），停止，不跳过或重复付款")

    def _ios_wait_bank_field_focus(self, tag, labels, anchor, xpath, element_id, wait_seconds=15,
                                   *, completed_roles=()):
        """聚焦后有界只读等待完整校验及两次稳定结构/身份；不重点击或输入。"""
        from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

        deadline = time.monotonic() + wait_seconds
        previous = None
        stable = 0
        foreground_reads = 0
        self._bank_focus_source = ""
        state = self._bank_focus_state = {"reason": "focus_pending", "reads": 0, "stable_reads": 0}
        while time.monotonic() < deadline:
            state["reads"] += 1
            state["reason"] = "source_read"
            self._bank_focus_source = self._ios_get_source_xml()
            root = ET.fromstring(self._bank_focus_source)
            state["reason"] = "anchor_validation"
            try:
                node = anchored_bank_field(root, labels, anchor, completed_roles=completed_roles)
            except BankFieldForegroundPendingError as exc:
                # 系统浮层（通知横幅等）临时劫持 WDA 树；只读重试有限次，恢复即继续。
                foreground_reads += 1
                state.update(reason=exc.reason, last_pending_reason=exc.reason,
                             foreground_reads=foreground_reads, stable_reads=0)
                if foreground_reads > BANK_FOREGROUND_PENDING_MAX_READS:
                    state["reason"] = "foreground_changed"
                    logger.warning("【%s】银行卡字段前台身份连续%s次未恢复，停止，不重点击或输入", tag,
                                   foreground_reads - 1)
                    raise BankFieldVerificationError("foreground_changed") from None
                previous, stable = None, 0
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                continue
            except (BankFieldLabelPendingError, BankFieldAvailabilityPendingError) as exc:
                state.update(reason=exc.reason, last_pending_reason=exc.reason, stable_reads=0)
                previous, stable = None, 0
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                continue
            except BankFieldVerificationError as exc:
                # 树内未找到乘客 App 节点：按系统真实前台 App 复核一次，
                # 确认仅是 WDA 树被系统浮层劫持（乘客 App 仍在前台）后才允许等待恢复。
                if exc.reason == "foreground_changed" and self._ios_active_bundle() == PASSENGER_BUNDLE_ID:
                    foreground_reads += 1
                    state.update(reason=exc.reason, last_pending_reason=exc.reason,
                                 foreground_reads=foreground_reads, stable_reads=0)
                    if foreground_reads > BANK_FOREGROUND_PENDING_MAX_READS:
                        state["reason"] = "foreground_changed"
                        logger.warning("【%s】银行卡字段前台身份连续%s次未恢复，停止，不重点击或输入", tag,
                                       foreground_reads - 1)
                        raise BankFieldVerificationError("foreground_changed") from None
                    previous, stable = None, 0
                    time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                    continue
                state.update(reason=exc.reason, stable_reads=0)
                # 调用方保存脱敏 bank_form_diagnostic；不将已填卡号的原始 XML 落盘。
                raise
            live_xpath = payment_node_xpath(root, node)
            if (re.sub(r"/XCUIElementType(?:TextField|SecureTextField)\[\d+\]", "/XCUIElementTypeTextField",
                       re.sub(r"/XCUIElementTypeOther\[\d+\](?=/)", "/XCUIElementTypeOther",
                       bank_window_path_key(live_xpath)))
                    != re.sub(r"/XCUIElementType(?:TextField|SecureTextField)\[\d+\]", "/XCUIElementTypeTextField",
                       re.sub(r"/XCUIElementTypeOther\[\d+\](?=/)", "/XCUIElementTypeOther",
                       bank_window_path_key(xpath)))):
                state["reason"] = "focused_field_path_changed"
                raise BankFieldVerificationError(state["reason"])
            state["reason"] = "live_element_lookup"
            controls = self.client(xpath=live_xpath).find_elements()
            if len(controls) == 0:
                relaxed_xpath = re.sub(r"/XCUIElementTypeOther\[\d+\]", "/XCUIElementTypeOther", live_xpath)
                if relaxed_xpath != live_xpath:
                    controls = self.client(xpath=relaxed_xpath).find_elements()
            if len(controls) != 1 or not controls[0].id:
                state["reason"] = "live_element_identity_changed"
                raise BankFieldVerificationError(state["reason"])
            if element_id and controls[0].id != element_id:
                state["reason"] = "live_element_id_refreshed"
                state["new_id"] = controls[0].id
                logger.info("【%s】银行卡聚焦后元素id刷新（xpath不变），使用新id继续", tag)
            state["reason"] = "live_element_availability"
            if not controls[0].displayed or not controls[0].enabled:
                state["reason"] = "live_element_unavailable"
                raise BankFieldVerificationError(state["reason"])
            signature = (controls[0].id, live_xpath, tuple((field.tag, payment_node_bounds(field)) for field in root.iter()
                                           if field.tag in ("XCUIElementTypeTextField", "XCUIElementTypeSecureTextField")),
                         tuple(payment_node_bounds(kb) for kb in root.iter("XCUIElementTypeKeyboard")
                               if kb.get("visible") == "true"))
            stable = stable + 1 if signature == previous else 1
            previous = signature
            state.update(reason="focus_stabilizing", stable_reads=stable)
            if stable >= 2 and time.monotonic() < deadline:
                state["reason"] = "focus_confirmed"
                logger.info("【%s】银行卡聚焦结构及当前控件身份已连续两次只读核验，不重复点击字段", tag)
                return controls[0]
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
        if state.get("last_pending_reason"):
            logger.warning("【%s】银行卡字段等待只读恢复超时（最后待恢复原因=%s），不重复点击或输入", tag,
                           state["last_pending_reason"])
        state["reason"] = "focus_stability_timeout"
        raise BankFieldVerificationError(state["reason"])

    def _ios_save_bank_form_diagnostic(self):
        diagnostic = getattr(self, "_bank_form_diagnostic", None)
        if not isinstance(diagnostic, dict):
            return
        try:
            directory = Path(REPORT_DIR) / "diagnostics"
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"{time.time_ns()}_bank_form.json"
            target.write_text(json.dumps(diagnostic, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.warning("银行卡脱敏结构诊断已保存：%s（不含卡片、账户及支付内容）", target)
        except Exception as exc:
            logger.warning("银行卡脱敏诊断保存失败（%s），保留原表单超时", type(exc).__name__)

    def _ios_pay(self, tag, payment, *, stage="postpaid"):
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
        self.retry_safe = False
        if stage == "postpaid":
            self._ios_select_postpaid_channel(tag, payment)
        if payment == "bankcard":
            submitted = self._ios_fill_bank_card_form(tag)
            if stage == "submitted":
                return submitted
            if not submitted:
                raise RuntimeError(f"{tag}: 银行卡表单未提交，停止流程，不记录支付成功")
            logger.info(f"【{tag}】银行卡及3DS步骤已提交，最终到账待司机同订单核验")
            self._ios_back_to_home(tag)
        elif stage == "submitted":
            self._ios_complete_alipay_payment(tag, return_home=False)
        else:
            self._ios_complete_alipay_payment(tag)
        return True

    def _ios_wait_postpaid_control(self, tag, label, *, confirm=False):
        """15秒内只读等待真实可用控件，不把瞬时缺失当失败或用其他渠道代替。"""
        from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

        monitor = self._ios_ensure_monitor()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            page = monitor.inspect(timeout=max(0.1, deadline - time.monotonic()))
            if page.root.get("bundleId") != PASSENGER_BUNDLE_ID:
                monitor.capture("postpaid_not_foreground")
                raise RuntimeError(f"{tag}: 后付费用页不在乘客前台，未发起付款")
            if page.has("支付失敗", "支付失败", "付款失敗", "付款失败", "訂單已取消", "订单已取消"):
                monitor.capture("postpaid_failed_or_cancelled")
                raise RuntimeError(f"{tag}: 当前订单支付失败或取消，停止付款")
            nodes = []
            visible, parents = payment_native_nodes(page.root, (PASSENGER_BUNDLE_ID,))
            if page.has("行程結束", "行程结束"):
                for node in visible:
                    values = [node.get(key, "").strip() for key in ("label", "name")]
                    if confirm:
                        matched = node.tag == "XCUIElementTypeButton" and any(
                            re.fullmatch(r"(?:確認支付|确认支付)(?:\s*\d+(?:\.\d+)?\s*HKD)?", value)
                            for value in values)
                    else:
                        matched = node.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeButton") and label in values
                    if matched:
                        nodes.append(node)
            if len(nodes) > 1:
                monitor.capture("postpaid_control_ambiguous")
                raise RuntimeError(f"{tag}: {label}支付控件不唯一，不选择首个")
            if len(nodes) == 1 and payment_node_available(nodes[0], parents):
                return payment_node_xpath(page.root, nodes[0])
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
        monitor.capture("postpaid_control_timeout")
        raise RuntimeError(f"{tag}: 未找到{label}支付选项或唯一可用控件，禁止选择其他方式或坐标代替")

    def _ios_postpaid_guard(self, tag, root=None):
        driver = getattr(self, "driver_ui", None)
        bound = getattr(driver, "bound_order_no", None)
        if (not isinstance(bound, str) or not bound.strip() or getattr(driver, "order_no", None) != bound
                or getattr(driver, "awaiting_new_order", True) is not False
                or getattr(driver, "backend", None) != "api"):
            raise RuntimeError(f"{tag}: 未绑定同单API证据，停止，不付款")
        for name in ("passenger_order_no", "_postpaid_bound_order"):
            value = getattr(self, name, None)
            if value is not None and value != bound:
                raise RuntimeError(f"{tag}: 乘客、编排与司机绑定订单不一致，不付款")
        status = driver.query_bound_order_status()
        if (not isinstance(status, dict) or status.get("order_no") != bound
                or status.get("source") != "/driverApi/order/tripDetail"
                or type(status.get("order_status")) is not int or status["order_status"] != 8
                or type(status.get("pay_status")) is not int or status["pay_status"] != 0
                or status.get("resolution") != "unresolved"):
            raise RuntimeError(f"{tag}: API未确认本单结束且待支付，不付款")
        bill = getattr(driver, "submitted_bill", None)
        bill_amount = None
        if isinstance(bill, dict):
            if bill.get("order_no") != bound:
                raise RuntimeError(f"{tag}: 已提交账单不是绑定单，不付款")
            bill_amount = bill.get("amount")
        current = root if root is not None else ET.fromstring(self._ios_get_source_xml())
        evidence = postpaid_native_evidence(current, bound, bill_amount)
        if driver.bound_order_no != bound or driver.order_no != bound or driver.awaiting_new_order:
            raise RuntimeError(f"{tag}: 支付检查期间订单绑定变化，不付款")
        previous_amount = getattr(self, "_postpaid_amount", None)
        if previous_amount is not None and previous_amount != evidence["amount"]:
            raise RuntimeError(f"{tag}: 已确认的本单页面费用发生变化，不付款")
        self.passenger_order_no = self._postpaid_bound_order = bound
        self._postpaid_amount = evidence["amount"]
        return evidence

    def _ios_select_postpaid_channel(self, tag, payment):
        """费用、API同单、渠道回读及按钮实时复核全部通过后，只提交一次。"""
        if payment not in ("bankcard", "alipay"):
            raise ValueError("后付渠道不允许替代")
        if getattr(self, "_postpaid_confirm_attempted", False) is True:
            raise RuntimeError(f"{tag}: 本单确认支付已尝试，只允许查询，不重复付款")
        self._ios_wait_postpaid_control(tag, "確認支付", confirm=True)
        self._ios_postpaid_guard(tag)
        label = "信用卡或扣帳卡" if payment == "bankcard" else "Alipay HK"
        self._ios_wait_postpaid_control(tag, label)
        root = ET.fromstring(self._ios_get_source_xml())
        if isinstance(getattr(self, "_existing_order_profile", None), tuple):
            from ui_framework.JRYG_existing_order import validate_recovery_payment_context

            validate_recovery_payment_context(self, root, payment)
        channel, selected = postpaid_channel_state(root, label)
        if not selected:
            if getattr(self, "_postpaid_channel_attempted", False) is True:
                raise RuntimeError(f"{tag}: 渠道选择已尝试，不重复选择")
            elements = self.client(xpath=payment_node_xpath(root, channel)).find_elements()
            if len(elements) != 1 or not elements[0].displayed or not elements[0].enabled:
                raise RuntimeError(f"{tag}: 实时渠道控件不唯一或不可用")
            self._postpaid_channel_attempted = True
            try:
                elements[0].tap()
            except Exception:
                self._postpaid_confirm_attempted = True
                raise RuntimeError(f"{tag}: 渠道选择响应未知，停止，不重复选择或付款") from None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            root = ET.fromstring(self._ios_get_source_xml())
            _, selected = postpaid_channel_state(root, label)
            if selected:
                break
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
        else:
            raise TimeoutError(f"{tag}: 渠道选中状态未确认，不付款")
        self._ios_wait_postpaid_control(tag, "確認支付", confirm=True)
        evidence = self._ios_postpaid_guard(tag)
        root = ET.fromstring(self._ios_get_source_xml())
        fresh = postpaid_native_evidence(root, evidence["order_no"], evidence["amount"])
        _, selected = postpaid_channel_state(root, label)
        if not selected:
            raise RuntimeError(f"{tag}: 提交前渠道选中状态变化、不可用或不唯一，不付款")
        elements = self.client(xpath=payment_node_xpath(root, fresh["button"])).find_elements()
        if len(elements) != 1 or not elements[0].displayed or not elements[0].enabled:
            raise RuntimeError(f"{tag}: 确认支付按钮实时核验失败，不付款")
        if isinstance(getattr(self, "_existing_order_profile", None), tuple):
            # 旧单需在实时查找控件后再次验证身份，不能对换单后的同布局按钮付款。
            verified = ET.fromstring(self._ios_get_source_xml())
            latest = self._ios_postpaid_guard(tag, root=verified)
            validate_recovery_payment_context(self, verified, payment, require_selected=True)
            _, still_selected = postpaid_channel_state(verified, label)
            if (not still_selected
                    or payment_node_bounds(latest["button"]) != payment_node_bounds(fresh["button"])):
                raise RuntimeError(f"{tag}: 旧单提交前页面或渠道变化，不付款")
            current = self.client(xpath=payment_node_xpath(verified, latest["button"])).find_elements()
            previous_id = getattr(elements[0], "id", None)
            if (len(current) != 1 or not current[0].displayed or not current[0].enabled
                    or not isinstance(previous_id, str) or not previous_id
                    or current[0].id != previous_id):
                raise RuntimeError(f"{tag}: 旧单确认支付实时控件身份变化，不付款")
            elements = current
        self._postpaid_confirm_attempted = True
        try:
            elements[0].tap()
        except Exception:
            raise RuntimeError(f"{tag}: 确认支付点击响应未知，只允许查询，不重复付款") from None
        time.sleep(5)

    def _ios_payment_page(self):
        """单次取树；只返回支付分类，不把读取失败当页面已就绪。"""
        try:
            source = self._ios_get_source_xml()
            page = classify_payment_page(source)
            page["source"] = source
        except DeviceUnlockError:
            raise
        except Exception:
            page = classify_payment_page("")
        candidate = page["channel_success"] or page["state"] == "success"
        if candidate:
            self._alipay_success_candidate = True
            if page["state"] == "success":
                page["state"] = "pending_success"
        page["success_candidate"] = bool(candidate)
        page["channel_success"] = False  # XML标题/文字不含完整同单金额证据，不接受视觉成功。
        page["result_diagnostic"].update(state=page["state"], channel_success=False,
                                         success_candidate=bool(candidate))
        self.payment_ui_phase = page["state"]
        self._alipay_pay_now_diagnostic = page["pay_diagnostic"]
        self._alipay_result_diagnostic = page["result_diagnostic"]
        if page["state"] in ("failed", "cancelled"):
            self._alipay_result_failed = True
        self._ios_observe_url_alert(page)
        alert_state = getattr(self, "_alipay_url_alert_state", None)
        if isinstance(alert_state, dict):
            page["pay_diagnostic"]["url_alert"] = {key: alert_state[key] for key in ("count", "status", "uncertain")}
            page["pay_diagnostic"]["url_alert"]["close_pending"] = getattr(self, "_alipay_url_alert_attempted", False) is True
        return page

    def _ios_save_pay_now_diagnostic(self):
        """保存最近一次读取的脱敏候选结构，不再次取树或访问支付接口。"""
        diagnostic = getattr(self, "_alipay_pay_now_diagnostic", None)
        if not isinstance(diagnostic, dict):
            return
        try:
            directory = Path(REPORT_DIR) / "diagnostics"
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"{time.time_ns()}_alipay_pay_now"
            target.with_suffix(".json").write_text(json.dumps(diagnostic, ensure_ascii=False, indent=2), encoding="utf-8")
            root = ET.Element("PaymentPage", state=diagnostic["state"], bundle=diagnostic["bundle"],
                              candidate_count=str(diagnostic["candidate_count"]), usable_count=str(diagnostic["usable_count"]),
                              visibility_override_count=str(diagnostic.get("visibility_override_count", 0)))
            if "url_alert" in diagnostic:
                ET.SubElement(root, "URLAlertClose", **{key: str(value) for key, value in diagnostic["url_alert"].items()})
            for control in diagnostic["controls"]:
                node = ET.SubElement(root, "PayNow", **{key: str(control[key]) for key in ("type", "visible", "enabled")},
                                     bounds=str(control["bounds"]), reasons=",".join(control["reasons"]))
                for container in control.get("visibility_overrides", []):
                    ET.SubElement(node, "SafariDocumentVisibilityOverride",
                                  **{key: str(container[key]) for key in ("type", "visible", "enabled")},
                                  bounds=str(container["bounds"]))
                for ancestor in control["ancestors"]:
                    ET.SubElement(node, "Ancestor", **{key: str(ancestor[key]) for key in ("type", "visible", "enabled")},
                                  bounds=str(ancestor["bounds"]))
            target.with_suffix(".xml").write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
            logger.warning("Pay Now脱敏诊断已保存：%s（JSON/XML候选及祖先属性，不含付款内容）", target)
        except Exception as exc:
            logger.warning("Pay Now脱敏诊断保存失败（%s），保留原支付异常", type(exc).__name__)

    def _ios_save_alipay_result_diagnostic(self):
        """保存最近结果回跳结构JSON/XML；不保存支付URL、原文或账户，不再次读树。"""
        diagnostic = getattr(self, "_alipay_result_diagnostic", None)
        if not isinstance(diagnostic, dict):
            return
        try:
            directory = Path(REPORT_DIR) / "diagnostics"
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"{time.time_ns()}_alipay_result"
            target.with_suffix(".json").write_text(json.dumps(diagnostic, ensure_ascii=False, indent=2), encoding="utf-8")
            root = ET.Element("AlipayResult", **{key: str(value) for key, value in diagnostic.items() if key != "controls"})
            for control in diagnostic["controls"]:
                node = ET.SubElement(root, "Evidence", **{key: str(control[key]) for key in
                                                        ("role", "type", "visible", "enabled", "bounds", "path_clear")})
                for ancestor in control["ancestors"]:
                    ET.SubElement(node, "Ancestor", **{key: str(value) for key, value in ancestor.items()})
            target.with_suffix(".xml").write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
            logger.warning("Alipay结果回跳脱敏结构已保存：%s（不含原始支付内容）", target)
        except Exception as exc:
            logger.warning("Alipay结果回跳诊断保存失败（%s），保留原支付异常", type(exc).__name__)

    def _ios_alipay_bound_state(self):
        bound = getattr(self, "_postpaid_bound_order", None)
        if not isinstance(bound, str) or not bound:
            return None  # 预付订单尚未创建：禁止凭渠道文字生成订单成功证据。
        driver = getattr(self, "driver_ui", None)
        if (getattr(driver, "bound_order_no", None) != bound or getattr(driver, "order_no", None) != bound
                or getattr(driver, "awaiting_new_order", True) is not False
                or getattr(self, "passenger_order_no", None) != bound):
            raise RuntimeError("Alipay查询时乘客、编排及司机绑定不一致，停止")
        state = driver.query_bound_order_status()
        if (not isinstance(state, dict) or state.get("order_no") != bound
                or state.get("source") != "/driverApi/order/tripDetail"
                or type(state.get("order_status")) is not int or state["order_status"] != 8
                or type(state.get("pay_status")) is not int):
            return "unknown"
        if state["pay_status"] == 1 and state.get("resolution") == "completed_paid":
            self._alipay_bound_paid = True
            return "paid"
        return "unpaid" if state["pay_status"] == 0 else "unknown"

    def _ios_check_payment_result(self, tag, page):
        if page["state"] in ("failed", "cancelled") or getattr(self, "_alipay_result_failed", False) is True:
            self._alipay_result_failed = True
            self._ios_screenshot("alipay_payment_failed.png")
            raise RuntimeError(f"{tag}: Alipay HK支付失败或取消，停止，不重复付款")
        return (page["channel_success"] or page["state"] == "success"
                or getattr(self, "_alipay_success_candidate", False) is True)

    def _ios_wait_and_click_alipay_pay_now(self, tag, wait_seconds=90):
        """原生处理→SDK→网页→结果分支；共用预算，只点击唯一可用 Pay Now 一次。"""
        if getattr(self, "_alipay_pay_now_attempted", False) is True:
            return "submitted"  # 同一实例已尝试付款；重入只允许等待结果。
        deadline = time.monotonic() + wait_seconds
        previous = None
        while time.monotonic() < deadline:
            page = self._ios_payment_page()
            candidate = self._ios_check_payment_result(tag, page)
            order_state = self._ios_alipay_bound_state()
            if order_state == "paid":
                return "success"
            if candidate:
                return "pending_success"  # 成功候选不证明到账，但必须永久退出付款点击流程。
            diagnostic = page["pay_diagnostic"]
            signature = (page["state"], json.dumps(diagnostic, sort_keys=True))
            if signature != previous:
                reasons = sorted({reason for control in diagnostic["controls"] for reason in control["reasons"]})
                logger.info("【%s】支付阶段=%s，Pay Now候选=%s，可用控件=%s，Safari文档可见性兼容=%s，拒绝原因=%s；不重启、不刷新或重付",
                            tag, page["state"], diagnostic["candidate_count"], diagnostic["usable_count"],
                            diagnostic.get("visibility_override_count", 0), reasons)
                previous = signature
            if order_state != "unknown" and page["state"] in ("web", "sdk") and len(page["pay_nodes"]) == 1:
                try:
                    if self._ios_safari_click_by_text("Pay Now", 196, 460, exact=True, allow_fallback=False):
                        return "submitted"
                except AlipayPaymentTapUncertainError:
                    logger.warning(f"【{tag}】Pay Now响应未知，只等待结果，禁止再次点击")
                    return "submitted"
            if self._ios_is_payment_url_alert(page):
                # 只关闭已识别的Safari网址错误提示，不接受未知SDK授权或重新打开支付。
                self._ios_safari_click_by_text("好", 0, 0, exact=True, allow_fallback=False)
            # 原生遮罩、未知SDK、未知应用、空树：不猜测按钮，不自动接受SDK授权。
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        self._ios_save_pay_now_diagnostic()
        self._ios_screenshot("alipay_page_load_timeout.png")
        state = previous[0] if previous is not None else "unread"
        alert_state = getattr(self, "_alipay_url_alert_state", None)
        alert_note = (f"；网址弹窗关闭次数={alert_state['count']}，关闭状态={alert_state['status']}"
                      if isinstance(alert_state, dict) else "")
        raise PaymentSDKTransitionTimeout(
            f"{tag}: 支付网页/Pay Now控件识别及点击复核衔接超时（{wait_seconds}秒，阶段={state}{alert_note}），"
            "未发出Pay Now点击；已留存脱敏候选诊断，只回查绑定订单，不重新确认支付")

    def _ios_verify_paid_trip_from_home(self, tag, bound):
        """仅导航已完成的可见行；每次打开详情重新读编号，不用列表顺序推断身份。"""
        deadline = time.monotonic() + 45

        def snapshot():
            return _PassengerHistoryPage(classify_payment_page(self._ios_get_source_xml()).get("root"))

        def wait_for(select, reason):
            while time.monotonic() < deadline:
                page = snapshot()
                value = select(page)
                if value is not None:
                    return page, value
                time.sleep(.3)
            raise PaymentResultTimeout(f"{tag}: 行程列表核验超时（{reason}），不重付")

        def tap(select, reason):
            page, node = wait_for(select, reason)
            path = payment_node_xpath(page.root, node)
            controls = self.client(xpath=path).find_elements()
            fresh = snapshot()
            current = select(fresh)
            if (current is None or payment_node_xpath(fresh.root, current) != path
                    or payment_node_bounds(current) != payment_node_bounds(node)):
                raise PaymentResultTimeout(f"{tag}: 行程导航目标变化（{reason}），不点击")
            live = self.client(xpath=path).find_elements()
            if (len(controls) != 1 or len(live) != 1 or not controls[0].id or controls[0].id != live[0].id
                    or not live[0].displayed or not live[0].enabled):
                raise PaymentResultTimeout(f"{tag}: 行程导航控件不可确认（{reason}），不点击")
            live[0].tap()  # 只点允许的导航控件；未知响应不重放。

        tab = lambda p, *names: p.unique(p.matches("StaticText", *names) or p.matches("Button", *names))
        tap(lambda p: tab(p, "我的", "我的，標籤頁") if p.home() else None, "首页→我的")
        tap(lambda p: p.unique(p.matches("StaticText", "我的行程") or p.matches("Button", "我的行程"), table_alias=True)
            if not p.bars and not p.home() else None, "我的→我的行程")
        listing, rows = wait_for(lambda p: p.completed_rows() or None, "已完成列表行")
        for index in range(min(len(rows), 8)):
            def row_at(p):
                candidates = p.completed_rows()
                return candidates[index] if index < len(candidates) else None

            tap(row_at, "已完成行→详情")
            _, order = wait_for(lambda p: p.ended_order(), "详情结束状态及唯一编号")
            matched = order == bound
            if matched and self._ios_alipay_bound_state() != "paid":
                raise PaymentResultTimeout(f"{tag}: 行程已结束但同单到账未确认，不重付")
            tap(lambda p: p.unique(p.matches("Image", "slm_icon_navi_arrow_left", "navi_arrow_left")
                                   or p.matches("Button", "slm_icon_navi_arrow_left", "navi_arrow_left"))
                if p.ended_order() == order else None, "详情→列表")
            if matched:
                tap(lambda p: p.unique([n for n in p.matches("Button", "slm base back arrow") if n in p.bars[0].iter()])
                    if len(p.bars) == 1 else None, "列表→我的")
                tap(lambda p: tab(p, "首頁", "主頁", "首页") if not p.bars and p.matches("StaticText", "我的行程") else None,
                    "我的→首页")
                wait_for(lambda p: True if p.home() else None, "返回首页")
                logger.info("【%s】支付后自然返回首页，已从我的行程核对已完成行、详情编号 %s 和同单到账", tag, bound)
                return
        raise PaymentResultTimeout(f"{tag}: 可见已完成行中未找到绑定订单，不重付")

    def _ios_complete_alipay_payment(self, tag, *, return_home=True):
        """单次付款→受限回跳→原生订单页，或自然首页后以我的行程核验同单。"""
        from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

        phase = self._ios_wait_and_click_alipay_pay_now(tag)
        result_deadline = time.monotonic() + 45
        return_deadline = None
        previous_result = None
        while True:
            page = self._ios_payment_page()
            self._ios_check_payment_result(tag, page)
            diagnostic = page["result_diagnostic"]
            signature = json.dumps(diagnostic, sort_keys=True)
            if signature != previous_result:
                logger.info("【%s】支付结果阶段=%s，渠道证据=%s，目标回跳控件=%s，指定结果host=%s，"
                            "结果文档只读兼容=%s，原生回跳遮罩只读兼容=%s，乘客订单页=%s",
                            tag, page["state"], page["channel_success"], diagnostic["return_control_count"],
                            diagnostic["known_result_host"], diagnostic["result_document_compatibility"],
                            diagnostic["result_overlay_compatibility"], page["app_order_ready"])
                previous_result = signature
            order_state = self._ios_alipay_bound_state()
            channel_success = (phase in ("success", "pending_success") or order_state == "paid"
                               or getattr(self, "_alipay_success_candidate", False) is True
                               or getattr(self, "_alipay_channel_success", False) is True)
            if channel_success and return_deadline is None:
                return_deadline = time.monotonic() + 30
                logger.info(f"【{tag}】已有渠道成功候选或同单到账证据，仅查询及受限回跳；最终仍须完整同单凭据")
            deadline = return_deadline if channel_success else result_deadline
            if channel_success and page["app_order_ready"]:
                self.payment_ui_phase = "app_returned"
                logger.info(f"【{tag}】已确认自然返回乘客原生订单页，最终到账仍待绑定订单核验")
                if return_home:
                    self._ios_back_to_home(tag)
                return
            bound = getattr(self, "_postpaid_bound_order", None)
            if (isinstance(bound, str) and bound and order_state == "paid" and page["state"] == "unknown"
                    and page.get("bundle") == PASSENGER_BUNDLE_ID and _PassengerHistoryPage(page.get("root")).home()):
                self._ios_verify_paid_trip_from_home(tag, bound)
                self.payment_ui_phase = "app_returned_via_history"
                return
            if time.monotonic() >= deadline:
                break
            open_label = page["return_open_label"]
            if (open_label and getattr(self, "_alipay_return_open_attempted", False) is not True
                    and (channel_success or getattr(self, "_alipay_pay_now_attempted", False) is True)):
                # 不需要state=success才能处理已知回跳弹框；点击也不产生成功证据。
                self._ios_safari_click_by_text(open_label, 0, 0, exact=True, allow_fallback=False)
            elif (channel_success and page["state"] in ("web", "success", "pending_success")
                  and getattr(self, "_alipay_merchant_return_attempted", False) is not True
                  and any(payment_label_matches(node, "Return to Merchant") for node in page["return_action_nodes"])):
                self._ios_safari_click_by_text("Return to Merchant", 0, 0, exact=True, allow_fallback=False)
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        self._ios_save_alipay_result_diagnostic()
        self._ios_screenshot("alipay_payment_unconfirmed.png")
        if channel_success:
            raise PaymentResultTimeout(f"{tag}: 渠道成功但乘客App订单页回跳未确认，只回查绑定订单，不拉起App冒充回跳或重付")
        raise PaymentResultTimeout(f"{tag}: 付款已尝试但结果未确认，只回查绑定订单，不重付或冒充成功")

    def _ios_wait_and_close_safari_alert(self, tag, wait_seconds=12):
        """清理已识别的Safari网址错误；已知SDK/网页连续3秒无弹窗才返回。

        按调用方预算等待，默认12秒；原生处理中、未知页面和读树失败不算就绪。
        不自动接受未知SDK授权，不盲点付款；返回值仅表示是否关闭过网址弹窗。
        该辅助方法不证明已进入支付网页，更不证明订单到账。
        """
        deadline = time.monotonic() + wait_seconds
        clear_since = None
        closed = False
        next_log = time.monotonic() + 10
        while time.monotonic() < deadline:
            page = self._ios_payment_page()
            self._ios_check_payment_result(tag, page)
            if self._ios_is_payment_url_alert(page):
                clear_since = None
                if self._ios_safari_click_by_text("好", 338, 440, exact=True, allow_fallback=False):
                    logger.info(f"【{tag}】已动态点击已识别的Safari网址错误弹窗'好'")
                    closed = True
            elif page["state"] in ("web", "sdk", "success"):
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
        raise PaymentSDKTransitionTimeout(f"{tag}: 页面读取或网址弹窗清理未就绪，未证明进入Safari支付网页，不重付")

    @staticmethod
    def _ios_url_alert_control(page):
        if page["bundle"] != "com.apple.mobilesafari" or page["state"] != "dialog":
            return None
        root = page.get("root")
        if root is None:
            return None
        parents = {child: parent for parent in root.iter() for child in parent}
        dialogs = []
        for node in root.iter():
            native_dialog = node.tag == "XCUIElementTypeOther" and node.get("name") == "SFDialogView"
            if node.tag != "XCUIElementTypeAlert" and not native_dialog:
                continue
            if not payment_node_available(node, parents):
                continue
            ancestor = parents.get(node)
            while ancestor is not None and ancestor.tag != "XCUIElementTypeWebView":
                ancestor = parents.get(ancestor)
            if ancestor is None or native_dialog:
                dialogs.append(node)
        dialogs = [node for node in dialogs if not any(node in list(other.iter())[1:]
                                                       for other in dialogs if other is not node)]
        if len(dialogs) != 1:
            return None
        dialog = dialogs[0]

        def native_available(node):
            if not payment_node_available(node, parents):
                return False
            ancestor = parents.get(node)
            while ancestor is not None and ancestor is not dialog:
                if ancestor.tag == "XCUIElementTypeWebView":
                    return False
                ancestor = parents.get(ancestor)
            return ancestor is dialog

        texts = tuple(sorted({node.get(key, "").strip() for node in dialog.iter()
                              if node.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeTextView")
                              and native_available(node)
                              for key in ("label", "name", "value") if node.get(key)}))
        if not any(any(word in text for word in ("网址无效", "網址無效", "地址無效")) for text in texts):
            return None
        buttons = [node for node in dialog.iter() if node.tag == "XCUIElementTypeButton"
                   and payment_label_matches(node, "好")]
        if len(buttons) != 1 or not native_available(buttons[0]):
            return None
        bounds = payment_node_bounds(buttons[0])
        if bounds is None:
            return None
        if dialog.tag == "XCUIElementTypeOther":
            dialog_bounds = payment_node_bounds(dialog)
            if dialog_bounds is None:
                return None
            x, y, width, height = bounds
            dx, dy, dw, dh = dialog_bounds
            if x < dx or y < dy or x + width > dx + dw or y + height > dy + dh:
                return None
        return buttons[0], (page["bundle"], texts, bounds)

    @classmethod
    def _ios_is_payment_url_alert(cls, page):
        return cls._ios_url_alert_control(page) is not None

    def _ios_observe_url_alert(self, page):
        state = getattr(self, "_alipay_url_alert_state", None)
        if not isinstance(state, dict):
            return
        clear = (page["bundle"] == "com.apple.mobilesafari" and page["state"] in ("web", "sdk", "pending_success")
                 and not page["alert_nodes"])
        if not clear:
            state["clear_since"] = None
            state["clear_reads"] = 0
            if self._ios_url_alert_control(page) is None:
                state["gap_invalidated"] = True
        elif getattr(self, "_alipay_url_alert_attempted", False) is True and not state["uncertain"]:
            now = time.monotonic()
            if state["clear_since"] is None:
                state["clear_since"] = now
            state["clear_reads"] += 1
            if state["clear_reads"] >= 2 and now - state["clear_since"] >= 1:
                self._alipay_url_alert_attempted = False
                state.update(status="closed_confirmed", gap_invalidated=False, last_control=None,
                             last_control_id=None)
                logger.info("Safari网址弹窗已连续只读确认消失；仅重新出现的已知原生弹窗可再次单次关闭")

    def _ios_close_payment_url_alert(self):
        page = self._ios_payment_page()
        if (getattr(self, "_alipay_success_candidate", False) is True
                or getattr(self, "_alipay_result_failed", False) is True):
            return False
        evidence = self._ios_url_alert_control(page)
        if evidence is None:
            return False
        state = getattr(self, "_alipay_url_alert_state", None)
        if not isinstance(state, dict):
            state = self._alipay_url_alert_state = {"count": 0, "uncertain": False, "status": "ready",
                                                   "clear_since": None, "clear_reads": 0,
                                                   "gap_invalidated": False, "last_control": None,
                                                   "last_control_id": None}
        if state["uncertain"] or state["count"] >= 2:
            return False
        pending = getattr(self, "_alipay_url_alert_attempted", False) is True
        previous_control = state.get("last_control") if pending else None
        if pending and (state.get("gap_invalidated", True) or previous_control is None):
            return False
        node, signature = evidence
        xpath = payment_node_xpath(page["root"], node)
        controls = self.client(xpath=xpath).find_elements()
        if pending:
            if len(controls) != 1 or not controls[0].id or controls[0].id == state.get("last_control_id"):
                return False
            try:
                if previous_control.displayed is not False:
                    return False
            except WDAStaleElementReferenceError:
                pass
            except DeviceUnlockError:
                raise
            except Exception:
                return False
        fresh = self._ios_payment_page()
        live = self._ios_url_alert_control(fresh)
        if live is None or live[1] != signature or getattr(self, "_alipay_success_candidate", False) is True:
            return False
        refreshed = self.client(xpath=payment_node_xpath(fresh["root"], live[0])).find_elements()
        if (len(controls) != 1 or len(refreshed) != 1 or not controls[0].id
                or controls[0].id != refreshed[0].id or not controls[0].displayed or not controls[0].enabled
                or not refreshed[0].displayed or not refreshed[0].enabled):
            return False
        if pending:
            if state.get("gap_invalidated", True) or refreshed[0].id == state.get("last_control_id"):
                return False
            try:
                if previous_control.displayed is not False:
                    return False
            except WDAStaleElementReferenceError:
                pass
            except DeviceUnlockError:
                raise
            except Exception:
                return False
            logger.info("上一Safari弹窗按钮已两次确认不可见或已失效，新弹窗按钮身份稳定；允许关闭第二个已知网址弹窗")
        self._alipay_url_alert_attempted = True
        self.retry_safe = False
        state.update(count=state["count"] + 1, status="awaiting_clear", clear_since=None, clear_reads=0,
                     gap_invalidated=False, last_control=refreshed[0], last_control_id=refreshed[0].id)
        try:
            refreshed[0].tap()
        except DeviceUnlockError:
            state.update(uncertain=True, status="close_response_unknown")
            raise
        except Exception as exc:
            state.update(uncertain=True, status="close_response_unknown")
            logger.warning("Safari网址弹窗关闭响应未知（%s），保留标记，不再次关闭或付款", type(exc).__name__)
            return False
        logger.info("已向实时唯一Safari原生'好'按钮发出单次关闭请求，等待只读确认弹窗消失")
        return True

    def _ios_safari_click_by_text(self, text_kw, fallback_x, fallback_y, exact=False, allow_fallback=True):
        """复核页面及唯一可用节点后动态点击；保留旧参数但所有支付动作禁用坐标兜底。"""
        if text_kw == "好":
            return self._ios_close_payment_url_alert()
        attempt_flag = {"Pay Now": "_alipay_pay_now_attempted", "打開": "_alipay_return_open_attempted",
                        "打开": "_alipay_return_open_attempted", "Open": "_alipay_return_open_attempted",
                        "Return to Merchant": "_alipay_merchant_return_attempted"}.get(text_kw)
        if attempt_flag and getattr(self, attempt_flag, False) is True:
            return False
        page = self._ios_payment_page()  # 点击前重新确认，避免读取之后出现遮罩。
        if text_kw == "Pay Now":
            if page["state"] in ("failed", "cancelled") or getattr(self, "_alipay_result_failed", False) is True:
                self._alipay_result_failed = True
                self._ios_screenshot("alipay_payment_failed.png")
                return False
            if self._ios_check_payment_result("Pay Now", page):
                return False
            alert_state = getattr(self, "_alipay_url_alert_state", None)
            if (getattr(self, "_alipay_url_alert_attempted", False) is True
                    or (isinstance(alert_state, dict) and alert_state["uncertain"])):
                return False
            order_state = self._ios_alipay_bound_state()
            if order_state in ("paid", "unknown"):
                return False
            if order_state == "unpaid":
                root = ET.fromstring(page["source"])
                try:
                    alipay_bound_document(root, self._postpaid_bound_order, self._postpaid_amount)
                except RuntimeError:
                    # iOS 27.x Safari 页面可能加载延迟，等待后重试一次
                    time.sleep(3)
                    page = self._ios_payment_page()
                    root = ET.fromstring(page["source"])
                    alipay_bound_document(root, self._postpaid_bound_order, self._postpaid_amount)
            nodes = page["pay_nodes"] if page["state"] in ("web", "sdk") else []
        elif text_kw in ("打開", "打开", "Open"):
            nodes = page["return_nodes"] if page["return_open_label"] == text_kw else []
        elif text_kw == "Return to Merchant":
            nodes = page["return_action_nodes"] if (page["state"] in ("web", "success", "pending_success")
                    and page["bundle"] == "com.apple.mobilesafari"
                    and (getattr(self, "_alipay_success_candidate", False) is True
                         or getattr(self, "_alipay_channel_success", False) is True)) else []
        else:
            return False
        candidates = [node for node in nodes
                      if node.tag in PAYMENT_CONTROL_TYPES
                      and node.get("visible") == "true" and node.get("enabled") == "true"
                      and (payment_label_matches(node, "Pay Now") if text_kw == "Pay Now" else
                           any((value == text_kw if exact else text_kw in value)
                               for value in (node.get("label", ""), node.get("name", ""))))]
        if text_kw == "Return to Merchant":
            candidates = [node for node in candidates if payment_label_matches(node, text_kw)]
            parents = {child: parent for parent in nodes for child in parent}
            candidates = unique_payment_controls(candidates, parents)
        if len(candidates) != 1:
            return False
        node = candidates[0]
        bounds = payment_node_bounds(node)
        if bounds is None:
            return False
        x, y, width, height = bounds
        live_element = None
        if text_kw == "Pay Now" and isinstance(getattr(self, "_postpaid_bound_order", None), str):
            fresh = self._ios_payment_page()
            if self._ios_check_payment_result("Pay Now", fresh) or fresh["bundle"] != page["bundle"]:
                return False
            candidates = fresh["pay_nodes"]
            if len(candidates) != 1 or payment_node_bounds(candidates[0]) != bounds:
                raise RuntimeError("Pay Now实时页面按钮或位置变化，不点击")
            root = fresh["root"]
            try:
                alipay_bound_document(root, self._postpaid_bound_order, self._postpaid_amount)
            except RuntimeError:
                # iOS 27.x Safari 页面可能加载延迟，等待后重试一次
                time.sleep(3)
                fresh = self._ios_payment_page()
                if self._ios_check_payment_result("Pay Now", fresh) or fresh["bundle"] != page["bundle"]:
                    return False
                root = fresh["root"]
                candidates = fresh["pay_nodes"]
                if len(candidates) != 1 or payment_node_bounds(candidates[0]) != bounds:
                    raise RuntimeError("Pay Now加载后按钮或位置变化，不点击")
                alipay_bound_document(root, self._postpaid_bound_order, self._postpaid_amount)
            xpath = payment_node_xpath(root, candidates[0])
            controls = self.client(xpath=xpath).find_elements()
            if len(controls) != 1 or not controls[0].displayed or not controls[0].enabled:
                raise RuntimeError("Pay Now实时原生按钮缺失、不唯一或不可用，不点击")
            live_element = controls[0]
        if attempt_flag:
            setattr(self, attempt_flag, True)  # 付款和回跳各自发出前加锁，丢响应也不重放。
            self.retry_safe = False
        try:
            if live_element is not None:
                live_element.tap()
            else:
                self.client.click(int(x + width / 2), int(y + height / 2))
        except DeviceUnlockError:
            raise
        except Exception as exc:
            if text_kw == "Pay Now":
                raise AlipayPaymentTapUncertainError("Pay Now点击已发出，禁止重复提交") from exc
            logger.warning("支付返回/网址弹窗点击响应未知（%s），不用坐标兜底", type(exc).__name__)
            return False
        logger.info("支付页面唯一可用控件'%s'已动态点击", text_kw)
        return True

    def _ios_payment_return_dialog(self, tag):
        """只接受明确指向阳光出行的原生Safari弹窗；同一真实按钮单次操作。"""
        source = self._ios_get_source_xml()
        page = classify_payment_page(source)
        if page["state"] != "dialog":
            return False
        if len(page["return_nodes"]) != 1:
            raise RuntimeError(f"{tag}: 回跳弹窗应用标题或唯一按钮未确认，不返回")
        if getattr(self, "_alipay_return_open_attempted", False) is True:
            raise RuntimeError(f"{tag}: 回跳已尝试，响应未确认，不重复返回")
        root = page["root"]
        node = page["return_nodes"][0]
        xpath = payment_node_xpath(root, node)
        controls = self.client(xpath=xpath).find_elements()
        fresh = classify_payment_page(self._ios_get_source_xml())
        if (len(controls) != 1 or not controls[0].displayed or not controls[0].enabled
                or fresh["bundle"] != page["bundle"] or len(fresh["return_nodes"]) != 1
                or payment_node_bounds(fresh["return_nodes"][0]) != payment_node_bounds(node)
                or fresh["return_open_label"] != page["return_open_label"]):
            raise RuntimeError(f"{tag}: 回跳目标或实时按钮变化，不返回")
        self._alipay_return_open_attempted = True
        try:
            controls[0].tap()
        except Exception:
            raise RuntimeError(f"{tag}: 回跳响应未知，停止，不重复返回") from None
        return True

    def _ios_back_to_home(self, tag):
        """优先底部 Tab 栏回首页；返回箭头作为备选。行程结束详情页直接走 Tab。

        背景：行程结束详情页点击左上角返回箭头后页面可能不变化（iOS UI 卡顿或箭头未响应），
        原逻辑因 ``texts in attempted`` 死等到 10 秒超时。改为优先使用底部 Tab 栏
        ``首頁/主頁/首页`` 直接切回首页，返回箭头仅在无 Tab 栏时作为备选。
        """
        from ui_framework.JRYG_ios_ui_elements import PASSENGER_BUNDLE_ID

        deadline = time.monotonic() + 10
        attempted = getattr(self, "_payment_navigation_attempted", None)
        if not isinstance(attempted, set):
            attempted = self._payment_navigation_attempted = set()

        home_labels = ("想去哪裡", "想去哪裏")
        tab_labels = ("首頁", "主頁", "首页")

        def snapshot():
            root = ET.fromstring(self._ios_get_source_xml())
            nodes, parents = payment_native_nodes(root, (PASSENGER_BUNDLE_ID,))
            if any(node.tag == "XCUIElementTypeWebView" for node in nodes):
                raise RuntimeError(f"{tag}: 仍在支付网页，不以返回坐标代替原生导航")
            texts = tuple(sorted({node.get(key, "") for node in nodes
                                  if node.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeButton")
                                  for key in ("label", "name") if node.get(key)}))
            home = any(payment_node_available(node, parents)
                       and node.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeButton")
                       and any(hl in node.get(key, "") for hl in home_labels
                               for key in ("label", "name")) for node in nodes)
            tab_nodes = [node for node in nodes
                         if node.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeButton")
                         and payment_node_available(node, parents)
                         and any(payment_label_matches(node, tl) for tl in tab_labels)]
            return root, nodes, parents, texts, home, tab_nodes

        while time.monotonic() < deadline:
            try:
                root, nodes, parents, texts, home, tab_nodes = snapshot()
                if home:
                    logger.info("【%s】已核验原生首页，仍非支付完成凭据", tag)
                    return True
                # 优先底部 Tab 栏回首页（行程结束详情页等任何有 Tab 栏的页面）
                if tab_nodes and texts not in attempted:
                    unique_tab = tab_nodes[0] if len(tab_nodes) == 1 else None
                    if unique_tab is None:
                        bounded = [(payment_node_bounds(n), n) for n in tab_nodes
                                   if payment_node_bounds(n) is not None]
                        if bounded:
                            unique_tab = max(bounded, key=lambda b: b[0][1] if b[0] else 0)[1]
                    if unique_tab is not None:
                        attempted.add(texts)
                        logger.info("【%s】检测到底部 Tab 栏首页标签，点击回首页", tag)
                        tab_xpath = payment_node_xpath(root, unique_tab)
                        tab_controls = self.client(xpath=tab_xpath).find_elements()
                        if (len(tab_controls) == 1 and tab_controls[0].id
                                and tab_controls[0].displayed and tab_controls[0].enabled):
                            tab_controls[0].tap()
                            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                            continue
                        logger.info("【%s】Tab 控件身份变化或不可用，转用返回箭头备选", tag)
                if texts in attempted:
                    # 同一步已点击且页面未变化：仅只读等待，不重复点击同一控件。
                    # 行程列表页等场景底部无 Tab 栏但仍有上级返回控件，可继续下一级返回。
                    if not tab_nodes and not any(payment_node_available(b, parents)
                                                for b in nodes
                                                if b.tag in ("XCUIElementTypeImage", "XCUIElementTypeButton")
                                                and b.get("name") in ("slm_icon_navi_arrow_left", "navi_arrow_left",
                                                                      "slm base back arrow")):
                        break
                    time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                    continue
                back = [node for node in nodes if node.tag in ("XCUIElementTypeImage", "XCUIElementTypeButton")
                        and node.get("name") in ("slm_icon_navi_arrow_left", "navi_arrow_left",
                                                 "slm base back arrow")]
                back = [node for node in back if payment_node_available(node, parents)]
                if not back:
                    if not tab_nodes:
                        raise RuntimeError(f"{tag}: 原生返回控件缺失或不可用，停止，不猜坐标")
                    time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                    continue
                if len(back) > 1:
                    # 多个返回控件时优先导航栏内的 back arrow（行程列表页→我的页），
                    # 详情页地图浮层的 navi_arrow_left 为次选。
                    in_bar = []
                    for node in back:
                        ancestor = parents.get(node)
                        while ancestor is not None:
                            if ancestor.tag == "XCUIElementTypeNavigationBar":
                                in_bar.append(node)
                                break
                            ancestor = parents.get(ancestor)
                    if len(in_bar) == 1:
                        back = in_bar
                    else:
                        raise RuntimeError(f"{tag}: 原生返回控件不唯一，停止，不猜坐标")
                xpath = payment_node_xpath(root, back[0])
                controls = self.client(xpath=xpath).find_elements()
                fresh, live_nodes, live_parents, live_texts, live_home, _ = snapshot()
                if live_home:
                    logger.info("【%s】点击前已自然切换到原生首页，不再读取或点击旧返回控件", tag)
                    return True
                if live_texts != texts:
                    time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                    continue
                live_back = [node for node in live_nodes if node.tag == back[0].tag
                             and node.get("name") == back[0].get("name")
                             and payment_node_available(node, live_parents)
                             and payment_node_bounds(node) == payment_node_bounds(back[0])]
                if len(live_back) != 1:
                    raise RuntimeError(f"{tag}: 导航控件位置或页面变化，停止，不重复返回")
                refreshed = self.client(xpath=payment_node_xpath(fresh, live_back[0])).find_elements()
                if (len(controls) != 1 or len(refreshed) != 1 or not controls[0].id
                        or controls[0].id != refreshed[0].id or not controls[0].displayed or not controls[0].enabled
                        or not refreshed[0].displayed or not refreshed[0].enabled):
                    raise RuntimeError(f"{tag}: 导航控件身份变化、不唯一或不可用，停止，不重复返回")
            except WDAStaleElementReferenceError:
                logger.info("【%s】返回点击前控件已失效，丢弃旧引用，仅重新读取页面并核验，不重放导航或付款", tag)
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                continue
            if time.monotonic() >= deadline:
                break
            attempted.add(texts)
            try:
                refreshed[0].tap()
            except Exception:
                raise RuntimeError(f"{tag}: 返回响应未知，保留提交标记，不重复返回") from None
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
        self._ios_screenshot("payment_back_home_unconfirmed.png")
        raise TimeoutError(f"{tag}: 导航控件或首页未确认，同一步已点击时仅只读等待，不重复导航")
