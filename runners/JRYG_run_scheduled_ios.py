"""每天06:00执行香港iOS批次；系统须提前唤醒，锁屏时从钥匙串读取密码自动解锁。"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, time as clock_time
import fcntl
import json
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import sys


PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
LABEL = "com.jryg.hk-ios.daily"
REPORT_DIR = PROJECT / "report"
LOG_DIR = PROJECT / "logs" / "scheduled"
PYTHON = PROJECT / ".venv" / "bin" / "python"
ENTRY = PROJECT / "JRYG_run_six_scenarios_ios.py"
UNLOCK_SCRIPT = PROJECT / "runners" / "JRYG_unlock_mac.sh"
WINDOW_START = clock_time(6, 0)
WINDOW_END = clock_time(6, 10)


def log(message):
    print(f"[{datetime.now().isoformat(timespec='seconds')}] {message}", flush=True)


def in_schedule_window(now, scheduled_at=None):
    if scheduled_at is not None:
        return scheduled_at <= now < scheduled_at + timedelta(minutes=10)
    return WINDOW_START <= now.time() < WINDOW_END


def parse_scheduled_at(value):
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("单次时间须为本机时间 YYYY-MM-DDTHH:MM") from None
    if result.tzinfo is not None or result.strftime("%Y-%m-%dT%H:%M") != value:
        raise argparse.ArgumentTypeError("单次时间须为本机时间 YYYY-MM-DDTHH:MM")
    return result


def mac_state():
    result = subprocess.run(
        ["/usr/sbin/ioreg", "-n", "Root", "-d", "1", "-a"],
        capture_output=True, check=True, timeout=5,
    )
    value = plistlib.loads(result.stdout)
    roots = value if isinstance(value, list) else [value]
    uid = os.getuid()
    console_uid = Path("/dev/console").stat().st_uid
    sessions = [user for root in roots if isinstance(root, dict)
                for user in root.get("IOConsoleUsers", []) if isinstance(user, dict)]
    logged_in = console_uid == uid and any(
        user.get("kCGSSessionUserIDKey") == uid
        and user.get("kCGSSessionOnConsoleKey") is True
        and user.get("kCGSessionLoginDoneKey") is True for user in sessions
    )
    locked = next((root.get("IOConsoleLocked") for root in roots if isinstance(root, dict)
                   and isinstance(root.get("IOConsoleLocked"), bool)), None)
    power = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True,
                           text=True, check=True, timeout=5)
    return {"logged_in": logged_in, "locked": locked, "ac_power": "'AC Power'" in power.stdout}


@contextmanager
def awake_for_run():
    hold = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())])
    try:
        subprocess.run(["/usr/bin/caffeinate", "-u", "-t", "5"], check=True, timeout=8)
        if hold.poll() is not None:
            raise RuntimeError("防休眠进程未保持运行，停止任务")
        yield
    finally:
        if hold.poll() is None:
            hold.terminate()
        try:
            hold.wait(timeout=5)
        except subprocess.TimeoutExpired:
            hold.kill()
            hold.wait(timeout=5)


def _dingtalk_enabled():
    """从 config/JRYG_settings.yaml 读取 dingtalk.enabled；默认 True。"""
    import yaml
    cfg = PROJECT / "config" / "JRYG_settings.yaml"
    if not cfg.is_file():
        return True
    with cfg.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return bool(data.get("dingtalk", {}).get("enabled", True))


def notification_marker(scheduled_at=None):
    day = scheduled_at if scheduled_at is not None else datetime.now()
    directory = REPORT_DIR / "scheduled" / day.strftime("%Y%m%d")
    if scheduled_at is not None:
        directory /= "once-" + scheduled_at.strftime("%H%M")
    return directory / "notification.json"


def schedule_notification_environment(marker):
    """完整定时批次显式授权通知；配置/环境关闭或单例调试仍静默。"""
    enabled = (os.environ.get("HK_IOS_DINGTALK_ENABLED", "1").strip().lower()
               in ("1", "true", "yes", "on")
               and not os.environ.get("HK_IOS_SCHEDULE_SCOPE") and _dingtalk_enabled())
    return {"HK_IOS_DINGTALK_ENABLED": "1" if enabled else "0",
            "HK_IOS_DINGTALK_SOURCE": "JRYG_run_scheduled_ios.py" if enabled else "",
            "HK_IOS_SCHEDULE_NOTIFICATION_MARKER": str(marker)}


def notify_schedule_failure(reason_code, scheduled_at=None):
    """缺少本次批次记录时发送一次启动失败摘要；与子批次共用去重标记。"""
    marker = notification_marker(scheduled_at)
    if marker.exists():
        return
    previous = {key: os.environ.get(key) for key in
                ("HK_IOS_DINGTALK_ENABLED", "HK_IOS_DINGTALK_SOURCE", "HK_IOS_SCHEDULE_NOTIFICATION_MARKER")}
    try:
        from ui_framework.JRYG_dingtalk_report import CASE_LABELS, notify_batch
        marker.parent.mkdir(parents=True, exist_ok=True)
        cases = (["JRYG_test_ios_charter_bankcard_order.py"]
                 if os.environ.get("HK_IOS_SCHEDULE_SCOPE") == "charter-bankcard-only" else CASE_LABELS)
        summary = {"exit_code": 2, "startup_failure": True, "reason_code": reason_code,
                   "cases": [{"case": case, "status": "not_run"} for case in cases]}
        path = marker.with_name("batch_result.json")
        path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        os.environ.update(schedule_notification_environment(marker))
        notify_batch(path)
    except (Exception, KeyboardInterrupt) as exc:
        log(f"启动失败通知未确认（{type(exc).__name__}），不影响任务退出码，不自动重发")
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def execute_batch(notification_marker=None):
    environment = os.environ.copy()
    if notification_marker is None:
        notification_marker = REPORT_DIR / "scheduled" / datetime.now().strftime("%Y%m%d") / "notification.json"
    environment.update(schedule_notification_environment(notification_marker))
    environment.pop("PYTEST_ADDOPTS", None)  # 不继承交互终端的单例过滤/调试参数。
    environment["PATH"] = ":".join(dict.fromkeys([
        str(PYTHON.parent), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
        "/usr/sbin", "/sbin", *environment.get("PATH", "").split(":"),
    ]))
    command = [str(PYTHON), str(ENTRY)]
    if environment.get("HK_IOS_SCHEDULE_SCOPE") == "charter-bankcard-only":
        command.append("--charter-bankcard-only")
    elif environment.get("HK_IOS_SCHEDULE_SCOPE") is not None:
        raise ValueError("未知的定时执行范围，不启动订单")
    child = subprocess.Popen(command, cwd=str(PROJECT), env=environment, start_new_session=True)
    previous = {}

    def forward(signum, _frame):
        if child.poll() is None:
            try:
                os.killpg(child.pid, signum)
            except ProcessLookupError:
                pass

    try:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, forward)
        return child.wait()
    finally:
        if child.poll() is None:
            forward(signal.SIGTERM, None)
            child.wait()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def record_missed_schedule(now, scheduled_at, state_file):
    """仅在持有调度锁、确认未执行后记录超时；不启动订单或自动重试。"""
    record = {"date": now.date().isoformat(), "status": "skipped", "exit_code": 2,
              "reason_code": "window_missed", "detected_at": now.isoformat(timespec="seconds")}
    if scheduled_at is not None:
        record["scheduled_at"] = scheduled_at.isoformat(timespec="minutes")
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    # 每日明细按日期保留，不因次日更新总状态而丢失跳过原因。
    history = notification_marker(scheduled_at).with_name("schedule_result.json")
    if history != state_file:
        history.parent.mkdir(parents=True, exist_ok=True)
        history.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    notify_schedule_failure("window_missed", scheduled_at)
    return 2


def run_scheduled(scheduled_at=None):
    now = datetime.now()
    if not in_schedule_window(now, scheduled_at):
        window = (f"{scheduled_at:%Y-%m-%d %H:%M}—{scheduled_at + timedelta(minutes=10):%H:%M}"
                  if scheduled_at is not None else "06:00—06:10")
        log(f"不在{window}启动窗口；跳过睡眠后迟到补跑，不下单或付款")
        # 提前调用及已过期的单次任务不通知、不占用当前计划的去重记录。
        if (scheduled_at is None and now.time() < WINDOW_START) or (
                scheduled_at is not None and (now < scheduled_at or now.date() != scheduled_at.date())):
            return 0
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    with (REPORT_DIR / ".ios-scheduled.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("已有定时任务执行中，跳过重复触发")
            return 0
        marker = notification_marker(scheduled_at)
        state_file = (marker.with_name("schedule_result.json") if scheduled_at is not None
                      else REPORT_DIR / "ios_schedule_result.json")
        previous = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
        if previous.get("date") == now.date().isoformat():
            log("本次计划已启动过，不因失败或重新唤醒自动重跑")
            return 0
        if marker.exists():
            log("本次计划通知已处理，不因启动失败或重新唤醒自动重跑")
            return 0
        if not in_schedule_window(now, scheduled_at):
            return record_missed_schedule(now, scheduled_at, state_file)
        if not PYTHON.is_file() or not os.access(PYTHON, os.X_OK) or not ENTRY.is_file():
            log("项目Python或六场景入口不存在，停止任务")
            notify_schedule_failure("entry_missing", scheduled_at)
            return 2
        state = mac_state()
        log("Mac系统已运行；锁屏状态：" + {True: "已锁屏", False: "未锁屏", None: "无法确认"}[state["locked"]])
        if not state["logged_in"]:
            log("未确认当前用户已登录控制台；需先登录Mac，不能自动越过登录或FileVault")
            notify_schedule_failure("session_unavailable", scheduled_at)
            return 2
        if not state["ac_power"]:
            log("Mac未接电，跳过定时批次；防系统休眠保护需要AC供电")
            notify_schedule_failure("session_unavailable", scheduled_at)
            return 2
        with awake_for_run():
            state = mac_state()
            if not state["logged_in"] or not state["ac_power"]:
                log("唤醒准备期间用户会话或供电发生变化，停止，不启动订单")
                notify_schedule_failure("session_unavailable", scheduled_at)
                return 2
            # 检测到锁屏时从钥匙串读取密码自动解锁
            if state["locked"]:
                log("检测到屏幕已锁定，尝试自动解锁（从钥匙串读取密码，不硬编码）")
                unlock_result = subprocess.run(
                    ["/bin/bash", str(UNLOCK_SCRIPT)],
                    capture_output=True, text=True, timeout=30,
                )
                for line in unlock_result.stdout.strip().splitlines():
                    log(f"[解锁] {line}")
                if unlock_result.returncode != 0:
                    for line in unlock_result.stderr.strip().splitlines():
                        log(f"[解锁错误] {line}")
                    log("自动解锁失败，继续执行但UI操作可能受影响")
                else:
                    state = mac_state()
                    log("解锁后锁屏状态：" + {True: "仍锁屏", False: "已解锁", None: "无法确认"}[state["locked"]])
            now = datetime.now()
            if not in_schedule_window(now, scheduled_at):
                log("准备完成时已超过启动窗口，跳过，不补跑")
                return record_missed_schedule(now, scheduled_at, state_file)
            record = {"date": now.date().isoformat(), "started_at": now.isoformat(timespec="seconds"),
                      "status": "started", "mac_locked": state["locked"]}
            if scheduled_at is not None:
                record["scheduled_at"] = scheduled_at.isoformat(timespec="minutes")
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            scope = ("包車價的士＋银行卡预付（单例）" if os.environ.get("HK_IOS_SCHEDULE_SCOPE") == "charter-bankcard-only"
                     else "常规批次")
            log(f"准备启动香港 iOS {scope}；沿用批次锁、支付核验及钉钉报告")
            try:
                exit_code = execute_batch(notification_marker=marker)
            except Exception as exc:
                exit_code = 2
                log(f"任务启动异常（{type(exc).__name__}），不自动重试")
            record.update(status="completed" if exit_code == 0 else "failed", exit_code=exit_code,
                          finished_at=datetime.now().isoformat(timespec="seconds"))
            state_file.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            if not marker.exists():
                notify_schedule_failure("runner_failed", scheduled_at)
            return exit_code


def main(argv=None):
    parser = argparse.ArgumentParser(description="Mac先由pmset提前唤醒，06:00启动UI自动化；锁屏时自动解锁")
    parser.add_argument("--run", action="store_true", help="在指定启动窗口真实执行订单和付款，不自动重试")
    parser.add_argument("--scheduled-at", type=parse_scheduled_at,
                        help="临时单次执行的本机时间 YYYY-MM-DDTHH:MM，不改变每日06:00计划")
    args = parser.parse_args(argv)
    if sys.platform != "darwin" or os.getuid() == 0:
        log("必须由已登录的普通macOS用户运行，不以root执行订单")
        return 2
    try:
        if args.run:
            if args.scheduled_at is None and "HK_IOS_DAILY_AT" in os.environ:
                # 按日期和时刻去重：改点当天不复用旧时刻的执行记录或群通知。
                args.scheduled_at = parse_scheduled_at(f"{datetime.now():%Y-%m-%d}T{os.environ['HK_IOS_DAILY_AT']}")
            return run_scheduled(args.scheduled_at)
        state = mac_state()
        log("只读检查：" + json.dumps(state, ensure_ascii=False))
        log("休眠中的电脑无法执行此脚本；请核对pmset提前唤醒计划，并保持Mac已登录解锁")
        log("未执行订单，未唤醒显示器，未启用定时任务")
        return 0
    except Exception as exc:
        log(f"定时入口失败（{type(exc).__name__}），停止，不重跑订单")
        if args.run and in_schedule_window(datetime.now(), args.scheduled_at):
            notify_schedule_failure("entry_failed", args.scheduled_at)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
