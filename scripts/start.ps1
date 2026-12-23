param([switch]$Headless, [switch]$Probe, [switch]$NoBrowser, [switch]$NoVoiceprint, [switch]$Settings)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
if (!(Test-Path '.desktop-venv/Scripts/python.exe')) {
    throw '请先执行 scripts/setup.ps1。'
}
$launchArguments = @()
if ($Headless) { $launchArguments += '--headless' }
if ($Probe) { $launchArguments += '--probe' }
if ($NoBrowser) { $launchArguments += '--no-browser' }
if ($Settings) { $launchArguments += '--settings' }
if ($NoVoiceprint) { $launchArguments += '--no-voiceprint' }
& ./.desktop-venv/Scripts/python.exe -X utf8 -m desktop.launch @launchArguments
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

