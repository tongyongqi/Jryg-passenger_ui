#!/bin/bash
# ==============================================================================
# 港版 iOS 乘客端 UI 自动化测试启动脚本
# ==============================================================================
# 功能：
#   1. 检查依赖工具（xcrun/xcodebuild/iproxy/curl）
#   2. 从 YAML 配置读取设备 UDID 和 WDA 地址
#   3. 检测 WDA 是否已就绪，未就绪则自动启动 iproxy + xcodebuild
#   4. 执行 pytest 测试并输出 HTML 报告路径
# 普通运行可能创建订单及提交测试支付；--collect-only仅收集，不启动设备。
# 第三方WDA工程只用于设备服务，乘客/司机订单业务由Python用例通过UI操作。
#
# 用法：
#   ./runners/JRYG_run_hk_ios.sh --batch            # 包车两例→打表三例，逐例清理后等待10秒
#   ./runners/JRYG_run_hk_ios.sh                    # 兼容单pytest会话执行全部测试
#   ./runners/JRYG_run_hk_ios.sh --collect-only     # 仅收集用例不执行
#   ./runners/JRYG_run_hk_ios.sh --prepare-only     # 仅验证WDA就绪，不执行订单用例
#   ./runners/JRYG_run_hk_ios.sh --inspect-driver   # 打开司机App核对页面，不出车、接单或付款
#   ./runners/JRYG_run_hk_ios.sh -k meter_cash      # 按关键词筛选执行
#   ./runners/JRYG_run_hk_ios.sh --case cases/JRYG_test_ios_charter_alipay_order.py
# cases的直接Python入口同样委托本脚本准备WDA，只执行该文件。
# ==============================================================================
set -u  # 引用未定义变量时报错

# 脚本归档在runners；资源、虚拟环境和产物始终相对项目根定位。
BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$BASE_DIR" || exit 1

PREPARE_ONLY=0
INSPECT_DRIVER=0
for arg in "$@"; do
    if [ "$arg" = "--prepare-only" ]; then PREPARE_ONLY=1; fi
    if [ "$arg" = "--inspect-driver" ]; then INSPECT_DRIVER=1; fi
done
if [ "$PREPARE_ONLY" -eq 1 ] || [ "$INSPECT_DRIVER" -eq 1 ]; then
    if [ "$#" -ne 1 ]; then
        echo "[错误] --prepare-only和--inspect-driver须单独使用，不能与订单或批量参数混用。"
        exit 2
    fi
    set --
fi

# Python直接入口透传原解释器；Shell独立运行仍优先使用项目虚拟环境。
if [ -n "${HK_IOS_PYTHON:-}" ]; then
    if [ ! -x "$HK_IOS_PYTHON" ]; then
        echo "[错误] 指定的 Python 解释器不可执行: $HK_IOS_PYTHON"
        exit 1
    fi
    PYTHON="$HK_IOS_PYTHON"
elif [ -x "$BASE_DIR/.venv/bin/python3" ]; then
    PYTHON="$BASE_DIR/.venv/bin/python3"
elif [ -x "$BASE_DIR/../.venv/bin/python3" ]; then
    PYTHON="$BASE_DIR/../.venv/bin/python3"
else
    PYTHON="python3"
fi

# --collect-only/--co/--help/-h 参数直接透传，跳过环境检查
for arg in "$@"; do
    case "$arg" in
        --batch|--retry-failed|--collect-only|--co|--help|-h)
            exec "$PYTHON" "$BASE_DIR/runners/JRYG_run_main_ios.py" "$@"
            ;;
    esac
done

"$PYTHON" -m ui_framework.JRYG_device_guard --mac-only --hold-pid "$$" || exit 1

# 检查依赖工具是否已安装
echo "JRYG 港版 iOS UI 自动化 -ios"
for tool in xcrun xcodebuild iproxy curl lsof; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "[错误] 缺少工具: $tool"
        exit 1
    fi
done

# 从 YAML 配置读取设备 UDID 和 WDA 地址
DEVICE_UDID=$("$PYTHON" -c 'from ui_framework.JRYG_config import SETTINGS; print(SETTINGS["device"]["udid"])') || exit 1
WDA_URL=$("$PYTHON" -c 'from ui_framework.JRYG_config import SETTINGS; print(SETTINGS["device"]["wda_url"])') || exit 1

