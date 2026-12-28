<#
.SYNOPSIS
    Task 6.3 — Builds the standalone PyInstaller one-folder distribution (`dist\VoicePromptAI\`).
#>
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ProjectRoot = Split-Path -Parent $ScriptDir
Set-Location $ProjectRoot

$SileroModel = Join-Path $ProjectRoot "models\silero_vad.onnx"
if (-not (Test-Path $SileroModel)) {
    Write-Host "[!] Warning: models\silero_vad.onnx not found. Run .\scripts\setup.ps1 first to bundle Silero VAD (otherwise the packaged app will fall back to RMS energy VAD)." -ForegroundColor Yellow
}

Write-Host "[1/1] Building one-folder package via voiceprompt.spec..." -ForegroundColor Cyan
uv run --with pyinstaller pyinstaller voiceprompt.spec --noconfirm --clean
if ($LASTEXITCODE -ne 0) {
    Write-Host "[!] PyInstaller build failed (exit $LASTEXITCODE)." -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host "`n[✓] Build complete: $(Join-Path $ProjectRoot 'dist\VoicePromptAI\VoicePromptAI.exe')" -ForegroundColor Green
