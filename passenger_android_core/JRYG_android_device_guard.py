"""Android 设备熄屏检测与唤醒；Mac 锁屏检测与防休眠。

不管执行到哪个阶段，如果设备熄屏，需要唤醒后继续执行，不能直接判断为错误。
Android 端已有 JRYG_device_guard.py 通过 WDA /wda/locked 检测和 /wda/unlock 唤醒；
Android 端通过 ADB 检测屏幕状态（mScreenOn / mAwake）并发送 KEYCODE_POWER 唤醒。

Mac 电脑熄屏通过 caffeinate 防休眠 + ioreg 检测锁屏状态；
锁屏时不中断测试，等待解锁后继续，不输入电脑密码。
"""

import logging
import re
import shutil
import subprocess
import time

LOG = logging.getLogger("JRYG_HK_android")


class DeviceUnlockError(RuntimeError):
    """设备锁屏唤醒失败，不应直接判断为测试错误，需手动解锁后继续。"""
    pass


# Android 可恢复的 App 包名
RESUMABLE_PACKAGES = {
    "com.sunlightmobility.client",
    "com.sunlightmobility.driver",
}

# vivo USB 连接方式选择弹窗的包名
USB_DIALOG_PACKAGES = {
    "com.vivo.frameworkui",
}

# USB 弹窗"取消"按钮文案（vivo OriginOS）
USB_DIALOG_CANCEL_TEXTS = ("取消",)


def _has_notification_shade(windows):
    return any(
        re.search(r"(?<![\w.])com\.android\.systemui(?=[:/\s])", window)
        and re.search(r"(?:^|[\s:/])NotificationShade(?=[\s}])", window)
        for window in re.findall(r"^\s*mCurrentFocus\s*=\s*(Window\{[^\n]+)", windows, re.M)
    )


class SystemOverlayError(DeviceUnlockError):
    """已识别的系统遮挡未能安全清理，不再重试唤醒。"""


def _keyguard_state(windows):
    state = re.search(r"^([ \t]*)KeyguardServiceDelegate\s*\n((?:\1[ \t]+[^\n]*\n?)*)", windows, re.M)
    return dict(re.findall(r"^[ \t]+(\w+)=([^\s]+)", state[2], re.M)) if state else {}


def _wait_for_window(udid, ready, message):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        windows = _adb_shell(udid, "dumpsys", "window", timeout=3)
        if re.search(r"^[ \t]*mCurrentFocus\s*=\s*Window\{", windows, re.M) and ready(windows):
            return windows
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    raise SystemOverlayError(message)


def _clear_notification_shade(udid, windows):
    keyguard = _keyguard_state(windows)
    if keyguard.get("showing") == "true":
        if keyguard.get("secure") != "false" or keyguard.get("mSimSecure") == "true":
            raise SystemOverlayError("Android 锁屏需要认证，已停止，不输入密码或点击业务页面")
        LOG.info("[设备锁屏] 检测到无密码锁屏，尝试退出锁屏")
        _adb_shell(udid, "wm", "dismiss-keyguard", timeout=5)
        windows = _wait_for_window(
            udid, lambda current: _keyguard_state(current).get("showing") == "false",
            "Android 无密码锁屏未确认退出，已停止，不点击业务页面",
        )
        LOG.info("[设备锁屏] 已确认退出锁屏")
    if _has_notification_shade(windows):
        LOG.info("[通知面板] 检测到 Android 系统通知面板，尝试收起")
        _adb_shell(udid, "cmd", "statusbar", "collapse", timeout=5)
        windows = _wait_for_window(
            udid, lambda current: not _has_notification_shade(current),
            "Android 系统通知面板未确认收起，已停止，不点击业务页面",
        )
        LOG.info("[通知面板] 已确认收起")
    return windows


def dismiss_system_overlays(udid):
    """收起明确可识别的系统通知面板，再处理其下可能出现的 vivo USB 弹窗。"""
    if not _adb_device_connected(udid):
        return False
    try:
        windows = _adb_shell(udid, "dumpsys", "window", timeout=10)
    except DeviceUnlockError:
        return False
    shade_visible = _has_notification_shade(windows)
    if shade_visible:
        try:
            windows = _clear_notification_shade(udid, windows)
        except SystemOverlayError:
            raise
        except DeviceUnlockError as exc:
            raise SystemOverlayError("Android 系统遮挡清理失败，已停止，不点击业务页面") from exc
    return dismiss_usb_dialog(udid, windows=windows) or shade_visible


