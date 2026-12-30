"""JRYG_Passenger_UI_HK-ios 自动化模块 —— JRYG_run_main_ios.py
==============================================================================
港版阳光出行 iOS 乘客端 UI 自动化测试主运行入口。

功能：
  1. 初始化运行所需目录（报告、日志、截图、配置）
  2. 收集所有 iOS 专用测试文件（cases/ 目录下 JRYG_test_ios_*.py）
  3. 通过 pytest 执行测试，生成 HTML 报告
  4. --batch依次执行七例；仅确认安全的失败可重试，签名配置失败停止批次
  5. 单例报告及批次结果保存到report/batches/时间戳，不覆盖每日历史；批次禁止重叠

测试用例组合（车型 × 支付方式）：
  - 打錶的士：現金(cash) / 電子支付后付（银行卡、Alipay HK独立文件）
  - 包車價的士：Alipay HK(alipay) / 信用卡(bankcard)
==============================================================================
"""

import argparse
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
import pytest

# 从runners目录定位项目根，直接运行与python -m运行使用相同配置和用例路径。
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# 导入目录初始化函数，确保运行前报告/日志/截图/配置目录已存在
from ui_framework.JRYG_dir_init import init_all_dirs
# 导入报告输出目录路径
from ui_framework.JRYG_config import REPORT_DIR, SETTINGS


FAILURE_REASONS = {
    "TimeoutError": "页面或业务步骤等待超时",
    "AssertionError": "用例断言未通过",
    "DriverAppNotForegroundError": "司机App未处于前台，禁止继续操作",
    "DriverPageReadError": "司机页面读取失败，禁止重滑或重提交",
    "DeviceUnlockError": "设备解锁失败",
    "RuntimeError": "UI流程或订单状态核验失败",
    "OSError": "设备连接、进程启动或文件操作失败",
    "Exception": "用例执行异常，详情见本例HTML及现场",
    "completion_gate": "当前订单未通过完成且已支付核验",
    "skipped": "用例被跳过，不能计为订单完成",
    "collection": "用例收集失败或未选中恰好一个订单用例",
    "result_missing": "未生成单例结果，可能在设备准备或启动阶段失败",
    "wda_signing": "WDA签名配置缺失，请在Xcode配置开发者账号、Team及描述文件；尚未启动订单用例",
    "result_invalid": "单例结果文件损坏或结构不合法",
    "missing_order": "没有唯一的已完成且已支付订单凭据",
    "duplicate_order": "订单号已被此前用例使用，不能冒充本次新结果",
    "child_failed": "用例或设备准备失败，详情见本例报告及终端日志",
    "dispatch_wait": "司机App保持接单中，等待期内未出现新订单；未接单，需核实真实派单或推送，不重新下单或付款",
    "passenger_state": "乘客真机登录或页面状态未确认；不是已证明的登录失败，保留现场，不整例重试",
    "existing_order": "乘客或司机存在遗留订单，不能作为本场景新订单；保留现场，不自动取消、接续或付款",
    "driver_login_transport": "司机登录请求传输失败，尚未确认登录完成；不整例重试",
    "driver_login": "司机登录配置或响应未确认，禁止下单或支付；不整例重试",
    "payment_sdk_transition_timeout": "支付SDK页面切换超时，不能确认支付执行结果；不重复提交付款",
    "payment_result_unknown": "支付结果未确认，保留同一订单现场；不重新下单或付款",
    "unresolved_bound_order": "前例订单未确认完成且已支付，停止后续新订单场景",
    "runner_error": "单例启动或结果核验异常",
    "interrupted": "用户或系统中断，停止后续用例",
    "app_crash": "App崩溃或异常退出，已记录现场并尝试重试",
    "service_error": "服务端异常（如接口不可用、订单状态不正确），暂停全部执行并记录",
}
FAILURE_PHASES = {"setup": "准备阶段", "call": "执行阶段", "teardown": "清理阶段",
                  "collection": "收集阶段", "runner": "子任务阶段"}
DRIVER_PHASES = {"login", "code", "offline", "prepared", "online", "offer", "departure", "pickup",
                 "onboard", "tail", "destination", "bill", "unpaid", "complete",
                 "cancelled", "network_location_error", "unknown"}

# 触发暂停全部执行的服务异常类型
SERVICE_ERROR_CODES = {"service_error", "app_crash"}
# 服务异常时暂停的秒数（0 表示直接停止全部后续用例）
SERVICE_ERROR_PAUSE_SECONDS = 30


def failure_detail(phase, error_type="Exception", *, reason_code=None, driver_phase=None):
    """仅保存白名单分类和阶段，不将异常正文、输入或外部结果原文写入汇总。"""
    phase = phase if isinstance(phase, str) and phase in FAILURE_PHASES else "runner"
    error_type = error_type if isinstance(error_type, str) and error_type in FAILURE_REASONS else "Exception"
    code = reason_code if isinstance(reason_code, str) and reason_code in FAILURE_REASONS else error_type
    detail = {"phase": phase, "error_type": error_type, "reason_code": code,
              "reason": f"{FAILURE_PHASES[phase]}：{FAILURE_REASONS[code]}"}
    if isinstance(driver_phase, str) and driver_phase in DRIVER_PHASES:
        detail["driver_phase"] = driver_phase
    return detail


