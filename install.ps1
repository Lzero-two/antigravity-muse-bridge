param(
  [Parameter(Mandatory = $true)]
  [string]$ConversationId,
  [string]$SidecarName = "muse-inbox",
  [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

if (-not $PythonExe) {
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if (-not $cmd) {
    throw "未在 PATH 中找到 python，请显式传入 -PythonExe <python.exe 绝对路径>"
  }
  $PythonExe = $cmd.Source
}

$srcDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$dstDir = Join-Path $env:USERPROFILE ".gemini\config\sidecars\$SidecarName"
New-Item -ItemType Directory -Force -Path $dstDir | Out-Null

$filesToCopy = @(
  "config_loader.py",
  "bridge.py",
  "wait_reply.py",
  "wait_muse_task.py",
  "dispatch_muse_task.py",
  "send-to-dy.ps1",
  "wait-dy-reply.ps1",
  "wait-muse-task.ps1"
)
foreach ($f in $filesToCopy) {
  Copy-Item -LiteralPath (Join-Path $srcDir $f) -Destination (Join-Path $dstDir $f) -Force
}

$sidecarObj = [ordered]@{
  display_name   = "Muse Inbox Bridge"
  description    = "Watch local inbox JSON files and silently deliver messages to whitelisted Antigravity desktop conversations via agentapi, while mirroring replies to outbox."
  command        = $PythonExe
  args           = @("bridge.py")
  restart_policy = "always"
}
[IO.File]::WriteAllText(
  (Join-Path $dstDir "sidecar.json"),
  ($sidecarObj | ConvertTo-Json -Depth 4) + "`n",
  [Text.UTF8Encoding]::new($false)
)

$cfgDst = Join-Path $dstDir "config.json"
$cfgObj = [ordered]@{
  default_conversation_id = $ConversationId.Trim().ToLower()
  allowed_conversations   = @($ConversationId.Trim().ToLower())
  python_executable       = $PythonExe
  data_dir                = ""
  poll_interval_ms        = 500
}
[IO.File]::WriteAllText(
  $cfgDst,
  ($cfgObj | ConvertTo-Json -Depth 4) + "`n",
  [Text.UTF8Encoding]::new($false)
)

Write-Output "Installed to: $dstDir"
Write-Output "Python:       $PythonExe"
Write-Output "Target Conv:  $($ConversationId.Trim().ToLower())"
Write-Output "Next step: Enable '$SidecarName' in Antigravity Automations / Sidecars."
