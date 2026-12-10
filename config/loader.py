"""
配置加载器 — 从 YAML + .env 读取配置，提供全局单例
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv


# 项目根目录（向上找到不含 __init__.py 的目录）
_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class EngineConfig:
    """执行引擎配置"""
    cli_path: str = ""
    project_path: str = ""
    port: int = 9421
    timeout: int = 30000


@dataclass
class ScreenshotConfig:
    """截图配置"""
    dir: str = "screenshots"
    quality: int = 80
    max_width: int = 1280


@dataclass
class ReportConfig:
    """报告配置"""
    dir: str = "reports"
    format: str = "html"


@dataclass
class ExecutionConfig:
    """执行配置"""
    step_wait: float = 0.5
    element_timeout: int = 10
    poll_interval: float = 0.3
    screenshot_on_fail: bool = True
    retry_count: int = 0


@dataclass
class AppConfig:
    """全局配置"""
    root_dir: str = str(_ROOT)
    engine: EngineConfig = field(default_factory=EngineConfig)
    screenshot: ScreenshotConfig = field(default_factory=ScreenshotConfig)
    report: ReportConfig = field(default_factory=ReportConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)

    def ensure_dirs(self) -> None:
        """确保输出目录存在"""
        Path(self.root_dir, self.screenshot.dir).mkdir(parents=True, exist_ok=True)
        Path(self.root_dir, self.report.dir).mkdir(parents=True, exist_ok=True)


def load() -> AppConfig:
    """加载配置（YAML + .env 环境变量覆盖）"""
    # 加载 .env
    env_path = Path(_ROOT, ".env")
    if env_path.exists():
        load_dotenv(env_path)

    # 读取 YAML
    yaml_path = Path(_ROOT, "config", "settings.yaml")
    data: dict = {}
    if yaml_path.exists():
        with open(yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    cfg = AppConfig()

    # 引擎配置（环境变量优先）
    eng_data = data.get("engine", {})
    cfg.engine = EngineConfig(
        cli_path=os.getenv("WECHAT_CLI_PATH", eng_data.get("cli_path", "")),
        project_path=os.getenv("MINIPROGRAM_PROJECT_PATH", eng_data.get("project_path", "")),
        port=int(os.getenv("AUTOMATOR_PORT", eng_data.get("port", 9421))),
        timeout=eng_data.get("timeout", 30000),
    )

    # 截图配置
    ss_data = data.get("screenshot", {})
    cfg.screenshot = ScreenshotConfig(
        dir=os.getenv("SCREENSHOT_DIR", ss_data.get("dir", "screenshots")),
        quality=ss_data.get("quality", 80),
        max_width=ss_data.get("max_width", 1280),
    )

    # 报告配置
    rep_data = data.get("report", {})
    cfg.report = ReportConfig(
        dir=os.getenv("REPORT_DIR", rep_data.get("dir", "reports")),
        format=rep_data.get("format", "html"),
    )

    # 执行配置
    exe_data = data.get("execution", {})
    cfg.execution = ExecutionConfig(
        step_wait=exe_data.get("step_wait", 0.5),
        element_timeout=exe_data.get("element_timeout", 10),
        poll_interval=exe_data.get("poll_interval", 0.3),
        screenshot_on_fail=exe_data.get("screenshot_on_fail", True),
        retry_count=exe_data.get("retry_count", 0),
    )

    return cfg


# 全局配置单例
config = load()
