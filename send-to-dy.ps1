param(
  [Parameter(Mandatory = $true)]
  [string]$Text,
  [string]$ConversationId = "",
  [string]$Model = "",
  [string]$Title = "",
  [bool]$AsUser = $true,
  [int]$WaitSec = 15,
  [switch]$WaitReply,
  [int]$ReplyTimeoutSec = 180,
  [int]$PollMs = 500,
  [switch]$IncludeProgress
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
$waitPy    = Join-Path $scriptDir "wait_reply.py"

if (-not $ConversationId) {
  if ($env:MUSE_BRIDGE_DEFAULT_CONV) {
    $ConversationId = $env:MUSE_BRIDGE_DEFAULT_CONV.Trim()
  } elseif ($cfg -and $cfg.default_conversation_id) {
    $ConversationId = "$($cfg.default_conversation_id)".Trim()
  }
}
if (-not $ConversationId -or $ConversationId -eq "00000000-0000-0000-0000-000000000000") {
  Write-Error "未配置目标会话 ID。请传入 -ConversationId 或在 config.json 中填写 default_conversation_id。"
  exit 1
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

# 若启用 -WaitReply，投递前先锁定当前最大 step_index，避免并发竞态漏接极速回复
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
  conversation_id = $ConversationId.ToLower()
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
  Start-Sleep -Milliseconds 300
}

if (-not $sendReceipt) {
  Write-Error "超时（${WaitSec}s）未收到投递回执，任务文件仍位于：$dst（请确认 Antigravity Sidecar muse-inbox 已启用）"
  exit 2
}

if (-not $WaitReply) {
  $sendReceipt | ConvertTo-Json -Depth 6
  exit 0
}

$pyArgs = @(
  "-u", $waitPy,
  "--conversation-id", $ConversationId,
  "--after-step", "$baseline",
  "--timeout-sec", "$ReplyTimeoutSec",
  "--poll-ms", "$PollMs"
)
if ($IncludeProgress) { $pyArgs += "--include-progress" }

$replyRaw = (& $pythonExe @pyArgs) -join "`n"
$replyRc  = $LASTEXITCODE
$replyObj = $null
try { $replyObj = $replyRaw | ConvertFrom-Json } catch { $replyObj = @{ status = "parse_error"; raw = $replyRaw } }

[ordered]@{
  status   = if ($replyRc -eq 0) { "ok" } else { "reply_timeout" }
  baseline = $baseline
  send     = $sendReceipt
  reply    = $replyObj
} | ConvertTo-Json -Depth 8

exit $replyRc
