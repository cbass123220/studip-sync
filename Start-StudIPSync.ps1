$ErrorActionPreference = 'Stop'
$Python = 'C:\StudIP-Sync\venv\Scripts\python.exe'
$Script = 'C:\StudIP-Sync\Vollsync\studip_sync.py'
if (-not (Test-Path -LiteralPath $Python)) { throw "Python fehlt: $Python" }
if (-not (Test-Path -LiteralPath $Script)) { throw "Skript fehlt: $Script" }
& $Python -u $Script --watch --dest 'C:\Studium' --profile 'C:\StudIP-Sync\Browser-Profil'
exit $LASTEXITCODE
