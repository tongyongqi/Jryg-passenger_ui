"""Alipay当前页面只读结果识别；DOM/OCR不提交付款或替代同订单到账核验。"""

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import tempfile
import time

from PIL import Image, ImageOps

from .JRYG_route_ocr import recognize_map


BROWSER_PACKAGES = frozenset((
    "com.vivo.browser", "com.android.chrome", "com.android.browser",
    "com.huawei.browser", "com.sec.android.app.sbrowser",
))
BASE_DIR = Path(__file__).resolve().parents[1]
FAILURE = re.compile(r"\b(?:FAILED|FAILURE|UNSUCCESSFUL|CANCELLED)\b", re.IGNORECASE)
SUCCESS = re.compile(r"\bSUCCESS\b", re.IGNORECASE)
FAILURE_LABELS = ("支付失敗", "支付失败", "付款失敗", "付款失败", "支付已取消")

VISIBLE_DOM_TEXT = """
const texts = [];
const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
while (walker.nextNode()) {
    const node = walker.currentNode;
    const text = node.textContent.trim();
    let element = node.parentElement;
    if (!text || !element || element.closest('script,style,noscript,template')) continue;
    let visible = true;
    for (let parent = element; parent; parent = parent.parentElement) {
        const style = getComputedStyle(parent);
        if (parent.hidden || style.display === 'none' || style.visibility !== 'visible'
            || Number(style.opacity) === 0) { visible = false; break; }
    }
    const range = document.createRange();
    range.selectNodeContents(node);
    const onscreen = Array.from(range.getClientRects()).some(rect =>
        rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < innerHeight
        && rect.right > 0 && rect.left < innerWidth);
    if (visible && onscreen) texts.push(text);
}
return texts;
"""


class AlipayContextRestoreError(RuntimeError):
    """DOM读取后无法恢复原生上下文，禁止继续点击付款或返回控件。"""


def payment_amount(texts):
    """提取唯一金额；收银台兼容HDK拼写，不从订单号猜金额。"""
    amounts = set()
    for text in texts:
        if not isinstance(text, str):
            continue
        matches = re.findall(r"(?:\bHKD\b|\bHDK\b|支付)\s*([0-9]+(?:\.[0-9]{1,2})?)"
                             r"|([0-9]+(?:\.[0-9]{1,2})?)\s*(?:HKD|HDK)\b", text, re.IGNORECASE)
        for before, after in matches:
            try:
                amounts.add(Decimal(before or after))
            except InvalidOperation:
                return None
    return amounts.pop() if len(amounts) == 1 else None


def payment_result(texts, *, require_context=False, expected_amount=None):
    """失败优先；成功必须是独立状态，视觉/DOM还须匹配支付上下文及本次金额。"""
    texts = [text.strip() for text in texts if isinstance(text, str) and text.strip()]
    if any(FAILURE.search(text) or any(label in text for label in FAILURE_LABELS) for text in texts):
        return "failure"
    if "ALIPAY_OCR_CONFLICT" in texts:
        return "unknown"
    if not require_context:
        return "success" if any(SUCCESS.fullmatch(text) for text in texts) else "unknown"
    joined = "\n".join(texts)
    amount = payment_amount(texts)
    context = re.search(r"Return\s+to\s+Merchant|Order\s+Amount|Pay\s+to", joined, re.IGNORECASE)
    if (amount is not None and (expected_amount is None or amount == expected_amount)
            and context and any(SUCCESS.fullmatch(text) for text in texts)):
        return "success"
    return "unknown"


def read_dom_texts(driver):
    """只尝试可用WebView并恢复原上下文；不自动下载驱动或点击网页。"""
    original = driver.current_context
    if not isinstance(original, str):
        return []
    texts = []
    try:
        package = driver.current_package
        contexts = driver.contexts
        for context in contexts:
            if context not in (f"WEBVIEW_{package}", "WEBVIEW_chrome" if package == "com.android.chrome" else ""):
                continue
            driver.switch_to.context(context)
            result = driver.execute_script(VISIBLE_DOM_TEXT)
            if isinstance(result, list):
                texts.extend(text for text in result if isinstance(text, str))
            if payment_result(texts, require_context=True) != "unknown":
                break
            texts = []
    except Exception:
        return []
    finally:
        try:
            if driver.current_context != original:
                driver.switch_to.context(original)
            if driver.current_context != original:
                raise RuntimeError("context mismatch")
        except Exception as exc:
            raise AlipayContextRestoreError("Alipay DOM查询后上下文恢复失败，停止，不再点击") from exc
    return texts


