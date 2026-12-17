# CodeBuddy Bridge 操作全流程指南

从拿到工程到日常使用，照着走即可。全程约 10 分钟（不含 CLI 登录）。

---

## 链路总览

```
Codex
  └─ openai_base_url → http://127.0.0.1:15721/v1   (CC Switch, 已有)
       └─ 路由到 codebuddy-bridge 供应商
            └─ http://127.0.0.1:15723/v1            (本工程桥接)
                 └─ codebuddy -p --output-format stream-json
                      └─ WorkBuddy 账号额度 + 模型
```

**关键**：Codex 侧不用改 `openai_base_url`，它已经指向 CC Switch。你只在 CC Switch 里加一个供应商，模型选择仍在 Codex 里做。

---

## 阶段 0 · 确认环境（1 分钟）

```bash
# 工程路径
cd /Users/frank/WorkBuddy/2026-12-16-11-11-42/codebuddy-bridge

# 内置 Python 能跑
./runtime/python/bin/python3 -V
# 期望: Python 3.13.12

# CLI 本体在
ls /Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy
```

两项都 OK 再往下。

---

## 阶段 1 · API Key 凭证（首次配置一次）

桥接用 **CodeBuddy API Key** 认证，不用扫码登录。首次双击 `launch.command` 时，脚本会提示你粘贴 API Key，保存到 `state/api-key.txt`（权限 600），之后每次启动自动读取，无需再管。

**如何拿到 API Key：**

1. 浏览器打开 https://copilot.tencent.com/profile/ 并登录（用你的 WorkBuddy 账号）
2. 在页面里找到「API Key」/「访问密钥」区域，创建或复制一个 Key
3. 首次运行脚本时粘贴进去即可

如果已有 Key，也可以直接写到文件里，跳过交互：

```bash
printf '你的APIKey' > /path/to/codebuddy-bridge/state/api-key.txt
chmod 600 /path/to/codebuddy-bridge/state/api-key.txt
```

或用环境变量（优先级高于文件）：

```bash
export CODEBUDDY_API_KEY="你的APIKey"
```

中国版账号脚本会自动设 `CODEBUDDY_INTERNET_ENVIRONMENT=internal`，不用手动配。

**验证：** 启动后发一个请求，若返回正常内容即认证成功；若 502 且错误含 `API Key 无效`，说明 Key 不对，重新配置即可。

## 阶段 2 · 启动桥接服务

**推荐：双击 `launch.command`**（macOS）。它自动做阶段 0 环境检查 + **阶段 1 登录（自动）** + 启动服务 + 回显日志，并在浏览器弹出管理 GUI。日志同时写入 `state/bridge.log`。

登录是自动的：脚本检测到 CLI 未登录时，会弹一个 Terminal 窗口跑 `/login`，你在里面扫码授权即可。脚本每 5 秒轮询，登录成功后自动继续启动服务（最多等 300 秒，可用 `CODEBUDDY_LOGIN_WAIT` 调整）。如果系统不允许脚本弹终端（权限限制），脚本会打印登录命令让你手动粘贴，然后继续等待检测。登录只需一次，CLI 之后会记住。

手动方式：

```bash
cd /Users/frank/WorkBuddy/2026-12-16-11-11-42/codebuddy-bridge
./start.sh
```

正常输出：

```
[INFO] bridge listening on 127.0.0.1:15723 (...)
[INFO] GUI: http://127.0.0.1:15723/
```

启动后**自动弹出管理界面**。没弹就手动访问日志里那个 GUI 地址。

**保持这个终端窗口开着**。服务在前台运行，Ctrl-C 停止。

### 管理 GUI 能做什么

进程拉起后浏览器自动打开 `http://127.0.0.1:<当前端口>/`，一页式管理：

- **API 接入信息**：Base URL、Chat/Responses 端点、API Key、协议——都带一键复制，直接填进 CC Switch
- **凭证**：直接粘贴 CodeBuddy API Key 保存，写入 `state/api-key.txt`（权限 600），不用碰终端；点「删除/解绑」可清除 Key、解除关联后重新填写（若 Key 来自环境变量，会提示需从启动环境移除）
- **全链路自检**：点「一键测试」，逐项检查 CLI 本体 → Node → 凭证 → 模型源 → 暴露模型 → **真实模型调用**。全绿即等价于一个可用 API 供应商，红项给修复提示
- **模型配置**：默认只有 `auto` 一个模型；从 WorkBuddy `product.json` 下拉全部模型（实测 42 个）自行加入，改动只写 `models.json`，编辑对外 ID / CLI model 值 / 上下文窗口，点「保存配置」即写入 `models.json` 并同步注册表
- **用量与日志**：总请求/成功率/Token/缓存命中率/Credits/平均延迟汇总卡片，分模型用量表，请求日志（状态筛选、搜索、点击展开完整遥测：usage 构成、阶段 stages、modelUsage、CLI init、结束原因、上下文用量、Credits），每 5 秒刷新

