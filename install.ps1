[CmdletBinding(PositionalBinding = $false)]
param(
  [Parameter(Mandatory = $true, Position = 0)]
  [string]$ConversationId,
  [string]$ChannelName = "main",
  [string]$SidecarName = "muse-inbox",
  [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

$cid = $ConversationId.Trim().ToLower()
if ($cid -notmatch '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' -or $cid -eq '00000000-0000-0000-0000-000000000000') {
  throw "请传入有效的 Antigravity 会话 UUID：-ConversationId <uuid>"
}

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
  "bridge_common.py",
  "muse_hub.py",
  "bridge.py",
  "wait_reply.py",
  "wait_muse_task.py",
  "dispatch_muse_task.py",
  "send-to-dy.ps1",
  "wait-dy-reply.ps1",
  "wait-muse-task.ps1",
  "wait-muse-hub.ps1",
  "bridge-doctor.ps1"
)
foreach ($f in $filesToCopy) {
  Copy-Item -LiteralPath (Join-Path $srcDir $f) -Destination (Join-Path $dstDir $f) -Force
}

$sidecarObj = [ordered]@{
  display_name   = "Muse Inbox Bridge"
  description    = "Watch local inbox JSON files and silently deliver messages to whitelisted Antigravity desktop conversations via agentapi, while mirroring replies and running health/offline-wake watchdog."
  command        = $PythonExe
  args           = @("bridge.py")
  restart_policy = "always"
}
[IO.File]::WriteAllText(
  (Join-Path $dstDir "sidecar.json"),
  ($sidecarObj | ConvertTo-Json -Depth 4) + "`n",
  [Text.UTF8Encoding]::new($false)
)

$chKey = $ChannelName.Trim().ToLower()
if (-not $chKey) { $chKey = "main" }
$cfgDst = Join-Path $dstDir "config.json"
$cfgObj = [ordered]@{
  default_channel         = $chKey
  default_conversation_id = $cid
  allowed_conversations   = @($cid)
  channels                = [ordered]@{
    $chKey = [ordered]@{
      label           = "Main Controller"
      conversation_id = $cid
      queue_dir       = "muse_tasks"
      send_script     = "send-to-dy.ps1"
    }
  }
  python_executable       = $PythonExe
  data_dir                = ""
  poll_interval_ms        = 400
}
[IO.File]::WriteAllText(
  $cfgDst,
  ($cfgObj | ConvertTo-Json -Depth 6) + "`n",
  [Text.UTF8Encoding]::new($false)
)

Write-Output "Installed v2.0 to: $dstDir"
Write-Output "Python:            $PythonExe"
Write-Output "Default Channel:   $chKey -> $cid"
Write-Output "Next step: Enable '$SidecarName' in Antigravity Automations / Sidecars, then run bridge-doctor.ps1."
