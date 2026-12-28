<#
.SYNOPSIS
    TextPrompt AI — Phase 0 Setup Script (uv sync + SymSpell dictionary + shared PromptCore API key wizard)
.DESCRIPTION
    1. Verifies `uv` is installed.
    2. Runs `uv sync --all-extras` to create the virtual environment and link `../promptcore`.
    3. Verifies the MIT-licensed SymSpell frequency dictionary bundled with `symspellpy`.
    4. Runs an interactive wizard to save free-tier API keys into Windows Credential Manager under service `PromptCore`.
#>

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ProjectRoot = Split-Path -Parent $ScriptDir
Set-Location $ProjectRoot

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  TextPrompt AI (Cloud Free-Tier Edition) — Setup Wizard  " -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

# 1. Check for uv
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

Write-Host "`n[1/3] Syncing Python workspace & editable '../promptcore' package..." -ForegroundColor Green
uv sync --all-extras
if ($LASTEXITCODE -ne 0) {
    Write-Host "[!] 'uv sync --all-extras' failed (exit $LASTEXITCODE)." -ForegroundColor Red
    exit $LASTEXITCODE
}

# 2. Verify bundled SymSpell frequency dictionary (shipped inside symspellpy wheel)
Write-Host "`n[2/3] Verifying bundled SymSpell English frequency dictionary..." -ForegroundColor Green
$DictCheck = uv run python -c "import importlib.resources as r; p = r.files('symspellpy') / 'frequency_dictionary_en_82_765.txt'; print('OK' if p.is_file() else 'MISSING')" 2>$null
if ($LASTEXITCODE -eq 0 -and $DictCheck -eq "OK") {
    Write-Host "      Bundled symspellpy dictionary verified." -ForegroundColor Gray
} else {
    Write-Host "[!] Bundled symspellpy dictionary not found; TypoEngine will fall back to built-in seed vocabulary." -ForegroundColor Yellow
}

# 3. Interactive Keyring Wizard (Service: PromptCore)
Write-Host "`n[3/3] Configuring Shared Free-Tier API Keys (Service: PromptCore)" -ForegroundColor Green
Write-Host "      Keys are stored in Windows Credential Manager and shared with VoicePrompt AI." -ForegroundColor Gray
Write-Host "      Press ENTER to keep an existing key or skip a provider.`n" -ForegroundColor Gray

$Providers = @(
    @{ Id = "groq";          Name = "Groq (Primary Fast/Quality)"; Url = "https://console.groq.com/keys" },
    @{ Id = "cerebras";      Name = "Cerebras (Fast Fallback)";    Url = "https://cloud.cerebras.ai/" },
    @{ Id = "gemini";        Name = "Google AI Studio (No-Billing Project)"; Url = "https://aistudio.google.com/apikey" },
    @{ Id = "openrouter";    Name = "OpenRouter (:free models)";   Url = "https://openrouter.ai/keys" },
    @{ Id = "github_models"; Name = "GitHub Models (Optional)";    Url = "https://github.com/settings/tokens" },
    @{ Id = "mistral";       Name = "Mistral Experiment (Optional)"; Url = "https://console.mistral.ai/api-keys/" }
)

foreach ($p in $Providers) {
    $id = $p.Id
    $existing = uv run python -c "import sys; from promptcore.secrets import get; k = get(sys.argv[1]); print('FOUND' if k else 'NONE')" $id 2>$null
    if ($LASTEXITCODE -eq 0 -and $existing -eq "FOUND") {
        $promptMsg = "  - $($p.Name) [Key already stored - press Enter to keep, or paste new]"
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
        if ($LASTEXITCODE -ne 0) {
            Write-Host "    [!] Failed to save API key for $id (exit $LASTEXITCODE)." -ForegroundColor Yellow
        }
    }
}

Write-Host "`n[✓] Setup complete! Configured providers in PromptCore keyring:" -ForegroundColor Cyan
uv run python -c "from promptcore.secrets import list_configured_providers; print('   ', ', '.join(list_configured_providers()) or 'None yet')"
Write-Host "`nNext:" -ForegroundColor Gray
Write-Host "  1. Verify LLM providers: uv run python ../promptcore/scripts/check_providers.py" -ForegroundColor Gray
Write-Host "  2. Launch TextPrompt:    uv run textprompt" -ForegroundColor Gray