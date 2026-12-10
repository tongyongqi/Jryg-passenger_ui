#!/usr/bin/env python3
"""
微信小程序 UI 自动化测试框架 — 命令行入口

用法:
  python run.py check                          # 环境检查
  python run.py run -s <suite.json>            # 执行测试套件
  python run.py run -s examples/testcases/login_test_suite.json
"""

import argparse
import json
import shutil
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel

from config import config

console = Console()


def cmd_check() -> None:
    """环境检查"""
    console.print(Panel("[bold cyan]微信小程序 UI 自动化测试框架 — 环境检查[/bold cyan]"))

    # Python 依赖
    console.print("\n[bold cyan]Python 依赖检查[/bold cyan]\n")
    deps = [
        ("openai", "openai（备用）"),
        ("PIL", "Pillow"),
        ("yaml", "pyyaml"),
        ("loguru", "loguru"),
        ("rich", "rich"),
        ("pydantic", "pydantic"),
        ("dotenv", "python-dotenv"),
    ]
    all_ok = True
    for module, package in deps:
        try:
            __import__(module)
            console.print(f"  ✓ {package}")
        except ImportError:
            console.print(f"  ✗ {package} (pip install {package})")
            all_ok = False

    # Node.js 环境
    console.print("\n[bold cyan]Node.js 环境检查[/bold cyan]\n")
    node_path = shutil.which("node")
    npm_path = shutil.which("npm")
    if node_path:
        console.print(f"  ✓ node: {node_path}")
    else:
        console.print("  ✗ node 未安装（miniprogram-automator 需要 Node.js）")
        all_ok = False
    if npm_path:
        console.print(f"  ✓ npm: {npm_path}")
    else:
        console.print("  ✗ npm 未安装")
        all_ok = False

    bridge_dir = Path(config.root_dir) / "bridge"
    node_modules = bridge_dir / "node_modules" / "miniprogram-automator"
    if node_modules.exists():
        console.print("  ✓ miniprogram-automator (npm 包已安装)")
    else:
        console.print("  ⚠ miniprogram-automator (npm 包未安装，首次连接时自动安装)")
        console.print(f"    手动安装: cd {bridge_dir} && npm install")

    # 微信开发者工具
    console.print("\n[bold cyan]微信开发者工具配置[/bold cyan]\n")
    if config.engine.cli_path:
        if Path(config.engine.cli_path).exists():
            console.print(f"  ✓ CLI 路径: {config.engine.cli_path}")
        else:
            console.print(f"  ⚠ CLI 路径不存在: {config.engine.cli_path}")
            all_ok = False
    else:
        console.print("  ✗ CLI 路径未配置（.env: WECHAT_CLI_PATH）")
        all_ok = False

    if config.engine.project_path:
        if Path(config.engine.project_path).exists():
            console.print(f"  ✓ 项目路径: {config.engine.project_path}")
        else:
            console.print(f"  ⚠ 项目路径不存在: {config.engine.project_path}")
    else:
        console.print("  ✗ 项目路径未配置（.env: MINIPROGRAM_PROJECT_PATH）")
        all_ok = False

    console.print(f"  端口: {config.engine.port}")

    # 目录
    console.print("\n[bold cyan]输出目录[/bold cyan]\n")
    config.ensure_dirs()
    console.print(f"  ✓ 截图目录: {Path(config.root_dir) / config.screenshot.dir}")
    console.print(f"  ✓ 报告目录: {Path(config.root_dir) / config.report.dir}")

    # 总结
    if all_ok:
        console.print("\n[green]✓ 环境检查通过[/green]\n")
    else:
        console.print("\n[yellow]⚠ 部分配置缺失，请按提示修复[/yellow]\n")


def cmd_run(suite_path: str) -> None:
    """执行测试套件"""
    from runner.test_runner import TestRunner

    runner = TestRunner()
    report = runner.run_suite(suite_path)

    if report.failed_cases > 0:
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="微信小程序 UI 自动化测试框架",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", help="子命令")

    sub.add_parser("check", help="环境检查")

    run_parser = sub.add_parser("run", help="执行测试套件")
    run_parser.add_argument("-s", "--suite", required=True, help="测试套件 JSON 文件路径")

    args = parser.parse_args()

    if args.command == "check":
        cmd_check()
    elif args.command == "run":
        cmd_run(args.suite)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