GUI 显示的 Base URL 会随端口漂移自动更新，不用手改。API Key 保存后自检会自动跑一遍。

### 端口漂移说明

如果 15723 被占用，服务自动顺延到 15724、15725…（最多试 20 个）。当前地址写在：

```bash
cat state/bridge.json
```

```json
{
  "port": 15724,
  "base_url": "http://127.0.0.1:15724/v1",
  "models": [...],
  "updated_at": "..."
}
```

**CC Switch 里填 base_url 时读这个文件，别写死端口。**

### 后台常驻（可选）

想关掉终端也运行，用 LaunchAgent。这是改系统配置，需要你确认后我再做。

### 快速自检

另开一个终端：

```bash
curl --noproxy '*' -s http://127.0.0.1:15723/health | python3 -m json.tool
```

看 `status: ok`、`cli_exists: true`。

---

## 阶段 3 · CC Switch 接入（GUI 操作）

打开 CC Switch，新增一个 codex 供应商：

| 字段 | 填什么 |
|---|---|
| 名称 | `codebuddy-bridge`（随意） |
| Base URL | `http://127.0.0.1:15723/v1`（漂移时读 `state/bridge.json`） |
| API Key | 任意非空字符串，如 `local-bridge`（桥接不校验，CLI 走登录态） |
| 协议 | `responses`（Codex 用这个）或 `chat_completions` |
| 模型列表 | `auto`, `deepseek-v3-2-volc`, `glm-5.1`, `kimi-k2.5`, `minimax-m2.7`, `glm-5v-turbo`, `glm-5.0`, `glm-4.7` |

模型清单也可以让 CC Switch 从 `GET /v1/models` 自动拉取。要加模型就编辑 `models.json`。

**注意**：这一步是在 CC Switch 里新增，不要动现有的 aihubmix / codex-official 供应商。

---

## 阶段 4 · Codex 切换模型

Codex 侧不用改 base_url。在 Codex 的模型选择器里，选你刚加的供应商下的模型。

或者编辑 `~/.codex/config.toml` 顶层：

```toml
model = "ccs-codebuddy-bridge/auto"   # 模型名前缀以 CC Switch 实际生成的为准
model_reasoning_effort = "high"
```

推理强度会映射到 CLI 的 `--effort`：

| Codex 传入 | CLI 档位 |
|---|---|
| minimal / none | minimal |
| low | low |
| medium / med | medium |
| high | high |
| xhigh / higher | xhigh |
| max | max |
| ultracode | ultracode |

---

## 阶段 5 · 端到端验证

### 5.1 直接打桥接

```bash
curl --noproxy '*' -sS http://127.0.0.1:15723/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"说一个字"}],"reasoning_effort":"low"}'
```

成功响应里应有：

- `choices[0].message.content` —— 模型回复
- `usage.prompt_tokens_details.cached_tokens` —— 缓存命中数
- `codebuddy_bridge.cache_hit_rate_pct` —— 缓存命中率
- `codebuddy_bridge.total_cost_usd` —— 成本
- `codebuddy_bridge.credits` / `credit_status` —— WorkBuddy 积分消耗
- `codebuddy_bridge.context_used` / `finish_reason` / `usage_by_category` —— 上下文用量、结束原因、上下文构成

### 5.2 经 CC Switch 打

```bash
curl --noproxy '*' -sS http://127.0.0.1:15721/v1/responses \
  -H "Content-Type: application/json" \
  -d '{"model":"<CC Switch 里显示的完整模型名>","input":"说一个字"}'
```

### 5.3 看统计报告

```bash
curl --noproxy '*' -s http://127.0.0.1:15723/stats | python3 -m json.tool
```

里面有价值段：`success_rate_pct`、`cache_hit_rate_pct`、`total_cost_usd`、`total_credits`、`avg_latency_ms`、`avg_api_latency_ms`、`aggregate_usage`、`by_model`（分模型用量）、`recent`（最近 500 条完整遥测日志）。GUI 的「用量与日志」同样可见。

### 5.4 真实验证

去 Codex 发一条消息。然后看桥接终端的日志，应该出现：

