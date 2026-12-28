"""香港Android运行器，独立场景顺序、批次完成凭据及失败即停规则。"""

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from passenger_android_core.JRYG_dir_init import init_all_dirs
from passenger_android_core.JRYG_config import REPORT_DIR, SETTINGS
from passenger_android_core import JRYG_shared
from passenger_android_core.JRYG_scenarios import is_scenario, scenario_nodes
from passenger_android_core.JRYG_run_main_android import CompletedOrderGate, batch_order, run_batch
from passenger_android_core.JRYG_android_device_guard import sleep_android_screen, sleep_mac_display


def run_case(nodeid, extra_args):
    """每轮独立进程创建/释放Appium会话，中断时等待清理，不启动下一例。"""
    process = subprocess.Popen([sys.executable, str(BASE_DIR / "JRYG_run_main.py"),
                                "--case", nodeid, *extra_args], cwd=BASE_DIR, start_new_session=True)
    try:
        return process.wait()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def run_tests(argv=None):
    interrupted_code = None

    def interrupt(signum, frame):
        nonlocal interrupted_code
        interrupted_code = 128 + signum
        raise KeyboardInterrupt

    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGTSTP)}
    try:
        for sig in previous:
            signal.signal(sig, interrupt)
        exit_code = _run_tests(argv)
        return interrupted_code if interrupted_code is not None else exit_code
    except KeyboardInterrupt:
        return interrupted_code if interrupted_code is not None else 130
    except BaseException:
        raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        # _sleep_screens_after_run(argv)  # 已注释：失败/结束后熄屏逻辑暂不启用


def _sleep_screens_after_run(argv=None):
    """自动化结束后（含报错/中断）主动熄灭 Android 设备和 Mac 电脑屏幕。

    批量模式中的子进程（--batch-result）跳过熄屏，避免用例间反复熄屏；
    仅批量父进程或单例模式结束时执行熄屏。

    # 已注释：以下熄屏逻辑暂不启用
    argv = list(argv or [])
    # 子进程由批量父进程通过 --batch-result 启动，不在此处熄屏
    if any(arg == "--batch-result" or arg.startswith("--batch-result=") for arg in argv):
        return
    # 仅收集模式不操作设备，不熄屏
    if any(arg in ("--collect-only", "--co", "--help", "-h") for arg in argv):
        return
    try:
        udid = SETTINGS.get("device", {}).get("udid")
        if udid:
            sleep_android_screen(udid)
    except Exception as exc:
        print(f"[熄屏] Android 熄屏失败：{exc}", flush=True)
    try:
        sleep_mac_display()
    except Exception as exc:
        print(f"[熄屏] Mac 熄屏失败：{exc}", flush=True)
    """
    pass


def _run_tests(argv=None):
    init_all_dirs()
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--case")
    parser.add_argument("--batch", action="store_true")
    parser.add_argument("--report-file")
    parser.add_argument("--batch-result", help=argparse.SUPPRESS)
    options, extra_args = parser.parse_known_args(list(argv or []))
    if options.batch_result:
        if (options.batch or not options.case or "::" not in options.case
                or not is_scenario(options.case)):
            print("[错误] 批量完成凭据只能由独立真机节点输出。")
            return 2
        selected = [str(BASE_DIR / options.case)]
    else:
        try:
            selected = scenario_nodes(case=options.case)
        except RuntimeError as exc:
            print(f"[错误] {exc}")
            return 2
        if not selected:
            print("[错误] 未匹配真机场景，请指定文件、类名、唯一方法名或完整节点。")
            return 2
        if options.batch:
            selected = batch_order(selected)
        print(f"[Android] 本次选中 {len(selected)} 条真机用例", flush=True)
    read_only = any(arg in ("--collect-only", "--co", "--help", "-h") for arg in extra_args)
    if options.batch and not read_only:
        if os.environ.get("HK_ANDROID_DINGTALK_OWNER"):
            return run_batch(selected, extra_args, run_case=run_case, report_dir=REPORT_DIR, platform="android")
        from passenger_android_core.JRYG_dingtalk_notify import send_batch_result, send_text

        results = []
        os.environ["HK_ANDROID_DINGTALK_OWNER"] = "batch"
        try:
            exit_code = run_batch(selected, extra_args, run_case=run_case, report_dir=REPORT_DIR,
                                  platform="android", result_callback=results.append)
        finally:
            os.environ.pop("HK_ANDROID_DINGTALK_OWNER", None)
        try:
            sent = (send_batch_result(str(results[0])) if len(results) == 1 else send_text(
                f"香港乘客端Android自动化（{len(selected)}场景）\n退出码：{exit_code}\n"
                "本次未生成批次报告，请核查运行日志；不重跑订单或付款。"
            )) is True
        except Exception as exc:
            print(f"[钉钉通知] 发送异常：{type(exc).__name__}", file=sys.stderr)
            sent = False
        if not sent:
            print(f"[钉钉通知] 发送未确认成功，业务退出码={exit_code}；不重跑测试或付款", file=sys.stderr)
        return exit_code if exit_code != 0 or sent else 3
    report_file = str(Path(options.report_file).resolve()) if options.report_file else str(
        Path(REPORT_DIR) / "JRYG_test_report_hk.html")
    pytest_args = ["-c", str(BASE_DIR / "pytest.ini"), "-v", "-s", *selected]
    if not read_only:
        pytest_args.extend([f"--html={report_file}", "--self-contained-html"])
    gate = CompletedOrderGate(selected[0]) if options.batch_result and not read_only else None
    exit_code = pytest.main(pytest_args + extra_args, plugins=[gate] if gate is not None else [])
    if gate is not None:
        if exit_code == 0 and not gate.passed:
            print("[停止] 指定用例未完整通过，跳过或预期失败不能计为成功。")
            exit_code = 1
        Path(options.batch_result).write_text(json.dumps(
            {"exit_code": int(exit_code), "completed_orders": gate.completed_orders,
             "passed_nodeid": gate.nodeid if exit_code == 0 else None},
            ensure_ascii=False, indent=2), encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    sys.exit(run_tests(sys.argv[1:]))
