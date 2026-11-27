# Stop AutoReel from starting automatically.
foreach ($name in "AutoReel Autopilot", "AutoReel Dashboard") {
    Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
}
Write-Host "AutoReel will no longer start automatically."