```
[INFO] cb_xxxx model=auto effort=low in=123 cache=45 out=67 cost=$0.000xxx 3400ms
```

---

## 日常使用

### 启动 / 停止

```bash
./start.sh          # 启动（前台）
Ctrl-C              # 停止
```

### 改模型清单

两种方式，都不用改代码：

- **GUI（推荐）**：在管理界面下拉上游模型 → 加入 → 编辑 → 点「保存配置」，即时生效
- **手改文件**：编辑 `models.json` 后需重启服务（启动时加载）

保存后到 CC Switch 刷新模型列表即可看到新模型。

```json
{"id": "对外名", "real_model": "CLI --model 值", "context_window": 200000,
 "capabilities": ["chat","tools"], "name": "显示名"}
```

`real_model: null` 表示不传 `--model`，用 CLI 默认。

改完重启服务，再在 CC Switch 里刷新模型列表。

### 看用量

- 实时：`curl --noproxy '*' -s http://127.0.0.1:15723/stats`
- 持久：`state/stats.json`（含 credits、上下文构成、阶段、init 等全部 CLI 原生遥测）
- WorkBuddy 后台：看账号额度（这是真实扣费口径）

---

## 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| 502 `Authentication required` | CLI 没登录 | 做阶段 1 |
| 502 `CLI call failed after 3 attempts` | CLI 路径错 / 崩溃 | 看 `/health` 的 `cli_exists`；用 `CODEBUDDY_CLI` 指定路径 |
| 端口连不上 | 端口漂移了 | 读 `state/bridge.json` 取当前端口 |
| 上游 502 Bad Gateway | 本地代理劫持 | 桥接已清代理变量；检查 Clash 是否把 15723 也代理了 |
| 缓存命中率 0 | 每次 prompt 完全不同 | 正常现象；检查是否用了 `NO_PROXY` 导致链路绕路 |
| 响应慢 | 每次起 CLI 进程 | 固有限制，无 token 级流式 |
| 成本显示 0 | CLI 的 result 事件没带 cost | 看 `codebuddy_bridge.duration_ms`；成本以 WorkBuddy 后台为准 |

### 查日志

桥接终端直接看。要更详细：

```bash
CODEBUDDY_BRIDGE_RETRIES=4 ./start.sh
```

---

## 迁移到新机器

1. 整个 `codebuddy-bridge/` 目录拷过去（55M+）
2. 确认目标机器是 arm64 Mac
3. 目标机器装好 WorkBuddy 并登录 CLI（阶段 1）
4. `./start.sh`
5. CC Switch 里重配供应商地址

Python 不用装，直接用 `runtime/python/bin/python3`。

---

## 边界与限制

- **CLI 本体不可移植**：在 `/Applications/WorkBuddy.app` 里，登录态也在那。这是唯一外部依赖。
- **对外协议对齐真实供应商**：抓了 aihubmix 的真实 Responses 流逐字段对照。SSE 四行格式（`id`/`event`/`:HTTP_STATUS/200`/`data`）、完整响应字段、usage 用 `input_tokens/output_tokens/*_details/x_details`、标准错误对象、限流返回 429 —— 全部与真实供应商一致。Codex 靠 `event:` 行分发事件，这是之前重连的根因。
- **流式**：`/v1/responses` 支持 SSE 流，事件名/结构与真实供应商一致，以 `response.completed` 收尾。reasoning 模式会返回 reasoning item（含 summary）。
- **成本口径**：`total_cost_usd` 是 CLI 上报的估算，真实扣费看 WorkBuddy 后台。
- **限流是按模型计的**：某模型报 429 时，换其他已授权模型通常可继续（GUI 全链路自检会明确报出限流和重置时间）。
- **不碰现有配置**：本工程不改 Codex 的 `config.toml`、不改 CC Switch 现有供应商。接入动作由你确认后执行。

---

## 快速命令卡

```bash
DIR=/Users/frank/WorkBuddy/2026-12-16-11-11-42/codebuddy-bridge

# 启动
cd $DIR && ./start.sh

# 健康检查
curl --noproxy '*' -s http://127.0.0.1:15723/health | python3 -m json.tool

# 当前端口
cat $DIR/state/bridge.json | grep -E '"port"|"base_url"'

# 用量报告
curl --noproxy '*' -s http://127.0.0.1:15723/stats | python3 -m json.tool

# 测试请求
curl --noproxy '*' -sS http://127.0.0.1:15723/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"hi"}]}'

# CLI 登录状态
/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy auth status
```
