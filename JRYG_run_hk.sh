#!/bin/bash
# 香港Android启动入口：运行五个独立订单场景，可用--case文件名选择单例。
# 帮助/仅收集模式跳过ADB探测；不启动抓包服务，原样传递pytest退出码。
set -u

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$BASE_DIR" || exit 1

if [ -x "$BASE_DIR/.venv/bin/python3" ]; then
    PYTHON="$BASE_DIR/.venv/bin/python3"
elif [ -x "$BASE_DIR/../.venv/bin/python3" ]; then
    PYTHON="$BASE_DIR/../.venv/bin/python3"
else
    PYTHON="python3"
fi

for arg in "$@"; do
    case "$arg" in
        --collect-only|--co|--help|-h)
            exec "$PYTHON" "$BASE_DIR/JRYG_run_main.py" "$@"
            ;;
    esac
done

echo "JRYG 港版 Android UI 自动化 -android"
if ! command -v adb >/dev/null 2>&1; then
    echo "[错误] 未检测到 adb，请配置 Android SDK。"
    exit 1
fi
adb devices || exit 1

"$PYTHON" "$BASE_DIR/JRYG_run_main.py" "$@"
exit_code=$?

# 已注释：失败/结束后熄灭 Mac 显示器逻辑暂不启用
# if command -v pmset >/dev/null 2>&1; then
#     /usr/bin/pmset displaysleepnow 2>/dev/null || true
# fi

if [ -f "$BASE_DIR/report/JRYG_test_report_hk.html" ]; then
    echo "[报告] file://$BASE_DIR/report/JRYG_test_report_hk.html"
fi
exit "$exit_code"
