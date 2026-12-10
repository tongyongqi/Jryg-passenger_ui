# 微信小程序 UI 自动化测试框架

基于 **miniprogram-automator**（微信官方 Node.js SDK）的微信小程序 UI 自动化测试框架。

纯传统测试方案 — 无 AI 依赖，通过 CSS 选择器定位元素，支持元素/文本/页面路径等多种断言。

## 架构概览

```
┌──────────────────────────────────────────────────────┐
│                    编排层 (runner)                      │
│         TestRunner — 测试执行流水线调度                   │
└───────┬──────────┬───────────────────────────────────┘
        │          │
┌───────▼────┐ ┌───▼─────────┐
│  基础层     │ │  判断层       │
│  engine    │ │  asserter    │
│  (Python)  │ │              │
│      │     │ │ 传统断言:      │
│      ▼     │ │ - 元素存在     │
│ ┌────────┐ │ │ - 元素可见     │
│ │ Node.js│ │ │ - 文本匹配     │
│ │ bridge │ │ │ - 元素数量     │
│ │  .js   │ │ │ - 页面路径     │
│ └───┬────┘ │ │ - 截图保存     │
└─────┼──────┘ └──────────────┘
      │ JSONL over subprocess
      ▼
┌─────────────────┐
│ miniprogram-    │
│ automator (npm) │
│ → 微信开发者工具  │
└─────────────────┘
```

## 目录结构

```
WeChatMiniProgramUIAutomation/
├── config/                  # 配置层
│   ├── loader.py            # 配置加载器（YAML + .env）
│   └── settings.yaml        # 主配置文件
├── models/                  # 数据模型
│   └── schemas.py           # Pydantic 模型（TestStep/TestCase/TestSuite/Report）
├── engine/                  # 基础层 — 执行引擎（Python 端）
│   └── automator_engine.py  # Python ↔ Node.js 桥接通信（JSONL 协议）
├── bridge/                  # Node.js 桥接层
│   ├── package.json         # npm 依赖（miniprogram-automator）
│   └── bridge.js            # 桥接脚本（JSON 指令 → automator API）
├── asserter/                # 判断层 — 传统断言
│   └── assertion_engine.py  # 元素/文本/页面路径断言
├── runner/                  # 编排层 — 执行流水线
│   └── test_runner.py       # 测试执行调度器 + 报告生成
├── utils/                   # 工具模块（预留）
├── examples/                # 示例
│   └── testcases/
│       └── login_test_suite.json  # 示例测试用例
├── screenshots/             # 截图输出（自动生成）
├── reports/                 # 测试报告（自动生成）
├── .env.example             # 环境变量模板
├── requirements.txt         # Python 依赖
├── run.py                   # 命令行入口
└── README.md
```

## 快速开始

### 1. 安装依赖

```bash
# Python 依赖
pip install -r requirements.txt

# Node.js 依赖
cd bridge && npm install && cd ..
```

### 2. 配置环境

```bash
cp .env.example .env
# 编辑 .env，填入微信开发者工具 CLI 路径和小程序项目路径
```

### 3. 环境检查

```bash
python run.py check
```

### 4. 编写测试用例

测试用例使用 JSON 格式，每个步骤可以是 `action`（操作）或 `assertion`（断言）：

```json
{
  "name": "登录测试",
  "cases": [
    {
      "title": "正常登录",
      "priority": "P0",
      "steps": [
        {
          "type": "assertion",
          "assertion": "element_exists",
          "selector": ".login-page",
          "title": "验证登录页加载"
        },
        {
          "type": "action",
          "action": "tap",
          "selector": ".login-btn",
          "title": "点击登录按钮"
        },
        {
          "type": "assertion",
          "assertion": "page_path",
          "expected": "pages/home/index",
          "operator": "contains",
          "title": "验证跳转首页"
        }
      ]
    }
  ]
}
```

### 5. 执行测试

```bash
python run.py run -s examples/testcases/login_test_suite.json
```

## 支持的操作

### ACTION 操作

| 操作 | 说明 | 必需字段 |
|---|---|---|
| `tap` | 点击元素 | `selector` |
| `input` | 输入文本 | `selector`, `value` |
| `scroll` | 滚动页面 | `value`（方向: up/down/left/right） |
| `long_press` | 长按元素 | `selector` |
| `back` | 返回上一页 | — |
| `navigate` | 导航到页面 | `value`（URL） |
| `wait` | 等待 | `value`（秒数） |

### ASSERTION 断言

| 断言类型 | 说明 | 必需字段 |
|---|---|---|
| `element_exists` | 元素是否存在 | `selector` |
| `element_visible` | 元素是否可见 | `selector` |
| `element_text` | 元素文本匹配 | `selector`, `expected`, `operator` |
| `element_count` | 元素数量匹配 | `selector`, `expected`, `operator` |
| `page_path` | 页面路径匹配 | `expected`, `operator` |
| `screenshot` | 截图保存 | `value`（文件名） |

### 断言操作符

| 操作符 | 说明 | 适用断言 |
|---|---|---|
| `==` | 等于 | element_text, element_count |
| `!=` | 不等于 | element_text, element_count |
| `contains` | 包含 | element_text, page_path |
| `not_contains` | 不包含 | element_text |
| `regex` | 正则匹配 | element_text |
| `>`, `>=`, `<`, `<=` | 数量比较 | element_count |

## CSS 选择器

使用微信小程序的 CSS 选择器语法定位元素：

- `.class-name` — 按 class 匹配
- `#id-name` — 按 id 匹配
- `view` — 按标签名匹配
- `.parent .child` — 后代选择器

## 技术说明

miniprogram-automator 是微信官方提供的 **Node.js** 自动化 SDK（npm 包），通过 WebSocket 连接微信开发者工具。本项目采用 **Python + Node.js 混合架构**：

- **Python 端**：测试用例管理、执行编排、断言验证、报告生成
- **Node.js 桥接层**（`bridge/bridge.js`）：封装 miniprogram-automator API，通过 JSONL 协议与 Python 通信
- **通信协议**：Python 发送 JSON 指令 → Node.js 执行 → 返回 JSON 结果
