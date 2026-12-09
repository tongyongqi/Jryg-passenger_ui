#!/usr/bin/env python3
"""定时任务入口：执行香港乘客端Android主流程，完成后发送钉钉通知。

使用方式：
  直接运行：.venv/bin/python hk_passenger_android_scheduled.py
  定时调度：通过 macOS launchd 或 crontab 定时调用本脚本

环境变量（可选）：
  DINGTALK_WEBHOOK       钉钉机器人 Webhook URL
  DINGTALK_SECRET        钉钉加签密钥
  DINGTALK_AT_MOBILES    需要 @ 的手机号（逗号分隔）

退出码：
  0  全部场景通过
  1  存在失败
  2  环境错误（未找到 Python 或启动脚本）
  3  业务通过但钉钉通知未确认成功
"""

import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime


def main(argv=None) -> int:
    project = Path(__file__).resolve().parent
    args = list(sys.argv[1:] if argv is None else argv)
    read_only = any(arg in ("--collect-only", "--co", "--help", "-h")
                    or arg.startswith("--collect-only=") for arg in args)
    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[定时任务] Android自动化开始：{started_at}", flush=True)
    python = project / ".venv/bin/python3"
    if not python.is_file() or not os.access(python, os.X_OK):
        python = project / ".venv/bin/python"
    entry = project / "hk_passenger_android_main_flow.py"
    environment_error = not python.is_file() or not os.access(python, os.X_OK) or not entry.is_file()

    # 确保报告目录存在，找到最新的 batch_result.json
    report_dir = project / "report"
    batches_dir = report_dir / "batches"

    # 记录运行前的最新 batch 目录，运行后找到新的
    existing_batches = set()
    if batches_dir.is_dir():
        existing_batches = {d.name for d in batches_dir.iterdir() if d.is_dir()}

    env = os.environ.copy()
    env["HK_ANDROID_PYTHON"] = str(python)
    env["HK_ANDROID_DINGTALK_OWNER"] = "scheduled"
    if environment_error:
        print("[定时任务] Python环境或启动入口不可用", file=sys.stderr)
        exit_code = 2
    else:
        try:
            exit_code = subprocess.call(
                [str(python), str(entry), *args], cwd=str(project), env=env,
            )
        except OSError as exc:
            print(f"[定时任务] 启动失败：{type(exc).__name__}", file=sys.stderr)
            exit_code = 2

    finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[定时任务] Android自动化结束：{finished_at}，退出码={exit_code}", flush=True)
    if read_only:
        print("[定时任务] 仅收集或帮助模式，不发送钉钉通知", flush=True)
        return exit_code

    # 查找本次运行产生的 batch_result.json
    batch_result_path = None
    if batches_dir.is_dir():
        new_batches = [d for d in batches_dir.iterdir()
                       if d.is_dir() and d.name not in existing_batches]
        if len(new_batches) == 1:
            result_file = new_batches[0] / "batch_result.json"
            if result_file.is_file():
                batch_result_path = str(result_file)

    sent = False
    try:
        from passenger_android_core.JRYG_dingtalk_notify import notifications_enabled, send_batch_result, send_text

        if not notifications_enabled():
            if batch_result_path:
                print(f"[定时任务] 批量结果：{batch_result_path}", flush=True)
            print("[钉钉通知] 调试期间已暂停发送，仅保留本地报告", flush=True)
            return exit_code
        if batch_result_path:
            print(f"[定时任务] 批量结果：{batch_result_path}", flush=True)
            sent = send_batch_result(batch_result_path) is True
        else:
            print("[定时任务] 未找到唯一的本次结果文件，发送状态通知", flush=True)
            sent = send_text(
                f"香港乘客端Android定时自动化\n"
                f"开始：{started_at}\n"
                f"结束：{finished_at}\n"
                f"退出码：{exit_code}\n"
                "未找到唯一的本次批量结果，请核查运行日志；未重跑订单或付款。"
            ) is True
    except Exception as exc:
        print(f"[定时任务] 钉钉通知异常：{type(exc).__name__}", file=sys.stderr)
    if not sent:
        print(f"[定时任务] 钉钉发送未确认成功，业务退出码={exit_code}；不重跑测试或付款", file=sys.stderr, flush=True)
        return exit_code if exit_code != 0 else 3
    print("[定时任务] 钉钉群通知发送成功", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