def ocr_payment_texts(observations):
    """只采用屏幕正文区域高置信度文字，排除地址栏及状态栏中的SUCCESS。"""
    texts = []
    for item in observations:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        values = [item.get(key) for key in ("confidence", "x", "y", "width", "height")]
        if not all(type(value) in (int, float) for value in values):
            continue
        confidence, x, y, width, height = values
        onscreen = (0 <= x < 1 and 0.12 <= y < 0.9 and 0 < width <= 1
                    and 0 < height <= 1 and x + width <= 1.01 and y + height <= 1.01)
        failed = FAILURE.search(item["text"]) or any(label in item["text"] for label in FAILURE_LABELS)
        if onscreen and failed and 0 <= confidence < 0.8:
            texts.append("ALIPAY_OCR_CONFLICT")
        if onscreen and 0.8 <= confidence <= 1:
            texts.append(item["text"])
    return texts


def ocr_payment_texts_relaxed(observations):
    """蒙层场景放宽置信度下限，补充金额与上下文；失败字样仍按冲突处理。

    仅供 require_context 成功判定使用：必须同时命中金额、上下文与SUCCESS，
    低置信文字单独不足以判定成功。
    """
    texts = []
    for item in observations:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        values = [item.get(key) for key in ("confidence", "x", "y", "width", "height")]
        if not all(type(value) in (int, float) for value in values):
            continue
        confidence, x, y, width, height = values
        onscreen = (0 <= x < 1 and 0.12 <= y < 0.9 and 0 < width <= 1
                    and 0 < height <= 1 and x + width <= 1.01 and y + height <= 1.01)
        failed = FAILURE.search(item["text"]) or any(label in item["text"] for label in FAILURE_LABELS)
        if onscreen and failed and 0 <= confidence < 0.8:
            texts.append("ALIPAY_OCR_CONFLICT")
        if onscreen and 0.5 <= confidence <= 1:
            texts.append(item["text"])
    return texts


def has_success_hint(observations):
    """低置信正文 SUCCESS 只阻止再次付款，不能作为已成功的证据。"""
    candidates = [dict(item, confidence=0.8) for item in observations if isinstance(item, dict)
                  and type(item.get("confidence")) in (int, float) and 0.5 <= item["confidence"] <= 1]
    return any(SUCCESS.fullmatch(text.strip()) for text in ocr_payment_texts(candidates))


def has_browser_open_overlay(native_texts, observations):
    """打开应用提示与支付结果独立，提示本身不意味着失败或成功。"""
    prompt = list(native_texts) + ocr_payment_texts([
        item for item in observations if isinstance(item, dict)
        and type(item.get("y")) in (int, float) and item["y"] < 0.25])
    return (any(isinstance(text, str) and text.strip() in ("打开", "打開") for text in prompt)
            and any(isinstance(text, str) and any(name in text for name in ("陽光出行", "阳光出行"))
                    for text in prompt))


def _page_order_matches(texts, expected_order):
    orders = set(re.findall(r"\b[A-Z0-9]{12}\b", "\n".join(texts)))
    return not expected_order or not orders or orders == {expected_order}