def safe_order_no(value):
    """订单号仅允许有限长度的标识符，禁止将接口正文或凭据写入汇总。"""
    return value if type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else None


def unknown_order_resolution(order_no=None):
    return {"order_no": safe_order_no(order_no), "resolution": "unknown", "source": "unavailable",
            "order_status": None, "pay_status": None}


def validate_order_resolution(value):
    """返回脱敏快照及是否合法；非法快照不能证明旧订单已解决。"""
    if value is None:
        return None, True
    keys = {"order_no", "resolution", "source", "order_status", "pay_status"}
    if (type(value) is not dict or set(value) != keys
            or (value["order_no"] is not None and safe_order_no(value["order_no"]) is None)
            or type(value["resolution"]) is not str
            or value["resolution"] not in ("completed_paid", "unresolved", "unknown")
            or type(value["source"]) is not str
            or value["source"] not in ("/driverApi/order/tripDetail", "unavailable")
            or any(value[key] is not None and type(value[key]) is not int
                   for key in ("order_status", "pay_status"))):
        return unknown_order_resolution(), False
    if (value["resolution"] == "completed_paid"
            and (value["order_no"] is None or value["source"] != "/driverApi/order/tripDetail"
                 or value["order_status"] != 8 or value["pay_status"] != 1)):
        return unknown_order_resolution(), False
    return {key: value[key] for key in ("order_no", "resolution", "source", "order_status", "pay_status")}, True