# 验证设备已连接
if ! xcrun devicectl device info details -d "$DEVICE_UDID" --timeout 20 >/dev/null; then
    echo "[错误] iPhone连接检查未通过，停止，不启动订单用例。"
    echo "请提前连接USB、解锁iPhone并确认信任此电脑及开发者模式；Mac运行时可保持锁屏。"
    exit 1
fi

# 创建日志目录
mkdir -p "$BASE_DIR/logs"

set -m
IPROXY_PID=""
XCODE_PID=""
TEST_PID=""

# 清理所有遗留的 8100 端口相关进程（iproxy、xcodebuild、WebDriverAgent）
# 每次脚本启动时和退出时都会调用，确保无孤儿进程残留
scavenge_port_8100() {
    local pid listener_command listener_state
    # 清理所有占用 8100 端口的进程（不限 iproxy 命令格式）
    for pid in $(lsof -nP -t -iTCP:8100 -sTCP:LISTEN 2>/dev/null || true); do
        listener_command=$(ps -p "$pid" -o command= 2>/dev/null || true)
        listener_state=$(ps -p "$pid" -o stat= 2>/dev/null | tr -d ' ')
        if kill -0 "$pid" 2>/dev/null; then
            echo "[清理] 结束占用8100端口的遗留进程 $pid ($listener_command)"
            kill -KILL "$pid" 2>/dev/null || true
        fi
    done
    # 清理所有 iproxy 进程（包括不带 -u 参数的孤儿进程）
    for pid in $(pgrep -f 'iproxy.*8100' 2>/dev/null || true); do
        if kill -0 "$pid" 2>/dev/null; then
            listener_command=$(ps -p "$pid" -o command= 2>/dev/null || true)
            echo "[清理] 结束遗留iproxy进程 $pid ($listener_command)"
            kill -KILL "$pid" 2>/dev/null || true
        fi
    done
    # 清理遗留的 xcodebuild WebDriverAgent 进程
    for pid in $(pgrep -f 'xcodebuild.*WebDriverAgent' 2>/dev/null || true); do
        if kill -0 "$pid" 2>/dev/null; then
            echo "[清理] 结束遗留WDA编译进程 $pid"
            kill -KILL "$pid" 2>/dev/null || true
        fi
    done
    # 等待端口释放
    for ((i=0; i<10; i++)); do
        if ! lsof -nP -iTCP:8100 -sTCP:LISTEN >/dev/null 2>&1; then break; fi
        sleep 0.2
    done
}

