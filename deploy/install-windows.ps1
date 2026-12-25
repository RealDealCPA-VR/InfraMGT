<#
.SYNOPSIS
    Install or uninstall InfraMGT collector or server as a Windows Scheduled Task.

.DESCRIPTION
    Configures a least-privilege Scheduled Task (defaulting to NT AUTHORITY\LOCAL SERVICE
    instead of SYSTEM), sets Machine-scope environment variables when a token is provided,
    and optionally adds a Windows Defender Firewall rule scoped strictly to the Tailscale
    CGNAT range (100.64.0.0/10).

    Run from an elevated PowerShell prompt (Run as Administrator).

.EXAMPLE
    .\deploy\install-windows.ps1 -Role Collector -InstallDir C:\inframgt -NodeId workstation `
        -Token "your-long-random-secret" -Tailscale -ConfigureFirewall

.EXAMPLE
    .\deploy\install-windows.ps1 -Role Server -InstallDir C:\inframgt `
        -ConfigPath C:\inframgt\config.json -Tailscale -ConfigureFirewall

.EXAMPLE
    .\deploy\install-windows.ps1 -Role Collector -Uninstall
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("Collector", "Server")]
    [string]$Role,

    [string]$InstallDir = "C:\inframgt",

    [string]$PythonPath = "",

    [string]$NodeId = $env:COMPUTERNAME.ToLowerInvariant(),

    [int]$Port = 0,

    [string]$Bind = "",

    [switch]$Tailscale,

    [string]$ConfigPath = "",

    [string]$TokenEnv = "INFRAMGT_NODE_TOKEN",

    [string]$Token = "",

    [string]$Account = "NT AUTHORITY\LOCAL SERVICE",

    [switch]$ConfigureFirewall,

    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-IsAdmin)) {
    throw "This script must be run from an elevated PowerShell session (Run as Administrator)."
}

$taskName = if ($Role -eq "Collector") { "InfraMGT Collector" } else { "InfraMGT Server" }
$fwRuleName = $taskName
if ($Port -le 0) {
    $Port = if ($Role -eq "Collector") { 8788 } else { 8787 }
}

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        Write-Host "Removed scheduled task '$taskName'."
    } else {
        Write-Host "Scheduled task '$taskName' not found."
    }
    if (Get-NetFirewallRule -DisplayName $fwRuleName -ErrorAction SilentlyContinue) {
        Remove-NetFirewallRule -DisplayName $fwRuleName
        Write-Host "Removed firewall rule '$fwRuleName'."
    }
    exit 0
}

if (-not $PythonPath) {
    $pyCmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $pyCmd) {
        throw "python.exe not found on PATH. Pass -PythonPath 'C:\Path\to\python.exe' (Python 3.10+)."
    }
    $PythonPath = $pyCmd.Source
}
if (-not (Test-Path -LiteralPath $PythonPath)) {
    throw "Python executable not found at '$PythonPath'."
}

$verCheck = & $PythonPath -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}'); sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) {
    throw "Python 3.10+ is required; found '$verCheck' at '$PythonPath'."
}

if (-not (Test-Path -LiteralPath $InstallDir)) {
    throw "Install directory '$InstallDir' does not exist. Copy the InfraMGT repo there first."
}

if ($Tailscale -and $Bind) {
    throw "Specify either -Tailscale or -Bind, not both."
}

if ($Token) {
    if (-not $TokenEnv) {
        throw "-TokenEnv must be non-empty when -Token is supplied."
    }
    # Machine scope ensures service accounts (LOCAL SERVICE / dedicated user)
    # can read the variable at boot (unlike user-scoped `setx` without /M).
    [Environment]::SetEnvironmentVariable($TokenEnv, $Token, "Machine")
    Write-Host "Stored $TokenEnv in Machine environment variables."
}

if ($Role -eq "Collector") {
    $collectorScript = Join-Path $InstallDir "collector.py"
    if (-not (Test-Path -LiteralPath $collectorScript)) {
        throw "collector.py not found at '$collectorScript'."
    }
    if ($TokenEnv) {
        $existingVal = [Environment]::GetEnvironmentVariable($TokenEnv, "Machine")
        if (-not $existingVal) {
            Write-Warning "$TokenEnv is not set at Machine scope. collector.py fails closed when --token-env is passed; set it via -Token or 'setx /M $TokenEnv <secret>'."
        }
    }
    $argList = @("`"$collectorScript`"", "serve", "--port", "$Port", "--node-id", $NodeId)
    if ($Tailscale) {
        $argList += "--tailscale"
    } elseif ($Bind) {
        $argList += @("--bind", $Bind)
    }
    if ($TokenEnv) {
        $argList += @("--token-env", $TokenEnv)
    }
    $arguments = $argList -join " "
} else {
    if (-not $ConfigPath) {
        $ConfigPath = Join-Path $InstallDir "config.json"
    }
    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        throw "Server config not found at '$ConfigPath'. Run 'python -m inframgt --init --config `"$ConfigPath`"' first."
    }
    $argList = @("-m", "inframgt", "--config", "`"$ConfigPath`"", "--port", "$Port")
    if ($Tailscale) {
        $argList += "--tailscale"
    } elseif ($Bind) {
        $argList += @("--host", $Bind)
    }
    $arguments = $argList -join " "
}

$action = New-ScheduledTaskAction -Execute $PythonPath -Argument $arguments -WorkingDirectory $InstallDir
$trigger = New-ScheduledTaskTrigger -AtStartup
# Delay briefly at boot so tailscaled and networking come up cleanly.
$trigger.Delay = "PT15S"

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

if ($Account -match "^(NT AUTHORITY\\)?(LOCAL SERVICE|NETWORK SERVICE|SYSTEM)$") {
    $principal = New-ScheduledTaskPrincipal -UserId $Account -LogonType ServiceAccount -RunLevel Limited
} else {
    $principal = New-ScheduledTaskPrincipal -UserId $Account -LogonType S4U -RunLevel Limited
}

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "InfraMGT $Role (read-only AI infrastructure telemetry)" `
    -Force | Out-Null

Write-Host "Registered scheduled task '$taskName' running as '$Account'."
Write-Host "  Command: `"$PythonPath`" $arguments"

if ($ConfigureFirewall) {
    if (Get-NetFirewallRule -DisplayName $fwRuleName -ErrorAction SilentlyContinue) {
        Remove-NetFirewallRule -DisplayName $fwRuleName
    }
    New-NetFirewallRule `
        -DisplayName $fwRuleName `
        -Direction Inbound `
        -Action Allow `
        -Protocol TCP `
        -LocalPort $Port `
        -RemoteAddress "100.64.0.0/10" | Out-Null
    Write-Host "Configured inbound firewall rule '$fwRuleName' for TCP/$Port from 100.64.0.0/10 only."
}

Write-Host "Start now with: Start-ScheduledTask -TaskName '$taskName'"