def check_batch_result(row, result_file, completed_orders):
    """核验单例文件和唯一完成凭据；失败原因分类重建，不透传异常或子例原文。"""
    row.update(retry_safe=False, blocks_new_orders=False, order_resolution=None)
    # 非订单用例（如设置页）不需要完成订单凭据，只看退出码
    is_non_order = "settings" in str(row.get("case", ""))
    try:
        result = json.loads(result_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        row["reason_code"] = "result_missing"
    except (OSError, ValueError):
        row["reason_code"] = "result_invalid"
    else:
        if isinstance(result, dict):
            resolution, resolution_valid = validate_order_resolution(result.get("order_resolution"))
            blocks_valid = type(result.get("blocks_new_orders", False)) is bool
            row["order_resolution"] = resolution
            row["blocks_new_orders"] = (not resolution_valid or not blocks_valid
                                        or result.get("blocks_new_orders") is True
                                        or (resolution is not None and resolution["resolution"] != "completed_paid"))
            if row["blocks_new_orders"] and resolution is None:
                row["order_resolution"] = unknown_order_resolution()
        if (not isinstance(result, dict) or type(result.get("exit_code")) is not int
                or not isinstance(result.get("completed_orders"), list)
                or not isinstance(result.get("failures", []), list)
                or any(not isinstance(detail, dict)
                       or not all(isinstance(detail.get(key), str) for key in ("phase", "error_type", "reason_code"))
                       for detail in result.get("failures", []))):
            row["reason_code"] = "result_invalid"
        else:
            failures = []
            for detail in result.get("failures", []):
                if isinstance(detail, dict):
                    failures.append(failure_detail(detail.get("phase"), detail.get("error_type"),
                                                   reason_code=detail.get("reason_code"),
                                                   driver_phase=detail.get("driver_phase")))
            if failures:
                row["failures"] = failures
            if any(detail["reason_code"] == "existing_order" for detail in failures):
                row["blocks_new_orders"] = True
                row["order_resolution"] = unknown_order_resolution()
            records = result["completed_orders"]
            # 排除崩溃和服务异常的失败用例——这些不可安全重试
            has_service_error = any(
                detail.get("reason_code") in SERVICE_ERROR_CODES
                for detail in failures)
            row["retry_safe"] = (result.get("retry_safe") is True and not records and bool(failures)
                                 and not row["blocks_new_orders"] and row["order_resolution"] is None
                                 and not has_service_error
                                 and row["exit_code"] == result["exit_code"] == 1
                                 and all(detail["phase"] == "call" and detail.get("driver_phase") == "online"
                                         and detail["reason_code"] in ("RuntimeError", "TimeoutError", "AssertionError",
                                                                       "DriverAppNotForegroundError", "DriverPageReadError",
                                                                       "DeviceUnlockError", "OSError")
                                         for detail in failures))
            if row["exit_code"] != 0 or result["exit_code"] != 0 or failures:
                row["exit_code"] = row["exit_code"] or result["exit_code"] or 1
                row["reason_code"] = failures[0]["reason_code"] if failures else "child_failed"
            elif is_non_order:
                # 非订单用例：退出码为0且无失败即视为通过，不检查订单凭据
                row.update(status="passed")
                return
            elif row["blocks_new_orders"]:
                row["reason_code"] = "completion_gate"
            elif (len(records) != 1 or not isinstance(records[0], dict)
                  or safe_order_no(records[0].get("order_no")) is None):
                row["reason_code"] = "missing_order"
            elif records[0]["order_no"] in completed_orders:
                row["reason_code"] = "duplicate_order"
            else:
                order_no = records[0]["order_no"]
                completed_orders.add(order_no)
                row.update(status="passed", order_no=order_no)
                return
    if row["reason_code"] in ("result_missing", "result_invalid"):
        row.update(blocks_new_orders=True, order_resolution=unknown_order_resolution(), retry_safe=False)
    row["status"] = "failed"
    row["exit_code"] = row["exit_code"] or 1
    row["reason"] = "; ".join(detail["reason"] for detail in row.get("failures", [])) or FAILURE_REASONS[row["reason_code"]]


class CompletedOrderGate:
    """批量子任务只接受一个已核验完成且已支付的订单，不把跳过或仅接单算成功。"""

    def __init__(self, *, retry_reopen_app=False):
        self.completed_orders = []
        self.failures = []
        self.interrupted = False
        self.retry_safe = False
        self.retry_reopen_app = retry_reopen_app
        self.order_resolution = None
        self.blocks_new_orders = False
        self.is_non_order = False  # 非订单用例（如设置页）不检查订单完成凭据

    def capture_failure_resolution(self, instance, error_type):
        if error_type in ("PassengerExistingOrderError", "DriverExistingOrderError"):
            self.order_resolution = unknown_order_resolution()
            self.blocks_new_orders = True
            self.retry_safe = False
            return
        driver = getattr(instance, "driver_ui", None)
        bound_order = next((value for value in (getattr(driver, "bound_order_no", None),
                                                getattr(driver, "order_no", None),
                                                getattr(instance, "completed_order_no", None))
                            if type(value) is str and value.strip()), None)
        raw = getattr(instance, "order_resolution", None)
        if raw is not None and type(raw) not in (dict, str, list, bool, int, float):
            raw = None
        resolution, valid = validate_order_resolution(raw)
        at_risk = (bound_order is not None or getattr(instance, "new_order_attempted", False) is True
                   or not valid or resolution is not None)
        paid = (valid and resolution is not None and resolution["resolution"] == "completed_paid"
                and (bound_order is None or resolution["order_no"] == bound_order))
        if at_risk:
            if resolution is None or (bound_order is not None and resolution["order_no"] != bound_order):
                resolution = unknown_order_resolution(bound_order)
            self.order_resolution = resolution
            self.blocks_new_orders = not paid
            self.retry_safe = False

    def pytest_keyboard_interrupt(self, excinfo):
        from _pytest.main import Interrupted

        if issubclass(excinfo.type, KeyboardInterrupt) and not issubclass(excinfo.type, Interrupted):
            self.interrupted = True
            self.failures.append(failure_detail("runner", reason_code="interrupted"))

    def pytest_collection_finish(self, session):
        items = session.items
        # 设置页等非订单用例（不继承 TestOrderBase）允许一次收集多个测试
        non_order_items = [item for item in items
                           if not any(getattr(cls, "__name__", "") == "TestOrderBase"
                                      for cls in type(item.instance).__mro__)]
        if not items:
            self.failures.append(failure_detail("collection", reason_code="collection"))
            raise pytest.UsageError("用例收集结果为空，请检查用例文件是否存在且可收集")
        if len(items) == len(non_order_items):
            # 全部是非订单用例（如设置页），不触发"恰好一个订单用例"限制
            return
        if len(items) != 1:
            self.failures.append(failure_detail("collection", reason_code="collection"))
            raise pytest.UsageError("批量每轮必须执行恰好一个订单用例，禁止空选择或多用例混跑")

    def pytest_collectreport(self, report):
        if report.failed:
            self.failures.append(failure_detail("collection", reason_code="collection"))

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        outcome = yield
        report = outcome.get_result()
        if report.when == "call":
            instance = item.instance
            driver = getattr(instance, "driver_ui", None)
            app_crashes = getattr(instance, "_app_crashes", [])
            has_crash = isinstance(app_crashes, list) and bool(app_crashes)
            completed = getattr(instance, "completed_order_no", None)
            phase = getattr(driver, "last_phase", None)
            self.retry_safe = (getattr(instance, "retry_safe", False) is True
                               and type(phase) is str and phase == "online"
                               and getattr(driver, "awaiting_new_order", False) is True
                               and not (type(completed) is str and completed.strip())
                               and getattr(instance, "resuming_order", False) is not True
                               and not has_crash)
            if report.failed or report.skipped:
                error_type = call.excinfo.typename if call.excinfo is not None else "Exception"
                error_type = error_type if type(error_type) is str else "Exception"
                self.capture_failure_resolution(instance, error_type)
        if report.failed or report.skipped:
            if report.when == "call" and any(detail["reason_code"] == "completion_gate" for detail in self.failures):
                return
            instance = item.instance
            driver = getattr(item.instance, "driver_ui", None)
            # 检测崩溃/服务异常
            app_crashes = getattr(instance, "_app_crashes", [])
            if isinstance(app_crashes, list) and app_crashes:
                self.failures.append(failure_detail(
                    report.when, "AppCrashError",
                    reason_code="app_crash",
                    driver_phase=getattr(driver, "last_phase", None)))
            else:
                error_type = call.excinfo.typename if call.excinfo is not None else "Exception"
                error_value = getattr(call.excinfo, "value", "")
                error_msg = str(error_value) if isinstance(error_value, (str, BaseException)) else ""
                if error_type == "DriverDispatchTimeout":
                    error_type, reason_code = "TimeoutError", "dispatch_wait"
                    self.retry_safe = False
                elif error_type in ("PassengerPageStateError", "PassengerExistingOrderError", "DriverExistingOrderError"):
                    reason_code = "passenger_state" if error_type == "PassengerPageStateError" else "existing_order"
                    error_type = "RuntimeError"
                    self.retry_safe = False
                elif error_type == "DriverLoginTransportError":
                    error_type, reason_code = "RuntimeError", "driver_login_transport"
                    self.retry_safe = False
                elif (error_type == "DriverLoginError"
                      or (error_type == "DriverBusinessError"
                          and type(getattr(driver, "last_phase", None)) is str
                          and driver.last_phase == "login")):
                    error_type, reason_code = "RuntimeError", "driver_login"
                    self.retry_safe = False
                elif error_type == "PaymentSDKTransitionTimeout":
                    error_type, reason_code = "TimeoutError", "payment_sdk_transition_timeout"
                    self.retry_safe = False
                elif error_type == "PaymentResultTimeout":
                    error_type, reason_code = "TimeoutError", "payment_result_unknown"
                    self.retry_safe = False
                elif any(kw in error_msg for kw in ("服務暫時出現問題", "服务暂时出现问题",
                                                     "系統錯誤", "系统错误", "服务异常")):
                    reason_code = "service_error"
                else:
                    reason_code = "skipped" if report.skipped else None
                self.failures.append(failure_detail(
                    report.when, error_type,
                    reason_code=reason_code,
                    driver_phase=getattr(driver, "last_phase", None)))

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        if item.instance is not None:
            item.instance.batch_new_order_only = True
            item.instance.batch_retry = self.retry_reopen_app
        outcome = yield
        # 非订单用例（不继承 TestOrderBase，如设置页）跳过订单完成凭据检查
        is_non_order = not any(getattr(cls, "__name__", "") == "TestOrderBase"
                               for cls in type(item.instance).__mro__) if item.instance else False
        if is_non_order:
            return
        if outcome.excinfo is not None:
            return
        instance = item.instance
        driver = getattr(instance, "driver_ui", None)
        order_no = getattr(instance, "completed_order_no", None)
        api_verified = True
        if getattr(driver, "backend", None) == "api":
            receipt = getattr(driver, "completion_verification", None)
            api_verified = (isinstance(receipt, dict)
                            and receipt.get("order_no") == order_no == driver.bound_order_no
                            and type(receipt.get("order_status")) is int and receipt["order_status"] == 8
                            and type(receipt.get("pay_status")) is int and receipt["pay_status"] == 1
                            and receipt.get("source") == "/driverApi/order/tripDetail")
        else:
            receipt = getattr(driver, "completion_verification", None)
            api_verified = (isinstance(receipt, dict) and receipt.get("order_no") == order_no
                            and receipt.get("completed_label") == "已完成" and receipt.get("paid_label") == "已支付"
                            and receipt.get("source") == "driver_ui")
        if (not order_no or driver is None or driver.last_phase != "complete"
                or order_no != driver.order_no or driver.awaiting_new_order
                or order_no in driver.completed_before_run or not api_verified):
            self.failures.append(failure_detail("call", "AssertionError", reason_code="completion_gate",
                                               driver_phase=getattr(driver, "last_phase", None)))
            outcome.force_exception(AssertionError("当前订单未通过完成且已支付核验，本用例失败并记录原因"))
            return
        self.completed_orders.append({"nodeid": item.nodeid, "order_no": order_no})


def run_batch(case_files, extra_args, *, run_case=None, report_dir=None, platform="ios", api_config=None):
    """共享批次门禁；平台桥接独立准备/清理设备，完成凭据通过后等待10秒。"""
    if run_case is None:
        from runners.JRYG_run_case_ios import run_case

    if os.environ.get("HK_DRIVER_UI_STOP_AFTER", "submitted") != "submitted":
        print("[错误] 批量不能使用仅接单模式，必须完成行程及同订单支付核验。")
        return 2
    if any(arg == "--html" or arg.startswith("--html=") for arg in extra_args):
        print("[错误] 批量自动保存独立报告，请勿用--html覆盖所有用例的报告。")
        return 2
    report_root = Path(REPORT_DIR if report_dir is None else report_dir)
    report_root.mkdir(parents=True, exist_ok=True)
    with (report_root / f".{platform}-batch.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("[错误] 已有iOS批次运行，拒绝重叠执行。")
            return 2
        batch_dir = report_root / "batches" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        batch_dir.mkdir(parents=True, exist_ok=False)
        rows = [{"sequence": index, "case": Path(path).name, "status": "not_run"}
                for index, path in enumerate(case_files, 1)]
        exit_code = 0
        completed_orders = set()
        interrupted_code = 130

        def interrupt(signum, frame):
            nonlocal interrupted_code
            interrupted_code = 128 + signum
            raise KeyboardInterrupt

        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGTSTP)}
        try:
            for sig in previous:
                signal.signal(sig, interrupt)
            for index, (case_file, row) in enumerate(zip(case_files, rows), 1):
                row["status"] = "running"
                row["started_at"] = datetime.now().isoformat(timespec="seconds")
                row["attempts"] = []
                row["retry_count"] = 0
                print(f"[批量 {index}/{len(case_files)}] 执行 {Path(case_file).name}", flush=True)
                for attempt_number in (1, 2, 3):
                    suffix = "" if attempt_number == 1 else f"_retry{attempt_number - 1}"
                    prefix = f"{index:02d}{suffix}"
                    result_file = batch_dir / f"{prefix}_result.json"
                    case_report = batch_dir / f"{prefix}_{Path(case_file).stem}.html"
                    attempt = {"attempt": attempt_number, "status": "running", "retry_safe": False,
                               "started_at": datetime.now().isoformat(timespec="seconds"),
                               "result": str(result_file), "report": str(case_report)}
                    row["attempts"].append(attempt)
                    row["retry_count"] = attempt_number - 1
                    row.update(result=str(result_file), report=str(case_report))
                    capture_args = []
                    if api_config is not None and platform == "ios":
                        if api_config.get("enabled"):
                            api_dir = batch_dir / f"{prefix}_api"
                            attempt["api_report"] = row["api_report"] = str(api_dir / "接口清单.txt")
                            capture_args = [f"--api-output={api_dir}", f"--api-namespace={api_config['namespace']}"]
                        else:
                            capture_args = ["--no-api-catalog"]
                    retry_args = ["--retry-reopen-app"] if attempt_number > 1 else []
                    try:
                        case_exit = int(run_case(case_file, [*extra_args, *capture_args, *retry_args,
                                                           f"--batch-result={result_file}", f"--report-file={case_report}"]))
                        attempt["exit_code"] = attempt["process_exit_code"] = case_exit
                        if case_exit >= 128 or case_exit < 0:
                            interrupted_code = case_exit if case_exit >= 128 else 128 - case_exit
                            raise KeyboardInterrupt
                        check_batch_result(attempt, result_file, completed_orders)
                        if platform == "ios" and case_exit == 78 and attempt.get("reason_code") == "result_missing":
                            detail = failure_detail("setup", reason_code="wda_signing")
                            attempt.update(reason_code="wda_signing", reason=detail["reason"],
                                           failures=[detail], retry_safe=False, blocks_new_orders=False,
                                           order_resolution=None)
                    except Exception as exc:
                        detail = failure_detail("runner", type(exc).__name__, reason_code="runner_error")
                        attempt.update(status="failed", exit_code=attempt.get("exit_code") or 1,
                                       reason_code="runner_error", reason=detail["reason"], failures=[detail], retry_safe=False,
                                       blocks_new_orders=True, order_resolution=unknown_order_resolution())
                    attempt["finished_at"] = datetime.now().isoformat(timespec="seconds")
                    if (attempt["status"] == "failed" and attempt_number <= 2
                            and platform == "ios" and attempt["retry_safe"]
                            and not attempt.get("blocks_new_orders")):
                        print(f"[重试] {attempt['reason']}；本轮已清理，等待5秒后重新打开App，"
                              f"重试当前用例{attempt_number}/2。", flush=True)
                        time.sleep(5)
                        continue
                    # 服务异常（App崩溃/服务端错误）暂停全部执行
                    if (attempt["status"] == "failed" and not attempt.get("blocks_new_orders")
                            and attempt.get("reason_code") in SERVICE_ERROR_CODES):
                        pause = SERVICE_ERROR_PAUSE_SECONDS
                        print(f"[暂停] 检测到服务异常（{attempt.get('reason_code')}），"
                              f"暂停全部执行 {pause} 秒后查询原因并记录；"
                              f"当前用例 {Path(case_file).name} 已跳过。", flush=True)
                        # 记录异常现场到批次目录
                        try:
                            crash_log = batch_dir / f"{prefix}_service_error.txt"
                            crash_log.write_text(
                                f"用例: {Path(case_file).name}\n"
                                f"异常类型: {attempt.get('reason_code')}\n"
                                f"失败原因: {attempt.get('reason')}\n"
                                f"发生时间: {attempt.get('finished_at')}\n"
                                f"重试次数: {attempt_number - 1}\n"
                                f"退出码: {attempt.get('exit_code')}\n",
                                encoding="utf-8")
                            print(f"[记录] 服务异常现场已保存: {crash_log}", flush=True)
                        except Exception:
                            pass
                        row.update({key: value for key, value in attempt.items()
                                   if key not in ("attempt", "started_at")})
                        time.sleep(pause)
                        # 服务异常后跳过当前用例，继续后续用例
                        break
                    row.update({key: value for key, value in attempt.items() if key not in ("attempt", "started_at")})
                    break
                if row["status"] == "passed":
                    print(f"[完成] 订单{row['order_no']}已完成且已支付，本轮进程已清理。", flush=True)
                else:
                    if exit_code == 0:
                        exit_code = row["exit_code"]
                    if row.get("blocks_new_orders") is True:
                        row["retry_note"] = "前例订单未确认完成且已支付，不重试当前用例，不启动后续场景"
                        blocked_order = safe_order_no((row.get("order_resolution") or {}).get("order_no"))
                        for pending in rows[index:]:
                            pending.update(status="not_run", reason_code="unresolved_bound_order",
                                           reason=FAILURE_REASONS["unresolved_bound_order"], source_case=row["case"])
                            if blocked_order is not None:
                                pending["blocked_order_no"] = blocked_order
                        print(f"[失败] {row['reason']}；退出码{row['exit_code']}。{row['retry_note']}。", flush=True)
                        print("[停止] 旧订单未解决，停止批次；后续场景保留为未运行，不重复下单或付款。", flush=True)
                        break
                    if row.get("reason_code") == "wda_signing":
                        row["retry_note"] = "已确认订单用例尚未启动；签名配置需人工修复，不自动重试"
                        for pending in rows[index:]:
                            pending.update(reason_code="wda_signing", reason="共用WDA签名配置不可用，未启动此用例")
                        print(f"[失败] {row['reason']}；退出码{row['exit_code']}。{row['retry_note']}。", flush=True)
                        print("[停止] 后续场景共用同一WDA签名，停止批次并保留为未运行，不重复构建或付款。", flush=True)
                        break
                    if row["retry_count"]:
                        row["retry_note"] = f"重试{row['retry_count']}次仍失败，不再重试，跳过当前用例"
                    else:
                        row["retry_note"] = "未证明为下单前安全失败，不整例重试，避免重复下单或付款"
                    print(f"[失败] {row['reason']}；退出码{row['exit_code']}。{row['retry_note']}；已记录，继续后续用例。", flush=True)
                if index < len(case_files):
                    print("[等待] 用例间隔10秒，之后才启动下一例。", flush=True)
                    time.sleep(10)
                    if platform == "ios":
                        print("[唤醒] 下一例先唤醒电脑；WDA就绪后自动唤醒并核验手机，不向已清理的WDA发送解锁请求。", flush=True)
        except KeyboardInterrupt:
            exit_code = interrupted_code
            print("[停止] 批量已中断，不继续后续用例。", flush=True)
        except Exception as exc:
            exit_code = exit_code or 1
            print(f"[停止] 批量调度异常（{type(exc).__name__}），不继续后续用例。", flush=True)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            for row in rows:
                if row["status"] == "running":
                    code = "interrupted" if exit_code >= 128 else "runner_error"
                    row.update(status="interrupted" if exit_code >= 128 else "failed",
                               exit_code=exit_code, reason_code=code, reason=FAILURE_REASONS[code],
                               finished_at=datetime.now().isoformat(timespec="seconds"))
                    for attempt in row.get("attempts", []):
                        if attempt["status"] == "running":
                            attempt.update(status=row["status"], exit_code=exit_code,
                                           reason_code=code, reason=FAILURE_REASONS[code],
                                           finished_at=row["finished_at"], retry_safe=False)
            summary = {"exit_code": exit_code, "interval_seconds": 10, "retry_delay_seconds": 5,
                       "max_retries": 2 if platform == "ios" else 0, "cases": rows}
            summary_file = batch_dir / "batch_result.json"
            summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[批量报告] {summary_file}", flush=True)
            if platform == "ios" and api_config is not None and api_config.get("enabled"):
                try:
                    from ui_framework.JRYG_api_catalog import merge_catalogs
                    print(f"[批次接口清单] {merge_catalogs(batch_dir, api_config)}", flush=True)
                except (Exception, KeyboardInterrupt) as exc:
                    print(f"[接口报告] 汇总失败（{type(exc).__name__}），不影响 UI 测试退出码。", flush=True)
            if platform == "ios":
                previous_notification = os.environ.get("HK_IOS_DINGTALK_ENABLED")
                try:
                    os.environ["HK_IOS_DINGTALK_ENABLED"] = (
                        previous_notification or "1" if SETTINGS.get("dingtalk", {}).get("enabled", True) else "0"
                    )
                    from ui_framework.JRYG_dingtalk_report import notify_batch
                    notify_batch(summary_file)
                except (Exception, KeyboardInterrupt) as exc:
                    print(f"[钉钉报告] 通知异常（{type(exc).__name__}），不影响测试退出码，不自动重发。", flush=True)
                finally:
                    if previous_notification is None:
                        os.environ.pop("HK_IOS_DINGTALK_ENABLED", None)
                    else:
                        os.environ["HK_IOS_DINGTALK_ENABLED"] = previous_notification
        return exit_code


