param(
    [Parameter(Mandatory = $true)]
    [string]$EndpointUrl,

    [Parameter(Mandatory = $true)]
    [string]$Token,

    [string]$AwBaseUrl = "http://localhost:5600",

    [string]$TaskName = "LifeTracker-AW-Sync"
)

$ErrorActionPreference = "Stop"

$DataDir = Join-Path $env:LOCALAPPDATA "LifeTracker"
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

$ConfigPath = Join-Path $DataDir "config.json"
$ConfigObj = @{
    endpoint_url = $EndpointUrl
    token        = $Token
    aw_base_url  = $AwBaseUrl
} | ConvertTo-Json -Depth 2

# Write UTF-8 without BOM so Python json.loads reads cleanly
[System.IO.File]::WriteAllText($ConfigPath, $ConfigObj, (New-Object System.Text.UTF8Encoding($false)))

$ScriptPath = Join-Path $PSScriptRoot "aw_sync.py"
if (-not (Test-Path $ScriptPath)) {
    throw "Cannot find aw_sync.py at $ScriptPath"
}

$PythonExe = $null
foreach ($candidate in @("pyw.exe", "pythonw.exe", "py.exe", "python.exe")) {
    $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") {
        $PythonExe = $cmd.Source
        break
    }
}

if (-not $PythonExe) {
    throw "Could not find a standalone Python executable (pyw.exe / pythonw.exe / py.exe)."
}

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$ScriptPath`" --once"
$TriggerRepeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15)
$TriggerLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger @($TriggerRepeat, $TriggerLogon) `
    -Settings $Settings `
    -Description "Syncs local ActivityWatch window, AFK, and Chrome web events to LifeTracker." `
    -Force | Out-Null

Write-Host "Configured $ConfigPath and registered Scheduled Task '$TaskName' (every 15 min + logon)." -ForegroundColor Green
