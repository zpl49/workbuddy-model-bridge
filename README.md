# CodeBuddy Bridge

把 WorkBuddy / CodeBuddy CLI 包装成 OpenAI 兼容的本地 API 供应商，供 CC Switch / Codex 统一调度。用你自己的 WorkBuddy 账号额度，无需向公司申请额外资源。

## 自包含说明

- **内置 Python 3.13.12**（`runtime/python/`，55MB）：不依赖系统 Python，不装任何全局包，只用标准库。整个目录拷到任何 Mac（arm64）可直接运行。
- **所有状态落在工程内** `state/`：注册表、统计，不写 `~/.cc-switch/` 或其他外部目录。
- **相对路径定位**：`start.sh` 从任意目录启动都能找到工程根。
- **Git 入库范围**：`runtime/`（平台相关本机运行时）、`state/`（含 API Key 与统计）、`models.json`（本机模型配置）由 `.gitignore` 排除。克隆后可直接用系统 Python 3.10+ 运行；GUI 首次保存模型时会生成 `models.json`（未生成时回退 `auto`）。

> 唯一外部依赖：**CodeBuddy CLI 本身**（在 `/Applications/WorkBuddy.app` 内，登录态也在那里），无法拷进工程。启动时自动探测；可用 `CODEBUDDY_CLI` 环境变量覆盖。

## 前置条件（一次）

用 **CodeBuddy API Key** 认证，不用扫码登录：

1. 打开 https://copilot.tencent.com/profile/ 登录，复制 API Key
2. 打开管理 GUI，在「凭证」里粘贴并保存（写入 `state/api-key.txt`，权限 600）

也可直接写文件 `state/api-key.txt` 或设环境变量 `CODEBUDDY_API_KEY`。中国版自动设 `CODEBUDDY_INTERNET_ENVIRONMENT=internal`。

## 工程结构

```
codebuddy-bridge/
├── bridge.py          入口（仅启动后端）
├── backend/           Python 后端（标准库，无第三方依赖）
│   ├── main.py        参数解析、端口漂移绑定、注册表、生命周期
│   ├── server.py      HTTP 服务、路由、SSE 流式
│   ├── config.py      路径与常量
│   ├── cli.py         CLI 调用（环境、命令、重试）
│   ├── models.py      models.json + product.json 模型目录
│   ├── protocol.py    Responses/Chat 协议映射
│   ├── credentials.py API Key 存取
│   ├── stats.py       请求记录与 CLI 遥测统计
│   ├── registry.py    端口注册表
│   ├── diagnose.py    全链路自检
│   └── util.py        日志与工具
├── frontend/          前端静态资源（由后端托管）
│   ├── index.html
│   ├── style.css
│   └── app.js
├── tests/             跨平台单测 + 生命周期测试
│   ├── test_platform.py
│   └── lifecycle_test.py
├── models.json        暴露模型配置
├── launch.command     一键启动（macOS）
├── launch.bat         一键启动（Windows 备用）
├── start.sh           手动启动脚本
└── runtime/python/    内置 Python 3.13.12
```

## 跨平台

| 系统 | 启动 | Python | CLI |
|---|---|---|---|
| macOS | 双击 `launch.command` 或 `./start.sh` | 内置 `runtime/python/` | WorkBuddy.app 自带 |
| Linux | `./start.sh` | 内置或 PATH 的 python3 ≥ 3.10 | 用 `CODEBUDDY_CLI` 指定 |
| Windows | 双击 `launch.bat` | `py -3` / PATH python ≥ 3.10，或把 Windows 版 Python 放到 `runtime\python\` | WorkBuddy 安装目录或 `CODEBUDDY_CLI` |

- 平台差异已内置：CLI 候选路径按 OS 切换；node 自动查 PATH 与 WorkBuddy 自带（darwin-arm64 / win32-x64）；Windows 下 `.cmd` 走 `cmd /c`、JS 入口走 `node <script>`；打开浏览器分别用 `open` / `start` / `xdg-open`
- 可用环境变量覆盖：`CODEBUDDY_CLI`、`CODEBUDDY_NODE`、`CODEBUDDY_PRODUCT_JSON`、`CODEBUDDY_API_KEY`

## 测试

```bash
python tests/test_platform.py          # 跨平台单元测试（无网络）
CODEBUDDY_API_KEY=... python tests/lifecycle_test.py   # 新设备从 0 到可用的生命周期测试
```

`lifecycle_test.py` 会把工程拷贝到临时目录（不含 `state/`），依次验证：无凭证启动 → GUI 填 Key → 自检 → 流式/非流式调用 → 统计 → 端口漂移 → 清理。不传 Key 时跳过真实调用阶段。

## 启动

```bash
./start.sh
```

- 默认监听 `127.0.0.1:15723`
- **端口漂移**：被占用则自动从 15723 顺延到 15724、15725…，当前地址写入 `state/bridge.json`
- 上游（CC Switch）读 `state/bridge.json` 的 `base_url` 即可获得当前端点，无需写死端口
- 环境变量：`CODEBUDDY_BRIDGE_PORT` / `CODEBUDDY_BRIDGE_TIMEOUT` / `CODEBUDDY_BRIDGE_RETRIES`

## CC Switch 接入

新增一个供应商：

| 字段 | 值 |
|---|---|
| Base URL | `http://127.0.0.1:15723/v1`（端口漂移时读 `state/bridge.json`） |
| 协议 | `responses` 或 `chat_completions` 均可 |
| API Key | 任意非空字符串（桥接不校验，CLI 用登录态） |
| 模型列表 | 见 `models.json`，或 GET `/v1/models` 动态获取 |

