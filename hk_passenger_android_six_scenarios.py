#!/usr/bin/env python3
"""兼容已有定时任务，委托香港安卓五场景主流程入口。"""

from pathlib import Path
import runpy


if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).resolve().with_name("香港乘客安卓包车打表六场景.py")), run_name="__main__")
