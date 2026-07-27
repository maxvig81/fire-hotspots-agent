<#
.SYNOPSIS
    Refresh the European fire-hotspot dataset on a schedule so the Copilot agent
    always serves fresh data.

.DESCRIPTION
    Runs extract_fires_europe.py with a rolling time window (last -WindowHours
    hours), writing a new timestamped fires_europe_<YYYY-MM-DD_HHMM>.geojson.
    The MCP server hot-reloads the newest snapshot automatically (no restart
    needed). Old snapshots beyond -Keep are pruned.

.EXAMPLE
    pwsh -File refresh.ps1            # loop forever, refresh every hour
    pwsh -File refresh.ps1 -Once      # single refresh pass, then exit
    pwsh -File refresh.ps1 -Install   # register an hourly Windows Scheduled Task
    pwsh -File refresh.ps1 -Uninstall # remove the scheduled task
#>
[CmdletBinding()]
param(
    [switch]$Once,
    [switch]$Install,
    [switch]$Uninstall,
    [int]$IntervalMinutes = 180,
    [double]$WindowHours = 72,
    [int]$Keep = 6,
    [int]$KeepCsv = 1,
    [double]$StaleLockHours = 3
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$TaskName   = "EuropeFireHotspots-Refresh"
$LogFile    = Join-Path $PSScriptRoot "refresh.log"
$LockFile   = Join-Path $PSScriptRoot ".refresh.lock"
$FirmsExtractor = Join-Path $PSScriptRoot "extract_fires_firms.py"
$EffisExtractor = Join-Path $PSScriptRoot "extract_fires_europe.py"

# Load the FIRMS key from a gitignored file so the scheduled task / loop can use
# it without embedding the secret in the task definition. Env var wins.
$KeyFile = Join-Path $PSScriptRoot ".firms_key"
if (-not $env:FIRMS_MAP_KEY -and (Test-Path $KeyFile)) {
    $env:FIRMS_MAP_KEY = (Get-Content $KeyFile -Raw).Trim()
}

function Write-Log($msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Write-Host $line
    Add-Content -Path $LogFile -Value $line
}

function Invoke-Refresh {
    # Skip if another refresh is still in progress (a crawl can outlast a short
    # interval); a lock older than $StaleLockHours is treated as abandoned.
    if (Test-Path $LockFile) {
        $age = (Get-Date) - (Get-Item $LockFile).LastWriteTime
        if ($age.TotalHours -lt $StaleLockHours) {
            Write-Log ("Previous refresh still running (lock age {0:n0} min) - skipping this run" -f $age.TotalMinutes)
            return
        }
        Write-Log ("Stale lock ({0:n1}h) - overriding" -f $age.TotalHours)
    }
    Set-Content -Path $LockFile -Value $PID
    try {
        Write-Log "Refresh start (window=${WindowHours}h)"
        $env:FIRE_WINDOW_HOURS = "$WindowHours"
        # Prefer NASA FIRMS (single request, no throttling) when a key is set;
        # fall back to the EFFIS/GWIS WFS extractor otherwise.
        if ($env:FIRMS_MAP_KEY) {
            $extractor = $FirmsExtractor
            $src = "FIRMS " + $(if ($env:FIRMS_SOURCE) { $env:FIRMS_SOURCE } else { "MODIS_NRT" })
        } else {
            $extractor = $EffisExtractor
            $src = "EFFIS/GWIS WFS"
        }
        Write-Log "Extractor: $src"
        & python $extractor 2>&1 | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
        if ($LASTEXITCODE -ne 0) {
            Write-Log "Refresh FAILED (python exit $LASTEXITCODE)"
            return
        }
        # Append the fresh snapshot's new detections to the deduplicated archive
        # (data/fires_archive.db) BEFORE pruning, so long-term history/statistics
        # survive even though the redundant snapshots are discarded.
        $newest = Get-ChildItem -Path $PSScriptRoot -Filter "fires_europe_*.geojson" |
            Sort-Object Name -Descending | Select-Object -First 1
        if ($newest) {
            & python (Join-Path $PSScriptRoot "archive_fires.py") ingest $newest.FullName 2>&1 |
                ForEach-Object { Add-Content -Path $LogFile -Value $_ }
            if ($LASTEXITCODE -ne 0) { Write-Log "Archive ingest FAILED (exit $LASTEXITCODE)" }
        }
        # Prune old snapshots. The MCP server only ever serves the newest snapshot
        # (hot-reload) and history now lives in the archive, so keep just a small
        # safety buffer of GeoJSON and even fewer CSVs (CSV duplicates GeoJSON).
        $retention = @{ "geojson" = $Keep; "csv" = $KeepCsv }
        foreach ($ext in $retention.Keys) {
            Get-ChildItem -Path $PSScriptRoot -Filter "fires_europe_*.$ext" |
                Sort-Object Name -Descending |
                Select-Object -Skip $retention[$ext] |
                ForEach-Object {
                    Write-Log "prune $($_.Name)"
                    Remove-Item $_.FullName -Force
                }
        }
        Write-Log "Refresh done"
    }
    finally {
        Remove-Item $LockFile -Force -ErrorAction SilentlyContinue
    }
}

if ($Install) {
    $pwshPath = (Get-Process -Id $PID).Path
    $argLine  = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Once -WindowHours $WindowHours -Keep $Keep -KeepCsv $KeepCsv"
    $action   = New-ScheduledTaskAction -Execute $pwshPath -Argument $argLine -WorkingDirectory $PSScriptRoot
    $trigger  = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
                    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
                    -ExecutionTimeLimit (New-TimeSpan -Hours $StaleLockHours)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
        -Description "Refresh of the Fire Hotspots Agent dataset (every $IntervalMinutes min)" -Force | Out-Null
    Write-Log "Installed scheduled task '$TaskName' (every $IntervalMinutes min). Note: 'python' must be on PATH for the task's user."
    return
}

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Log "Removed scheduled task '$TaskName'"
    return
}

if ($Once) {
    Invoke-Refresh
    return
}

Write-Log "Starting refresh loop (every $IntervalMinutes min). Ctrl+C to stop."
while ($true) {
    Invoke-Refresh
    Start-Sleep -Seconds ($IntervalMinutes * 60)
}