## 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | **管理 GUI**（启动后自动弹出） |
| GET | `/api/config` | 当前配置：Base URL、各端点、CLI、effort 档位、模型清单 |
| GET | `/api/upstream-models` | WorkBuddy `product.json` 中的全部对话模型（约 42 个，供 GUI 下拉）——不信任 `--help`，那是 CLI lite 子集 |
| POST | `/api/models` | 保存模型配置到 `models.json`，即时生效 |
| GET | `/health` | 健康检查、CLI 状态、当前统计 |
| GET | `/v1/models` | 模型列表（含上下文窗口、能力标记） |
| POST | `/v1/chat/completions` | OpenAI chat 兼容 |
| POST | `/v1/responses` | OpenAI Responses 兼容（Codex 用这个） |
| GET | `/api/key-status` | API Key 配置状态（脱敏） |
| POST | `/api/key` | GUI 保存 API Key 到 `state/api-key.txt` |
| DELETE | `/api/key` | GUI 删除 Key、解除关联（环境变量来源会提示需从启动环境移除） |
| POST | `/api/diagnose` | 全链路自检（CLI/凭证/模型源/真实调用） |
| GET | `/stats` | 用量汇总 + 分模型用量 + 最近 500 条请求日志（含完整 CLI 遥测） |

`--no-browser` 可禁止启动时自动弹 GUI（脚本化场景用）。

## 反馈能力（供应商级）

每次响应都带 `codebuddy_bridge` 字段，CC Switch 可读取：

```json
"codebuddy_bridge": {
  "request_id": "cb_xxx",
  "real_model": "deepseek-v3-2-volc",
  "effort": "high",
  "total_cost_usd": 0.0012,
  "duration_ms": 3400,
  "duration_api_ms": 1200,
  "cache_hit_rate_pct": 94.6,
  "credits": 0.06,
  "credit_status": "known",
  "finish_reason": "stop",
  "context_used": 24216,
  "service_tier": "standard",
  "usage_by_category": {"systemPrompt": 2402, "conversation": 1616, "tools": 20171, "mcp": 0, "skills": 27},
  "session_id": "...",
  "num_turns": 3,
  "stages": [{"model": "deepseek-v4.1-flash", "usage": {}, "credits": 0.06}]
}
```

标准 `usage` 完整透传：Responses 为 `input_tokens/output_tokens/input_tokens_details/output_tokens_details/x_details`；Chat 为 `prompt_tokens/completion_tokens`。

`/stats` 汇总：总请求数、成功率、聚合 token（含缓存读/写、推理 token）、缓存命中率、累计 Credits 与成本、平均延迟/上游 API 延迟、分模型用量（`by_model`）以及最新 500 条请求日志（`recent`：端点、流式标记、耗时、轮次、结束原因、上下文用量、分类构成、credits、modelUsage、CLI 会话 init、阶段 stages、权限拒绝）。GUI「用量与日志」按主流供应商控制台展示汇总卡片、分模型用量表与可展开请求日志。

## 参数映射

| 入参（OpenAI） | CLI 参数 |
|---|---|
| `model` | `--model`（查 `models.json` 的 `real_model`） |
| `reasoning.effort` / `reasoning_effort` | `--effort`（minimal/low/medium/high/xhigh/max/ultracode） |
| `messages[].content` | 拼成 prompt，system 单独提取 |
| `max_tokens` | 忽略（由 CLI 侧约束） |

## 稳定性设计

- **端口漂移**：占用即顺延，注册表每 10 秒刷新
- **调用重试**：CLI 失败自动重试 2 次，指数退避（1s/2s/4s）
- **代理隔离**：调用 CLI 时清除 HTTP_PROXY 等变量，避免本地代理劫持上游连接
- **统计持久化**：请求记录与全量 CLI 遥测（usage/credits/耗时/上下文/阶段/init）落 `state/stats.json`，重启不丢

## 模型清单

编辑 `models.json` 即可增删模型，无需改代码：

```json
{"id": "对外模型名", "real_model": "CLI --model 值", "context_window": 200000, "capabilities": ["chat","tools"], "name": "显示名"}
```

`real_model: null` 表示不传 `--model`，用 CLI 默认模型。

## 限制

- 对外协议严格对齐真实 Responses 供应商（抓 aihubmix 真实流逐字段对照）：SSE 四行格式（`id`/`event`/`:HTTP_STATUS/200`/`data`）、完整响应对象字段、usage 用 `input_tokens/output_tokens/*_details/x_details`（非 chat 的 prompt_tokens）、标准错误对象（message/type/param/code）、限流返回 429
- `/v1/responses` 支持 SSE 流式：事件名/字段与真实供应商一致（response.created/in_progress/output_item.added/reasoning_text.delta/output_text.delta/.../response.completed）
- 增量文本由 CLI 一次性给出，非逐 token；但事件序列完整，Codex 不再报 stream disconnected
- 每次调用起一个 CLI 进程，首 token 延迟高于原生 API
- 消耗的是 WorkBuddy 账号额度；具体扣减规则以 WorkBuddy 后台为准
