$ErrorActionPreference = 'Stop'
$ConfigPath = Join-Path $PSScriptRoot 'sources.json'
$Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $Config.publish) { throw 'Uploadkonfiguration fehlt.' }
$Remote = [string]$Config.publish.repository
$Directory = [string]$Config.publish.directory
if ($Remote -notmatch '^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git$') {
    throw 'Uploadziel muss eine GitHub-HTTPS-Adresse ohne Zugangsdaten sein.'
}
& git --version
if ($LASTEXITCODE -ne 0) { throw 'Git fuer Windows fehlt.' }
& git credential-manager --version
if ($LASTEXITCODE -ne 0) { throw 'Git Credential Manager fehlt. Aktuelles Git fuer Windows installieren.' }
if (-not (Test-Path -LiteralPath $Directory)) {
    & git -c credential.helper= -c credential.helper=manager clone -- $Remote $Directory
    if ($LASTEXITCODE -ne 0) { throw 'GitHub-Anmeldung oder Klonen fehlgeschlagen.' }
}
if (-not (Test-Path -LiteralPath (Join-Path $Directory '.git') -PathType Container)) {
    throw 'Zielordner ist kein Git-Repository und wird nicht ueberschrieben.'
}
$ActualRemote = & git -C $Directory remote get-url origin
if ($LASTEXITCODE -ne 0 -or $ActualRemote.TrimEnd('/') -ne $Remote.TrimEnd('/')) {
    throw 'Das vorhandene Repository hat ein anderes Uploadziel.'
}
& git -C $Directory config --local --replace-all credential.helper manager
if ($LASTEXITCODE -ne 0) { throw 'Credential-Konfiguration fehlgeschlagen.' }
& git -C $Directory config --local user.name ([string]$Config.publish.author_name)
& git -C $Directory config --local user.email ([string]$Config.publish.author_email)
& git -C $Directory config --local core.longpaths true
& git -C $Directory config --local core.autocrlf false
& git -c credential.helper= -c credential.helper=manager -C $Directory push --dry-run origin HEAD:refs/heads/main
if ($LASTEXITCODE -ne 0) { throw 'GitHub-Schreibzugriff konnte nicht bestaetigt werden.' }
Write-Host 'GitHub-Anmeldung eingerichtet. Keine Passwoerter im Synchronisationsskript gespeichert.'
Write-Host 'Danach den ersten Upload mit --publish-only ausfuehren.'
