<#
.SYNOPSIS
    Windows PowerShell -> WSL2 ext4 workstation bridge for macos-cross-action.

.DESCRIPTION
    Lets Windows 10/11 developers run `apple-cross setup`, `apple-cross build`,
    `apple-cross env`, `apple-cross package`, and `apple-cross remote-test`
    directly from PowerShell on ANY Windows drive (C:\, D:\, etc.) without
    manually opening a WSL shell.

    Translates Windows input/output paths via `wslpath -u`, strips `/mnt/<drive>`
    Windows PATH pollution inside WSL2, pins SDKs, brew-deps, KONAN_DATA_DIR,
    and build caches (CARGO_TARGET_DIR, GRADLE_USER_HOME, CMake build dir) onto
    native WSL2 ext4 (`~/.cache/macos-cross/workspaces/<sha256-12>/`), and writes
    finished `.dmg`, `.pkg`, `.xcframework.zip`, and `.dSYM.zip` outputs directly
    back to the requested Windows path.
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$script:PathValueFlags = @(
    "--arm64-binary",
    "--x64-binary",
    "--app-bundle",
    "--jvm-jars-dir",
    "--icon-path",
    "--info-plist-path",
    "--resources-dir",
    "--frameworks-dir",
    "--p12-file",
    "--installer-p12-file",
    "--entitlements-path",
    "--output-dir",
    "--dmg-out",
    "--pkg-out",
    "--homebrew-out",
    "--updater-out",
    "--out-dir",
    "--local-sdk-path",
    "--ios-sdk-path",
    "--ios-simulator-sdk-path",
    "--pkg-scripts-dir",
    "--xcframework-headers",
    "--xcframework-modulemap",
    "--privacy-manifest-path",
    "--bundles-dir",
    "--ipa-out",
    "--altstore-source-out",
    "--www-dir",
    "--miniapp-dir",
    "--miniapp-zip",
    "--sdk-path",
    "--ext-sdk-path",
    "--uni-sdk-dir",
    "--workspace"
)

$script:OutputPathFlags = @(
    "--output-dir",
    "--dmg-out",
    "--pkg-out",
    "--homebrew-out",
    "--updater-out",
    "--ipa-out",
    "--altstore-source-out",
    "--out-dir"
)

function Format-PosixSingleQuoted {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string]$Value
    )
    $escaped = $Value.Replace("'", "'""'""'")
    return "'" + $escaped + "'"
}

function Get-WorkspaceCacheSlug {
    param(
        [Parameter(Mandatory = $true)]
        [string]$WorkspacePath
    )
    $normalized = $WorkspacePath.Trim().Replace("\", "/").TrimEnd("/").ToLowerInvariant()
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($normalized)
        $hashBytes = $sha.ComputeHash($bytes)
        $hex = [System.BitConverter]::ToString($hashBytes).Replace("-", "").ToLowerInvariant()
        return $hex.Substring(0, 12)
    }
    finally {
        $sha.Dispose()
    }
}

function Test-LooksLikeWindowsPath {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string]$Candidate
    )
    if ([string]::IsNullOrWhiteSpace($Candidate)) {
        return $false
    }
    if ($Candidate -match '^[A-Za-z]:[\\/]') {
        return $true
    }
    if ($Candidate.StartsWith("\\")) {
        return $true
    }
    if ($Candidate.Contains("\")) {
        return $true
    }
    return $false
}

