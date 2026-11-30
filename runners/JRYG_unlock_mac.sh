#!/bin/bash
# 从钥匙串读取电脑密码并解锁屏幕；密码不硬编码、不落盘、不输出。
# 依赖：钥匙串条目 jryg-hk-ios:mac-unlock (acct=tongyongqi)
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

SERVICE="jryg-hk-ios:mac-unlock"
ACCOUNT="tongyongqi"

# 检查当前是否已锁屏（用 ioreg 检测，不依赖 Python Quartz 模块）
LOCKED=$(/usr/sbin/ioreg -n Root -d 1 -r -k IOConsoleLocked 2>/dev/null | /usr/bin/grep -o '"IOConsoleLocked" = [A-Za-z]*' | /usr/bin/awk -F'= ' '{print $2}')

if [[ "$LOCKED" == "No" ]]; then
    echo "[解锁] 屏幕已解锁，无需操作"
    exit 0
fi

if [[ "$LOCKED" != "Yes" ]]; then
    echo "[解锁] 无法确认锁屏状态（IOConsoleLocked=$LOCKED），尝试解锁" >&2
fi

echo "[解锁] 检测到屏幕已锁定，正在通过 AppleScript 解锁..."

# 从钥匙串读取密码（不输出到日志）
PASSWORD=$(/usr/bin/security find-generic-password -a "$ACCOUNT" -s "$SERVICE" -w 2>/dev/null)
if [[ -z "$PASSWORD" ]]; then
    echo "[解锁] 钥匙串中未找到电脑密码（service=$SERVICE account=$ACCOUNT）；请运行 install 脚本或手动添加。" >&2
    exit 1
fi

# 通过 AppleScript 输入密码解锁屏幕
# 先唤醒屏幕，等待密码输入框出现，再输入密码回车
if ! /usr/bin/osascript -e "
tell application \"System Events\"
    key code 103
    delay 2
    delay 0.5
    keystroke \"$PASSWORD\"
    delay 0.5
    key code 36
    delay 2
end tell
" 2>&1; then
    echo "[解锁] AppleScript 解锁失败；可能需要手动授权辅助功能权限（系统设置 > 隐私与安全 > 辅助功能）" >&2
    exit 2
fi

# 等待解锁完成
sleep 2

# 再次检查解锁状态
LOCKED_AFTER=$(/usr/sbin/ioreg -n Root -d 1 -r -k IOConsoleLocked 2>/dev/null | /usr/bin/grep -o '"IOConsoleLocked" = [A-Za-z]*' | /usr/bin/awk -F'= ' '{print $2}')

if [[ "$LOCKED_AFTER" == "No" ]]; then
    echo "[解锁] 屏幕解锁成功"
    exit 0
elif [[ "$LOCKED_AFTER" == "Yes" ]]; then
    echo "[解锁] 屏幕仍处于锁定状态" >&2
    exit 3
else
    echo "[解锁] 解锁后无法确认锁屏状态（IOConsoleLocked=$LOCKED_AFTER）" >&2
    exit 3
fi
