<#
.SYNOPSIS
    Idempotently creates or updates the mcp-gateway Desktop shortcut.

.DESCRIPTION
    Creates 'mcp-gateway.lnk' on the current user's Desktop pointing to:
      powershell.exe -NoProfile -ExecutionPolicy Bypass -File "<repo>\scripts\start.ps1"
    with working directory set to the repository root.

.EXAMPLE
    .\scripts\install_shortcut.ps1
#>

[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$startScript = Join-Path $repoRoot "scripts\start.ps1"

if (-not (Test-Path -LiteralPath $startScript -PathType Leaf)) {
    Write-Error "Launcher script not found at '$startScript'."
    exit 1
}

$desktopDir = [Environment]::GetFolderPath("Desktop")
$shortcutPath = Join-Path $desktopDir "mcp-gateway.lnk"

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = "powershell.exe"
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$startScript`""
$shortcut.WorkingDirectory = $repoRoot
$shortcut.Description = "Start mcp-gateway (fast worker, heavy worker, and Discord bot)"
$shortcut.Save()

Write-Host "[install_shortcut] Ready: $shortcutPath" -ForegroundColor Green
