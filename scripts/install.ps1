<#
.SYNOPSIS
    Zero-UAC user-level Windows installer for macos-cross (PowerShell -> WSL2 ext4 bridge).

.DESCRIPTION
    Adds this repository's `bin\` directory to the current Windows user's PATH
    via `[Environment]::SetEnvironmentVariable("Path", ..., "User")` (no admin
    privileges / UAC prompt required) and optionally bootstraps the WSL2 Ubuntu
    toolchain cache by invoking `bin\macos-cross.ps1 setup`.
#>
[CmdletBinding()]
param(
    [switch]$BootstrapWsl,
    [switch]$AcceptAppleSdkLicense,
    [string]$Distro = "",
    [string]$DeploymentTarget = "13.0",
    [string]$BrewDeps = "",
    [switch]$InstallSwift,
    [switch]$InstallNsh,
    [switch]$KotlinNative,
    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Normalize-PathEntry {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string]$Entry
    )
    return $Entry.Trim().TrimEnd("\")
}

function Update-UserPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$BinDir,
        [switch]$Remove
    )
    $normalizedTarget = Normalize-PathEntry -Entry $BinDir
    $currentUserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($null -eq $currentUserPath) {
        $currentUserPath = ""
    }

    $entries = New-Object System.Collections.Generic.List[string]
    $alreadyPresent = $false

    foreach ($raw in ($currentUserPath -split ";")) {
        $trimmed = $raw.Trim()
        if ([string]::IsNullOrEmpty($trimmed)) {
            continue
        }
        $norm = Normalize-PathEntry -Entry $trimmed
        if ($norm.Equals($normalizedTarget, [System.StringComparison]::OrdinalIgnoreCase)) {
            if ($Remove) {
                continue
            }
            $alreadyPresent = $true
        }
        $entries.Add($trimmed)
    }

    if (-not $Remove -and -not $alreadyPresent) {
        $entries.Add($BinDir)
    }

    $updatedPath = $entries -join ";"
    [Environment]::SetEnvironmentVariable("Path", $updatedPath, "User")

    # Sync current PowerShell session PATH immediately
    $sessionEntries = New-Object System.Collections.Generic.List[string]
    $inSession = $false
    foreach ($raw in ($env:PATH -split ";")) {
        $trimmed = $raw.Trim()
        if ([string]::IsNullOrEmpty($trimmed)) {
            continue
        }
        $norm = Normalize-PathEntry -Entry $trimmed
        if ($norm.Equals($normalizedTarget, [System.StringComparison]::OrdinalIgnoreCase)) {
            if ($Remove) {
                continue
            }
            $inSession = $true
        }
        $sessionEntries.Add($trimmed)
    }
    if (-not $Remove -and -not $inSession) {
        $sessionEntries.Add($BinDir)
    }
    $env:PATH = $sessionEntries -join ";"

    return (-not $alreadyPresent)
}

$repoRoot = Split-Path -Parent $PSScriptRoot
$binDir = Join-Path $repoRoot "bin"
$bridgeScript = Join-Path $binDir "apple-cross.ps1"
if (-not (Test-Path -LiteralPath $bridgeScript)) {
    $bridgeScript = Join-Path $binDir "macos-cross.ps1"
}

if (-not (Test-Path -LiteralPath $bridgeScript)) {
    Write-Error "[install.ps1] Could not locate $bridgeScript"
    exit 1
}

if ($Uninstall) {
    Update-UserPath -BinDir $binDir -Remove | Out-Null
    Write-Host "[apple-cross] Removed '$binDir' from Windows User PATH."
    exit 0
}

$added = Update-UserPath -BinDir $binDir
if ($added) {
    Write-Host "[apple-cross] Added '$binDir' to Windows User PATH (zero-UAC)."
}
else {
    Write-Host "[apple-cross] '$binDir' is already present in Windows User PATH."
}

Write-Host "[macos-cross] Available commands in PowerShell and CMD: macos-cross setup | env | build | package | remote-test"

if ($BootstrapWsl) {
    $setupArgs = New-Object System.Collections.Generic.List[string]
    if (-not [string]::IsNullOrWhiteSpace($Distro)) {
        $setupArgs.Add("--distro")
        $setupArgs.Add($Distro.Trim())
    }
    $setupArgs.Add("setup")
    if ($AcceptAppleSdkLicense) {
        $setupArgs.Add("--accept-apple-sdk-license")
    }
    if (-not [string]::IsNullOrWhiteSpace($DeploymentTarget)) {
        $setupArgs.Add("--deployment-target")
        $setupArgs.Add($DeploymentTarget.Trim())
    }
    if (-not [string]::IsNullOrWhiteSpace($BrewDeps)) {
        $setupArgs.Add("--brew-deps")
        $setupArgs.Add($BrewDeps.Trim())
    }
    if ($InstallSwift) {
        $setupArgs.Add("--install-swift")
    }
    if ($InstallNsh) {
        $setupArgs.Add("--install-nsh")
    }
    if ($KotlinNative) {
        $setupArgs.Add("--kotlin-native")
    }

    Write-Host "[macos-cross] Bootstrapping native WSL2 ext4 toolchain cache..."
    & $bridgeScript @setupArgs
    exit $LASTEXITCODE
}

Write-Host "[macos-cross] Next step: run 'macos-cross setup --accept-apple-sdk-license' to initialize the WSL2 ext4 toolchain cache."
exit 0
