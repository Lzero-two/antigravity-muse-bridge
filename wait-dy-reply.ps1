param(
  [string]$ConversationId = "",
  [int]$AfterStep = -1,
  [int]$TimeoutSec = 300,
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

$pyArgs = @(
  "-u", $waitPy,
  "--after-step", "$AfterStep",
  "--timeout-sec", "$TimeoutSec",
  "--poll-ms", "$PollMs"
)
if ($ConversationId) { $pyArgs += @("--conversation-id", $ConversationId) }
if ($IncludeProgress) { $pyArgs += "--include-progress" }

& $pythonExe @pyArgs
exit $LASTEXITCODE
