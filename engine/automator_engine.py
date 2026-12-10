"""
基础层 — miniprogram-automator 执行引擎封装（Python → Node.js 桥接）

miniprogram-automator 是 Node.js 包，本模块通过 subprocess 启动 Node.js 桥接进程，
使用 JSONL（换行分隔的 JSON）协议进行双向通信。

通信流程：
  Python (subprocess stdin) → JSON 指令 → Node.js bridge.js
  Node.js bridge.js (stdout) → JSON 响应 → Python (subprocess stdout)

提供小程序自动化操作的统一接口：
- 连接/断开微信开发者工具（通过 WebSocket）
- 元素查找（选择器）
- UI 操作（tap、input、scroll、长按）
- 截图采集
- 页面等待
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from loguru import logger

from config import config


class AutomatorEngine:
    """miniprogram-automator 执行引擎（Python ↔ Node.js 桥接）"""

    def __init__(self) -> None:
        self._process: Optional[subprocess.Popen] = None
        self._connected = False
        self._lock = threading.Lock()
        self._screenshot_counter = 0

    @property
    def connected(self) -> bool:
        return self._connected

    # ============================================
    # 进程管理与通信
    # ============================================

    def _ensure_bridge(self) -> None:
        """确保 Node.js 桥接进程已启动"""
        if self._process and self._process.poll() is None:
            return  # 进程已在运行

        bridge_dir = Path(config.root_dir) / "bridge"
        bridge_script = bridge_dir / "bridge.js"

        if not bridge_script.exists():
            raise FileNotFoundError(f"桥接脚本不存在: {bridge_script}")

        # 确保依赖已安装
        node_modules = bridge_dir / "node_modules"
        if not node_modules.exists():
            logger.info("安装 Node.js 依赖 miniprogram-automator...")
            npm_cmd = ["npm", "install", "--prefix", str(bridge_dir)]
            result = subprocess.run(npm_cmd, capture_output=True, text=True, timeout=60)
            if result.returncode != 0:
                raise RuntimeError(
                    f"npm install 失败: {result.stderr}\n"
                    f"请手动运行: cd {bridge_dir} && npm install"
                )
            logger.success("Node.js 依赖安装完成")

        # 启动桥接进程
        logger.info("启动 Node.js 桥接进程...")
        self._process = subprocess.Popen(
            ["node", str(bridge_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,  # 行缓冲
        )

        # 等待就绪信号
        ready = self._read_response(timeout=10)
        if not ready or ready.get("status") != "ok":
            raise RuntimeError(f"桥接进程启动失败: {ready}")

        logger.debug("Node.js 桥接进程就绪")

    def _send_command(self, cmd: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        """发送指令到桥接进程并等待响应"""
        with self._lock:
            if not self._process or self._process.poll() is not None:
                raise RuntimeError("桥接进程未运行")

            line = json.dumps(cmd) + "\n"
            self._process.stdin.write(line)
            self._process.stdin.flush()

            try:
                return self._read_response(timeout=timeout)
            except TimeoutError:
                # 超时后桥接进程状态可能不一致，重启它
                logger.warning(f"桥接响应超时，重启桥接进程: cmd={cmd.get('cmd')}")
                self._kill_bridge()
                raise

    def _kill_bridge(self) -> None:
        """杀掉桥接进程，下次 _ensure_bridge 会重启"""
        if self._process:
            try:
                self._process.kill()
                self._process.wait(timeout=2)
            except Exception:
                pass
            self._process = None
            self._connected = False

    def _read_response(self, timeout: float = 15.0) -> dict[str, Any]:
        """从桥接进程读取一行 JSON 响应"""
        if not self._process or not self._process.stdout:
            raise RuntimeError("桥接进程 stdout 不可用")

        # 使用线程读取避免阻塞
        result_holder: dict[str, Any] = {}
        def _read():
            try:
                line = self._process.stdout.readline()
                if line:
                    result_holder["data"] = json.loads(line.strip())
            except Exception as e:
                result_holder["error"] = str(e)

        reader = threading.Thread(target=_read, daemon=True)
        reader.start()
        reader.join(timeout=timeout)

        if reader.is_alive():
            raise TimeoutError(f"等待桥接响应超时 ({timeout}s)")
        if "error" in result_holder:
            raise RuntimeError(f"读取响应失败: {result_holder['error']}")
        return result_holder.get("data", {})

    # ============================================
    # 连接管理
    # ============================================

    def connect(self, ws_endpoint: Optional[str] = None) -> None:
        """连接微信开发者工具

        Args:
            ws_endpoint: WebSocket 端点地址，如 ws://127.0.0.1:9421
                         如果不传，默认使用 ws://127.0.0.1:{config.engine.port}
        """
        # 先确保桥接进程就绪
        self._ensure_bridge()

        if ws_endpoint is None:
            port = config.engine.port
            ws_endpoint = f"ws://127.0.0.1:{port}"

        logger.info(f"连接微信开发者工具: {ws_endpoint}")

        # 发送连接指令
        result = self._send_command(
            {"cmd": "connect", "wsEndpoint": ws_endpoint},
            timeout=config.engine.timeout / 1000,
        )

        if result.get("status") != "ok":
            raise RuntimeError(
                f"连接微信开发者工具失败: {result.get('error', '未知错误')}\n"
                f"请确保:\n"
                f"  1. 微信开发者工具已打开\n"
                f"  2. 已通过 CLI 启动自动化端口:\n"
                f"     {config.engine.cli_path} auto --project '{config.engine.project_path}' --auto-port {port}\n"
                f"  3. 端口 {port} 未被占用"
            )

        self._connected = True
        logger.success(f"微信开发者工具连接成功: {ws_endpoint}")

    def start_devtools_with_auto_port(self) -> None:
        """通过微信开发者工具 CLI 启动自动化端口

        运行命令: {cli_path} auto --project {project_path} --auto-port {port}
        """
        cli_path = config.engine.cli_path
        project_path = config.engine.project_path
        port = config.engine.port

        if not cli_path:
            raise ValueError("未配置微信开发者工具 CLI 路径")
        if not project_path:
            raise ValueError("未配置小程序项目路径")

        cmd = [cli_path, "auto", "--project", project_path, "--auto-port", str(port)]
        logger.info(f"启动微信开发者工具自动化端口: {' '.join(cmd)}")

        # 异步启动（不等待退出）
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # 等待端口就绪
        logger.info("等待自动化端口就绪...")
        time.sleep(3)

    def disconnect(self) -> None:
        """断开连接并关闭桥接进程"""
        if self._connected:
            try:
                self._send_command({"cmd": "disconnect"}, timeout=5)
            except Exception as e:
                logger.warning(f"断开连接时异常: {e}")

        if self._process:
            try:
                self._process.stdin.close()
                self._process.wait(timeout=3)
            except Exception:
                self._process.kill()
            finally:
                self._process = None

        self._connected = False
        logger.info("微信开发者工具连接已断开")

    def __enter__(self) -> "AutomatorEngine":
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.disconnect()

    # ============================================
    # 元素查找
    # ============================================

    def query_elements(self, selector: str, timeout: float = 0, visible: bool = False) -> dict[str, Any]:
        """通过原生选择器查询，timeout 是包含轮询的总预算（秒）。"""
        if not 0 <= timeout <= 60:
            raise ValueError("元素等待时间必须在 0 到 60 秒之间")
        result = self._send_command(
            {"cmd": "elementVisible" if visible else "elementExists", "selector": selector,
             "waitMs": int(timeout * 1000)},
            timeout=(timeout or 2.5) + 1,
        )
        self._check_result(result, f"原生元素查询 {selector}")
        return result["data"]

    def element_exists(self, selector: str) -> bool:
        """检查元素是否存在，查询错误不当作元素不存在。"""
        return self.query_elements(selector)["exists"]

    def element_visible(self, selector: str) -> bool:
        """检查元素尺寸及 display、visibility、opacity。"""
        return self.query_elements(selector, visible=True)["visible"]

    def element_count(self, selector: str) -> int:
        """统计当前页面内原生选择器匹配数量。"""
        return self.query_elements(selector)["count"]

    def try_element(self, selector: str, timeout: float = 3.0) -> bool:
        """在总预算内等待元素出现。"""
        return self.query_elements(selector, timeout)["exists"]

    # ============================================
    # UI 操作
    # ============================================

    def tap(self, selector: str) -> None:
        """点击元素"""
        result = self._send_command({"cmd": "tap", "selector": selector})
        self._check_result(result, f"点击元素 {selector}")
        logger.debug(f"点击元素: {selector}")
        self._step_wait()

    def input(self, selector: str, text: str) -> None:
        """输入文本"""
        result = self._send_command({"cmd": "input", "selector": selector, "text": text})
        self._check_result(result, f"输入文本 '{text}' 到 {selector}")
        logger.debug(f"输入文本 '{text}' 到元素: {selector}")
        self._step_wait()

    def long_press(self, selector: str, duration: int = 1000) -> None:
        """长按元素"""
        result = self._send_command({"cmd": "longPress", "selector": selector, "duration": duration})
        self._check_result(result, f"长按元素 {selector}")
        logger.debug(f"长按元素: {selector}")
        self._step_wait()

    def tap_by_text(self, text: str) -> None:
        """按文本内容查找并点击元素

        在 button / view 等标签中查找包含指定文本的元素并点击。
        适用于无法通过 CSS 选择器定位的文字按钮（如"同意"、"取消"等）。
        """
        result = self._send_command({"cmd": "tapByText", "text": text})
        self._check_result(result, f"点击文本 '{text}'")
        logger.debug(f"按文本点击: {text}")
        self._step_wait()

    def element_by_text(self, text: str) -> bool:
        """检查是否存在包含指定文本的元素"""
        result = self._send_command({"cmd": "elementByText", "text": text})
        if result.get("status") == "ok":
            return result.get("data", {}).get("exists", False)
        return False

    def try_element_by_text(self, text: str, timeout: float = 3.0) -> bool:
        """尝试等待包含指定文本的元素出现"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.element_by_text(text):
                return True
            time.sleep(0.3)
        return False

    def scroll(self, direction: str = "down", distance: int = 100) -> None:
        """滚动页面"""
        result = self._send_command({
            "cmd": "scroll",
            "direction": direction,
            "distance": distance,
        })
        self._check_result(result, f"滚动 {direction} {distance}px")
        logger.debug(f"滚动 {direction} {distance}px")
        self._step_wait()

    def relaunch(self, url: str) -> None:
        """清空页面栈，从指定入口启动测试。"""
        result = self._send_command({"cmd": "relaunch", "url": url}, timeout=7)
        self._check_result(result, f"打开套件入口 {url}")

    def navigate_to(self, url: str) -> None:
        """导航到小程序页面"""
        result = self._send_command({"cmd": "navigate", "url": url})
        self._check_result(result, f"导航到 {url}")
        logger.info(f"导航到页面: {url}")
        self._step_wait()

    def go_back(self) -> None:
        """返回上一页"""
        result = self._send_command({"cmd": "back"})
        self._check_result(result, "返回上一页")
        logger.debug("返回上一页")
        self._step_wait()

    # ============================================
    # 截图
    # ============================================

    def screenshot(self, filename: str, timeout: float = 5.0) -> str:
        """截图并保存到文件，timeout 单位为秒。"""
        if not 0 < timeout <= 60:
            raise ValueError("截图等待时间必须大于 0 且不超过 60 秒")
        ss_dir = str(Path(config.root_dir) / config.screenshot.dir)
        result = self._send_command({
            "cmd": "screenshot",
            "filename": filename,
            "dir": ss_dir,
            "timeoutMs": int(timeout * 1000),
        }, timeout=timeout + 1)

        if result.get("status") != "ok":
            raise RuntimeError(f"截图失败: {result.get('error')}")

        filepath = result.get("data", {}).get("path", "")
        logger.debug(f"截图已保存: {filepath}")
        return filepath

    # ============================================
    # 页面信息
    # ============================================

    def ensure_privacy_consent(self, timeout_ms: int = 12000) -> None:
        """在同一个超时预算内处理隐私页并等待首页就绪。"""
        result = self._send_command(
            {"cmd": "ensurePrivacyConsent", "timeoutMs": timeout_ms},
            timeout=timeout_ms / 1000 + 1,
        )
        self._check_result(result, "登录套件启动前确认隐私政策")
        data = result["data"]
        if data.get("method") == "tap_event":
            logger.info(f"已派发隐私页同意按钮的 tap 事件，首页已就绪：{data['path']}")
        elif data["clicked"]:
            logger.info(f"已点击隐私页同意按钮，首页已就绪：{data['path']}")
        else:
            logger.info(f"已同意隐私政策且首页已就绪，跳过点击：{data['path']}")

    def current_page_path(self) -> str:
        """获取当前页面路径"""
        result = self._send_command({"cmd": "currentPage"})
        if result.get("status") == "ok":
            return result.get("data", {}).get("path", "")
        return ""

    def page_data(self) -> dict[str, Any]:
        """获取当前页面 data"""
        result = self._send_command({"cmd": "pageData"})
        if result.get("status") == "ok":
            return result.get("data", {}).get("data", {})
        return {}

    def evaluate(self, expression: str) -> Any:
        """在小程序 JS 环境中执行表达式"""
        result = self._send_command({"cmd": "evaluate", "expression": expression})
        if result.get("status") == "ok":
            return result.get("data", {}).get("result")
        raise RuntimeError(f"evaluate 失败: {result.get('error')}")

    def wait_for(self, ms: int = 1000) -> None:
        """等待指定毫秒"""
        self._send_command({"cmd": "waitFor", "ms": ms})

    # ============================================
    # 内部工具
    # ============================================

    def _check_result(self, result: dict[str, Any], action_desc: str) -> None:
        """检查桥接返回结果，失败则抛异常"""
        if result.get("status") != "ok":
            error = result.get("error", "未知错误")
            raise RuntimeError(f"{action_desc} 失败: {error}")

    def _step_wait(self) -> None:
        """每步操作后的默认等待"""
        wait = config.execution.step_wait
        if wait > 0:
            time.sleep(wait)


# 全局引擎实例
engine = AutomatorEngine()