def batch_order(case_files):
    """设置页三条前置验证在前，包车两渠道次之，打表线上支付在后，现金最后；网约车经济型在打表之后。"""
    names = (
        "JRYG_test_ios_settings.py",
        "JRYG_test_ios_charter_alipay_order.py",
        "JRYG_test_ios_charter_bankcard_order.py",
        "JRYG_test_ios_meter_epayment_alipay_order.py",
        "JRYG_test_ios_meter_epayment_bankcard_order.py",
        "JRYG_test_ios_meter_cash_order.py",
        "JRYG_test_ios_online_alipay_order.py",
        "JRYG_test_ios_online_bankcard_order.py",
    )
    ranks = {name: index for index, name in enumerate(names)}
    return sorted(case_files, key=lambda path: ranks.get(Path(path).name, len(ranks)))


def _collect_failed_cases(report_root, all_cases):
    """从最近一次批次报告中读取失败的场景，按原始批次顺序返回。"""
    batches_dir = report_root / "batches"
    if not batches_dir.is_dir():
        return []
    batch_dirs = sorted((d for d in batches_dir.iterdir() if d.is_dir()),
                        key=lambda d: d.name, reverse=True)
    case_names = {Path(c).name: c for c in all_cases}
    for batch_dir in batch_dirs:
        result_file = batch_dir / "batch_result.json"
        if not result_file.is_file():
            continue
        try:
            summary = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cases = summary.get("cases", [])
        if not isinstance(cases, list):
            continue
        failed = []
        for row in cases:
            if not isinstance(row, dict):
                continue
            if row.get("status") == "failed":
                case_name = row.get("case")
                if case_name in case_names:
                    failed.append(case_names[case_name])
        if failed:
            # 只保留找到的失败场景，按原始批次顺序排列
            order = {Path(c).name: i for i, c in enumerate(all_cases)}
            return sorted(failed, key=lambda c: order.get(Path(c).name, len(order)))
        # 上次批次全部通过，返回空
        if any(isinstance(row, dict) and row.get("status") == "passed" for row in cases):
            return []
    return []


