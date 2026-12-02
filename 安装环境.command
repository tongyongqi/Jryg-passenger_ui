#!/bin/bash
# 安装环境 — 创建虚拟环境并安装依赖
cd "$(dirname "$0")"

echo "=== 安装部署工具虚拟环境 (.venv-deploy) ==="
python3 -m venv .venv-deploy
.venv-deploy/bin/pip install -r shared/requirements-deploy.txt -q

echo ""
echo "=== 安装完成 ==="
echo "  运行: .venv-deploy/bin/python main.py"
