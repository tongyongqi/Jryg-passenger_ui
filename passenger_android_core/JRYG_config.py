"""香港Android目录与YAML配置入口；导入时加载一次，不连接设备或热更新。"""

import os
import yaml

# 项目根目录 JRYG_Passenger_UI_HK-android
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 各核心目录路径
COMMON_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(BASE_DIR, "config")
CASES_DIR = os.path.join(BASE_DIR, "cases")
REPORT_DIR = os.path.join(BASE_DIR, "report")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
SCREENSHOTS_DIR = os.path.join(BASE_DIR, "screenshots")

# 全局配置文件路径
SETTINGS_FILE = os.path.join(CONFIG_DIR, "JRYG_settings.yaml")
LOG_FILE = os.path.join(LOGS_DIR, "JRYG_run.log")

def load_settings():
    """加载公共配置及不入库的本地覆盖；环境变量凭据优先。"""
    result = {}
    if os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            result = yaml.safe_load(f) or {}
    local_file = os.path.join(os.path.dirname(SETTINGS_FILE), "JRYG_settings.local.yaml")
    if os.path.exists(local_file):
        with open(local_file, "r", encoding="utf-8") as f:
            overrides = yaml.safe_load(f) or {}
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key].update(value)
            else:
                result[key] = value
    for section, variable in (("database", "JRYG_DATABASE_PASSWORD"), ("redis", "JRYG_REDIS_PASSWORD")):
        if variable in os.environ:
            result.setdefault(section, {})["password"] = os.environ[variable]
    return result

SETTINGS = load_settings()
