# Run tests, then build the exe and the installer with the version in DentalBatchApp.py.
# Usage: powershell -ExecutionPolicy Bypass -File build.ps1
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

function Assert-LastExitCode($step) {
    if ($LASTEXITCODE -ne 0) { Write-Host "FAILED: $step" -ForegroundColor Red; exit 1 }
}

$match = Select-String -Path DentalBatchApp.py -Pattern '^APP_VERSION = "(\d+\.\d+\.\d+)"'
if (-not $match) { Write-Host 'FAILED: APP_VERSION not found' -ForegroundColor Red; exit 1 }
$version = $match.Matches[0].Groups[1].Value
Write-Host "Building version $version"

$python = '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    python -m venv .venv
    Assert-LastExitCode 'create .venv'
}
& $python -m pip install --quiet --disable-pip-version-check pyinstaller==6.22.3
Assert-LastExitCode 'install PyInstaller'

# Through cmd: PowerShell 5.1 treats stderr output of native programs as errors.
cmd /c "$python -B -m unittest discover -s tests 2>&1"
Assert-LastExitCode 'tests'

cmd /c "$python -m PyInstaller --noconfirm --log-level WARN DentalSTLBatchProcessor.spec 2>&1"
Assert-LastExitCode 'PyInstaller (is the app still open?)'

$iscc = 'C:\Program Files\Inno Setup 7\ISCC.exe'
if (-not (Test-Path $iscc)) { Write-Host "FAILED: $iscc not found" -ForegroundColor Red; exit 1 }
& $iscc /Q "/DMyAppVersion=$version" Dental.iss
Assert-LastExitCode 'Inno Setup'

Write-Host "Done: version $version" -ForegroundColor Green
Get-Item dist\DentalSTLBatchProcessor.exe, installer_output\DentalSTLBatchProcessor_Setup.exe |
    Format-Table Name, Length, LastWriteTime
