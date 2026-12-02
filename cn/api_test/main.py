"""
JRYG 接口自动化测试 —— 入口
"""

import os, sys
_root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
if _root_dir not in sys.path:
    sys.path.insert(0, _root_dir)

from shared.core.api_framework import ApiTestFramework

if __name__ == "__main__":
    framework = ApiTestFramework(os.path.join(os.path.dirname(__file__), "config"))
    framework.run()
