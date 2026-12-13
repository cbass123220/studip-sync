# Aus einem frisch entpackten studip-sync-Repository ausführen.
[CmdletBinding()]
param(
    [string]$Target = 'C:\StudIP-Sync\Vollsync',
    [string]$Python = 'C:\StudIP-Sync\venv\Scripts\python.exe',
    [string]$StudyRoot = 'C:\Studium',
    [string]$State = 'C:\StudIP-Sync\sync-state.json',
    [switch]$EnablePublishing,
    [string]$Repository = '',
    [string]$TaskName = 'StudIP-Sync',
    [switch]$SkipBackfill
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Python fehlt: $Python" }
if ([IO.Path]::GetFullPath($Target).TrimEnd('\') -eq $PSScriptRoot.TrimEnd('\')) {
    throw 'Update in einen separaten Ordner entpacken; nicht aus dem installierten Ziel starten.'
}
$Task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$WasRunning = $Task -and $Task.State -eq 'Running'
if ($WasRunning) { Stop-ScheduledTask -TaskName $TaskName }
try {
    # Python hält den gleichen OS-Prozessschutz wie der Stundenbetrieb.
    # Ein manuell gestarteter --watch-Prozess muss vorher mit Strg+C enden.
    & $Python (Join-Path $PSScriptRoot 'install_update.py') --target $Target --state $State --with-dependencies
    if ($LASTEXITCODE -ne 0) { throw 'Update fehlgeschlagen. Sicherung/Fehlermeldung prüfen; manuelle Sync-Prozesse vorher beenden.' }
    Push-Location $Target
    try {
        & $Python -m unittest discover -v
        if ($LASTEXITCODE -ne 0) { throw 'Tests fehlgeschlagen; keine Konvertierung/Veröffentlichung gestartet.' }
    } finally { Pop-Location }
    $ConfigPath = Join-Path $Target 'sources.json'
    if ($EnablePublishing) {
        if ($Repository -notmatch '^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git$') {
            throw '-Repository muss eine GitHub-HTTPS-Clone-URL ohne Zugangsdaten sein.'
        }
        $Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $Config.publish.repository = $Repository
        $Config.publish.enabled = $true
        $Config | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $ConfigPath -Encoding UTF8
        & (Join-Path $Target 'Setup-MaterialSync.ps1')
        if ($LASTEXITCODE -ne 0) { throw 'GitHub-Einrichtung fehlgeschlagen.' }
    }
    if (-not $SkipBackfill) {
        # Jeder Aufruf bleibt begrenzt; weitere Aufrufe arbeiten den Rest ab.
        for ($Batch = 0; $Batch -lt 1000; $Batch++) {
            & $Python (Join-Path $Target 'studip_sync.py') --extract-only --dest $StudyRoot --state $State --config $ConfigPath
            if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne 2) { throw 'Konvertierung konnte nicht gestartet werden.' }
            $Progress = Get-Content -LiteralPath $State -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($Progress.last_extraction.failed -gt 0 -or $Progress.last_extraction.partial -gt 0) {
                Write-Warning 'Einige Dokumente brauchen Prüfung/OCR. Details stehen im Konvertierungsstatus.'
            }
            if ($Progress.last_extraction.converted -eq 0 -and $Progress.last_extraction.failed -eq 0) { break }
            if ($Progress.last_extraction.pending -eq 0) { break }
        }
    }
    $Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($Config.publish.enabled) {
        & $Python (Join-Path $Target 'studip_sync.py') --publish-only --dest $StudyRoot --state $State --config $ConfigPath
        if ($LASTEXITCODE -ne 0) { throw 'Upload nicht bestätigt; lokaler Downloadbetrieb bleibt erhalten. Protokoll prüfen.' }
    }
    Write-Host 'Update und lokale Prüfungen abgeschlossen. AI_INDEX.md ist nach erfolgreichem Upload im Material-Repository verfügbar.'
} finally {
    if ($WasRunning) { Start-ScheduledTask -TaskName $TaskName }
}