def dismiss_usb_dialog(udid, *, windows=None):
    """检测并关闭 vivo USB 连接方式选择弹窗。

    vivo 手机（如 V2303A）在 USB 插入/充电切换时会弹出
    "USB 已连接"弹窗（VivoUsbDialog），覆盖在 App 上层，
    导致 Appium 无法识别登录页或操作 App。

    通过 dumpsys window 检测 mCurrentFocus 是否为 USB 弹窗，
    如果是则通过 uiautomator dump 定位"取消"按钮坐标并点击关闭。

    :param udid: Android 设备 UDID
    :return: True 表示关闭了弹窗，False 表示无弹窗
    """
    if windows is None:
        if not _adb_device_connected(udid):
            return False
        try:
            windows = _adb_shell(udid, "dumpsys", "window", timeout=10)
        except DeviceUnlockError:
            return False
    # 检测 mCurrentFocus 是否包含 USB 弹窗
    has_usb_dialog = False
    for line in windows.splitlines():
        line = line.strip()
        if "mCurrentFocus" in line and any(
            pkg in line for pkg in USB_DIALOG_PACKAGES
        ):
            has_usb_dialog = True
            break
    if not has_usb_dialog:
        return False
    LOG.info("[USB弹窗] 检测到 vivo USB 连接方式弹窗，尝试自动关闭")
    # 通过 uiautomator dump 定位"取消"按钮坐标
    try:
        _adb_shell(udid, "uiautomator", "dump", "/sdcard/_usb_dialog.xml", timeout=10)
        xml = _adb_shell(udid, "cat", "/sdcard/_usb_dialog.xml", timeout=10)
    except DeviceUnlockError:
        LOG.warning("[USB弹窗] UI dump 失败，尝试直接按返回键关闭")
        try:
            _adb_shell(udid, "input", "keyevent", "4", timeout=5)
            time.sleep(1)
        except DeviceUnlockError:
            pass
        return False
    # 解析 XML 找"取消"按钮的 bounds
    import xml.etree.ElementTree as ET
    import re
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        LOG.warning("[USB弹窗] UI dump XML 解析失败，尝试按返回键关闭")
        try:
            _adb_shell(udid, "input", "keyevent", "4", timeout=5)
            time.sleep(1)
        except DeviceUnlockError:
            pass
        return False
    cancel_node = None
    for node in root.iter("node"):
        text = (node.get("text") or "").strip()
        desc = (node.get("content-desc") or "").strip()
        if text in USB_DIALOG_CANCEL_TEXTS or desc.startswith("取消"):
            # 优先选择 Button 类型的节点
            if "Button" in (node.get("class") or ""):
                cancel_node = node
                break
            if cancel_node is None:
                cancel_node = node
    if cancel_node is None:
        LOG.warning("[USB弹窗] 未找到取消按钮，尝试按返回键关闭")
        try:
            _adb_shell(udid, "input", "keyevent", "4", timeout=5)
            time.sleep(1)
        except DeviceUnlockError:
            pass
        return False
    # 提取 bounds 并点击中心
    bounds_str = cancel_node.get("bounds", "")
    match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_str)
    if not match:
        LOG.warning("[USB弹窗] 取消按钮坐标解析失败，尝试按返回键关闭")
        try:
            _adb_shell(udid, "input", "keyevent", "4", timeout=5)
            time.sleep(1)
        except DeviceUnlockError:
            pass
        return False
    x1, y1, x2, y2 = int(match.group(1)), int(match.group(2)), int(match.group(3)), int(match.group(4))
    cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
    try:
        _adb_shell(udid, "input", "tap", str(cx), str(cy), timeout=5)
    except DeviceUnlockError:
        LOG.warning("[USB弹窗] 点击取消按钮失败")
        return False
    time.sleep(1)
    # 验证弹窗是否已关闭
    try:
        output2 = _adb_shell(udid, "dumpsys", "window", timeout=10)
        still_has = any(
            pkg in line for line in output2.splitlines()
            if "mCurrentFocus" in line
            for pkg in USB_DIALOG_PACKAGES
        )
    except DeviceUnlockError:
        still_has = False
    if still_has:
        LOG.warning("[USB弹窗] 点击取消后弹窗仍存在，尝试按返回键关闭")
        try:
            _adb_shell(udid, "input", "keyevent", "4", timeout=5)
            time.sleep(1)
        except DeviceUnlockError:
            pass
        return False
    LOG.info("[USB弹窗] USB 连接弹窗已关闭")
    return True


