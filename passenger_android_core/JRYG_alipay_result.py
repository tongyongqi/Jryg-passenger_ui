"""Alipay当前页面只读结果识别；DOM/OCR不提交付款或替代同订单到账核验。"""

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import tempfile
import time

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


def read_page_result(client, native_texts, *, deadline, use_visual=True, expected_amount=None):
    """原生→可见DOM→当前截图OCR；视觉成功须核对本次已确认的付款金额。"""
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
    if status == "success" and expected_amount is None:
        status = "unknown"
    if status != "unknown":
        return status, "dom"
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "unknown", "none"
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
        status = payment_result(ocr_payment_texts(observations), require_context=True, expected_amount=expected_amount)
        if status == "success" and expected_amount is None:
            status = "unknown"
        return status, "ocr" if status != "unknown" else "none"
    except Exception:
        return "unknown", "none"
