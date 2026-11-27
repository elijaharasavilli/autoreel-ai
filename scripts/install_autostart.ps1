# AutoReel AI - start Autopilot and the dashboard automatically when you log in to Windows.
# Run once from the project folder:  powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $project ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) { throw "Virtual environment not found: $pythonw" }

$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"

$autopilot = New-ScheduledTaskAction -Execute $pythonw -Argument "-m autoreel.cli autopilot" `
    -WorkingDirectory $project
Register-ScheduledTask -TaskName "AutoReel Autopilot" -Action $autopilot -Trigger $trigger `
    -Settings $settings -Description "Posts Reels, processes the inbox, weekly reports" -Force | Out-Null

$dashboard = New-ScheduledTaskAction -Execute $pythonw `
    -Argument "-m streamlit run autoreel/dashboard/app.py" -WorkingDirectory $project
Register-ScheduledTask -TaskName "AutoReel Dashboard" -Action $dashboard -Trigger $trigger `
    -Settings $settings -Description "AutoReel dashboard on port 8501" -Force | Out-Null

# Keep the laptop awake while plugged in, and keep running when the lid is closed (plugged in).
powercfg /change standby-timeout-ac 0
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /setactive SCHEME_CURRENT

Start-ScheduledTask -TaskName "AutoReel Autopilot"
Start-ScheduledTask -TaskName "AutoReel Dashboard"
Write-Host "Done! Autopilot and the dashboard now start by themselves when you log in."
Write-Host "Dashboard: http://localhost:8501   Logs: data\logs\autoreel.log"
