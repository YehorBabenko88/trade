# Registers the watchdog of the local stand as a Windows task. Needs an elevated shell.
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Root <stand folder>
param([Parameter(Mandatory)][string]$Root, [string]$TaskName='Trade local stand autostart')
$ErrorActionPreference='Stop'
$Root=(Resolve-Path $Root).Path.TrimEnd('\')
$python=Join-Path $Root '.venv\Scripts\python.exe'
$script=Join-Path $PSScriptRoot 'watchdog.py'
foreach($f in $python,$script,(Join-Path $Root 'start-local.ps1')){ if(!(Test-Path $f)){ throw "missing $f" } }
$old=Get-ScheduledTask $TaskName -ErrorAction SilentlyContinue
if($old){ Export-ScheduledTask $TaskName | Out-File (Join-Path $Root "local-state\task-before-$(Get-Date -Format yyyyMMdd-HHmmss).xml") -Encoding utf8 }
$user="$env:USERDOMAIN\$env:USERNAME"
$boot=New-ScheduledTaskTrigger -AtStartup; $boot.Delay='PT30S'
$logon=New-ScheduledTaskTrigger -AtLogOn -User $user
$every=New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 5)
$action=New-ScheduledTaskAction -Execute $python -Argument "`"$script`" --root `"$Root`"" -WorkingDirectory $Root
# S4U: runs without a logon and outside the desktop session, so neither a logoff nor an
# aborted Windows shutdown ends the services. No password is stored, no administrator rights.
$principal=New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
$settings=New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20) `
  -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 6
Register-ScheduledTask $TaskName -Trigger $boot,$logon,$every -Action $action -Principal $principal -Settings $settings -Force | Out-Null
Get-ScheduledTask $TaskName | Select-Object TaskName,State
