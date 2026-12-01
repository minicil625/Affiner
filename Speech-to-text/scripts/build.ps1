<#
.SYNOPSIS
    Task 6.3 — Builds the standalone PyInstaller one-folder distribution (`dist\VoicePromptAI\`).
#>
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ProjectRoot = Split-Path -Parent $ScriptDir
Set-Location $ProjectRoot

Write-Host "[1/2] Ensuring PyInstaller is installed in the uv environment..." -ForegroundColor Cyan
uv pip install pyinstaller

Write-Host "[2/2] Building one-folder package via voiceprompt.spec..." -ForegroundColor Cyan
uv run pyinstaller voiceprompt.spec --noconfirm --clean

Write-Host "`n[✓] Build complete: $(Join-Path $ProjectRoot 'dist\VoicePromptAI\VoicePromptAI.exe')" -ForegroundColor Green
