#!/usr/bin/env python3
"""兼容已有定时任务，委托香港安卓主流程自动收集入口。"""

from pathlib import Path
import runpy


if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).resolve().with_name("hk_passenger_android_main_flow.py")), run_name="__main__")
