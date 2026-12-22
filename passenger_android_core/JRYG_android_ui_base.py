"""五场景复用的下单结果等待、报价刷新及OTP回读；设备与操作由原生Mixin提供。"""

import time
import xml.etree.ElementTree as ET

from .JRYG_logger import logger
from . import JRYG_android_ui_elements as E


class AndroidBase:
    """仅保留五场景仍使用或显式绑定的公共方法。"""

    LOGIN_PHONE = "11001727"
    LOGIN_CODE = "123456"

    def _android_reselect_refreshed_estimate(self, tag, car_type):
        """收到明确更新提示后，连续两次回读稳定报价，再精确重选同路线车型；不点击支付。"""
        original = getattr(self, "_android_call_route_key", None)
        self._android_retry_estimate_quote = None
        if original is None:
            raise AssertionError("缺少原路线凭据，禁止因预估更新重新呼叫")
        logger.info("【%s】预估已更新，等待报价刷新稳定，保留原起终点：%s", tag, original)
        previous = None
        deadline = time.monotonic() + E.ESTIMATE_REFRESH_TIMEOUT
        while time.monotonic() < deadline:
            root = ET.fromstring(self.client.source(format="xml"))
            if root.get("bundleId") != E.PASSENGER_BUNDLE_ID:
                raise AssertionError("预估刷新时乘客App已离开前台，禁止重试呼叫")
            texts = [(node.get("label") or node.get("name") or node.get("value") or "")
                     for node in root.iter() if node.get("visible") == "true"]
            if any(keyword in text for text in texts for keyword in E.ORDER_FAIL_KEYWORDS):
                raise AssertionError("预估刷新时已出现订单或支付失败，禁止重试呼叫")
            if any(keyword in text for text in texts for keyword in E.CASHIER_PAGE_KEYWORDS):
                return "cashier"
            if any(keyword in text for text in texts for keyword in E.ORDER_SUCCESS_KEYWORDS):
                return "success"
            route = self._android_estimate_route_identity(root)
            if route is not None and route != original:
                raise AssertionError(f"预估刷新后起终点已变化：{route}，禁止重试呼叫")
            quote = self._android_estimate_quote(root, car_type)
            if quote is not None and quote == previous:
                label = E.CHARTER_CAR_LABEL if car_type == "charter" else E.METER_CAR_LABEL
                self._android_click_estimate_car(car_type)
                time.sleep(1)
                current = self._android_estimate_quote(ET.fromstring(self.client.source(format="xml")), car_type)
                if current == quote:
                    self._android_retry_estimate_quote = quote
                    logger.info("【%s】已精确重选%s，原路线及新报价回读一致：%s；尚未呼叫", tag, label, quote[1])
                    return "ready"
                previous = None
            else:
                previous = quote
            time.sleep(1)
        self._android_screenshot("JRYG_android_estimate_refresh_timeout.png")
        raise AssertionError("预估刷新30秒内未稳定，未重试呼叫、未支付")

    def _android_click_refreshed_estimate_call(self, tag, car_type):
        """再次核对刷新凭据后仅点击一次真实呼叫Button，不执行模糊或坐标兜底。"""
        expected = getattr(self, "_android_retry_estimate_quote", None)
        current = self._android_estimate_quote(ET.fromstring(self.client.source(format="xml")), car_type)
        if expected is None or current != expected or current[0] != self._android_call_route_key:
            raise AssertionError("重试呼叫前路线或报价再次变化，停止，不重复提交")
        self._android_retry_estimate_quote = None
        self._android_click_estimate_call()
        logger.info("【%s】预估刷新后已单次重试呼叫，继续等待收银台或订单结果", tag)
        time.sleep(5)

    @staticmethod
    def _android_otp_value_confirmed(value, expected, placeholder):
        """仅精确实际值算确认；空值、占位符、掩码或长度相同均不能证明输入成功。"""
        return (isinstance(value, str) and isinstance(expected, str) and bool(expected)
                and value not in ("", placeholder) and expected != placeholder and value == expected)

    def _android_wait_order_result(self, tag, max_checks=15):
        """轮询返回下单、收银台、失败或遗留订单状态，不重复提交呼叫和支付。"""
        logger.info(f"  >> [{tag}] 等待下单结果...")
        result = "timeout"
        for wait_sec in range(max_checks):
            time.sleep(2)
            page_texts = self._android_get_all_texts(self.client)
            logger.info(f"  [{tag} {wait_sec*2}s] 页面文本: {page_texts[:200]}")

            # 下单请求网络抖动会弹出「網絡信號異常」，遮挡页面且不推进下单状态，先关闭
            if any(any(kw in text for kw in E.NETWORK_ERROR_KEYWORDS) for text in page_texts):
                logger.warning(f"  [{tag} {wait_sec*2}s] 检测到网络异常弹窗，关闭后继续等待下单结果")
                self._android_dismiss_network_error(tag=tag)
                continue

            if any(kw in text for text in page_texts for kw in E.PAYMENT_UNCONFIRMED_KEYWORDS):
                logger.warning("【%s】付款记录或退款结果待核对，禁止重新下单付款", tag)
                return "payment_unconfirmed"
            if any(kw in text for text in page_texts for kw in E.ORDER_CANCELLED_KEYWORDS):
                return "cancelled_order"
            if any(kw in t for t in page_texts for kw in E.ORDER_FAIL_KEYWORDS):
                logger.warning(f"  [{tag} {wait_sec*2}s] 下单失败")
                result = "fail"
                break

            if any(kw in text for text in page_texts for kw in E.CASHIER_PAGE_KEYWORDS):
                logger.info("【%s】已进入收银台，不再重试确认呼叫", tag)
                return "cashier"
            if any(kw in t for t in page_texts for kw in E.ORDER_SUCCESS_KEYWORDS):
                logger.info(f"  [{tag} {wait_sec*2}s] 【下单成功】")
                result = "success"
                break
            if any(kw in text for text in page_texts for kw in E.ESTIMATE_UPDATED_KEYWORDS):
                logger.warning("【%s】检测到预估更新提示，返回同路线重选流程", tag)
                return "estimate_updated"

            if any(("未完成" in t and ("訂單" in t or "订单" in t)) for t in page_texts):
                logger.warning(f"  [{tag} {wait_sec*2}s] 检测到'未完成訂單'弹窗")
                result = "ongoing_order"
                break

            if any(kw in t for t in page_texts for kw in ["溫馨提示", "温馨提示", "我知道了", "準備出發", "准备出发"]):
                if any("取消次數已達上限" in t or "取消次数已达上限" in t for t in page_texts):
                    logger.warning(f"  [{tag} {wait_sec*2}s] 检测到取消次数已达上限提示")
                    for btn_kw in ["確定", "确定", "好", "OK"]:
                        btn = self.client(textContains=btn_kw)
                        if btn.exists:
                            btn.click()
                            time.sleep(1)
                            break
                    result = "cancel_limit_reached"
                    break
                logger.info(f"  [{tag} {wait_sec*2}s] 检测到温馨提示页，点击确认...")
                for btn_kw in ["我知道了", "準備出發", "准备出发", "我知道"]:
                    btn = self.client(textContains=btn_kw)
                    if btn.exists:
                        btn.click()
                        logger.info(f"  >> 已点击'{btn_kw}'")
                        time.sleep(3)
                        break
                continue

            if any(kw in t for t in page_texts for kw in E.DISTANCE_TOO_CLOSE_KEYWORDS):
                logger.warning(f"  [{tag} {wait_sec*2}s] 起终点距离太近，需切换终点")
                result = "too_close"
                for btn_kw in ["確定", "确定", "好", "OK", "知道了"]:
                    btn = self.client(textContains=btn_kw)
                    if btn.exists:
                        btn.click()
                        time.sleep(1)
                        break
                break

            if any(kw in t for t in page_texts for kw in E.ORDER_PROCESSING_KEYWORDS):
                logger.info(f"  [{tag} {wait_sec*2}s] 处理中...")

        return result