def read_page_result(client, native_texts, *, deadline, use_visual=True, expected_amount=None,
                     expected_order=None):
    """原生→可见DOM→截图OCR→蒙层正文增强；模糊成功只进入查询，不允许再次付款。"""
    status = payment_result(native_texts)
    if status == "failure":
        return status, "native"
    driver = getattr(client, "driver", None)
    try:
        package = driver.current_package
    except Exception:
        return "unknown", "none"
    if package not in BROWSER_PACKAGES:
        return "unknown", "none"
    if status == "success":
        return status, "native"
    if not use_visual or time.monotonic() >= deadline:
        return "unknown", "none"
    try:
        dom_texts = read_dom_texts(driver)
    except AlipayContextRestoreError:
        raise
    except Exception:
        dom_texts = []
    if driver.current_package != package:
        return "unknown", "none"
    status = payment_result(dom_texts, require_context=True, expected_amount=expected_amount)
    if status == "success" and (expected_amount is None or not _page_order_matches(dom_texts, expected_order)):
        status = "unknown"
    if status != "unknown":
        return status, "dom"
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "unknown", "none"
    pending_success = False
    try:
        data_dir = BASE_DIR / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="alipay_", dir=data_dir) as directory:
            image = Path(directory) / "current.png"
            client.screenshot(str(image))
            remaining = deadline - time.monotonic()
            if remaining <= 0 or driver.current_package != package:
                return "unknown", "none"
            observations = recognize_map(image, 1, timeout=min(10, remaining))
            if time.monotonic() >= deadline or driver.current_package != package:
                return "unknown", "none"
            texts = ocr_payment_texts(observations)
            status = payment_result(texts, require_context=True, expected_amount=expected_amount)
            if status == "success" and (expected_amount is None or not _page_order_matches(texts, expected_order)):
                status = "unknown"
            if status != "unknown":
                return status, "ocr"
            if not has_browser_open_overlay(native_texts, observations):
                return "unknown", "none"
            pending_success = has_success_hint(observations) or any(
                SUCCESS.fullmatch(text.strip()) for text in dom_texts)
            if "ALIPAY_OCR_CONFLICT" in texts:
                return ("pending_success", "ocr_underlay") if pending_success else ("unknown", "none")
            # 蒙层遮挡时金额与上下文常被压低置信度，放宽后仍需金额+上下文+SUCCESS三者齐全
            relaxed = ocr_payment_texts_relaxed(observations)
            if "ALIPAY_OCR_CONFLICT" not in relaxed:
                relaxed_status = payment_result(relaxed, require_context=True, expected_amount=expected_amount)
                if (relaxed_status == "success" and expected_amount is not None
                        and payment_amount(relaxed) == expected_amount
                        and _page_order_matches(relaxed, expected_order)):
                    return "success", "ocr_underlay"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return ("pending_success", "ocr_underlay") if pending_success else ("unknown", "none")
            underlay = Path(directory) / "underlay.png"
            with Image.open(image) as original:
                width, height = original.size
                top, bottom = int(height * 0.25), int(height * 0.9)
                body = original.convert("RGB").crop((0, top, width, bottom))
                ImageOps.autocontrast(body).save(underlay)
            enhanced = recognize_map(underlay, 1, timeout=min(10, max(0.01, deadline - time.monotonic())))
            mapped = [dict(item, y=top / height + item["y"] * (bottom - top) / height,
                           height=item["height"] * (bottom - top) / height)
                      for item in enhanced if isinstance(item, dict)
                      and type(item.get("y")) in (int, float) and type(item.get("height")) in (int, float)
                      and 0 <= item["y"] < 1 and 0 < item["height"] <= 1
                      and item["y"] + item["height"] <= 1.01]
            if time.monotonic() >= deadline or driver.current_package != package:
                return ("pending_success", "ocr_underlay") if pending_success else ("unknown", "none")
            pending_success = pending_success or has_success_hint(mapped)
            enhanced_texts = ocr_payment_texts(mapped)
            status = payment_result(enhanced_texts, require_context=True, expected_amount=expected_amount)
            if status == "success" and (expected_amount is None
                                        or payment_amount(texts + enhanced_texts) != expected_amount
                                        or not _page_order_matches(texts + enhanced_texts, expected_order)):
                status = "unknown"
            if status != "unknown":
                return status, "ocr_underlay"
            # 增强识别同样放宽置信度，仍需金额+上下文+SUCCESS三者齐全
            relaxed_enhanced = ocr_payment_texts_relaxed(mapped)
            if "ALIPAY_OCR_CONFLICT" not in relaxed_enhanced:
                relaxed_status = payment_result(relaxed_enhanced, require_context=True,
                                                expected_amount=expected_amount)
                combined = texts + relaxed_enhanced
                if (relaxed_status == "success" and expected_amount is not None
                        and payment_amount(combined) == expected_amount
                        and _page_order_matches(combined, expected_order)):
                    return "success", "ocr_underlay"
            return ("pending_success", "ocr_underlay") if pending_success else ("unknown", "none")
    except Exception:
        return ("pending_success", "ocr_underlay") if pending_success else ("unknown", "none")