def _adb_shell(udid, *args, timeout=10):
    """执行 adb shell 命令，返回 stdout 文本；失败抛异常。"""
    cmd = ["adb", "-s", udid, "shell", *args]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=True
        )
        return result.stdout.strip()
    except subprocess.TimeoutExpired:
        raise DeviceUnlockError(f"ADB 命令超时：{' '.join(args)}")
    except subprocess.CalledProcessError as exc:
        raise DeviceUnlockError(
            f"ADB 命令失败：{' '.join(args)}，退出码={exc.returncode}，"
            f"stderr={exc.stderr.strip()[:200]}"
        )
    except FileNotFoundError:
        raise DeviceUnlockError("未检测到 adb，请配置 Android SDK")


def _adb_device_connected(udid):
    """检测 ADB 设备是否已连接且已授权，不抛异常。"""
    if not shutil.which("adb"):
        return False
    try:
        result = subprocess.run(
            ["adb", "devices"], capture_output=True, text=True, timeout=10, check=True
        )
        devices = dict(
            line.split()[:2]
            for line in result.stdout.splitlines()[1:]
            if len(line.split()) >= 2
        )
        return devices.get(udid) == "device"
    except Exception:
        return False


def is_screen_on(udid):
    """检测 Android 设备屏幕是否点亮。

    依次尝试以下方式，任意一种成功即返回：
    1. mScreenOn=true/false
    2. mWakefulness=Awake/Asleep
    3. mAwake=true/false

    设备未连接时不阻断测试，返回 True 让后续设备连接步骤报更准确的错误。

    :param udid: Android 设备 UDID
    :return: True 表示屏幕点亮或设备未连接，False 表示熄屏
    """
    if not _adb_device_connected(udid):
        return True
    output = _adb_shell(udid, "dumpsys", "power", timeout=10)
    # 方式1：mScreenOn=true/false
    for line in output.splitlines():
        line = line.strip()
        if "mScreenOn=" in line:
            for part in line.split():
                if part.startswith("mScreenOn="):
                    return part.split("=", 1)[1].strip().lower() == "true"
    # 方式2：mWakefulness=Awake/Asleep
    for line in output.splitlines():
        line = line.strip()
        if "mWakefulness=" in line:
            value = line.split("=", 1)[1].strip().lower()
            return value == "awake"
    # 方式3：mAwake=true/false
    for line in output.splitlines():
        line = line.strip()
        if "mAwake=" in line:
            for part in line.split():
                if part.startswith("mAwake="):
                    return part.split("=", 1)[1].strip().lower() == "true"
    # 所有方式都未检测到，不假设，返回 True 并静默（不打日志避免刷屏）
    return True


def wake_screen(udid):
    """唤醒 Android 设备屏幕：发送 KEYCODE_POWER（26）。

    如果屏幕已点亮则不重复发送；
    如果屏幕熄灭则发送一次电源键唤醒，不输入锁屏密码。
    屏幕点亮时清理已识别的系统遮挡。
    """
    if is_screen_on(udid):
        dismiss_system_overlays(udid)
        return False
    LOG.info("[熄屏检查] Android 设备已熄屏，发送 KEYCODE_POWER 唤醒，不输入密码")
    _adb_shell(udid, "input", "keyevent", "26", timeout=5)
    time.sleep(2)
    if is_screen_on(udid):
        dismiss_system_overlays(udid)
        LOG.info("[熄屏检查] Android 设备已唤醒，继续执行")
        return True
    # 可能需要上滑解锁（防锁屏壁纸页）
    try:
        _adb_shell(udid, "input", "swipe", "500", "1500", "500", "500", "300", timeout=5)
        time.sleep(1)
    except DeviceUnlockError:
        pass
    if is_screen_on(udid):
        dismiss_system_overlays(udid)
        LOG.info("[熄屏检查] Android 设备已唤醒（上滑后），继续执行")
        return True
    raise DeviceUnlockError(
        "Android 设备仍处于熄屏状态，可能需要锁屏密码或手动解锁。"
        "已停止，不重复下单或付款，但不直接判定为测试错误"
    )


