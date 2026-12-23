# Antigravity ↔ Muse Bridge v2.0（零依赖本机双向高可靠桥接）

> **中文文档（当前）** | **[English Documentation](#english-documentation)**

基于 **Google Antigravity Sidecar**（`sidecar.json` + 官方 `agentapi send-message --as-user`）与原子文件队列构建的 **零依赖、零端口、零凭据** 本机双向互通桥接，用于打通 **Antigravity 桌面端（单会话或多项目窗口）** 与 **Meta Muse 桌面端** 之间的静默消息收发、防漏回复读取、统一多频道唤醒与离线强提醒。

---

## v2.0 核心升级与特性

- **统一多频道事件枢纽（`wait-muse-hub.ps1` / `muse_hub.py`）**：
  - 彻底解决多项目窗口队列割裂（挂 A 漏 B/C）及「等任务漏回复 / 等回复漏任务」痛点；
  - Muse 只需挂 **1 条统一守望命令**，即可同时监听所有已配置频道的任务单与 Antigravity 新聊天回复；
  - **防双挂互斥（`RC=4 superseded`）**：新实例启动自动顶替僵死旧实例，杜绝多进程抢单；
  - **单频道 `stop` 不误杀全局**：支持 `--scope channel` 仅暂停单频道，仅 `--scope all` 才全局休眠（`RC=3`）。
- **持久化已读游标 + 防早退聚合（`read_cursors.json`）**：
  - 自动记录每个会话的已读 `step_index`：重连时不传 `-AfterStep` 也会从上次已读步接着查，**毫秒级捞回两次调用空窗期内落盘的全部漏网回复**；
  - 新增 `-SettleMs`（连续回复静默聚合，防只截到一句过渡提示）与 `-SinceLastUser`；
  - 自动回查 `transcript_full.jsonl` 防止长回复截断，并修复日志压缩/截断后步号未重置的隐藏问题。
- **高可靠投递守护 + 离线桌面提醒（`bridge.py` v2.0）**：
  - `config.json` **2 秒自动热加载**，新增或切换频道会话无需重启 Sidecar；
  - 投递内置 **3 次指数退避重试** 与 **落盘验证**（校验 `transcript.jsonl` 真实写入并记录到回执）；
  - 租约超时自动回收（`Lease + ACK`）防任务中途掉线失踪；
  - **离线唤醒看门狗**：当任务在 `pending/` 积压超过 `12s` 且 Muse 未在线监听时，去重触发一次 Windows 托盘气泡轻提醒并写入 `wake_alerts.jsonl`（可通过 `MUSE_DISABLE_TOAST=1` 关闭）。
- **发信防呆与一键体检（`bridge-doctor.ps1`）**：
  - PowerShell 脚本采用命名参数锁定（除 `-Text` 外禁止位置参数串位）+ UUID 预校验；
  - `bridge-doctor.ps1` 1 秒输出 `bridge.py` 存活心跳、全部频道在线状态、待办/在途/未读回复与近期失败回执。
- **零第三方依赖**：纯 Python 3 标准库 + Windows PowerShell 5.1+（UTF-8 BOM），无需 `pip`/`npm`，不暴露任何本地端口。

---

## 架构总览

```mermaid
flowchart LR
    subgraph Muse["Muse 桌面端"]
        M1["send-to-dy.ps1 -WaitReply -TaskId"]
        M2["wait-muse-hub.ps1 统一多频道守望"]
    end

    subgraph Queue["本机原子文件队列（sidecar_data/muse-inbox/data）"]
        Q1["inbox/*.json -> done / failed"]
        Q2["outbox/ + read_cursors.json"]
        Q3["*_tasks/pending -> in_progress -> completed"]
        Q4["hub.heartbeat.json + bridge.health.json"]
    end

    subgraph AGY["Antigravity 桌面端（多窗口）"]
        S["bridge.py v2.0 (Sidecar 重试/热加载/离线看门狗)"]
        C["白名单会话们（transcript.jsonl）"]
        D["muse_hub.py dispatch / dispatch_muse_task.py"]
    end

    M1 -->|原子写入| Q1
    Q1 -->|重试 + 落盘校验| S
    S -->|agentapi send-message| C
    C -->|增量监听 + 游标| Q2
    D -->|原子派单 + --wait-claim-sec| Q3
    Q3 -->|任务 RC=0 / 停挂 RC=3| M2
    Q2 -->|未读新回复 RC=0| M2
    S -.->|离线积压气泡提醒| Q4
```

---

## 目录结构

| 文件 | 作用 |
| :--- | :--- |
| `bridge.py` | Antigravity Sidecar v2.0 守护进程：热加载配置、重试投递、落盘校验、`outbox` 同步与离线唤醒看门狗 |
| `bridge_common.py` | 公共可靠底座：原子写、PID 存活检测、持久化游标、租约回收、全局心跳与离线气泡提醒 |
| `muse_hub.py` | 统一多频道事件枢纽 CLI（`wait` / `dispatch` / `ack` / `status` / `mark-read`） |
| `config_loader.py` | 配置加载器（兼容 v1 单会话与 v2 多频道 `channels` 配置，支持环境变量覆盖） |
| `config.example.json` | 配置文件模板（复制为 `config.json` 后填入真实会话 UUID） |
| `sidecar.example.json` | Antigravity Sidecar 声明模板 |
| `install.ps1` | Windows 一键安装脚本（复制全部 v2.0 文件并生成 `sidecar.json` 与 `config.json`） |
| `wait-muse-hub.ps1` | **推荐**：Muse 统一多频道待命脚本（同时监听全频道任务单与新回复） |
| `bridge-doctor.ps1` | 一键全景体检脚本（检查守护进程、心跳、待办、未读游标与近期报错） |
| `send-to-dy.ps1` | Muse → Antigravity 发消息入口（支持 `-Channel`、`-TaskId` 自动结单、`-WaitReply`、`-SettleMs`） |
| `wait-dy-reply.ps1` / `wait_reply.py` | 独立等回复脚本（默认启用持久化游标防漏收，支持 `-SettleMs` / `-SinceLastUser` / `-FromNow`） |
| `wait-muse-task.ps1` / `wait_muse_task.py` | 单频道任务待命脚本（v2.0 已补齐心跳与租约回收，向后兼容） |
| `dispatch_muse_task.py` | 总控派单脚本（支持 `--channel`、`--wait-claim-sec`、`--type browser_task / general_task / stop`） |
| `tests/test_bridge_suite.py` | 7 项全隔离端到端自动化测试套件 |

---

## 快速安装（Windows）

```powershell
git clone https://github.com/Lzero-two/antigravity-muse-bridge.git
cd antigravity-muse-bridge

# 替换为你自己的 Antigravity 目标会话 UUID
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -ConversationId "<YOUR_CONVERSATION_UUID>"
```

安装完成后，在 Antigravity 桌面端 **Automations / Sidecars** 启用 `muse-inbox`，然后运行自检：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\bridge-doctor.ps1"
```

### 多频道配置示例（`config.json`，支持热重载）

```json
{
  "default_channel": "main",
  "channels": {
    "main": {
      "label": "Main Controller",
      "conversation_id": "11111111-2222-3333-4444-555555555555",
      "queue_dir": "muse_tasks",
      "send_script": "send-to-dy.ps1"
    },
    "project_b": {
      "label": "Project B",
      "conversation_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
      "queue_dir": "project_b_tasks",
      "send_script": "send-to-dy.ps1"
    }
  },
  "python_executable": "",
  "data_dir": "",
  "poll_interval_ms": 400
}
```

---

## 日常使用指南

### 1. Muse 统一挂起待命（推荐）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\wait-muse-hub.ps1" -TimeoutSec 1800
```

**退出码约定**：

| 退出码 | JSON `status` | 含义与动作 |
| :---: | :--- | :--- |
| **`0`** | `"task"` | 领到任一频道新任务（已写入租约进入 `in_progress/`）→ 执行后用 `send-to-dy.ps1 -Channel <ch> -TaskId <id>` 自动结单回传 |
| **`0`** | `"reply"` | 收到任一频道未读 Antigravity 新回复（已自动推进游标）→ 读取 `content` 处理 |
| **`0`** | `"channel_stop"` | 单个频道宣布暂停待命 → 可继续监听 `remaining_channels` |
| **`3`** | `"stop"` | 收到全局停止待命信号（`--scope all` 或单频道模式停挂）→ 立刻停挂进入 0 Token 休眠 |
| **`2`** | `"timeout"` | 等待到期无新事件 → 按需续挂 |
| **`4`** | `"superseded"` | 已有更新的 Hub 实例接管 → 旧实例优雅退出，不要续挂 |
| **`1`** | — | 参数或运行异常 |

### 2. Muse 发消息并自动结单/等回复

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\send-to-dy.ps1" `
  -Channel main -TaskId "<TASK_ID>" -Text "已完成任务" -WaitReply -SettleMs 1200 -ReplyTimeoutSec 180
```

### 3. Antigravity 派单并确认 Muse 是否秒接单

```powershell
# 派发任务并等待 8 秒确认 Muse 是否瞬间认领
python "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\muse_hub.py" dispatch `
  --channel main `
  --title "检查页面状态" `
  --url "https://example.com" `
  --instructions "打开页面核对后回传" `
  --wait-claim-sec 8

# 全部收工，通知 Muse 全局休眠（RC=3）
python "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\muse_hub.py" dispatch --channel main --type stop --scope all
```

---

## 运行单元测试

```powershell
python -m unittest discover -s tests -v
```

## Token 消耗与省流说明

- **待命期间 0 Token 消耗**：`bridge.py` 与 `wait-muse-hub.ps1` 均由纯本机 Python 轮询本地文件（每 `0.4s`），**不调用任何大模型 API**。
- **仅在唤醒瞬间消耗 Token**：收到新任务/新回复（`RC=0`）或超时续挂（`RC=2`）时才唤醒 Muse。
- **彻底 0 Token 休眠**：收工时发 `--type stop --scope all`（`RC=3`），Muse 立即停挂不续挂；若离线期间又有紧急任务，桌面气泡看门狗会及时轻提醒。

## 安全与隐私说明

- `config.json`、`channels.json`、`sidecar.json` 与运行期 `data/` 均在 `.gitignore` 中，切勿提交个人会话 ID 或聊天记录；
- 所有外部消息严格校验白名单 UUID，不暴露任何网络端口。

---

<a id="english-documentation"></a>

# English Documentation

> **[中文文档](#antigravity--muse-bridge-v20零依赖本机双向高可靠桥接)** | **English Documentation (Current)**

A **zero-dependency, port-free, credential-free** local bidirectional bridge (v2.0) connecting **Google Antigravity Desktop** (via official Sidecar `sidecar.json` and `agentapi send-message --as-user`) with **Meta Muse Desktop**.

## What's New in v2.0

- **Unified Multi-Channel Event Hub (`wait-muse-hub.ps1` / `muse_hub.py`)**: One standby process watches **all configured channels** for both dispatched tasks and new Antigravity replies simultaneously—eliminating missed cross-channel tasks and reply/task blind spots.
- **Duplicate Standby Guard (`RC=4 superseded`) & Scoped Stop**: A new hub instance gracefully supersedes stale duplicate waiters; per-channel `stop` (`--scope channel`) won't accidentally kill other active channels, while `--scope all` exits cleanly with `RC=3`.
- **Persisted Read Cursors (`read_cursors.json`) & Burst Settling (`-SettleMs`)**: Reconnecting without `-AfterStep` resumes from the last read `step_index`, catching every reply written during gaps; optional `-SettleMs` aggregates back-to-back replies to avoid premature wake-ups on brief progress messages.
- **Resilient Sidecar Daemon (`bridge.py` v2.0)**: Hot-reloads `config.json` every 2s, retries failed `agentapi` sends with exponential backoff (up to 3 retries), verifies `transcript.jsonl` growth after delivery, auto-reclaims expired task leases (`Lease + ACK`), and triggers a throttled Windows tray notification if tasks sit unclaimed while Muse is offline (`MUSE_DISABLE_TOAST=1` to disable).
- **One-Command Diagnostics (`bridge-doctor.ps1`) & Positional Argument Guards**: Inspect daemon health, per-channel heartbeats, pending tasks, unread replies, and recent failures in one call.

## Quick Start (Windows)

```powershell
git clone https://github.com/Lzero-two/antigravity-muse-bridge.git
cd antigravity-muse-bridge

powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -ConversationId "<YOUR_CONVERSATION_UUID>"
```

Enable `muse-inbox` under Antigravity **Automations / Sidecars**, then verify:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\bridge-doctor.ps1"
```

## Usage

```powershell
# 1. Unified standby in Muse (watches all channels for tasks + unread replies)
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\wait-muse-hub.ps1" -TimeoutSec 1800

# 2. Send report from Muse, auto-ack task, and wait for settled reply
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\send-to-dy.ps1" `
  -Channel main -TaskId "<TASK_ID>" -Text "Task finished" -WaitReply -SettleMs 1200

# 3. Dispatch task from Antigravity with instant claim check
python "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\muse_hub.py" dispatch `
  --channel main --title "Check webpage" --url "https://example.com" `
  --instructions "Inspect page and report back." --wait-claim-sec 8

# 4. End standby cleanly (0-token idle)
python "$env:USERPROFILE\.gemini\config\sidecars\muse-inbox\muse_hub.py" dispatch --channel main --type stop --scope all
```

## Tests

```powershell
python -m unittest discover -s tests -v
```

## License

MIT License. See [LICENSE](LICENSE).
