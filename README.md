# Antigravity ↔ Muse Bridge（零依赖本机双向静默桥接）

> **中文文档（当前）** | **[English Documentation](#english-documentation)**

基于 **Google Antigravity Sidecar**（`sidecar.json` + 官方 `agentapi send-message --as-user`）与原子文件队列构建的 **零依赖、零端口、零凭据** 本机双向互通桥接，用于打通 **Antigravity 桌面端会话** 与 **Meta Muse 桌面端** 之间的静默收发消息、同步等回复以及专属浏览器任务派发/唤醒闭环。

---

## 核心特性

- **零第三方依赖**：纯 Python 3 标准库 + Windows PowerShell，无需 `pip`/`npm` 依赖，无需暴露本地 HTTP/WebSocket/CDP 端口。
- **严守官方入口与白名单**：只通过 Antigravity 官方 `agentapi send-message --as-user` 静默投递，不碰剪贴板、不抢前台焦点、不探测私有接口；通过 `config.json` 严格限制允许互通的白名单会话 ID。
- **防竞态同步等回复（`-WaitReply`）**：`send-to-dy.ps1 -WaitReply` 在投递前先锁定会话基线步号（`step_index`），彻底杜绝极速回复丢消息；同时自动回查 `transcript_full.jsonl` 防止超长回复被截断。
- **聊天通道与任务通道分离（`muse_tasks`）**：
  - **聊天/汇报通道**（`inbox/` ↔ `outbox/`）：Muse 主动给 Antigravity 发指令并拿完整回复；
  - **专属任务队列**（`muse_tasks/pending` → `claimed`）：Antigravity 总控主动向后台待命的 Muse 派发浏览器操控等任务单（0.5s 内原子认领唤醒），**不与日常聊天和巡检消息串台**，并支持发送 `stop` 结束待命信号让 Muse 优雅收工。

---

## 架构总览

```mermaid
flowchart LR
    subgraph Muse["Muse 桌面端"]
        M1["send-to-dy.ps1 -WaitReply"]
        M2["wait-muse-task.ps1 后台待命"]
    end

    subgraph Queue["本机原子文件队列（sidecar_data/muse-inbox/data）"]
        Q1["inbox/*.json"]
        Q2["outbox/latest.json + events.jsonl"]
        Q3["muse_tasks/pending -> claimed"]
    end

    subgraph AGY["Antigravity 桌面端"]
        S["bridge.py (Sidecar 常驻进程)"]
        C["目标总控会话（transcript.jsonl）"]
        D["dispatch_muse_task.py 派单脚本"]
    end

    M1 -->|原子写入| Q1
    Q1 -->|agentapi send-message| S
    S -->|静默投递| C
    C -->|增量监听 transcript| S
    S -->|实时落盘| Q2
    C -.->|wait_reply.py 命中返回| M1
    D -->|原子派发任务/stop信号| Q3
    Q3 -->|RC=0 唤醒 / RC=3 停挂| M2
```

---

## 目录结构

| 文件 | 作用 |
| :--- | :--- |
| `bridge.py` | Antigravity Sidecar 守护进程：消费 `inbox/*.json` 静默投递 + 增量监听 `transcript.jsonl` 写入 `outbox/` |
| `config_loader.py` | 统一配置加载器（支持 `config.json` 与环境变量覆盖） |
| `config.example.json` | 配置文件模板（需复制为 `config.json` 并填入会话 ID） |
| `sidecar.example.json` | Antigravity Sidecar 声明模板 |
| `install.ps1` | Windows 一键安装向导（复制脚本、检测 Python 并生成 `sidecar.json` / `config.json`） |
| `send-to-dy.ps1` | Muse → Antigravity 发消息入口（支持 `-WaitReply` 原地阻塞等完整回复） |
| `wait-dy-reply.ps1` / `wait_reply.py` | 独立等回复脚本（支持 `--after-step`、`--print-baseline`、`--include-progress`） |
| `wait-muse-task.ps1` / `wait_muse_task.py` | Antigravity → Muse 专属任务待命脚本（支持原子认领、`-TimeoutSec 0` 单次轮询、`-Peek` 只读预览） |
| `dispatch_muse_task.py` | Antigravity 总控派单脚本（支持 `--type browser_task / general_task / stop`） |
| `tests/test_bridge_suite.py` | 全隔离自动化单元测试套件 |

---

## 快速安装（Windows）

### 方式一：一键脚本安装（推荐）

```powershell
git clone https://github.com/Lzero-two/antigravity-muse-bridge.git
cd antigravity-muse-bridge

# 将 <你的Antigravity会话UUID> 替换为目标总控会话 ID
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -ConversationId "<你的Antigravity会话UUID>"
```

安装完成后，在 Antigravity 桌面端的 **Automations / Sidecars** 中启用 `muse-inbox` 即可自动拉起后台桥接进程（`restart_policy: "always"`）。

### 方式二：手动配置

1. 将仓库脚本复制到 `%USERPROFILE%\.gemini\config\sidecars\muse-inbox\`；
2. 复制 `config.example.json` 为 `config.json`，填入 `default_conversation_id` 与 `allowed_conversations`；
3. 复制 `sidecar.example.json` 为 `sidecar.json`，必要时将 `command` 改为本机 `python.exe` 绝对路径；
4. 在 Antigravity 中启用 `muse-inbox` Sidecar。

---

## 日常使用指南

### 1. Muse 向 Antigravity 发消息并原地等回复

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\send-to-dy.ps1" `
  -Text "汇报当前进度" -WaitReply -ReplyTimeoutSec 180
```

- 省略 `-ConversationId` 时自动使用 `config.json` 中配置的默认总控会话；
- 返回完整 JSON，包含 `baseline`、`send`（投递回执）和 `reply`（含 `step_index`、`next_after_step`、`content`）。

### 2. Muse 挂起待命接收 Antigravity 派发的专属任务

**后台长守候（任务一落盘 0.5 秒内秒级唤醒）：**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\wait-muse-task.ps1" -TimeoutSec 1800
```

**定时任务单次轮询（不阻塞立即返回）：**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\wait-muse-task.ps1" -TimeoutSec 0
```

**退出码约定**：

| 退出码 | JSON `status` | 含义与建议动作 |
| :---: | :--- | :--- |
| **`0`** | `"task"` | 领到新任务（已自动从 `pending/` 原子移入 `claimed/` 防重）→ 执行任务并调用 `send-to-dy.ps1` 回传结果 |
| **`3`** | `"stop"` | 收到总控发来的**结束待命信号**（`task.type == "stop"` / `action == "stop_waiting"`）→ 立即退出待命，不再续挂 |
| **`2`** | `"timeout"` | 等待超时且队列为空 → 仍在任务期可继续续挂 |
| **`1`** | — | 脚本参数或运行异常 |

### 3. Antigravity 总控向 Muse 派单 / 发送结束待命信号

**派发浏览器协作任务：**

```powershell
python "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\dispatch_muse_task.py" `
  --type browser_task `
  --title "在浏览器中核对页面状态" `
  --url "https://example.com" `
  --instructions "打开页面检查状态后调用 send-to-dy.ps1 回传结果"
```

**全部收工，通知 Muse 结束待命：**

```powershell
python "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\dispatch_muse_task.py" --type stop
```

---

## 运行单元测试

```powershell
python -m unittest discover -s tests -v
```

## Token 消耗与省流说明

- **等待期间 0 Token 消耗**：`bridge.py` Sidecar 与 `wait-muse-task.ps1` 均由纯本机 Python 轮询本地文件（每 `0.5s` 扫描一次目录），**不调用任何大模型接口**，等待期间完全不耗 Token（CPU 几乎 0%，仅占几 MB 内存）。
- **仅在唤醒瞬间消耗 Token**：
  1. **收到真实任务（`RC=0`）**：唤醒 Muse 执行任务并回传结果（正常业务消耗）；
  2. **等待超时续挂（`RC=2`）**：例如 `-TimeoutSec 1800`（30 分钟）到期无任务返回超时，Muse 被唤醒判断是否续挂会消耗 **1 轮对话 Token**；
  3. **定时轮询模式（`-TimeoutSec 0`）**：每次定时触发 AI 判断都会消耗 Token，仅适合低频定时检查。
- **最佳实践（彻底 0 Token 休眠）**：无后续浏览器/桌面任务时，总控直接执行 `dispatch_muse_task.py --type stop` 发送结束待命信号（`RC=3`），Muse 收到后立刻退出等待不再续挂，两边共同进入 **0 Token 静默休眠**。

## 安全与隐私说明

- `config.json`、`sidecar.json` 及运行期数据目录均已写入 `.gitignore`，切勿将包含个人会话 ID 或聊天记录的运行数据提交到公开仓库；
- 切换新总控会话时，只需更新 `config.json` 中的 `default_conversation_id` 与 `allowed_conversations` 并重启 `muse-inbox` Sidecar 进程，Muse 侧调用命令无需任何修改。

---

<a id="english-documentation"></a>

# English Documentation

> **[中文文档](#antigravity--muse-bridge零依赖本机双向静默桥接)** | **English Documentation (Current)**

A **zero-dependency, port-free, credential-free** local bidirectional bridge connecting **Google Antigravity Desktop** (via official Sidecar `sidecar.json` and `agentapi send-message --as-user`) with **Meta Muse Desktop**. It enables silent message delivery, race-free synchronous reply waiting, and an isolated task queue for dispatching browser or desktop automation tasks from Antigravity to Muse.

## Key Features

- **Zero External Dependencies**: Pure Python 3 standard library + Windows PowerShell. No `pip`/`npm` packages, no local HTTP/WebSocket/CDP ports, no clipboard or window-focus hijacking.
- **Official Entrypoint & Strict Whitelist**: Delivers messages exclusively through Antigravity's `agentapi send-message --as-user` to whitelisted conversation UUIDs declared in `config.json`.
- **Race-Free Synchronous Reply (`-WaitReply`)**: Captures the conversation's baseline `step_index` before sending to prevent missing fast replies, and automatically resolves truncated long messages from `transcript_full.jsonl`.
- **Isolated Control & Task Channels**:
  - **Chat / Report Channel** (`inbox/` ↔ `outbox/`): Muse sends requests to an Antigravity controller session and receives structured replies.
  - **Dedicated Task Queue** (`muse_tasks/pending` → `claimed`): Antigravity dispatches structured JSON tasks (e.g., browser actions) to a waiting Muse process via atomic file moves without colliding with normal chat logs, including a dedicated `stop` signal (`exit code 3`) to end standby cleanly.

## Quick Start (Windows)

```powershell
git clone https://github.com/Lzero-two/antigravity-muse-bridge.git
cd antigravity-muse-bridge

powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -ConversationId "<YOUR_ANTIGRAVITY_CONVERSATION_UUID>"
```

Then enable `muse-inbox` under Antigravity **Automations / Sidecars** (`restart_policy: "always"`).

## Usage

### 1. Send from Muse and wait for Antigravity reply

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\send-to-dy.ps1" `
  -Text "Report current progress" -WaitReply -ReplyTimeoutSec 180
```

### 2. Standby in Muse for Antigravity-dispatched tasks

```powershell
# Blocking standby (wakes within 0.5s when a task arrives)
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\wait-muse-task.ps1" -TimeoutSec 1800

# Non-blocking single poll (ideal for scheduled polling)
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\wait-muse-task.ps1" -TimeoutSec 0
```

**Exit Codes**:
- `0` (`status: "task"`): Claimed a task atomically into `claimed/`. Execute and report back via `send-to-dy.ps1`.
- `3` (`status: "stop"`): Received end-of-standby signal (`task.type == "stop"` / `action == "stop_waiting"`). Stop waiting immediately.
- `2` (`status: "timeout"`): No task arrived before timeout.
- `1`: Script or argument error.

### 3. Dispatch a task or stop signal from Antigravity

```powershell
# Dispatch a browser task
python "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\dispatch_muse_task.py" `
  --type browser_task `
  --title "Inspect webpage status" `
  --url "https://example.com" `
  --instructions "Verify the target page and report back via send-to-dy.ps1."

# Send stop-waiting signal when idle
python "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\dispatch_muse_task.py" --type stop
```

## Token Usage & Cost Control

- **Zero Tokens While Waiting**: Both `bridge.py` (Sidecar) and `wait-muse-task.ps1` are pure local Python processes checking local directories every `0.5s`. They make **zero LLM API calls** while idle.
- **Tokens Are Only Used on Wake-up**:
  1. **Task claimed (`RC=0`)**: Wakes Muse to execute the task and reply (normal work).
  2. **Standby timeout (`RC=2`)**: When `-TimeoutSec` (e.g. `1800s` / 30 min) expires with no task, waking Muse to decide whether to re-arm consumes **1 turn** of tokens.
- **Best Practice for 0-Token Idle**: When no further browser/desktop tasks remain, run `dispatch_muse_task.py --type stop` (`RC=3`). Muse immediately exits standby without re-arming, keeping both sides at **0 token consumption**.

## Tests

```powershell
python -m unittest discover -s tests -v
```

## License

MIT License. See [LICENSE](LICENSE).
