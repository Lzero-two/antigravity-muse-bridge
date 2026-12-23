[CmdletBinding(PositionalBinding = $false)]
param(
  [Parameter(Mandatory = $true, Position = 0)]
  [string]$Text,
  [string]$ConversationId = "",
  [string]$Channel = "",
  [string]$Model = "",
  [string]$Title = "",
  [bool]$AsUser = $true,
  [int]$WaitSec = 15,
  [switch]$WaitReply,
  [int]$ReplyTimeoutSec = 180,
  [int]$PollMs = 400,
  [int]$SettleMs = 0,
  [switch]$IncludeProgress,
  [string]$TaskId = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = "1"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$cfgPath   = if ($env:MUSE_BRIDGE_CONFIG) { $env:MUSE_BRIDGE_CONFIG } else { Join-Path $scriptDir "config.json" }
$cfg       = $null
if (Test-Path $cfgPath) {
  $cfg = Get-Content -Raw -Encoding UTF8 $cfgPath | ConvertFrom-Json
}

function Resolve-PythonExe {
  if ($env:MUSE_BRIDGE_PYTHON -and (Test-Path $env:MUSE_BRIDGE_PYTHON)) { return $env:MUSE_BRIDGE_PYTHON }
  if ($cfg -and $cfg.python_executable -and (Test-Path $cfg.python_executable)) { return $cfg.python_executable }
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  $py = Get-Command py -ErrorAction SilentlyContinue
  if ($py) { return $py.Source }
  throw "未找到 Python 3，请在 config.json 中配置 python_executable 或将 python 加入 PATH。"
}

$pythonExe = Resolve-PythonExe
$waitPy = Join-Path $scriptDir "wait_reply.py"
$hubPy  = Join-Path $scriptDir "muse_hub.py"

if (-not $ConversationId -and $Channel) {
  $chKey = $Channel.Trim().ToLower()
  if ($cfg -and $cfg.channels -and ($cfg.channels.PSObject.Properties.Name -contains $chKey)) {
    $ConversationId = "$($cfg.channels.$chKey.conversation_id)".Trim()
  }
}
if (-not $ConversationId) {
  if ($env:MUSE_BRIDGE_DEFAULT_CONV) {
    $ConversationId = $env:MUSE_BRIDGE_DEFAULT_CONV.Trim()
  } elseif ($cfg -and $cfg.default_conversation_id) {
    $ConversationId = "$($cfg.default_conversation_id)".Trim()
  }
}
$ConversationId = $ConversationId.Trim().ToLower()
if ($ConversationId -notmatch '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' -or $ConversationId -eq "00000000-0000-0000-0000-000000000000") {
  Write-Error "未配置或非法的目标会话 ID：$ConversationId（提示：除 -Text 外其余参数均必须使用命名参数，例如 -Channel main -TaskId xxx -WaitReply）"
  exit 1
}

$ackResult = $null
if ($TaskId -and (Test-Path $hubPy)) {
  $ackArgs = @("-u", $hubPy, "ack", "--task-id", $TaskId, "--status", "done", "--note", "reported via send-to-dy.ps1")
  if ($Channel) { $ackArgs += @("--channel", $Channel) }
  $ackRaw = (& $pythonExe @ackArgs) -join "`n"
  try { $ackResult = $ackRaw | ConvertFrom-Json } catch { $ackResult = @{ raw = $ackRaw } }
}

$dataDir = $null
if ($env:MUSE_BRIDGE_DATA_DIR) {
  $dataDir = $env:MUSE_BRIDGE_DATA_DIR
} elseif ($env:ANTIGRAVITY_EXECUTABLE_DATA_DIR) {
  $dataDir = $env:ANTIGRAVITY_EXECUTABLE_DATA_DIR
} elseif ($cfg -and $cfg.data_dir) {
  $dataDir = "$($cfg.data_dir)"
} else {
  $appData = if ($env:ANTIGRAVITY_APP_DATA_DIR) { $env:ANTIGRAVITY_APP_DATA_DIR } else { Join-Path $env:USERPROFILE ".gemini\antigravity" }
  $dataDir = Join-Path $appData "sidecar_data\muse-inbox\data"
}

$inbox   = Join-Path $dataDir "inbox"
$done    = Join-Path $dataDir "done"
$failed  = Join-Path $dataDir "failed"
New-Item -ItemType Directory -Force -Path $inbox, $done, $failed | Out-Null

$baseline = -1
if ($WaitReply) {
  $baseOut = & $pythonExe -u $waitPy --conversation-id $ConversationId --print-baseline
  if ($LASTEXITCODE -ne 0) {
    Write-Error "读取会话基线步号失败：$baseOut"
    exit 1
  }
  $baseline = [int]($baseOut | Select-Object -Last 1).Trim()
}

$id = [guid]::NewGuid().ToString()
$payload = [ordered]@{
  conversation_id = $ConversationId
  text            = $Text
  as_user         = $AsUser
}
if ($Model) { $payload.model = $Model }
if ($Title) { $payload.title = $Title }

$json = $payload | ConvertTo-Json -Compress
$tmp  = Join-Path $inbox "$id.tmp"
$dst  = Join-Path $inbox "$id.json"
[IO.File]::WriteAllText($tmp, $json, [Text.UTF8Encoding]::new($false))
Move-Item -Force $tmp $dst

$doneReceipt   = Join-Path $done "$id.receipt.json"
$failedReceipt = Join-Path $failed "$id.receipt.json"
$deadline = (Get-Date).AddSeconds($WaitSec)
$sendReceipt = $null
while ((Get-Date) -lt $deadline) {
  if (Test-Path $doneReceipt) {
    $sendReceipt = (Get-Content -Raw -Encoding UTF8 $doneReceipt | ConvertFrom-Json)
    break
  }
  if (Test-Path $failedReceipt) {
    Get-Content -Raw -Encoding UTF8 $failedReceipt
    exit 1
  }
  Start-Sleep -Milliseconds 250
}

if (-not $sendReceipt) {
  Write-Error "超时（${WaitSec}s）未收到投递回执，任务文件仍位于：$dst（请运行 bridge-doctor.ps1 检查状态）"
  exit 2
}

function Get-AllQueuesBrief {
  if (-not (Test-Path $hubPy)) { return $null }
  try {
    $raw = (& $pythonExe -u $hubPy status) -join "`n"
    $obj = $raw | ConvertFrom-Json
    return [ordered]@{
      unified_hub_online = $obj.summary.unified_hub.online
      total_pending      = $obj.summary.total_pending
      total_unread       = $obj.summary.total_unread_replies
    }
  } catch { return $null }
}

if (-not $WaitReply) {
  [ordered]@{
    send       = $sendReceipt
    task_ack   = $ackResult
    all_queues = (Get-AllQueuesBrief)
  } | ConvertTo-Json -Depth 7
  exit 0
}

$pyArgs = @(
  "-u", $waitPy,
  "--conversation-id", $ConversationId,
  "--after-step", "$baseline",
  "--timeout-sec", "$ReplyTimeoutSec",
  "--poll-ms", "$PollMs",
  "--settle-ms", "$SettleMs"
)
if ($IncludeProgress) { $pyArgs += "--include-progress" }

$replyRaw = (& $pythonExe @pyArgs) -join "`n"
$replyRc  = $LASTEXITCODE
$replyObj = $null
try { $replyObj = $replyRaw | ConvertFrom-Json } catch { $replyObj = @{ status = "parse_error"; raw = $replyRaw } }

[ordered]@{
  status     = if ($replyRc -eq 0) { "ok" } else { "reply_timeout" }
  baseline   = $baseline
  send       = $sendReceipt
  task_ack   = $ackResult
  reply      = $replyObj
  all_queues = (Get-AllQueuesBrief)
} | ConvertTo-Json -Depth 8

exit $replyRc
