# Startet einen dauerhaften Prozess bei der Windows-Anmeldung, ohne Passwort.
# Bereits laufender Sync darf offen bleiben: der Prozessschutz verhindert Dopplung.
$ErrorActionPreference = 'Stop'
$TaskName = 'StudIP-Sync'
$Runner = 'C:\StudIP-Sync\Vollsync\Start-StudIPSync.ps1'
if (-not (Test-Path -LiteralPath $Runner)) { throw "Startdatei fehlt: $Runner" }
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    throw "Die Aufgabe '$TaskName' existiert bereits und wurde nicht verändert."
}
$UserId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -File "' + $Runner + '"') -WorkingDirectory 'C:\StudIP-Sync\Vollsync'
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
$Principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName $TaskName -Description 'Stud.IP-Dateien stündlich synchronisieren; Browseranmeldung manuell, keine gespeicherten Passwörter.' -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings | Out-Null
Write-Host 'Autostart eingerichtet. Start bei der nächsten Windows-Anmeldung.'
Write-Host 'Sofort manuell starten: Start-ScheduledTask -TaskName StudIP-Sync'
