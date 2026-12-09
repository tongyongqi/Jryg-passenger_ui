"""Appium 就绪检测及本地服务生命周期，不创建会话或执行订单。"""

import fcntl
import json
import logging
import math
from pathlib import Path
import socket
import subprocess
import time
import urllib.request

from appium.webdriver.appium_service import AppiumService

LOG = logging.getLogger("JRYG_HK_android")
REPORT_DIR = Path(__file__).resolve().parents[1] / "report" / "appium"


def _server_ready(url):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{url}/status", timeout=2) as response:
            result = json.load(response)
        value = result.get("value", {})
        return (value.get("ready") is True
                and isinstance(value.get("build", {}).get("version"), str))
    except (OSError, ValueError, AttributeError, TypeError):
        return False


class AppiumServerLease:
    """复用可用服务，只停止当前用例自行启动的本地 Appium。"""

    def __init__(self):
        self.service = None
        self.log = None
        self.lock = None

    def acquire(self, device, *, report_dir=None):
        host = device.get("appium_host", "127.0.0.1")
        port = device.get("appium_port", 4723)
        timeout = device.get("appium_start_timeout", 30)
        if not isinstance(host, str) or not host or "/" in host or ":" in host:
            raise ValueError("Android appium_host 必须为主机名或 IPv4 地址")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("Android appium_port 必须为 1–65535 的整数")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Android appium_start_timeout 必须为正数秒")
        url = f"http://{host}:{port}"
        local = host in ("127.0.0.1", "localhost")
        directory = Path(report_dir) if report_dir is not None else REPORT_DIR
        try:
            if local:
                directory.mkdir(parents=True, exist_ok=True)
                self.lock = (directory / f".server-{port}.lock").open("a+")
                try:
                    fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError(f"Appium {url} 已由其他用例使用，停止本次运行，不重跑订单") from None
            if _server_ready(url):
                LOG.info("[Appium] 复用已就绪服务：%s", url)
                return self
            if not local:
                raise RuntimeError(f"远程 Appium {url} 不可用，请在远程主机启动服务")
            try:
                connection = socket.create_connection((host, port), timeout=2)
            except OSError:
                pass
            else:
                connection.close()
                raise RuntimeError(f"Appium {url} 端口已占用但 /status 未就绪，不停止已有进程")
            log_path = directory / f"appium_{port}_{time.time_ns()}.log"
            self.log = log_path.open("w", encoding="utf-8")
            log_path.chmod(0o600)
            self.service = AppiumService()
            LOG.info("[Appium] 自动启动本地服务：%s；日志：%s", url, log_path)
            try:
                self.service.start(
                    args=["--address", host, "--port", str(port), "--base-path", "/",
                          "--log-no-colors"],
                    stdout=self.log, stderr=subprocess.STDOUT, timeout_ms=int(timeout * 1000),
                )
                if not self.service.is_running or not _server_ready(url):
                    raise RuntimeError("Appium /status 未就绪")
            except Exception as exc:
                raise RuntimeError(
                    f"Appium {url} 启动失败（{type(exc).__name__}），请检查 Node/Appium 和 "
                    f"UiAutomator2 驱动；日志：{log_path}；未重跑订单或付款"
                ) from None
            LOG.info("[Appium] 本地服务已就绪：%s", url)
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        service, self.service = self.service, None
        try:
            if service is not None:
                service.stop()
        finally:
            if self.log is not None:
                self.log.close()
                self.log = None
            if self.lock is not None:
                self.lock.close()
                self.lock = None