function Convert-WindowsPathOfflineFallback {
    param(
        [Parameter(Mandatory = $true)]
        [string]$WindowsPath
    )
    $full = $WindowsPath
    if ($full -notmatch '^[A-Za-z]:[\\/]' -and -not $full.StartsWith("\\")) {
        $full = [System.IO.Path]::GetFullPath($full)
    }
    if ($full -match '^([A-Za-z]):[\\/](.*)$') {
        $drive = $Matches[1].ToLowerInvariant()
        $rest = $Matches[2].Replace("\", "/")
        if ([string]::IsNullOrEmpty($rest)) {
            return "/mnt/$drive"
        }
        return "/mnt/$drive/$rest"
    }
    return $full.Replace("\", "/")
}

function ConvertTo-WslPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$InputPath,
        [string]$Distro = "",
        [switch]$AllowNonExistent,
        [switch]$OfflineOnly
    )
    if ([string]::IsNullOrWhiteSpace($InputPath)) {
        return $InputPath
    }
    if ($InputPath.StartsWith("/") -or $InputPath.StartsWith("~")) {
        return $InputPath
    }

    $resolvedWin = $InputPath
    if ($resolvedWin -notmatch '^[A-Za-z]:[\\/]' -and -not $resolvedWin.StartsWith("\\")) {
        $resolvedWin = [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $resolvedWin))
    }

    if ($OfflineOnly) {
        return Convert-WindowsPathOfflineFallback -WindowsPath $resolvedWin
    }

    $wslPrefix = @()
    if (-not [string]::IsNullOrWhiteSpace($Distro)) {
        $wslPrefix = @("-d", $Distro)
    }

    # Resolve parent directory + leaf if AllowNonExistent so wslpath -u succeeds cleanly
    # even when the target .dmg/.pkg/output folder does not exist yet.
    $targetForWslpath = $resolvedWin
    $trailingParts = New-Object System.Collections.Generic.List[string]
    if ($AllowNonExistent) {
        $probe = $resolvedWin
        if ($probe -notmatch '^[A-Za-z]:\\$') {
            $probe = $probe.TrimEnd("\", "/")
        }
        while (-not [string]::IsNullOrEmpty($probe) -and -not (Test-Path -LiteralPath $probe)) {
            $leaf = Split-Path -Path $probe -Leaf
            $parent = Split-Path -Path $probe -Parent
            if ([string]::IsNullOrEmpty($parent) -or $parent -eq $probe) {
                break
            }
            $trailingParts.Add($leaf)
            $probe = $parent
        }
        if (-not [string]::IsNullOrEmpty($probe)) {
            $targetForWslpath = $probe
        }
    }

    $rawOut = & wsl.exe @wslPrefix -- wslpath -u -- $targetForWslpath 2>$null
    $rc = $LASTEXITCODE
    if ($rc -ne 0 -or [string]::IsNullOrWhiteSpace(($rawOut -join ""))) {
        return Convert-WindowsPathOfflineFallback -WindowsPath $resolvedWin
    }

    $wslBase = (($rawOut -join "`n").Trim()).TrimEnd("/")
    if ($trailingParts.Count -gt 0) {
        for ($i = $trailingParts.Count - 1; $i -ge 0; $i--) {
            $wslBase = $wslBase + "/" + $trailingParts[$i]
        }
    }
    return $wslBase
}

function Convert-XcframeworkSlicesArg {
    param(
        [Parameter(Mandatory = $true)]
        [string]$RawSlices,
        [string]$Distro = "",
        [switch]$OfflineOnly
    )
    $trimmed = $RawSlices.Trim()
    if ([string]::IsNullOrEmpty($trimmed) -or $trimmed.StartsWith("{") -or $trimmed.StartsWith("[")) {
        return $RawSlices
    }
    $parts = $trimmed -split ","
    $converted = New-Object System.Collections.Generic.List[string]
    foreach ($part in $parts) {
        $entry = $part.Trim()
        if ([string]::IsNullOrEmpty($entry)) {
            continue
        }
        $eqIdx = $entry.IndexOf("=")
        if ($eqIdx -gt 0) {
            $sliceId = $entry.Substring(0, $eqIdx).Trim()
            $slicePath = $entry.Substring($eqIdx + 1).Trim()
            $wslPath = ConvertTo-WslPath -InputPath $slicePath -Distro $Distro -OfflineOnly:$OfflineOnly
            $converted.Add("$sliceId=$wslPath")
        }
        else {
            $converted.Add($entry)
        }
    }
    return ($converted -join ",")
}

