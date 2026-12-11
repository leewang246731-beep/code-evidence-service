# Register the two services as logon tasks (example).
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File install-autostart.example.ps1 `
#     -DaemonHome "C:\evidence-service\daemon" -NodeExe "C:\Program Files\nodejs\node.exe" `
#     -PythonExe "C:\evidence-service\pyenv\Scripts\python.exe"
# Uninstall:
#   Unregister-ScheduledTask -TaskName GitNexusIndexDaemon -Confirm:$false
#   Unregister-ScheduledTask -TaskName GitNexusRagServer   -Confirm:$false

param(
  [Parameter(Mandatory = $true)] [string]$DaemonHome,
  [Parameter(Mandatory = $true)] [string]$NodeExe,
  [Parameter(Mandatory = $true)] [string]$PythonExe
)

$User    = $env:USERNAME
$Node    = $NodeExe
$Daemon  = Join-Path $DaemonHome 'daemon.js'
$RagCmd  = Join-Path $DaemonHome 'rag\rag-server.cmd'
$WorkDir = $DaemonHome

function Register-AtLogon {
  param([string]$TaskName, [string]$Exe, [string]$Args, [string]$WorkDir, [string]$Desc)
  $action  = New-ScheduledTaskAction -Execute $Exe -Argument $Args -WorkingDirectory $WorkDir
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
  $settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
  $principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
  Register-ScheduledTask -TaskName $TaskName `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description $Desc -Force
  Write-Host "registered: $TaskName"
}

Register-AtLogon -TaskName 'GitNexusIndexDaemon' -Exe $Node `
  -Args ('"{0}"' -f $Daemon) -WorkDir $WorkDir `
  -Desc 'GitNexus multi-branch index daemon (127.0.0.1:9999)'

Register-AtLogon -TaskName 'GitNexusRagServer' -Exe 'cmd.exe' `
  -Args ('/c "{0}"' -f $RagCmd) -WorkDir $WorkDir `
  -Desc 'GitNexus RAG retrieval service (127.0.0.1:9998)'
