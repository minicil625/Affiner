<#
.SYNOPSIS
    Build standalone Windows distribution (`dist\Affiner\Affiner.exe`) via PyInstaller.
#>

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ProjectRoot = Split-Path -Parent $ScriptDir
Set-Location $ProjectRoot

Write-Host "Building Affiner via PyInstaller..." -ForegroundColor Cyan
uv run --with pyinstaller pyinstaller --noconfirm affiner.spec

if ($LASTEXITCODE -ne 0) {
    Write-Host "[!] PyInstaller build failed (exit $LASTEXITCODE)." -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host "[✓] Build complete: $ProjectRoot\dist\Affiner\Affiner.exe" -ForegroundColor Green
