<#
.SYNOPSIS
    Creates a dedicated non-admin Windows user for running mcp-gateway's worker.py
    with NTFS permissions limited strictly to WORKSPACE_ROOT.

.DESCRIPTION
    Must be run from an elevated (Administrator) PowerShell prompt.
    Does NOT hardcode any password — prompts securely at runtime.

.PARAMETER WorkspaceRoot
    Dedicated empty directory outside mcp-gateway where the agent is allowed to read/write.

.PARAMETER Username
    Local non-admin Windows account name to create/configure (default: agy-worker).

.PARAMETER GatewayDir
    Path to the mcp-gateway repository (defaults to parent of this scripts/ folder).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$WorkspaceRoot,

    [string]$Username = "agy-worker",

    [string]$GatewayDir = (Split-Path -Parent $PSScriptRoot)
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Refuse if WorkspaceRoot overlaps GatewayDir.
$ResolvedGw = (Resolve-Path -LiteralPath $GatewayDir).Path
if (-not (Test-Path -LiteralPath $WorkspaceRoot)) {
    New-Item -ItemType Directory -Path $WorkspaceRoot -Force | Out-Null
}
$ResolvedWs = (Resolve-Path -LiteralPath $WorkspaceRoot).Path

if ($ResolvedWs.StartsWith($ResolvedGw, [System.StringComparison]::OrdinalIgnoreCase) -or
    $ResolvedGw.StartsWith($ResolvedWs, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "WorkspaceRoot ($ResolvedWs) must be separate from GatewayDir ($ResolvedGw)."
}

# Create local non-admin user if it does not already exist.
if (-not (Get-LocalUser -Name $Username -ErrorAction SilentlyContinue)) {
    $Password = Read-Host -Prompt "Enter a strong password for local user '$Username'" -AsSecureString
    New-LocalUser -Name $Username -Password $Password -Description "Sandboxed non-admin worker for mcp-gateway" | Out-Null
    Write-Host "Created local non-admin user '$Username'."
} else {
    Write-Host "Local user '$Username' already exists; skipping creation."
}

# Grant Modify (R/W) on WORKSPACE_ROOT only.
icacls $ResolvedWs /grant "${Username}:(OI)(CI)M" | Out-Null
Write-Host "Granted Modify access on '$ResolvedWs' to '$Username'."

# Explicitly deny reading .env inside mcp-gateway.
$EnvFile = Join-Path $ResolvedGw ".env"
if (Test-Path -LiteralPath $EnvFile) {
    icacls $EnvFile /deny "${Username}:(R)" | Out-Null
    Write-Host "Explicitly denied read access to '$EnvFile' for '$Username'."
}

Write-Host ""
Write-Host "Setup complete! Add these lines to your .env:" -ForegroundColor Green
Write-Host "  WORKSPACE_ROOT=$ResolvedWs"
Write-Host "  WORKSPACE_STRICT_SANDBOX=1"
Write-Host "  GUARDRAILS_PROMPT_CHECK=1"
Write-Host "  WORKER_REQUIRED_USER=$Username"
Write-Host ""
Write-Host "Verify & launch worker as '$Username':" -ForegroundColor Green
Write-Host "  runas /user:$Username `"powershell -NoExit -Command \`"cd '$ResolvedGw'; .\.venv\Scripts\python.exe worker.py --check-security\`"`""
Write-Host ""
Write-Host "NOTE: On first run as '$Username', sign in to agy with 'agy login' under that user account."