def ensure_unlocked(udid, *, deadline=None):
    """检测 Android 设备熄屏并唤醒，不管执行到哪个阶段都唤醒后继续。

    与 Android 端 JRYG_device_guard.ensure_unlocked 接口对齐，
    供共享订单流程在关键节点调用。

    设备未连接时不阻断测试，返回 False 让后续设备连接步骤报更准确的错误。

    :param udid: Android 设备 UDID
    :param deadline: 可选，截止时间（monotonic）；默认 30 秒超时
    :return: True 表示执行了唤醒，False 表示无需唤醒或设备未连接
    :raises DeviceUnlockError: 唤醒超时或失败（设备已连接但无法唤醒）
    """
    # 设备未连接时不阻断，让后续 ensure_device 报准确错误
    if not _adb_device_connected(udid):
        return False

    if deadline is None:
        deadline = time.monotonic() + 30
    deadline = min(deadline, time.monotonic() + 30)

    if is_screen_on(udid):
        dismiss_system_overlays(udid)
        return False

    while time.monotonic() < deadline:
        try:
            return wake_screen(udid)
        except SystemOverlayError:
            raise
        except DeviceUnlockError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(2)
            time.sleep(min(2, max(0, deadline - time.monotonic())))

    raise DeviceUnlockError(
        "Android 设备锁屏唤醒超时（30秒），可能需要锁屏密码或手动解锁。"
        "请手动解锁后重试，不应直接判定为测试错误"
    )


def resume_app(udid, package):
    """唤醒后恢复指定 App 到前台。

    :param udid: Android 设备 UDID
    :param package: 要恢复的 App 包名
    """
    if package not in RESUMABLE_PACKAGES:
        raise DeviceUnlockError(
            f"恢复 App 不在允许范围内：{package}，停止操作"
        )
    try:
        _adb_shell(udid, "am", "start", "-n", f"{package}/", timeout=5)
    except DeviceUnlockError:
        # am start 可能因没有指定 Activity 而失败，降级用 monkey 启动
        try:
            _adb_shell(udid, "monkey", "-p", package, "-c",
                       "android.intent.category.LAUNCHER", "1", timeout=5)
        except DeviceUnlockError:
            LOG.warning("[熄屏检查] 恢复 App 前台失败，继续执行")


# ==================== Mac 电脑熄屏保护 ====================

def mac_is_locked():
    """检测 Mac 电脑是否锁屏。

    通过 ioreg 读取 IOConsoleLocked 字段。
    :return: True 表示已锁屏，False 表示未锁屏，None 表示无法确认
    """
    if not _is_macos():
        return None
    try:
        result = subprocess.run(
            ["/usr/sbin/ioreg", "-n", "Root", "-d", "1", "-a"],
            capture_output=True, check=True, timeout=5,
        )
        import plistlib
        value = plistlib.loads(result.stdout)
        roots = value if isinstance(value, list) else [value]
        locked = next(
            (root.get("IOConsoleLocked") for root in roots
             if isinstance(root, dict)
             and isinstance(root.get("IOConsoleLocked"), bool)),
            None,
        )
        return locked
    except Exception:
        return None


def mac_is_logged_in():
    """检测 Mac 当前用户是否已登录控制台。"""
    if not _is_macos():
        return True
    try:
        import os
        from pathlib import Path
        uid = os.getuid()
        console_uid = Path("/dev/console").stat().st_uid
        if console_uid != uid:
            return False
        result = subprocess.run(
            ["/usr/sbin/ioreg", "-n", "Root", "-d", "1", "-a"],
            capture_output=True, check=True, timeout=5,
        )
        import plistlib
        value = plistlib.loads(result.stdout)
        roots = value if isinstance(value, list) else [value]
        sessions = [
            user for root in roots if isinstance(root, dict)
            for user in root.get("IOConsoleUsers", [])
            if isinstance(user, dict)
        ]
        return any(
            user.get("kCGSSessionUserIDKey") == uid
            and user.get("kCGSSessionOnConsoleKey") is True
            and user.get("kCGSessionLoginDoneKey") is True
            for user in sessions
        )
    except Exception:
        return True


def mac_is_ac_power():
    """检测 Mac 是否接通电源。"""
    if not _is_macos():
        return True
    try:
        result = subprocess.run(
            ["/usr/bin/pmset", "-g", "batt"],
            capture_output=True, text=True, check=True, timeout=5,
        )
        return "'AC Power'" in result.stdout
    except Exception:
        return True


def _is_macos():
    """检测当前操作系统是否为 macOS。"""
    import sys
    return sys.platform == "darwin"


# Mac 防休眠进程引用
_mac_caffeinate_hold = None


