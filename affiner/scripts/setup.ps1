<#
.SYNOPSIS
    Affiner — Unified Setup Script (uv sync + Silero VAD + PromptCore keyring wizard)
#>

param(
    [switch]$WithLocalSTT
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ProjectRoot = Split-Path -Parent $ScriptDir
Set-Location $ProjectRoot

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  Affiner — Unified Text & Voice Setup                    " -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

if (-not (Get-Command "uv" -ErrorAction SilentlyContinue)) {
    Write-Host "[!] 'uv' is not installed." -ForegroundColor Yellow
    $answer = Read-Host "Download and run the official installer from https://astral.sh/uv/install.ps1? [y/N]"
    if ($answer -notmatch "^(y|yes)$") {
        Write-Host "Setup aborted. Install 'uv' manually (e.g. 'winget install --id=astral-sh.uv -e') and re-run setup.ps1." -ForegroundColor Red
        exit 1
    }
    irm https://astral.sh/uv/install.ps1 | iex
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
}

if ($WithLocalSTT) {
    Write-Host "`n[1/3] Syncing Python workspace with '../promptcore' and optional [local-stt] (faster-whisper)..." -ForegroundColor Green
    uv sync --all-extras
} else {
    Write-Host "`n[1/3] Syncing Python workspace & editable '../promptcore' package..." -ForegroundColor Green
    uv sync --extra dev
    Write-Host "      Tip: Pass -WithLocalSTT to also install offline faster-whisper." -ForegroundColor Gray
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "[!] 'uv sync' failed (exit $LASTEXITCODE)." -ForegroundColor Red
    exit $LASTEXITCODE
}

# Download pinned Silero VAD v5.1.2 ONNX model (~2.3 MB, MIT license)
$ModelsDir = Join-Path $ProjectRoot "models"
if (-not (Test-Path $ModelsDir)) {
    New-Item -ItemType Directory -Path $ModelsDir | Out-Null
}
$VadPath = Join-Path $ModelsDir "silero_vad.onnx"
$VadUrl = "https://raw.githubusercontent.com/snakers4/silero-vad/v5.1.2/src/silero_vad/data/silero_vad.onnx"
$VadExpectedSha256 = "2623A2953F6FF3D2C1E61740C6CDB7168133479B267DFEF114A4A3CC5BDD788F"

if (-not (Test-Path $VadPath)) {
    Write-Host "`n[2/3] Downloading Silero VAD v5.1.2 ONNX model (~2.3 MB, MIT)..." -ForegroundColor Green
    $VadTmp = "$VadPath.tmp"
    try {
        Invoke-WebRequest -Uri $VadUrl -OutFile $VadTmp -UseBasicParsing
        $ActualHash = (Get-FileHash -Path $VadTmp -Algorithm SHA256).Hash.ToUpperInvariant()
        if ($ActualHash -ne $VadExpectedSha256) {
            Remove-Item -Path $VadTmp -Force -ErrorAction SilentlyContinue
            throw "SHA-256 mismatch for silero_vad.onnx"
        }
        Move-Item -Path $VadTmp -Destination $VadPath -Force
        Write-Host "      Verified & saved to $VadPath" -ForegroundColor Gray
    } catch {
        Remove-Item -Path $VadTmp -Force -ErrorAction SilentlyContinue
        Write-Host "      [!] Could not download silero_vad.onnx ($($_.Exception.Message))." -ForegroundColor Yellow
        Write-Host "          Affiner will fall back to built-in NumPy RMS VAD." -ForegroundColor Yellow
    }
} else {
    Write-Host "`n[2/3] Silero VAD ONNX model already present at $VadPath." -ForegroundColor Green
}

Write-Host "`n[3/3] Configuring API Keys (Windows Credential Manager: PromptCore)" -ForegroundColor Green
Write-Host "      Press ENTER to keep an existing key or skip a provider.`n" -ForegroundColor Gray

$Providers = @(
    @{ Id = "groq";       Name = "Groq (Recommended — Free LLM + Whisper STT)"; Url = "https://console.groq.com/keys" },
    @{ Id = "gemini";     Name = "Google AI Studio (Optional Backup LLM + STT)"; Url = "https://aistudio.google.com/apikey" },
    @{ Id = "openrouter"; Name = "OpenRouter (Optional :free LLM Backup)";       Url = "https://openrouter.ai/keys" }
)

foreach ($p in $Providers) {
    $id = $p.Id
    $existing = uv run python -c "import sys; from promptcore.secrets import get; k = get(sys.argv[1]); print('FOUND' if k else 'NONE')" $id 2>$null
    if ($LASTEXITCODE -eq 0 -and $existing -eq "FOUND") {
        $promptMsg = "  - $($p.Name) [Key already stored - Enter to keep, or paste new]"
    } else {
        $promptMsg = "  - $($p.Name) ($($p.Url)) [Paste key or Enter to skip]"
    }

    $secureKey = Read-Host $promptMsg -AsSecureString
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
    try {
        $plainKey = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
    if (-not [string]::IsNullOrWhiteSpace($plainKey)) {
        $plainKey.Trim() | uv run python -c "import sys; from promptcore.secrets import set_key; ok = set_key(sys.argv[1], sys.stdin.read().strip()); print('    Saved to keyring.' if ok else '    Failed to save.'); sys.exit(0 if ok else 1)" $id
    }
}

Write-Host "`n[✓] Setup complete!" -ForegroundColor Cyan
Write-Host "  1. Check setup:    uv run python scripts/check_setup.py" -ForegroundColor Gray
Write-Host "  2. Launch Affiner: uv run affiner" -ForegroundColor Gray
