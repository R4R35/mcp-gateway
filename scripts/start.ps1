<#
.SYNOPSIS
    Unattended Windows launcher for mcp-gateway (fast worker, heavy worker, and Discord bot).

.DESCRIPTION
    Runs preflight config and security checks, then launches three panes inside
    Windows Terminal (wt.exe) — falling back to three separate PowerShell windows
    when wt.exe is unavailable:
      - mcp-worker-fast  (--lane fast  --recover-stale-after <N>)
      - mcp-worker-heavy (--lane heavy --recover-stale-after <N>)
      - mcp-discord-bot

    Each role is wrapped in an auto-restart loop that restarts on unexpected
    crash exit codes and stops cleanly on exit code 0, 130, -1073741510 (Ctrl+C),
    or when -NoRestart is passed.

    NOTE (Windows OS account isolation):
      - Running all roles on your main Windows account requires
        WORKER_REQUIRED_USER to be empty in .env.
      - For separate OS-user isolation (e.g. a non-admin 'agy-worker' account),
        keep WORKER_REQUIRED_USER=agy-worker in .env and start the worker roles
        under that account via Task Scheduler or runas.

.EXAMPLE
    .\scripts\start.ps1
    .\scripts\start.ps1 -Role fast -FastConcurrency 2 -RecoverStaleAfter 60
    .\scripts\start.ps1 -Role bot -NoRestart
#>

[CmdletBinding()]
param(
    [ValidateSet("all", "fast", "heavy", "bot")]
    [string]$Role = "all",

    [ValidateRange(1, 16)]
    [int]$FastConcurrency = 1,

    [ValidateRange(1, 16)]
    [int]$HeavyConcurrency = 1,

    [ValidateRange(1, 3600)]
    [double]$HeartbeatInterval = 15,

    [ValidateRange(0, 86400)]
    [int]$RecoverStaleAfter = 60,

    [ValidateRange(1, 300)]
    [int]$RestartDelaySeconds = 5,

    [switch]$NoRestart
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$pythonExe = Join-Path $repoRoot ".venv\Scripts\python.exe"
$scriptPath = $PSCommandPath

if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
    Write-Error "Virtual environment Python not found at '$pythonExe'. Create .venv and install requirements first."
    exit 1
}

function Invoke-PreflightChecks {
    param([string]$TargetRole)

    Push-Location $repoRoot
    try {
        if ($TargetRole -in @("all", "bot")) {
            Write-Host "[start] Running Discord bot config check..." -ForegroundColor Cyan
            & $pythonExe "discord_bot.py" "--check-config"
            if ($LASTEXITCODE -ne 0) {
                Write-Error "discord_bot.py --check-config failed with exit code $LASTEXITCODE."
                exit $LASTEXITCODE
            }
        }

        if ($TargetRole -in @("all", "fast", "heavy")) {
            Write-Host "[start] Running worker security check..." -ForegroundColor Cyan
            & $pythonExe "worker.py" "--check-security" `
                "--heartbeat-interval" "$HeartbeatInterval" `
                "--recover-stale-after" "$RecoverStaleAfter"
            if ($LASTEXITCODE -ne 0) {
                Write-Error "worker.py --check-security failed with exit code $LASTEXITCODE."
                exit $LASTEXITCODE
            }
        }
    }
    finally {
        Pop-Location
    }
}

function Invoke-SupervisedRole {
    param(
        [string]$Name,
        [string[]]$PyArgs
    )

    $Host.UI.RawUI.WindowTitle = $Name
    $cleanExitCodes = @(0, 130, -1073741510)

    Push-Location $repoRoot
    try {
        while ($true) {
            Write-Host "[start][$Name] Launching: $pythonExe $($PyArgs -join ' ')" -ForegroundColor Green
            & $pythonExe @PyArgs
            $code = $LASTEXITCODE

            if ($NoRestart -or ($cleanExitCodes -contains $code)) {
                Write-Host "[start][$Name] Exited cleanly (code=$code)." -ForegroundColor Yellow
                exit $code
            }

            Write-Warning "[start][$Name] Crashed with exit code $code. Restarting in ${RestartDelaySeconds}s (Ctrl+C to stop)..."
            Start-Sleep -Seconds $RestartDelaySeconds
        }
    }
    finally {
        Pop-Location
    }
}

function Get-RoleChildArgs {
    param([string]$ChildRole)

    $list = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", "`"$scriptPath`"",
        "-Role", $ChildRole,
        "-FastConcurrency", "$FastConcurrency",
        "-HeavyConcurrency", "$HeavyConcurrency",
        "-HeartbeatInterval", "$HeartbeatInterval",
        "-RecoverStaleAfter", "$RecoverStaleAfter",
        "-RestartDelaySeconds", "$RestartDelaySeconds"
    )
    if ($NoRestart) {
        $list += "-NoRestart"
    }
    return $list
}

Invoke-PreflightChecks -TargetRole $Role

if ($Role -eq "fast") {
    Invoke-SupervisedRole -Name "mcp-worker-fast" -PyArgs @(
        "worker.py",
        "--lane", "fast",
        "--concurrency", "$FastConcurrency",
        "--heartbeat-interval", "$HeartbeatInterval",
        "--recover-stale-after", "$RecoverStaleAfter"
    )
}
elseif ($Role -eq "heavy") {
    Invoke-SupervisedRole -Name "mcp-worker-heavy" -PyArgs @(
        "worker.py",
        "--lane", "heavy",
        "--concurrency", "$HeavyConcurrency",
        "--heartbeat-interval", "$HeartbeatInterval",
        "--recover-stale-after", "$RecoverStaleAfter"
    )
}
elseif ($Role -eq "bot") {
    Invoke-SupervisedRole -Name "mcp-discord-bot" -PyArgs @(
        "discord_bot.py"
    )
}
else {
    $wtCmd = Get-Command "wt.exe" -ErrorAction SilentlyContinue
    $fastArgs = Get-RoleChildArgs -ChildRole "fast"
    $heavyArgs = Get-RoleChildArgs -ChildRole "heavy"
    $botArgs = Get-RoleChildArgs -ChildRole "bot"

    if ($wtCmd) {
        Write-Host "[start] Launching 3 panes in Windows Terminal (wt.exe)..." -ForegroundColor Cyan
        $quotedRepoRoot = "`"$repoRoot`""
        $wtArgs = @(
            "-w", "new",
            "new-tab", "--title", "mcp-worker-fast", "-d", $quotedRepoRoot, "powershell.exe"
        ) + $fastArgs + @(
            ";",
            "split-pane", "-H", "--title", "mcp-worker-heavy", "-d", $quotedRepoRoot, "powershell.exe"
        ) + $heavyArgs + @(
            ";",
            "split-pane", "-V", "--title", "mcp-discord-bot", "-d", $quotedRepoRoot, "powershell.exe"
        ) + $botArgs

        Start-Process -FilePath $wtCmd.Source -ArgumentList $wtArgs
    }
    else {
        Write-Host "[start] wt.exe not found; launching 3 separate PowerShell windows..." -ForegroundColor Yellow
        Start-Process -FilePath "powershell.exe" -WorkingDirectory $repoRoot -ArgumentList $fastArgs
        Start-Process -FilePath "powershell.exe" -WorkingDirectory $repoRoot -ArgumentList $heavyArgs
        Start-Process -FilePath "powershell.exe" -WorkingDirectory $repoRoot -ArgumentList $botArgs
    }
    exit 0
}
