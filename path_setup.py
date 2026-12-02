"""
路径引导模块 — 确保所有脚本都能找到 shared/ 下的通用模块

用法（在 hk/ 或 cn/ 下的脚本顶部添加）:
    import path_setup  # noqa: F401  — 自动将项目根目录加入 sys.path

之后即可:
    from shared.logger.xxx import xxx
    from shared.config_common import config_common
    from shared.login_common import login_common
"""
import os, sys
_root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ''))
if _root_dir not in sys.path:
    sys.path.insert(0, _root_dir)

import os
import sys

# 当前文件在项目根目录，直接加入
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
