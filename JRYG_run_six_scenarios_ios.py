#!/usr/bin/env python3
"""香港iOS包车与打表批量入口；保留原文件名，当前执行七个场景。

直接运行或由明确授权的launchd调度器调用时发送钉钉摘要；调试传入--no-dingtalk强制静默。
传入--collect-only只收集用例，不准备设备或执行订单。
"""

import os
from pathlib import Path
import sys
from typing import Optional, Sequence


def main(argv: Optional[Sequence[str]] = None, *, manual_run: bool = False) -> int:
    project = Path(__file__).resolve().parent
    python = project / ".venv/bin/python"
    runner = project / "runners/JRYG_run_hk_ios.sh"
    if sys.platform != "darwin":                                   
        print("错误：iOS真机自动化需要在macOS上运行。", file=sys.stderr)
        return 2
    if not python.is_file() or not os.access(python, os.X_OK):
        print(f"错误：未找到iOS自动化Python环境：{python}", file=sys.stderr)
        return 2
    if not runner.is_file():
        print(f"错误：未找到iOS自动化启动脚本：{runner}", file=sys.stderr)
        return 2

    args = list(sys.argv[1:] if argv is None else argv)
    environment = os.environ.copy()
    scheduled_run = (environment.get("HK_IOS_DINGTALK_SOURCE") == "JRYG_run_scheduled_ios.py"
                     and bool(environment.get("HK_IOS_SCHEDULE_NOTIFICATION_MARKER"))
                     and not environment.get("HK_IOS_SCHEDULE_SCOPE"))
    silent = not (manual_run or scheduled_run) or "--no-dingtalk" in args or any(
        arg in args for arg in ("--collect-only", "--co", "--help", "-h", "--retry-failed", "--charter-bankcard-only")
    )
    args = [arg for arg in args if arg != "--no-dingtalk"]
    if environment.get("HK_IOS_SCHEDULE_SCOPE") or (
            environment.get("HK_IOS_SCHEDULE_NOTIFICATION_MARKER") and not scheduled_run):
        silent = True
    environment["HK_IOS_DINGTALK_SOURCE"] = ("" if silent else
        "JRYG_run_scheduled_ios.py" if scheduled_run else Path(__file__).name)
    if silent:
        environment["HK_IOS_DINGTALK_ENABLED"] = "0"
    else:
        environment.setdefault("HK_IOS_DINGTALK_ENABLED", "1")
    print("[钉钉报告] 本次静默，不发送群消息。" if environment["HK_IOS_DINGTALK_ENABLED"].strip().lower()
          not in ("1", "true", "yes", "on") else "[钉钉报告] 已授权入口：批次结束后发送一次摘要。", flush=True)
    if "--charter-bankcard-only" in args:
        if args != ["--charter-bankcard-only"]:
            print("银行卡单例模式不能与其他场景或参数组合。", file=sys.stderr)
            return 2
        from runners.JRYG_run_main_ios import run_batch
        from ui_framework.JRYG_api_catalog import load_config
        from ui_framework.JRYG_config import SETTINGS
        from urllib.parse import urlparse

        cfg = load_config("test")
        if cfg.get("namespace") != "test" or urlparse(SETTINGS["driver_api"]["base_url"]).hostname != "driver-test.sunlightmobility.hk":
            print("未确认香港 test 环境，停止单例执行。", file=sys.stderr)
            return 2
        case = project / "cases" / "JRYG_test_ios_charter_bankcard_order.py"
        return run_batch([str(case.resolve(strict=True))], [], platform="ios", api_config=cfg)
    retry_failed = "--retry-failed" in args
    if retry_failed:
        print("香港乘客端iOS：只跑上次批次失败的场景", flush=True)
        batch_arg = "--retry-failed"
    else:
        print("香港乘客端iOS：设置页三例 + 包车两例 + 打表三例 + 网约车两例（共十例）", flush=True)
        batch_arg = "--batch"
    print("乘客端 UI 下单与支付，司机按 driver_api.enabled 配置使用接口辅助；仅确认安全的失败可重试，不重复付款。", flush=True)
    print("请连接USB并信任开发者证书；会检测锁屏并尝试解锁，密码锁无法自动通过时请手动解锁。", flush=True)
    print(f"报告目录：{project / 'report/batches'}", flush=True)
    environment["HK_IOS_PYTHON"] = str(python)
    os.execve("/bin/bash", ["/bin/bash", str(runner), batch_arg, *args], environment)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(manual_run=True))
    except OSError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        raise SystemExit(2)
