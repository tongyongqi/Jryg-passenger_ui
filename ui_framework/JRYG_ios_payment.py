"""香港iOS乘客UI共用支付：后付渠道选择、银行卡/OTP、Alipay HK及返回App。

仅操作当前WDA设备，不登录司机接口、不提交司机账单。支付步骤提交不代表
订单到账；调用方仍需核验订单支付状态。预付已打开支付页时不重复确认或返回首页。
订单用例经_ios_complete_payment委托_ios_pay，包车预付通过submitted阶段复用；
公共启动和地址设置不在支付模块内执行，避免付款阶段重新启动或重新下单。
"""

import json
import math
from pathlib import Path
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from ui_framework.JRYG_config import REPORT_DIR
from ui_framework.JRYG_logger import logger
from ui_framework.JRYG_device_guard import DeviceUnlockError


class AlipayPaymentTapUncertainError(RuntimeError):
    """付款点击已发出但响应异常，调用方只能等待结果，不能再次提交。"""


class PaymentSDKTransitionTimeout(TimeoutError):
    """原生处理/SDK/网页衔接未就绪；未证明付款完成，禁止重新提交。"""


class PaymentResultTimeout(TimeoutError):
    """付款已尝试但结果未确认；只能回查同订单，禁止重付。"""


PAYMENT_CONTROL_TYPES = ("XCUIElementTypeButton", "XCUIElementTypeStaticText", "XCUIElementTypeLink")


def payment_label_matches(node, label):
    """仅规范化空白后精确匹配，不接受金额、否定词或其他按钮文案。"""
    return any(" ".join(node.get(key, "").split()) == label for key in ("label", "name"))