function Convert-MacosCrossArguments {
    param(
        [AllowEmptyCollection()]
        [string[]]$RawArgs = @(),
        [string]$Distro = "",
        [switch]$OfflineOnly
    )
    $translated = New-Object System.Collections.Generic.List[string]
    $passthrough = $false
    $i = 0

    while ($i -lt $RawArgs.Count) {
        $arg = $RawArgs[$i]

        if ($passthrough) {
            $translated.Add($arg)
            $i++
            continue
        }

        if ($arg -eq "--") {
            $passthrough = $true
            $translated.Add($arg)
            $i++
            continue
        }

        # Strip bridge-only --distro / -Distro option if passed on CLI
        if ($arg -eq "--distro" -and ($i + 1) -lt $RawArgs.Count) {
            $i += 2
            continue
        }
        if ($arg -like "--distro=*") {
            $i++
            continue
        }

        if ($arg -eq "--xcframework-slices" -and ($i + 1) -lt $RawArgs.Count) {
            $translated.Add($arg)
            $translated.Add((Convert-XcframeworkSlicesArg -RawSlices $RawArgs[$i + 1] -Distro $Distro -OfflineOnly:$OfflineOnly))
            $i += 2
            continue
        }
        if ($arg -like "--xcframework-slices=*") {
            $val = $arg.Substring("--xcframework-slices=".Length)
            $translated.Add("--xcframework-slices=" + (Convert-XcframeworkSlicesArg -RawSlices $val -Distro $Distro -OfflineOnly:$OfflineOnly))
            $i++
            continue
        }

        # Keep --cache-dir on WSL ext4; warn if caller passed a Windows drive path
        if ($arg -eq "--cache-dir" -and ($i + 1) -lt $RawArgs.Count) {
            $nextVal = $RawArgs[$i + 1]
            if (Test-LooksLikeWindowsPath -Candidate $nextVal) {
                Write-Warning "[macos-cross.ps1] Ignoring Windows drive --cache-dir '$nextVal'; pinning cache onto native WSL2 ext4 (~/.cache/macos-cross)."
                $i += 2
                continue
            }
            $translated.Add($arg)
            $translated.Add($nextVal)
            $i += 2
            continue
        }
        if ($arg -like "--cache-dir=*") {
            $val = $arg.Substring("--cache-dir=".Length)
            if (Test-LooksLikeWindowsPath -Candidate $val) {
                Write-Warning "[macos-cross.ps1] Ignoring Windows drive --cache-dir '$val'; pinning cache onto native WSL2 ext4 (~/.cache/macos-cross)."
                $i++
                continue
            }
            $translated.Add($arg)
            $i++
            continue
        }

        # Handle --flag value form for path flags
        if ($script:PathValueFlags -contains $arg -and ($i + 1) -lt $RawArgs.Count) {
            $isOutput = $script:OutputPathFlags -contains $arg
            $wslVal = ConvertTo-WslPath -InputPath $RawArgs[$i + 1] -Distro $Distro -AllowNonExistent:$isOutput -OfflineOnly:$OfflineOnly
            $translated.Add($arg)
            $translated.Add($wslVal)
            $i += 2
            continue
        }

        # Handle --flag=value form for path flags
        $matchedEquals = $false
        foreach ($flag in $script:PathValueFlags) {
            $prefix = $flag + "="
            if ($arg.StartsWith($prefix)) {
                $val = $arg.Substring($prefix.Length)
                $isOutput = $script:OutputPathFlags -contains $flag
                $wslVal = ConvertTo-WslPath -InputPath $val -Distro $Distro -AllowNonExistent:$isOutput -OfflineOnly:$OfflineOnly
                $translated.Add($prefix + $wslVal)
                $matchedEquals = $true
                break
            }
        }
        if ($matchedEquals) {
            $i++
            continue
        }

        $translated.Add($arg)
        $i++
    }

    return ,$translated.ToArray()
}

