"""空原生 WebView 的 Alipay 沙箱按钮识别，仅允许已绑定后付单的单次操作。"""

from pathlib import Path
import re
from statistics import median
import tempfile
import time
import xml.etree.ElementTree as ET

from PIL import Image

from .JRYG_alipay_result import BROWSER_PACKAGES, has_success_hint, ocr_payment_texts, payment_amount, payment_result
from .JRYG_logger import logger
from .JRYG_route_ocr import recognize_map
from .JRYG_shared_payment import AlipayPaymentTapUncertainError

BASE_DIR = Path(__file__).resolve().parents[1]


def read_snapshot(client, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    data_dir = BASE_DIR / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="alipay_button_", dir=data_dir) as directory:
            image = Path(directory) / "current.png"
            client.screenshot(str(image))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            observations = recognize_map(image, 1, timeout=min(10, remaining))
            with Image.open(image) as original:
                rgb = original.convert("RGB")
                width, height = rgb.size
                background = median(median(rgb.getpixel((int(width * x), int(height * y))))
                                    for x in (0.01, 0.5, 0.99) for y in (0.72, 0.8, 0.88))
                panel_background = median(median(rgb.getpixel((int(width * x), int(height * 0.19))))
                                          for x in (0.05, 0.5, 0.95))
        if time.monotonic() >= deadline:
            return None
        return {"observations": observations, "size": (width, height),
                "background": background, "panel_background": panel_background}
    except (OSError, ValueError, RuntimeError, TimeoutError):
        return None


def wallet_page(snapshot, order_no, expected_amount):
    """必须匹配本单、唯一金额、钱包正文、唯一高置信度按钮；遮罩不视为可付款。"""
    if not snapshot or expected_amount is None:
        return None
    observations = snapshot["observations"]
    texts = ocr_payment_texts(observations)
    status = payment_result(texts)
    if status == "failure" or "ALIPAY_OCR_CONFLICT" in texts:
        raise RuntimeError("Alipay 视觉页面含支付失败或冲突，禁止点击付款")
    if status == "success":
        return None
    reliable = [item for item in observations if isinstance(item, dict)
                and type(item.get("confidence")) in (int, float) and 0.9 <= item["confidence"] <= 1
                and isinstance(item.get("text"), str)]
    panel_name = any(item["text"].strip() in ("陽光出行", "阳光出行")
                     and 0.1 <= item.get("y", 1) < 0.22 for item in reliable)
    panel_open = any(item["text"].strip() in ("打开", "打開") and item.get("x", 0) > 0.65
                     and 0.1 <= item.get("y", 1) < 0.22 for item in reliable)
    dimmed = snapshot["background"] < 210
    overlay = panel_name and panel_open and dimmed and snapshot["panel_background"] > 235
    if dimmed and not overlay:
        return None
    if not overlay and (panel_name or panel_open or snapshot["background"] < 235):
        return None
    if overlay:
        shaded = [dict(item, confidence=1) for item in observations if isinstance(item, dict)
                  and type(item.get("confidence")) in (int, float) and 0.5 <= item["confidence"] <= 1]
        body_texts = ocr_payment_texts(shaded)
        if sum(payment_amount([text]) == expected_amount for text in body_texts) < 2:
            return None
    else:
        body_texts = texts
    joined = "\n".join(body_texts)
    orders = set(re.findall(r"\b[A-Z0-9]{12}\b", joined))
    if (orders != {order_no} or order_no not in texts or payment_amount(body_texts) != expected_amount
            or not all(re.search(label, joined, re.IGNORECASE) for label in
                       (r"Order\s+Information", r"Order\s+Amount", r"Total\s+Amount"))):
        return None
    buttons = [item for item in reliable if re.fullmatch(r"Pay\s+Now", item["text"].strip(), re.IGNORECASE)
               and item["text"] in texts]
    if len(buttons) > 1:
        raise RuntimeError("Alipay 视觉 Pay Now 按钮不唯一，禁止点击")
    if len(buttons) != 1:
        return None
    bounds = tuple(buttons[0][key] for key in ("x", "y", "width", "height"))
    dismiss_bounds = None
    if overlay:
        headings = [item for item in reliable if re.fullmatch(r"Order\s+Information", item["text"].strip(), re.IGNORECASE)
                    and item["text"] in texts and 0.25 <= item["y"] <= 0.5]
        if len(headings) != 1:
            return None
        dismiss_bounds = tuple(headings[0][key] for key in ("x", "y", "width", "height"))
        hx, hy, hw, hh = dismiss_bounds
        px, py, pw, ph = bounds
        if hx < px + pw and hx + hw > px and hy < py + ph and hy + hh > py:
            return None
    return {"bounds": bounds, "overlay": overlay, "size": snapshot["size"],
            "dismiss_bounds": dismiss_bounds}