def run_tests(argv=None):
    """JRYG 港版 iOS UI 自动化测试执行引擎入口。

    流程：
    1. 初始化必需文件夹
    2. 收集所有 iOS 测试文件
    3. 组装 pytest 参数（-v -s --html 报告）
    4. 执行 pytest 并返回退出码

    :param argv: --batch顺序执行七例、逐例清理和等待10秒；--case保留独立场景入口。
    无--batch时兼容原pytest会话；--batch的收集/帮助不启动设备，不等待。
    每个批量场景通过Shell准备WDA，仅--case运行pytest，不递归进入批量。
    :return: pytest 退出码（0=成功，非 0=有失败或错误）。
    """
    print("\n" + "="*50)
    print("      JRYG 港版阳光出行 iOS 测试执行引擎 -ios (Start)")
    print("="*50)

    # 初始化必需文件夹（报告、日志、截图、配置）
    init_all_dirs()

    # HTML 测试报告输出路径
    report_file = os.path.join(REPORT_DIR, "JRYG_test_report_hk_ios.html")

    # --case由直接Python入口指定；其余选项保留原样交给pytest。
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--case")
    parser.add_argument("--batch", action="store_true")
    parser.add_argument("--retry-failed", action="store_true",
                        help="只跑上一次批次中失败的场景（passed跳过）")
    parser.add_argument("--report-file")
    parser.add_argument("--batch-result", help=argparse.SUPPRESS)
    parser.add_argument("--retry-reopen-app", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--api-namespace", choices=("test", "dev"))
    parser.add_argument("--api-output")
    parser.add_argument("--no-api-catalog", action="store_true")
    options, extra_args = parser.parse_known_args(list(argv or []))
    if options.batch and options.case:
        print("[错误] --batch与--case不能同时使用。")
        return 2
    if options.batch and options.retry_failed:
        print("[错误] --batch与--retry-failed不能同时使用；--retry-failed自动按批次模式运行。")
        return 2
    if options.batch_result and not options.case:
        print("[错误] 批量完成凭据只能由独立场景输出。")
        return 2
    if options.report_file:
        report_file = str(Path(options.report_file).resolve())

    # 收集所有 iOS 专用测试文件（cases/ 目录下 JRYG_test_ios_*.py）
    # 设置页三条前置验证 + 参数化下单用例（车型 × 支付方式组合）
    ios_test_files = [
        # 设置页前置验证：邮箱保存回读、隐私中心协议阅读、平台协议及规则阅读
        os.path.join(BASE_DIR, "cases", "JRYG_test_ios_settings.py"),
        # 打錶的士：現金 / 電子支付后付（Alipay HK、银行卡）
        os.path.join(BASE_DIR, "cases", "JRYG_test_ios_meter_cash_order.py"),
        os.path.join(BASE_DIR, "cases", "JRYG_test_ios_meter_epayment_bankcard_order.py"),
        os.path.join(BASE_DIR, "cases", "JRYG_test_ios_meter_epayment_alipay_order.py"),
        # 包車價的士：Alipay HK / 信用卡/扣帳卡
        os.path.join(BASE_DIR, "cases", "JRYG_test_ios_charter_alipay_order.py"),
        os.path.join(BASE_DIR, "cases", "JRYG_test_ios_charter_bankcard_order.py"),
        # 網約車經濟型：Alipay HK / 信用卡/扣帳卡
        os.path.join(BASE_DIR, "cases", "JRYG_test_ios_online_alipay_order.py"),
        os.path.join(BASE_DIR, "cases", "JRYG_test_ios_online_bankcard_order.py"),
    ]

    if options.case:
        case_path = Path(options.case)
        if not case_path.is_absolute():
            case_path = Path(BASE_DIR) / case_path
        case_path = case_path.resolve()
        if case_path.parent != Path(BASE_DIR) / "cases" or not case_path.name.startswith("JRYG_test_ios_") or case_path.suffix != ".py" or not case_path.is_file():
            print("[错误 -ios] --case必须指定本项目cases内存在的iOS场景文件！")
            return 2

    # 共享基线不变；iOS批量按包车两例→打表三例顺序运行。
    batch_files = batch_order(ios_test_files)
    if options.retry_failed:
        retry_files = _collect_failed_cases(report_root=Path(REPORT_DIR), all_cases=batch_files)
        if not retry_files:
            print("[retry-failed] 未找到失败的用例，或上次批次全部通过；无需重跑。")
            return 0
        print(f"[retry-failed] 只跑上次失败的 {len(retry_files)} 个场景："
              + " → ".join(Path(f).stem.replace("JRYG_test_ios_", "") for f in retry_files), flush=True)
        selected_files = retry_files
    elif options.case:
        selected_files = [str(case_path)] if options.case else batch_files if options.batch else ios_test_files
    else:
        selected_files = batch_files if options.batch else ios_test_files
    missing = [path for path in selected_files if not Path(path).is_file()]
    if missing:
        print(f"[错误 -ios] 用例文件缺失，不能缩减批次冒充全部执行：{missing}")
        return 2
    existing_files = selected_files
    read_only = any(arg in ("--collect-only", "--co", "--help", "-h") for arg in extra_args)
    api_config = None
    if not read_only:
        api_config = {"enabled": False}
        if not options.no_api_catalog:
            try:
                from ui_framework.JRYG_api_catalog import load_config
                api_config = load_config(options.api_namespace)
            except Exception as exc:
                print(f"[接口采集] 配置加载失败（{type(exc).__name__}），本轮禁用采集，不影响 UI 测试。", flush=True)
    if options.batch or options.retry_failed:
        if options.batch:
            print("[顺序] 包车Alipay HK → 包车银行卡 → 打表电子支付Alipay HK → 打表电子支付银行卡 → 打表现金 → 网约车Alipay HK → 网约车银行卡", flush=True)
        if not read_only:
            return run_batch(existing_files, extra_args, report_dir=options.api_output, api_config=api_config)

    # 组装 pytest 参数
    pytest_args = [
        "-c", os.path.join(BASE_DIR, "pytest.ini"),  # 指定 pytest 配置文件
        "-v", "-s",                                   # 详细输出 + 不捕获 print
    ] + existing_files

    # 非 collect-only 模式时生成 HTML 报告
    if not any(arg in ("--collect-only", "--co") for arg in extra_args):
        pytest_args.extend([f"--html={report_file}", "--self-contained-html"])
        print(f"输出香港 iOS UI 测试报告: {report_file}")

    gate = CompletedOrderGate(retry_reopen_app=options.retry_reopen_app) if options.batch_result and not read_only else None
    if gate is not None:
        gate.is_non_order = any("settings" in Path(f).name for f in existing_files)
    capture = None
    plugins = [gate] if gate is not None else []
    if api_config is not None and api_config.get("enabled"):
        from ui_framework.JRYG_ui_trace import UITracePlugin
        api_dir = Path(options.api_output) if options.api_output else Path(REPORT_DIR) / "api_runs" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        capture = UITracePlugin(api_dir)
        plugins.append(capture)
        print(f"[接口采集] 香港 {api_config['namespace']}，报告目录：{api_dir}")
    try:
        exit_code = pytest.main(pytest_args + extra_args, plugins=plugins)
    finally:
        if capture is not None:
            try:
                from ui_framework.JRYG_api_catalog import finish_capture
                print(f"[接口清单] {finish_capture(capture, api_config)}", flush=True)
            except (Exception, KeyboardInterrupt) as exc:
                print(f"[接口报告] 生成失败（{type(exc).__name__}），不影响 UI 测试退出码，不重跑订单。", flush=True)
    if gate is not None:
        if gate.interrupted:
            exit_code = 130
        if exit_code == 0 and not gate.is_non_order and (len(gate.completed_orders) != 1 or gate.failures):
            exit_code = 1
            print("[失败] 用例被跳过、存在阶段失败或没有完成订单，保存结果；父进程核验订单状态后决定是否停止批次。")
        elif exit_code == 0 and gate.is_non_order and gate.failures:
            exit_code = 1
            print("[失败] 非订单用例存在阶段失败，保存结果。")
        if exit_code != 0 and not gate.failures:
            gate.failures.append(failure_detail("runner", reason_code="child_failed"))
        result_file = Path(options.batch_result)
        result_file.write_text(json.dumps({"exit_code": int(exit_code), "completed_orders": gate.completed_orders,
                                          "failures": gate.failures,
                                          "order_resolution": gate.order_resolution,
                                          "blocks_new_orders": gate.blocks_new_orders is True,
                                          "retry_safe": (gate.retry_safe is True and not gate.completed_orders
                                                         and not gate.interrupted and not gate.blocks_new_orders
                                                         and gate.order_resolution is None),
                                          "reason": "; ".join(detail["reason"] for detail in gate.failures)},
                                          ensure_ascii=False, indent=2), encoding="utf-8")

    print("="*50)
    print("      JRYG 港版阳光出行 iOS 测试执行引擎 -ios (Completed)")
    print("="*50 + "\n")
    return exit_code

if __name__ == "__main__":
    # 直接运行此文件时，透传命令行参数给 run_tests
    sys.exit(run_tests(sys.argv[1:]))