function Build-WslBridgeScript {
    param(
        [Parameter(Mandatory = $true)]
        [string]$WslRepoRoot,
        [Parameter(Mandatory = $true)]
        [string]$WslWorkDir,
        [Parameter(Mandatory = $true)]
        [string]$WorkspaceSlug,
        [AllowEmptyCollection()]
        [string[]]$TranslatedArgs = @()
    )

    $quotedLauncher = Format-PosixSingleQuoted -Value ($WslRepoRoot.TrimEnd("/") + "/bin/macos-cross")
    $quotedCwd = Format-PosixSingleQuoted -Value $WslWorkDir
    $quotedSlug = Format-PosixSingleQuoted -Value $WorkspaceSlug

    $quotedArgsList = New-Object System.Collections.Generic.List[string]
    foreach ($item in $TranslatedArgs) {
        $quotedArgsList.Add((Format-PosixSingleQuoted -Value $item))
    }
    $argsJoined = $quotedArgsList -join " "
    $execLine = if ([string]::IsNullOrEmpty($argsJoined)) {
        "exec $quotedLauncher"
    }
    else {
        "exec $quotedLauncher $argsJoined"
    }

    $lines = @(
        "set -euo pipefail",
        "# Strip Windows /mnt/<drive> PATH pollution inside WSL2 before resolving tools",
        '_mc_clean_path=""',
        'IFS=":" read -r -a _mc_entries <<< "${PATH:-}"',
        'for _mc_entry in "${_mc_entries[@]}"; do',
        '  case "$_mc_entry" in',
        '    ""|/mnt/[a-zA-Z]|/mnt/[a-zA-Z]/*) continue ;;',
        '  esac',
        '  if [ -n "$_mc_clean_path" ]; then',
        '    _mc_clean_path="${_mc_clean_path}:${_mc_entry}"',
        '  else',
        '    _mc_clean_path="${_mc_entry}"',
        '  fi',
        'done',
        'if [ -n "$_mc_clean_path" ]; then export PATH="$_mc_clean_path"; fi',
        "# Pin SDKs, brew-deps, KONAN_DATA_DIR, and project build caches onto native WSL2 ext4",
        'export MACOS_CROSS_CACHE_DIR="${HOME}/.cache/macos-cross"',
        'export KONAN_DATA_DIR="${MACOS_CROSS_CACHE_DIR}/konan"',
        "export MACOS_CROSS_WORKSPACE_CACHE=`"`${MACOS_CROSS_CACHE_DIR}/workspaces/`"$quotedSlug",
        'export CARGO_TARGET_DIR="${MACOS_CROSS_WORKSPACE_CACHE}/cargo-target"',
        'export GRADLE_USER_HOME="${MACOS_CROSS_WORKSPACE_CACHE}/gradle-home"',
        'export MACOS_CROSS_GRADLE_PROJECT_CACHE_DIR="${MACOS_CROSS_WORKSPACE_CACHE}/gradle-cache"',
        'export CMAKE_BINARY_DIR="${MACOS_CROSS_WORKSPACE_CACHE}/cmake-build"',
        'mkdir -p "$MACOS_CROSS_CACHE_DIR" "$KONAN_DATA_DIR" "$CARGO_TARGET_DIR" "$GRADLE_USER_HOME" "$MACOS_CROSS_GRADLE_PROJECT_CACHE_DIR" "$CMAKE_BINARY_DIR"',
        "cd $quotedCwd",
        $execLine
    )
    return ($lines -join "`n") + "`n"
}

function Find-NativeWindowsPython {
    if (-not [string]::IsNullOrWhiteSpace($env:APPLE_CROSS_PYTHON)) {
        if (Test-Path -LiteralPath $env:APPLE_CROSS_PYTHON) {
            return ,@($env:APPLE_CROSS_PYTHON)
        }
    }
    foreach ($candName in @("python.exe", "python3.exe")) {
        $cmds = @(Get-Command $candName -All -ErrorAction SilentlyContinue)
        foreach ($cmd in $cmds) {
            $src = $cmd.Source
            if ([string]::IsNullOrWhiteSpace($src)) {
                continue
            }
            $verOut = & $src --version 2>&1
            if ($LASTEXITCODE -eq 0 -and (($verOut -join " ") -match "Python\s+3\.")) {
                return ,@($src)
            }
        }
    }
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($null -ne $pyLauncher) {
        $verOut = & $pyLauncher.Source -3 --version 2>&1
        if ($LASTEXITCODE -eq 0 -and (($verOut -join " ") -match "Python\s+3\.")) {
            return ,@($pyLauncher.Source, "-3")
        }
    }
    return $null
}

$script:LastBridgeExitCode = 0

function Invoke-NativeWindowsCross {
    param(
        [AllowEmptyCollection()]
        [string[]]$NativeArgs = @()
    )
    $repoRootWin = Split-Path -Parent $PSScriptRoot
    $pySpec = Find-NativeWindowsPython
    if ($null -eq $pySpec) {
        Write-Error "[apple-cross.ps1] Native Windows mode requires Python 3.11+ (`winget install Python.Python.3.12`)."
        $script:LastBridgeExitCode = 1
        return
    }
    $filtered = New-Object System.Collections.Generic.List[string]
    foreach ($item in $NativeArgs) {
        if ($item -ne "--native") {
            $filtered.Add($item)
        }
    }
    $prevPyPath = $env:PYTHONPATH
    if ([string]::IsNullOrWhiteSpace($prevPyPath)) {
        $env:PYTHONPATH = $repoRootWin
    }
    else {
        $env:PYTHONPATH = "$repoRootWin;$prevPyPath"
    }
    try {
        $pyExe = $pySpec[0]
        $pyExtra = @()
        if ($pySpec.Count -gt 1) {
            $pyExtra = $pySpec[1..($pySpec.Count - 1)]
        }
        & $pyExe @pyExtra -m src.local_cli @($filtered.ToArray())
        $script:LastBridgeExitCode = [int]$LASTEXITCODE
        return
    }
    finally {
        $env:PYTHONPATH = $prevPyPath
    }
}