cleanup() {
    local exit_code=$? pid pending round
    trap - EXIT
    trap '' INT TERM HUP TSTP
    # 先清理本次启动的进程
    for pid in "$TEST_PID" "$XCODE_PID" "$IPROXY_PID"; do
        [ -n "$pid" ] || continue
        if ps -p "$pid" -o stat= 2>/dev/null | grep -q 'T'; then
            kill -KILL -- "-$pid" 2>/dev/null || true
        else
            kill -TERM -- "-$pid" 2>/dev/null || true
        fi
    done
    for ((round=0; round<25; round++)); do
        pending=0
        for pid in "$TEST_PID" "$XCODE_PID" "$IPROXY_PID"; do
            [ -n "$pid" ] || continue
            if kill -0 -- "-$pid" 2>/dev/null; then pending=1; fi
        done
        [ "$pending" -eq 1 ] || break
        sleep 0.2
    done
    for pid in "$TEST_PID" "$XCODE_PID" "$IPROXY_PID"; do
        [ -n "$pid" ] || continue
        if kill -0 -- "-$pid" 2>/dev/null; then
            kill -KILL -- "-$pid" 2>/dev/null || true
        fi
        wait "$pid" 2>/dev/null || true
    done
    # 再扫描清理所有遗留的 8100 端口相关进程（防止孤儿进程残留）
    scavenge_port_8100
    if [ -n "$TEST_PID$XCODE_PID$IPROXY_PID" ]; then
        echo "[清理] 本次测试、WDA及转发进程已结束；不取消订单、不收车。"
    fi
    exit "$exit_code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
trap 'exit $((128 + $(kill -l TSTP)))' TSTP

# 启动前先清理遗留进程，防止上次失败留下的孤儿进程占用端口
scavenge_port_8100

# 检测 WDA 是否已就绪（返回 /status 包含 "WebDriverAgent is ready"）
wda_ready() {
    curl -fsS --max-time 3 "$WDA_URL/status" 2>/dev/null | grep -q 'WebDriverAgent is ready'
}

# WDA 未就绪时自动启动
if ! wda_ready; then
    # 非 localhost 地址无法自动启动，直接报错
    if [ "$WDA_URL" != "http://127.0.0.1:8100" ]; then
        echo "[错误] 指定的 WDA 地址不可用: $WDA_URL"
        exit 1
    fi
    # pre_cleanup 已在脚本启动时清理过，此处为二次防御：
    # 如果端口仍被占用（可能是运行中其他进程新启动的），再次清理
    scavenge_port_8100
    if lsof -nP -iTCP:8100 -sTCP:LISTEN >/dev/null 2>&1; then
        echo "[错误] 8100端口仍被占用且WDA无响应；已尝试清理所有相关进程但未成功，请手动检查。"
        exit 1
    fi
    iproxy -u "$DEVICE_UDID" 8100 8100 >"$BASE_DIR/logs/iproxy-ios.log" 2>&1 &
    IPROXY_PID=$!
    sleep 2
    if ! kill -0 "$IPROXY_PID" 2>/dev/null; then
        echo "[错误] 本次USB转发启动失败，请检查logs/iproxy-ios.log。"
        exit 1
    fi
    # iproxy 就绪后再次检查 WDA，仍未就绪则通过 xcodebuild 编译启动
    if ! wda_ready; then
        # 显式指定开发团队，避免命令行因 Xcode 未缓存账号而报 "No Accounts"
        SIGNING_ARGS=(CODE_SIGN_STYLE=Automatic DEVELOPMENT_TEAM="${HK_IOS_TEAM_ID:-DNPR65VFPL}")
        PROFILE_DIR="$HOME/Library/Developer/Xcode/UserData/Provisioning Profiles"
        PROFILE_COUNT=0
        if [ -d "$PROFILE_DIR" ]; then
            PROFILE_COUNT=$(ls -1 "$PROFILE_DIR"/*.mobileprovision 2>/dev/null | wc -l | tr -d ' ')
        fi
        if [ "$PROFILE_COUNT" -gt 0 ]; then
            echo "[准备设备] 本地检测到 $PROFILE_COUNT 份描述文件，启用 -allowProvisioningUpdates 以匹配当前 bundle id。"
            SIGNING_ARGS+=(-allowProvisioningUpdates)
        elif [ "${HK_IOS_UNATTENDED:-0}" = "1" ]; then
            echo "[准备设备] 无人值守模式且本地无描述文件：不启用 -allowProvisioningUpdates，避免锁屏下弹窗阻塞。"
            echo "          请在前台用 Xcode 执行一次 Product → Test 生成描述文件，或运行 bash runners/JRYG_run_hk_ios.sh --prepare-only。"
        else
            echo "[准备设备] 前台模式：启用 -allowProvisioningUpdates 自动下载/更新描述文件。"
            SIGNING_ARGS+=(-allowProvisioningUpdates)
        fi
        xcodebuild test \
            -project "$BASE_DIR/iOS-Tagent/WebDriverAgent.xcodeproj" \
            -scheme WebDriverAgentRunner \
            -derivedDataPath "$BASE_DIR/iOS-Tagent/DerivedData-ios" \
            -destination "id=$DEVICE_UDID" \
            "${SIGNING_ARGS[@]}" \
            >"$BASE_DIR/logs/wda-ios.log" 2>&1 &
        XCODE_PID=$!
        # 轮询等待 WDA 就绪（最多 90 次 × 2 秒 = 180 秒）
        for ((i=0; i<90; i++)); do
            if wda_ready; then break; fi
            if ! kill -0 "$XCODE_PID" 2>/dev/null; then break; fi
            if ((i % 10 == 0)); then
                echo "[准备设备] WDA 启动中，探测 $((i+1))/90；详情: $BASE_DIR/logs/wda-ios.log"
            fi
            sleep 2
        done
    fi
fi

# 最终确认 WDA 已就绪
if ! wda_ready; then
    if [ -n "$XCODE_PID" ] && grep -q 'Developer App Certificate is not trusted' "$BASE_DIR/logs/wda-ios.log" 2>/dev/null; then
        echo "[错误] WDA开发者证书尚未在iPhone上获得信任。"
        echo "请在手机打开：设置 → 通用 → VPN与设备管理 → 开发者App → 信任，然后重新运行；无需打开Xcode。"
    elif [ -n "$XCODE_PID" ] && grep -Eiq 'Developer Mode.*(disabled|not enabled)|enable Developer Mode' "$BASE_DIR/logs/wda-ios.log" 2>/dev/null; then
        echo "[错误] iPhone开发者模式未开启，请提前在手机设置 → 隐私与安全 → 开发者模式中完成授权。"
    elif [ -n "$XCODE_PID" ] && grep -Eiq 'error: (No Accounts:|No profiles for |No signing certificate )|User interaction is not allowed|errSecInteractionNotAllowed|errSecAuthFailed|errSecInternalComponent' "$BASE_DIR/logs/wda-ios.log" 2>/dev/null; then
        echo "[错误] WDA签名配置不可用：Xcode账号、描述文件、证书或签名私钥访问授权异常。"
        echo "请在Xcode → Settings → Accounts登录对应Apple ID；打开iOS-Tagent/WebDriverAgent.xcodeproj，选择WebDriverAgentRunner → Signing & Capabilities，启用Automatically manage signing并选择正确Team。"
        echo "提前在前台完成签名钥匙串对codesign的访问授权，选择已连接的iPhone执行Product → Test；不要等锁屏定时任务处理授权弹窗。"
        echo "本次失败发生在当前订单用例启动前，未启动该用例的下单或付款；签名需人工配置，不自动重试。详情：$BASE_DIR/logs/wda-ios.log"
        echo "完成授权后，在无批次运行时用bash runners/JRYG_run_hk_ios.sh --prepare-only验证；该入口不执行订单。"
        exit 78
    else
        echo "[错误] WDA 未就绪，请检查 logs/wda-ios.log、签名和设备信任状态。"
        echo "如构建停在codesign或授权弹窗，请提前在前台完成签名钥匙串授权；延长等待或解锁Mac不是自动重试方案。"
    fi
    echo "当前订单用例尚未启动；请先在空闲时运行bash runners/JRYG_run_hk_ios.sh --prepare-only验证设备。"
    exit 1
fi

"$PYTHON" -m ui_framework.JRYG_device_guard --wda-url "$WDA_URL" &
TEST_PID=$!
wait "$TEST_PID"
UNLOCK_RC=$?
TEST_PID=""
if [ "$UNLOCK_RC" -ne 0 ]; then
    echo "[错误] iPhone未确认解锁，停止执行订单用例；请检查锁屏密码或WDA连接。"
    exit "$UNLOCK_RC"
fi

if [ "$PREPARE_ONLY" -eq 1 ]; then
    echo "[设备就绪] WDA及解锁验证通过；未执行订单用例。本次启动的WDA和转发进程将在退出时清理。"
    exit 0
fi

# 每次任务运行前重置 App 状态（定时任务/批量用例每次调用都会执行）
# 调试时设置环境变量 HK_IOS_SKIP_APP_RESET=1 可跳过此检查
if [ "${HK_IOS_SKIP_APP_RESET:-}" != "1" ]; then
    "$PYTHON" -m ui_framework.JRYG_app_reset --wda-url "$WDA_URL" || true
fi

if [ "$INSPECT_DRIVER" -eq 1 ]; then
    "$PYTHON" -m ui_framework.JRYG_driver_ui --inspect --wda-url "$WDA_URL" --timeout 45 --step-timeout 30 &
    TEST_PID=$!
    wait "$TEST_PID"
    exit "$?"
fi

# 执行 pytest 测试
"$PYTHON" "$BASE_DIR/runners/JRYG_run_main_ios.py" "$@" &
TEST_PID=$!
wait "$TEST_PID"
exit_code=$?

REPORT_FILE="$BASE_DIR/report/JRYG_test_report_hk_ios.html"
for arg in "$@"; do
    case "$arg" in
        --report-file=*) REPORT_FILE="${arg#--report-file=}" ;;
    esac
done
if [ -f "$REPORT_FILE" ]; then
    echo "[报告] file://$REPORT_FILE"
fi
exit "$exit_code"
