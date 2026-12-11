#!/bin/bash
set -euo pipefail

PROJECT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
LABEL="com.jryg.hk-ios.wake-guard"
SOURCE="$PROJECT/runners/$LABEL.plist"
DESTINATION="$HOME/Library/LaunchAgents/$LABEL.plist"
MODE="${1:---check}"

if [[ "$#" -gt 1 || ( "$MODE" != "--check" && "$MODE" != "--install" && "$MODE" != "--update" ) ]]; then
    echo "用法：bash runners/JRYG_install_wake_guard_ios.sh [--check|--install|--update]"
    exit 2
fi
if [[ "$(uname -s)" != "Darwin" || "$(id -u)" -eq 0 ]]; then
    echo "请由已登录的普通macOS用户运行，不使用sudo。"
    exit 2
fi
/usr/bin/plutil -lint "$SOURCE"
if [[ "$(/usr/bin/plutil -extract Label raw -o - "$SOURCE")" != "$LABEL" ]]; then
    echo "防休眠任务Label不一致，停止。"
    exit 2
fi
if [[ "$MODE" == "--check" ]]; then
    echo "等待期保护：每天14:10运行系统caffeinate，15分钟后退出；只读检查，不执行订单或付款。"
    exit 0
fi

DOMAIN="gui/$(id -u)"
LOADED=false
if JOB=$(/bin/launchctl print "$DOMAIN/$LABEL" 2>/dev/null); then
    LOADED=true
fi
if [[ "$MODE" == "--install" && ( "$LOADED" == true || -e "$DESTINATION" || -L "$DESTINATION" ) ]]; then
    echo "已有防休眠任务，未覆盖；请使用--update。"
    exit 2
fi
if [[ -e "$DESTINATION" || -L "$DESTINATION" ]]; then
    if [[ ! -f "$DESTINATION" || -L "$DESTINATION" || "$(/usr/bin/stat -f %u "$DESTINATION")" != "$(id -u)" ]]; then
        echo "既有防休眠配置不是当前用户的普通文件，停止。"
        exit 2
    fi
    if [[ "$(/usr/bin/plutil -extract Label raw -o - "$DESTINATION")" != "$LABEL" ]]; then
        echo "既有防休眠配置Label不一致，停止。"
        exit 2
    fi
elif [[ "$LOADED" == true ]]; then
    echo "已加载防休眠任务但配置缺失，停止，不卸载未知任务。"
    exit 2
fi
outside_guard_window() {
    local HOUR MINUTE CURRENT
    HOUR=$(/bin/date +%H)
    MINUTE=$(/bin/date +%M)
    CURRENT=$((10#$HOUR * 60 + 10#$MINUTE))
    local CONFIG H M START
    for CONFIG in "$SOURCE" "$DESTINATION"; do
        [[ -f "$CONFIG" ]] || continue
        H=$(/usr/bin/plutil -extract StartCalendarInterval.Hour raw -o - "$CONFIG")
        M=$(/usr/bin/plutil -extract StartCalendarInterval.Minute raw -o - "$CONFIG")
        START=$((10#$H * 60 + 10#$M))
        if (( CURRENT >= START && CURRENT < START + 15 )); then
            echo "处于新或旧防休眠窗口，停止更新，不中断防休眠。"
            return 1
        fi
    done
}
outside_guard_window || exit 2
/bin/mkdir -p "$HOME/Library/LaunchAgents" "$PROJECT/logs/scheduled"
if [[ -f "$DESTINATION" ]]; then
    BACKUP="$DESTINATION.backup.$(/bin/date +%Y%m%d-%H%M%S)"
    if [[ -e "$BACKUP" ]]; then
        echo "备份已存在，停止，不覆盖。"
        exit 2
    fi
    /bin/cp -p "$DESTINATION" "$BACKUP"
    /bin/chmod 600 "$BACKUP"
    echo "原防休眠任务已备份：$BACKUP"
fi
outside_guard_window || exit 2
if [[ "$LOADED" == true ]]; then
    JOB=$(/bin/launchctl print "$DOMAIN/$LABEL")
    if printf '%s\n' "$JOB" | /usr/bin/grep -Eq '^[[:space:]]*(pid =|state = running)'; then
        echo "防休眠任务正在运行，停止更新，不终止保护。"
        exit 2
    fi
    /bin/launchctl bootout "$DOMAIN/$LABEL"
fi
/bin/cp "$SOURCE" "$DESTINATION"
/bin/chmod 600 "$DESTINATION"
if ! /bin/launchctl bootstrap "$DOMAIN" "$DESTINATION"; then
    echo "防休眠任务加载失败；配置已保留，请检查LaunchAgents。未执行订单，未自动重试。"
    exit 2
fi
echo "已启用每日14:10等待期防休眠，持续15分钟；加载时不立即运行，不修改订单计划。"
