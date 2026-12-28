<#
.SYNOPSIS
    Task 6.3 — Builds the standalone PyInstaller one-folder distribution (`dist\TextPromptAI\`).
#>
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ProjectRoot = Split-Path -Parent $ScriptDir
Set-Location $ProjectRoot

Write-Host "[1/1] Building one-folder package via textprompt.spec..." -ForegroundColor Cyan
uv run --with pyinstaller pyinstaller textprompt.spec --noconfirm --clean
if ($LASTEXITCODE -ne 0) {
    Write-Host "[!] PyInstaller build failed (exit $LASTEXITCODE)." -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host "`n[✓] Build complete: $(Join-Path $ProjectRoot 'dist\TextPromptAI\TextPromptAI.exe')" -ForegroundColor Green