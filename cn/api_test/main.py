"""
JRYG 接口自动化测试 —— 入口
"""
import path_setup  # noqa: F401  — 引导 shared/ 模块路径

from shared.core.api_framework import ApiTestFramework

if __name__ == "__main__":
    framework = ApiTestFramework(os.path.join(os.path.dirname(__file__), "config"))
    framework.run()
