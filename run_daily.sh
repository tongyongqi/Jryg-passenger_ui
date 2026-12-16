#!/bin/bash
# 每天早晨7点定时执行香港乘客端Android全场景自动化并发送钉钉群通知
# crontab: 0 7 * * * /bin/bash /Users/tongyongqi/Desktop/codebuddy-daima/JRYG_Passenger_UI_HK-android_副本/run_daily.sh

set -euo pipefail

PROJECT_DIR="/Users/tongyongqi/Desktop/codebuddy-daima/JRYG_Passenger_UI_HK-android_副本"
PYTHON="$PROJECT_DIR/.venv/bin/python3"
ENTRY="$PROJECT_DIR/hk_passenger_android_scheduled.py"
LOG_DIR="$PROJECT_DIR/logs"

# 确保 PATH 包含 adb 等工具
export PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/Users/tongyongqi/Downloads/platform-tools:/Users/tongyongqi/Library/Android/sdk/platform-tools:$PATH"

# 确保 Homebrew 环境变量（node/appium 等可能依赖）
if [ -f /opt/homebrew/bin/brew ]; then
    eval "$(/opt/homebrew/bin/brew shellenv)"
elif [ -f /usr/local/bin/brew ]; then
    eval "$(/usr/local/bin/brew shellenv)"
fi

# 日志目录
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/cron_daily_$(date +%Y%m%d).log"

echo "========================================" >> "$LOG_FILE"
echo "[cron] 定时任务启动：$(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"
echo "[cron] 项目目录：$PROJECT_DIR" >> "$LOG_FILE"
echo "[cron] Python：$PYTHON" >> "$LOG_FILE"
echo "[cron] PATH：$PATH" >> "$LOG_FILE"

# 检查 Android 设备连接
if ! adb devices | grep -q "device$"; then
    echo "[cron] 错误：未检测到已连接的 Android 设备，跳过执行" >> "$LOG_FILE"
    exit 2
fi

echo "[cron] 设备已连接，开始执行自动化" >> "$LOG_FILE"

# 执行主流程
"$PYTHON" "$ENTRY" >> "$LOG_FILE" 2>&1
EXIT_CODE=$?

echo "[cron] 自动化执行完成，退出码=$EXIT_CODE：$(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"
echo "========================================" >> "$LOG_FILE"

exit $EXIT_CODE