def mac_prevent_sleep():
    """启动 caffeinate 防止 Mac 休眠。

    使用 -i（防系统空闲休眠）+ -s（防系统休眠）+ -w（绑定当前进程）。
    同时用 -u -t 5 点亮显示器。
    """
    global _mac_caffeinate_hold
    if not _is_macos():
        return
    try:
        # 点亮显示器
        subprocess.run(
            ["/usr/bin/caffeinate", "-u", "-t", "5"],
            check=True, timeout=8,
        )
        # 如果已有防休眠进程且仍在运行，不重复启动
        if _mac_caffeinate_hold is not None and _mac_caffeinate_hold.poll() is None:
            return
        # 启动防休眠进程，绑定当前进程
        _mac_caffeinate_hold = subprocess.Popen(
            ["/usr/bin/caffeinate", "-i", "-s", "-w", str(_get_pid())]
        )
        LOG.info("[Mac 防休眠] 已启动 caffeinate 防休眠进程")
    except Exception as exc:
        LOG.warning("[Mac 防休眠] 启动失败（%s），继续执行", type(exc).__name__)


def mac_stop_prevent_sleep():
    """停止 Mac 防休眠进程。"""
    global _mac_caffeinate_hold
    if _mac_caffeinate_hold is not None and _mac_caffeinate_hold.poll() is None:
        try:
            _mac_caffeinate_hold.terminate()
            _mac_caffeinate_hold.wait(timeout=5)
        except Exception:
            try:
                _mac_caffeinate_hold.kill()
                _mac_caffeinate_hold.wait(timeout=5)
            except Exception:
                pass
    _mac_caffeinate_hold = None


def _get_pid():
    """获取当前进程 PID。"""
    import os
    return os.getpid()


def sleep_android_screen(udid):
    """自动化结束后主动熄灭 Android 设备屏幕。

    通过 ADB 发送 KEYCODE_POWER（26）使设备熄屏；屏幕已熄灭则不重复发送。
    设备未连接时跳过，不抛异常。

    :param udid: Android 设备 UDID
    """
    if not _adb_device_connected(udid):
        LOG.warning("[熄屏] 设备 %s 未连接，跳过 Android 熄屏", udid)
        return
    if not is_screen_on(udid):
        LOG.info("[熄屏] Android 设备已熄屏，无需重复熄屏")
        return
    try:
        _adb_shell(udid, "input", "keyevent", "26", timeout=5)
        time.sleep(1)
        if not is_screen_on(udid):
            LOG.info("[熄屏] Android 设备已熄屏")
        else:
            LOG.warning("[熄屏] 发送电源键后 Android 设备仍未熄屏")
    except DeviceUnlockError as exc:
        LOG.warning("[熄屏] Android 熄屏失败：%s", exc)
    except Exception as exc:
        LOG.warning("[熄屏] Android 熄屏异常：%s", exc)


def sleep_mac_display():
    """自动化结束后主动熄灭 Mac 电脑显示器。

    先停止 caffeinate 防休眠进程，再通过 pmset displaysleepnow 立即熄灭显示器。
    非 macOS 环境跳过。
    """
    if not _is_macos():
        return
    # 先停止防休眠进程，否则显示器不会被熄灭
    mac_stop_prevent_sleep()
    try:
        subprocess.run(
            ["/usr/bin/pmset", "displaysleepnow"],
            capture_output=True, timeout=5,
        )
        LOG.info("[熄屏] Mac 显示器已熄灭")
    except Exception as exc:
        LOG.warning("[熄屏] Mac 熄屏失败：%s", exc)


def ensure_mac_awake():
    """检测 Mac 锁屏状态并尝试唤醒，不输入电脑密码。

    如果 Mac 已锁屏，不中断测试，使用 caffeinate -u 尝试点亮显示器，
    等待用户解锁后继续。如果未锁屏则启动防休眠保护。

    :return: True 表示 Mac 可用，False 表示锁屏中等待
    """
    if not _is_macos():
        return True

    locked = mac_is_locked()
    if locked is False:
        # 未锁屏，启动防休眠
        mac_prevent_sleep()
        return True

    if locked is True:
        LOG.warning(
            "[Mac 锁屏检测] Mac 已锁屏，尝试点亮显示器，不输入电脑密码；"
            "等待解锁后继续，不中断测试"
        )
        try:
            subprocess.run(
                ["/usr/bin/caffeinate", "-u", "-t", "5"],
                check=True, timeout=8,
            )
        except Exception:
            pass
        # 再次检查
        time.sleep(2)
        locked = mac_is_locked()
        if locked is False:
            mac_prevent_sleep()
            LOG.info("[Mac 锁屏检测] Mac 已解锁，继续执行")
            return True
        LOG.warning(
            "[Mac 锁屏检测] Mac 仍处于锁屏状态，请手动解锁；"
            "测试将等待，不直接判定为错误"
        )
        return False

    # 无法确认锁屏状态，启动防休眠后继续
    mac_prevent_sleep()
    return True
