"""五场景地图Canvas实际路线核验；无法唯一识别配置起终点时拒绝呼叫。"""

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

BASE_DIR = Path(__file__).resolve().parents[1]


def recognize_map(image_path, map_bottom, *, timeout=30):
    """调用macOS Vision识别指定区域文字，允许调用方限制剩余预算。"""
    if sys.platform != "darwin" or not shutil.which("xcrun"):
        raise RuntimeError("Canvas路线核验需要macOS Vision及Xcode命令行工具，未跳过路线核验")
    project_key = hashlib.sha256(str(BASE_DIR.resolve()).encode()).hexdigest()[:16]
    cache = BASE_DIR / "data/vision_module_cache" / project_key
    cache.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            ["xcrun", "swift", "-module-cache-path", str(cache), str(BASE_DIR / "tools/JRYG_vision_ocr.swift"),
             str(image_path), str(map_bottom)], capture_output=True, text=True, timeout=timeout, check=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"地图OCR执行失败，未继续呼叫：{(exc.stderr or '').strip()[:1000]}") from exc
    observations = json.loads(result.stdout)
    if not isinstance(observations, list):
        raise RuntimeError("地图OCR结果格式错误，未继续呼叫")
    return observations


def recognize_markers(image_path, map_bottom):
    """仅从当前截图地图标记区域识别地址，避免历史地址混入。"""
    import cv2
    from PIL import Image

    image = cv2.imread(str(image_path))
    if image is None:
        raise RuntimeError("地图截图无法读取")
    screen_height, screen_width = image.shape[:2]
    mask = cv2.inRange(image[:int(screen_height * map_bottom)], (242, 242, 242), (255, 255, 255))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    observations = []
    with Image.open(image_path) as original:
        for index, contour in enumerate(contours):
            x, y, width, height = cv2.boundingRect(contour)
            if not (0.15 * screen_width < width < 0.6 * screen_width
                    and 0.015 * screen_height < height < 0.08 * screen_height
                    and cv2.contourArea(contour) > 0.45 * width * height):
                continue
            left, top = x + int(height * 0.25), y + int(height * 0.15)
            bottom = y + int(height * 0.85)
            variants = []
            with tempfile.TemporaryDirectory(prefix="jryg-marker-") as directory:
                for margin in (0.9, 0.5):
                    right = x + width - int(height * margin)
                    if right <= left:
                        continue
                    label = original.crop((left, top, right, bottom))
                    label = label.resize((label.width * 2, label.height * 2))
                    path = Path(directory) / f"marker-{index}-{margin}.png"
                    label.save(path)
                    recognized = recognize_map(path, 1)
                    if not recognized:
                        continue
                    score = (min(item.get("confidence", 0) for item in recognized),
                             sum(len(item.get("text", "").strip()) for item in recognized))
                    positioned = [{**item, "x": (left + item["x"] * (right - left)) / screen_width,
                                   "y": (top + item["y"] * (bottom - top)) / screen_height,
                                   "width": item["width"] * (right - left) / screen_width,
                                   "height": item["height"] * (bottom - top) / screen_height}
                                  for item in recognized]
                    variants.append((score, positioned))
            if variants:
                observations.extend(max(variants, key=lambda item: item[0])[1])
    return observations


def map_route(observations, map_bottom, *, start_names=None, end_names=None):
    """仅配置路线的唯一可信起终点地图标记可构成已确认路线。"""
    from .JRYG_config import SETTINGS

    limits = SETTINGS["order_validation"]
    start_names = limits["start_names"] if start_names is None else start_names
    end_names = limits["end_names"] if end_names is None else end_names
    if not start_names or not end_names:
        return None
    def normalize(value):
        return re.sub(r"\s+", "", value).translate(str.maketrans(
            {"铁": "鐵", "学": "學", "园": "園", "（": "(", "）": ")"})).rstrip("，,。〉>＞")
    start_labels = {normalize(name) for name in start_names}
    end_labels = {normalize(name) for name in end_names}
    starts, ends = [], []
    for item in observations:
        confidence = item.get("confidence", 0)
        x, y = item.get("x", -1), item.get("y", -1)
        width, height = item.get("width", 0), item.get("height", 0)
        if (not isinstance(item.get("text"), str) or confidence < 0.5
                or not 0 <= x < 1 or width <= 0 or x + width > 1.01
                or not 0 <= y < map_bottom or height <= 0 or y + height > map_bottom):
            continue
        text = normalize(item["text"])
        if text in start_labels:
            starts.append(start_names[0])
        if text in end_labels:
            ends.append(end_names[0])
    if len(starts) != 1 or len(ends) != 1:
        return None
    return starts[0], ends[0]


def current_map_route(client, map_bottom):
    """只读截图最多两次，截图前后均校验乘客App仍处于前台。"""
    expected_package = "com.sunlightmobility.client"
    if client.driver.current_package != expected_package:
        raise RuntimeError("截图前乘客App不在前台，未核验路线")
    for attempt in range(2):
        with tempfile.TemporaryDirectory(prefix="jryg-route-") as directory:
            path = Path(directory) / "route.png"
            client.screenshot(str(path))
            observations = recognize_markers(path, map_bottom)
        if client.driver.current_package != expected_package:
            raise RuntimeError("截图核验期间乘客App已离开前台，未继续呼叫")
        route = map_route(observations, map_bottom)
        if route is not None:
            return route
        if attempt == 0:
            time.sleep(1)
    return None