function Invoke-MacosCrossBridge {
    param(
        [AllowEmptyCollection()]
        [string[]]$RawArgs = @()
    )

    $wantNative = $false
    if ($env:APPLE_CROSS_NATIVE -eq "1" -or $env:APPLE_CROSS_NATIVE -eq "true") {
        $wantNative = $true
    }
    foreach ($a in $RawArgs) {
        if ($a -eq "--") {
            break
        }
        if ($a -eq "--native") {
            $wantNative = $true
            break
        }
    }
    if ($wantNative) {
        Invoke-NativeWindowsCross -NativeArgs $RawArgs
        return
    }

    $wslCmd = Get-Command wsl.exe -ErrorAction SilentlyContinue
    if ($null -eq $wslCmd) {
        $fallbackPy = Find-NativeWindowsPython
        if ($null -ne $fallbackPy) {
            Write-Warning "[apple-cross.ps1] wsl.exe not found; running in pure Native Windows mode (--native)."
            Invoke-NativeWindowsCross -NativeArgs $RawArgs
            return
        }
        Write-Error (
            "[macos-cross.ps1] wsl.exe was not found on PATH. " +
            "Install WSL2 with Ubuntu 24.04 via 'wsl --install -d Ubuntu-24.04' and retry."
        )
        $script:LastBridgeExitCode = 1
        return
    }

    # Resolve optional WSL distro name from --distro or MACOS_CROSS_WSL_DISTRO
    $distro = ""
    if (-not [string]::IsNullOrWhiteSpace($env:MACOS_CROSS_WSL_DISTRO)) {
        $distro = $env:MACOS_CROSS_WSL_DISTRO.Trim()
    }
    for ($idx = 0; $idx -lt $RawArgs.Count; $idx++) {
        if ($RawArgs[$idx] -eq "--") {
            break
        }
        if ($RawArgs[$idx] -eq "--distro" -and ($idx + 1) -lt $RawArgs.Count) {
            $distro = $RawArgs[$idx + 1].Trim()
            break
        }
        if ($RawArgs[$idx] -like "--distro=*") {
            $distro = $RawArgs[$idx].Substring("--distro=".Length).Trim()
            break
        }
    }

    $repoRootWin = Split-Path -Parent $PSScriptRoot
    $cwdWin = (Get-Location).Path

    $wslRepoRoot = ConvertTo-WslPath -InputPath $repoRootWin -Distro $distro
    $wslWorkDir = ConvertTo-WslPath -InputPath $cwdWin -Distro $distro
    $workspaceSlug = Get-WorkspaceCacheSlug -WorkspacePath $cwdWin
    $translatedArgs = Convert-MacosCrossArguments -RawArgs $RawArgs -Distro $distro

    $bashScript = Build-WslBridgeScript `
        -WslRepoRoot $wslRepoRoot `
        -WslWorkDir $wslWorkDir `
        -WorkspaceSlug $workspaceSlug `
        -TranslatedArgs $translatedArgs

    $b64 = [System.Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($bashScript))
    $wslInvokeArgs = @()
    if (-not [string]::IsNullOrWhiteSpace($distro)) {
        $wslInvokeArgs += @("-d", $distro)
    }
    $wslInvokeArgs += @("--", "bash", "-c", "source <(base64 -d <<<$b64)")

    & wsl.exe @wslInvokeArgs
    $script:LastBridgeExitCode = [int]$LASTEXITCODE
    return
}

# Execute directly unless dot-sourced for unit testing
if ($MyInvocation.InvocationName -ne ".") {
    Invoke-MacosCrossBridge -RawArgs $CliArgs
    exit $script:LastBridgeExitCode
}