def payment_node_bounds(node):
    """点击坐标只来自真实控件；拒绝缺失、非有限数及无面积边界。"""
    try:
        bounds = tuple(float(node.get(key, "")) for key in ("x", "y", "width", "height"))
    except (TypeError, ValueError):
        return None
    if (not all(math.isfinite(value) and 0 <= value < 10000 for value in bounds)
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
    if any(re.search(r"\b(?:FAILED|FAILURE|UNSUCCESSFUL)\b", text, re.I)
           or any(word in text for word in ("支付失敗", "支付失败", "付款失敗", "付款失败")) for text in texts):
        return "failed"
    if any(re.search(r"\b(?:CANCELLED|CANCELED)\b", text, re.I)
           or any(word in text for word in ("支付已取消", "付款已取消", "訂單已取消", "订单已取消")) for text in texts):
        return "cancelled"
    if (any(node.tag == "XCUIElementTypeActivityIndicator" for node in nodes)
            or any(re.search(r"\b(?:PROCESSING|PAYMENT IN PROGRESS)\b", text, re.I)
                   or any(word in text for word in ("付款中", "支付中", "正在支付", "正在付款", "處理中", "处理中",
                                                    "正在處理付款", "正在处理付款")) for text in texts)):
        return "native_processing"
    return None


def safari_result_document_evidence(app, parents, state, *, return_overlay=False):
    """已知结果页的只读证据兼容，绝不用于任何付款或回跳点击。

    只接受与可见外层WebView同矩形的一个hidden Other文档；原生地址
    必须为指定host，同文档需唯一SUCCESS/Pay to/Order Amount。仅严格
    识别的原生目标App回跳遮罩可使最多两层同矩形内层WebView标记隐藏。
    未知弹框、其他隐藏祖先、按钮残留、失败/取消/处理状态全部拒绝。
    """
    known_host = safari_known_result_host(app, parents)
    evidence = {"nodes": [], "known_host": known_host, "compatible": False, "overlay": False}
    if (not known_host or state in ("failed", "cancelled", "native_processing")
            or (state == "dialog" and not return_overlay)
            or any(payment_label_matches(node, "Pay Now") for node in app.iter())):
        return evidence  # 全页面有残留Pay Now时不兼容结果，也不清掉既有付款候选。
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
        # 结果兼容不能让残留付款页成为成功证据。
        if any(payment_label_matches(node, "Pay Now") for node in descendants):
            continue
        displayed = [node for node in descendants if node.get("visible") == "true"
                     and node.get("enabled") == "true" and result_path_clear(node)]
        labels = [node.get(key, "").strip() for node in displayed for key in ("label", "name", "value")]
        if (payment_blocking_state(labels, displayed)
                or any(node.tag == "XCUIElementTypeAlert" or node.get("name") == "SFDialogView" for node in displayed)):
            continue  # 隐藏文档内的未知遮罩同样阻断，不能因普通遍历漏掉它就记录成功。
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
    if len(documents) == 1:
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
    result.update(state="unknown", bundle=bundle)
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
    texts = list(dict.fromkeys(node.get(key, "").strip() for node in nodes
                               for key in ("label", "name", "value") if node.get(key, "").strip()))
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
    evidence_texts = {node.get(key, "").strip() for node in evidence_nodes
                      for key in ("label", "name", "value") if node.get(key, "").strip()}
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
    if document_evidence["compatible"]:
        result["channel_success"] = True  # 只读证据，不改动任何付款或回跳候选集合。
        if result["state"] in ("unknown", "web", "sdk"):
            result["state"] = "success"
    result["app_order_ready"] = passenger_order_page_ready(bundle, result["state"], raw_visible_nodes, raw_enabled_nodes)
    result["pay_diagnostic"] = payment_candidate_diagnostic(app, result, parents, visibility_overrides)
    result["result_diagnostic"] = payment_result_diagnostic(app, parents, result, document_evidence)
    return result


class HKIOSPaymentMixin:
    """由iOSBase继承，所有香港iOS用例共享同一支付入口。"""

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
            if not page.has_type("Alert") and page.has("行程結束", "行程结束"):
                for node in page.nodes:
                    if node.get("enabled") != "true":
                        continue
                    values = [node.get(key, "").strip() for key in ("label", "name")]
                    if confirm:
                        matched = node.tag == "XCUIElementTypeButton" and any(
                            re.fullmatch(r"(?:確認支付|确认支付)(?:\s*\d+(?:\.\d+)?\s*HKD)?", value)
                            for value in values)
                    else:
                        matched = node.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeButton") and label in values
                    if matched:
                        nodes.append(node)
            if len(nodes) == 1:
                node = nodes[0]
                predicates = " or ".join(f'@{key}="{node.get(key)}"' for key in ("label", "name") if node.get(key))
                return f'//{node.tag}[@visible="true" and @enabled="true" and ({predicates})]'
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
        monitor.capture("postpaid_control_timeout")
        raise RuntimeError(f"{tag}: 未找到{label}支付选项或唯一可用控件，禁止选择其他方式或坐标代替")

    def _ios_select_postpaid_channel(self, tag, payment):
        """仅用于后付费用页；渠道及确认支付各单次点击，响应异常不重复提交。"""
        label = "信用卡或扣帳卡" if payment == "bankcard" else "Alipay HK"
        option = self._ios_wait_postpaid_control(tag, label)
        self.client(xpath=option).click()
        logger.info(f"【{tag}】已选择'{label}'")
        confirm = self._ios_wait_postpaid_control(tag, "確認支付", confirm=True)
        self.client(xpath=confirm).click()
        time.sleep(5)

    def _ios_payment_page(self):
        """单次取树；只返回支付分类，不把读取失败当页面已就绪。"""
        try:
            page = classify_payment_page(self._ios_get_source_xml())
        except DeviceUnlockError:
            raise
        except Exception:
            page = classify_payment_page("")
        self.payment_ui_phase = page["state"]
        self._alipay_pay_now_diagnostic = page["pay_diagnostic"]
        self._alipay_result_diagnostic = page["result_diagnostic"]
        if page["channel_success"]:
            self._alipay_channel_success = True  # 同一付款实例已读到渠道结果，回跳后不要求保留SDK文案。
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

    def _ios_check_payment_result(self, tag, page):
        if page["state"] in ("failed", "cancelled"):
            self._ios_screenshot("alipay_payment_failed.png")
            raise RuntimeError(f"{tag}: Alipay HK支付失败或取消，停止，不重复付款")
        return page["channel_success"]

    def _ios_wait_and_click_alipay_pay_now(self, tag, wait_seconds=90):
        """原生处理→SDK→网页→结果分支；共用预算，只点击唯一可用 Pay Now 一次。"""
        if getattr(self, "_alipay_pay_now_attempted", False) is True:
            return "submitted"  # 同一实例已尝试付款；重入只允许等待结果。
        deadline = time.monotonic() + wait_seconds
        previous = None
        while time.monotonic() < deadline:
            page = self._ios_payment_page()
            if self._ios_check_payment_result(tag, page):
                return "success"  # SDK可能已直接返回结果，不再寻找或点击Pay Now。
            diagnostic = page["pay_diagnostic"]
            signature = (page["state"], json.dumps(diagnostic, sort_keys=True))
            if signature != previous:
                reasons = sorted({reason for control in diagnostic["controls"] for reason in control["reasons"]})
                logger.info("【%s】支付阶段=%s，Pay Now候选=%s，可用控件=%s，Safari文档可见性兼容=%s，拒绝原因=%s；不重启、不刷新或重付",
                            tag, page["state"], diagnostic["candidate_count"], diagnostic["usable_count"],
                            diagnostic.get("visibility_override_count", 0), reasons)
                previous = signature
            if page["state"] in ("web", "sdk") and len(page["pay_nodes"]) == 1:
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
        raise PaymentSDKTransitionTimeout(
            f"{tag}: 支付网页/Pay Now控件识别及点击复核衔接超时（{wait_seconds}秒，阶段={state}），"
            "未发出Pay Now点击；已留存脱敏候选诊断，只回查绑定订单，不重新确认支付")

    def _ios_complete_alipay_payment(self, tag, *, return_home=True):
        """单次付款→独立渠道结果→受限回跳→原生订单页；最终到账仍由同订单关卡核验。"""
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
            channel_success = phase == "success" or getattr(self, "_alipay_channel_success", False) is True
            if channel_success and return_deadline is None:
                return_deadline = time.monotonic() + 30
                logger.info(f"【{tag}】已读到渠道成功结果，等待自然回到乘客订单页；仍非订单到账证明")
            deadline = return_deadline if channel_success else result_deadline
            if channel_success and page["app_order_ready"]:
                self.payment_ui_phase = "app_returned"
                logger.info(f"【{tag}】已确认自然返回乘客原生订单页，最终到账仍待绑定订单核验")
                if return_home:
                    self._ios_back_to_home(tag)
                return
            if time.monotonic() >= deadline:
                break
            open_label = page["return_open_label"]
            if (open_label and getattr(self, "_alipay_return_open_attempted", False) is not True
                    and (channel_success or getattr(self, "_alipay_pay_now_attempted", False) is True)):
                # 不需要state=success才能处理已知回跳弹框；点击也不产生成功证据。
                self._ios_safari_click_by_text(open_label, 0, 0, exact=True, allow_fallback=False)
            elif (channel_success and page["state"] in ("web", "success")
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
    def _ios_is_payment_url_alert(page):
        return (page["bundle"] == "com.apple.mobilesafari" and page["state"] == "dialog"
                and any(any(word in text for word in ("网址无效", "網址無效", "地址無效", "打不开", "無法連接"))
                        for text in page["texts"]))

    def _ios_safari_click_by_text(self, text_kw, fallback_x, fallback_y, exact=False, allow_fallback=True):
        """复核页面及唯一可用节点后动态点击；保留旧参数但所有支付动作禁用坐标兜底。"""
        attempt_flag = {"Pay Now": "_alipay_pay_now_attempted", "打開": "_alipay_return_open_attempted",
                        "打开": "_alipay_return_open_attempted", "Open": "_alipay_return_open_attempted",
                        "Return to Merchant": "_alipay_merchant_return_attempted"}.get(text_kw)
        if attempt_flag and getattr(self, attempt_flag, False) is True:
            return False
        page = self._ios_payment_page()  # 点击前重新确认，避免读取之后出现遮罩。
        if text_kw == "Pay Now":
            nodes = page["pay_nodes"] if page["state"] in ("web", "sdk") else []
        elif text_kw == "好":
            nodes = page["alert_nodes"] if self._ios_is_payment_url_alert(page) else []
        elif text_kw in ("打開", "打开", "Open"):
            nodes = page["return_nodes"] if page["return_open_label"] == text_kw else []
        elif text_kw == "Return to Merchant":
            nodes = page["return_action_nodes"] if (page["state"] in ("web", "success")
                    and page["bundle"] == "com.apple.mobilesafari"
                    and getattr(self, "_alipay_channel_success", False) is True) else []
        else:
            return False
        allowed_types = PAYMENT_CONTROL_TYPES if text_kw != "好" else (
            "XCUIElementTypeButton", "XCUIElementTypeStaticText")
        candidates = [node for node in nodes
                      if node.tag in allowed_types
                      and node.get("visible") == "true" and node.get("enabled") == "true"
                      and (payment_label_matches(node, "Pay Now") if text_kw == "Pay Now" else
                           any((value == text_kw if exact else text_kw in value)
                               for value in (node.get("label", ""), node.get("name", ""))))]
        if text_kw == "Return to Merchant":
            candidates = [node for node in candidates if payment_label_matches(node, text_kw)]
            parents = {child: parent for parent in nodes for child in parent}
            candidates = unique_payment_controls(candidates, parents)
        elif text_kw == "好":
            candidates = [node for node in candidates
                          if not any(node is not other and node in list(other.iter())[1:] for other in candidates)]
        if len(candidates) != 1:
            return False
        node = candidates[0]
        bounds = payment_node_bounds(node)
        if bounds is None:
            return False
        x, y, width, height = bounds
        if attempt_flag:
            setattr(self, attempt_flag, True)  # 付款和回跳各自发出前加锁，丢响应也不重放。
            self.retry_safe = False
        try:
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

    def _ios_back_to_home(self, tag):
        """复用原返回首页步骤，不修改司机状态或再次提交付款。"""
        for _ in range(5):
            texts = self._ios_get_all_texts(self.client)
            if any("想去哪裡" in t or "主頁" in t for t in texts):
                logger.info(f"【{tag}】已返回首页")
                return True
            back_wda = self.client(xpath='//XCUIElementTypeImage[contains(@name,"navi_arrow_left")]')
            if back_wda.exists:
                back_wda.click()
            else:
                self.client.click(34, 82)
            time.sleep(1)
        logger.warning(f"【{tag}】未能返回首页（重试 5 次仍非首页）")
        car = getattr(self, "CAR_TYPE", "passenger")
        payment = getattr(self, "PAYMENT", "payment")
        self._ios_screenshot(f"JRYG_{car}_{payment}_back_home_fail.png")
        return False