def _native_guard(driver, package):
    if driver.current_package != package or driver.current_context != "NATIVE_APP":
        return False
    root = ET.fromstring(driver.page_source)
    nodes = [node for node in root.iter() if node.get("displayed", "true") == "true"]
    if not any(node.get("class") == "android.webkit.WebView" and node.get("package") == package
               for node in nodes):
        return False
    if any(node.get("resource-id", "").split("/")[-1] == "alertTitle"
           or node.get("resource-id") in ("android:id/button1", "android:id/button2")
           or "Alert" in node.get("class", "") or "Dialog" in node.get("class", "") for node in nodes):
        return False
    return any("simulation-wallet" in (node.get("text") or "").lower() for node in nodes)


def click_bound_pay_now(subject, tag, deadline):
    order_no = subject._android_alipay_bound_order()
    expected_amount = getattr(subject, "_alipay_expected_amount", None)
    driver = subject.client.driver
    package = driver.current_package
    if not order_no or expected_amount is None or package not in BROWSER_PACKAGES:
        return False
    if not _native_guard(driver, package):
        return False
    first_snapshot = read_snapshot(subject.client, deadline)
    if (first_snapshot and has_success_hint(first_snapshot["observations"])
            and payment_result(ocr_payment_texts(first_snapshot["observations"])) != "failure"):
        subject._alipay_success_pending = True
        return False
    first = wallet_page(first_snapshot, order_no, expected_amount)
    if not first or not _native_guard(driver, package):
        return False
    second_snapshot = read_snapshot(subject.client, deadline)
    if (second_snapshot and has_success_hint(second_snapshot["observations"])
            and payment_result(ocr_payment_texts(second_snapshot["observations"])) != "failure"):
        subject._alipay_success_pending = True
        return False
    second = wallet_page(second_snapshot, order_no, expected_amount)
    if (not second or first["size"] != second["size"] or first["overlay"] != second["overlay"]
            or any(abs(a - b) > 0.015 for a, b in zip(first["bounds"], second["bounds"]))
            or time.monotonic() >= deadline or not _native_guard(driver, package)
            or subject._android_alipay_bound_order() != order_no):
        return False
    width, height = subject.client.window_size()
    if (width, height) != second["size"]:
        return False
    if second["overlay"]:
        if package != "com.vivo.browser" or getattr(subject, "_alipay_browser_panel_dismissed", False):
            return False
        if (not first["dismiss_bounds"] or not second["dismiss_bounds"]
                or any(abs(a - b) > 0.015 for a, b in zip(first["dismiss_bounds"], second["dismiss_bounds"]))):
            return False
        x, y, heading_width, heading_height = second["dismiss_bounds"]
        subject._alipay_browser_panel_dismissed = True
        try:
            subject.client.click(int((x + heading_width / 2) * width), int((y + heading_height / 2) * height))
        except Exception as exc:
            raise RuntimeError("Alipay 浏览器浮层关闭响应未确认，停止，不重复点击或付款") from exc
        subject._alipay_next_visual_probe = 0
        logger.info("【%s】已单次点击蒙层下非付款标题，尝试收起 vivo 浮层；未使用返回键，仍需重新核验结果及页面", tag)
        return False
    x, y, button_width, button_height = second["bounds"]
    try:
        subject.client.click(int((x + button_width / 2) * width), int((y + button_height / 2) * height))
    except Exception as exc:
        raise AlipayPaymentTapUncertainError("Alipay 视觉 Pay Now 点击已发出，禁止再次付款") from exc
    logger.info("【%s】空 WebView 已经两次核验本单、金额和无遮挡 Pay Now，按实时按钮位置单次点击", tag)
    return True
