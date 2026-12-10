# Add Windows Defender exclusions for the PyInstaller build folders.
#
# PyInstaller reads/writes thousands of files under .venv/, build/ and dist/;
# real-time AV scanning of those is often the slowest part of a build.
# Run elevated (the script re-launches itself through UAC if needed):
#   powershell -ExecutionPolicy Bypass -File .\add_defender_exclusions.ps1
param([switch]$Pause)

# Self-elevate: Add-MpPreference requires administrator rights.
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $relaunch = @(
        "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", "`"$PSCommandPath`"", "-Pause"
    )
    Start-Process powershell -Verb RunAs -ArgumentList $relaunch -Wait
    return
}

# Folder exclusions are recursive, so the project root covers .venv\ (the
# Python environment PyInstaller reads) plus build\ and dist\ outputs.
# The uv cache is included because `uv sync` / `uv run` restore packages
# from there on every build.
$exclusions = @($PSScriptRoot)
$uvCache = Join-Path $env:LOCALAPPDATA "uv\cache"
if (Test-Path $uvCache) {
    $exclusions += $uvCache
}

foreach ($path in $exclusions) {
    Add-MpPreference -ExclusionPath $path
    Write-Host "Excluded: $path"
}

Write-Host ""
Write-Host "Current Defender path exclusions:"
(Get-MpPreference).ExclusionPath | ForEach-Object { Write-Host "  $_" }

if ($Pause) {
    Read-Host "Press Enter to close"
}
