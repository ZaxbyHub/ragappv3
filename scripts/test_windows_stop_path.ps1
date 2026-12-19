# Exercise the shipped Windows process-group launcher and stop path.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$tempRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
$scratch = Join-Path $tempRoot ("ragapp stop smoke " + [guid]::NewGuid().ToString('N'))
$python = (Get-Command python -CommandType Application -ErrorAction Stop |
    Select-Object -First 1).Source
$priorMarker = $env:RAGAPP_MARKER_DIR
$priorPython = $env:BACKEND_PYTHON
$fixtures = [System.Collections.Generic.List[object]]::new()

function Assert-OwnedListener {
    param([int]$Port, [int]$ExpectedPid)
    $connections = @(Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue)
    if ($connections.Count -ne 1 -or $connections[0].State -ne 'Listen' -or
        $connections[0].OwningProcess -ne $ExpectedPid) {
        throw "listener ownership mismatch for port $Port"
    }
}

function Assert-StopOutput {
    param([string]$Output)
    if (-not $Output.Contains('sent graceful CTRL_BREAK to grouped backend') -or
        -not $Output.Contains('stopped gracefully') -or
        $Output.Contains('reported exit code') -or $Output.Contains('force-stopped') -or
        $Output.Contains('no grouped-backend marker match')) {
        throw 'stop output did not confirm delivered and graceful shutdown'
    }
}

function Assert-StopResult {
    param([string]$Sentinel, [double]$Elapsed, [int]$ExitCode)
    if (-not (Test-Path -LiteralPath $Sentinel -PathType Leaf)) {
        throw 'SIGBREAK completion sentinel is missing'
    }
    if ($ExitCode -ne 0 -or $Elapsed -gt 140) {
        throw "grouped backend exit or deadline failed: exit=$ExitCode seconds=$Elapsed"
    }
}

function Assert-ExpectedFailure {
    param([scriptblock]$Check, [string]$Expected)
    $caught = $null
    try {
        & $Check
    } catch {
        $caught = $_.Exception.Message
    }
    if ($null -eq $caught -or -not $caught.Contains($Expected)) {
        throw "negative control did not fail at the expected check: $Expected"
    }
    Write-Output "Negative control rejected: $Expected"
}

function Start-Fixture {
    param([string]$Name, [bool]$WriteSentinel)
    $dir = Join-Path $scratch $Name
    New-Item -ItemType Directory -Path (Join-Path $dir 'scripts') -Force | Out-Null
    foreach ($scriptName in @('win_grouped_backend.py', 'win_send_ctrl_break.py')) {
        Copy-Item -LiteralPath (Join-Path $repoRoot "scripts/$scriptName") -Destination (Join-Path $dir "scripts/$scriptName")
    }
    Copy-Item -LiteralPath (Join-Path $repoRoot 'stop-services.ps1') -Destination (Join-Path $dir 'stop-services.ps1')
    $fixturePath = Join-Path $dir 'listener.py'
    @'
import os
import signal
import socket
import sys
import time
from pathlib import Path

ready = Path(sys.argv[1])
sentinel = Path(sys.argv[2])
write_sentinel = sys.argv[3] == "1"
listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
listener.bind(("127.0.0.1", 0))
listener.listen()

def stop(_signum, _frame):
    if write_sentinel:
        sentinel.write_text("SIGBREAK", encoding="utf-8")
    listener.close()
    raise SystemExit(0)

signal.signal(signal.SIGBREAK, stop)
ready.write_text(f"{os.getpid()} {listener.getsockname()[1]}\n", encoding="utf-8")
while True:
    time.sleep(0.1)
'@ | Set-Content -LiteralPath $fixturePath -Encoding utf8
    $ready = Join-Path $dir 'ready.txt'
    $sentinel = Join-Path $dir 'stopped.txt'
    $wrapper = Join-Path $dir 'scripts/win_grouped_backend.py'
    $env:RAGAPP_MARKER_DIR = $dir
    $env:BACKEND_PYTHON = $python
    # Start-Process joins its argument array, so quote each path before passing it.
    $arguments = @(
        ('"{0}"' -f $wrapper), ('"{0}"' -f $python), ('"{0}"' -f $fixturePath),
        ('"{0}"' -f $ready), ('"{0}"' -f $sentinel), $(if ($WriteSentinel) { '1' } else { '0' })
    )
    $process = Start-Process -FilePath $python -ArgumentList $arguments -WindowStyle Hidden -PassThru
    $fixture = [pscustomobject]@{ Dir = $dir; Wrapper = $process; Child = $null; Port = 0; Sentinel = $sentinel }
    $fixtures.Add($fixture)
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    $marker = Join-Path $dir '.cache/backend.pid'
    $readyParts = @()
    $markerParts = @()
    while ($readyParts.Count -ne 2 -or $markerParts.Count -ne 2) {
        if ((Test-Path -LiteralPath $ready -PathType Leaf) -and
            (Test-Path -LiteralPath $marker -PathType Leaf)) {
            $readyText = Get-Content -LiteralPath $ready -Raw
            $markerText = Get-Content -LiteralPath $marker -Raw
            if ($null -ne $readyText -and $null -ne $markerText -and
                $readyText.EndsWith("`n") -and $markerText.EndsWith("`n")) {
                $separators = [char[]]@(' ', "`t", "`r", "`n")
                $readyParts = @($readyText.Split($separators, [StringSplitOptions]::RemoveEmptyEntries))
                $markerParts = @($markerText.Split($separators, [StringSplitOptions]::RemoveEmptyEntries))
                if ($readyParts.Count -eq 2 -and $markerParts.Count -eq 2) { break }
            }
        }
        if ($process.HasExited -or [DateTime]::UtcNow -ge $deadline) {
            throw "grouped backend did not start: $Name"
        }
        Start-Sleep -Milliseconds 100
        $process.Refresh()
    }
    if ([int]$readyParts[0] -ne [int]$markerParts[0]) {
        throw "group marker does not identify the ready listener: $Name"
    }
    $childId = [int]$markerParts[0]
    $childInfo = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $childId"
    if ($null -eq $childInfo -or $childInfo.ParentProcessId -ne $process.Id) {
        throw "grouped child is not owned by the launched wrapper: $Name"
    }
    $fixture.Child = Get-Process -Id $childId -ErrorAction Stop
    $fixture.Port = [int]$readyParts[1]
    Assert-OwnedListener -Port $fixture.Port -ExpectedPid $childId
    return $fixture
}

function Invoke-OwnedStop {
    param($Fixture)
    Assert-OwnedListener -Port $Fixture.Port -ExpectedPid $Fixture.Child.Id
    # Port zero cannot be a listening socket. Check for any records because
    # the shipped stop script enumerates all states on its frontend port.
    $frontendPort = 0
    if (@(Get-NetTCPConnection -LocalPort $frontendPort -ErrorAction SilentlyContinue).Count -ne 0) {
        throw 'frontend port is already in use'
    }
    $env:BACKEND_PYTHON = $python
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        $output = (& (Join-Path $Fixture.Dir 'stop-services.ps1') -BackendPort $Fixture.Port -FrontendPort $frontendPort | Out-String)
    } finally {
        # The shipped script changes this preference in its scope.
        $ErrorActionPreference = 'Stop'
        $watch.Stop()
    }
    return [pscustomobject]@{ Output = $output; Elapsed = $watch.Elapsed.TotalSeconds }
}

function Invoke-StopCheck {
    param($Fixture)
    $stop = Invoke-OwnedStop $Fixture
    Write-Output $stop.Output
    Assert-StopOutput -Output $stop.Output
    if (-not $Fixture.Wrapper.WaitForExit(5000)) {
        throw 'grouped wrapper did not exit after stop script'
    }
    Assert-StopResult -Sentinel $Fixture.Sentinel -Elapsed $stop.Elapsed -ExitCode $Fixture.Wrapper.ExitCode
}

try {
    New-Item -ItemType Directory -Path $scratch -ErrorAction Stop | Out-Null
    $normal = Start-Fixture -Name 'normal' -WriteSentinel $true
    Invoke-StopCheck $normal

    $noDelivery = Start-Fixture -Name 'no-delivery' -WriteSentinel $true
    Set-Content -LiteralPath (Join-Path $noDelivery.Dir 'stop-services.ps1') -Encoding utf8 -Value 'param($BackendPort, $FrontendPort) Write-Output "no signal sent"'
    Assert-ExpectedFailure -Expected 'stop output did not confirm' -Check {
        Invoke-StopCheck $noDelivery
    }

    $noSentinel = Start-Fixture -Name 'no-sentinel' -WriteSentinel $false
    Assert-ExpectedFailure -Expected 'SIGBREAK completion sentinel is missing' -Check {
        Invoke-StopCheck $noSentinel
    }

    $other = Start-Fixture -Name 'other-listener' -WriteSentinel $true
    Assert-ExpectedFailure -Expected 'listener ownership mismatch' -Check {
        Assert-OwnedListener -Port $other.Port -ExpectedPid $noDelivery.Child.Id
    }
    # Restore the shipped stop script and give it the OTHER owned process's
    # marker. It may force-stop the selected fixture, but must not signal
    # either fixture as a matched group or disturb the other listener.
    Copy-Item -LiteralPath (Join-Path $repoRoot 'stop-services.ps1') -Destination (Join-Path $noDelivery.Dir 'stop-services.ps1') -Force
    Copy-Item -LiteralPath (Join-Path $other.Dir '.cache/backend.pid') -Destination (Join-Path $noDelivery.Dir '.cache/backend.pid') -Force
    $wrongMarker = Invoke-OwnedStop $noDelivery
    Write-Output $wrongMarker.Output
    if (-not $wrongMarker.Output.Contains('no grouped-backend marker match') -or
        -not $wrongMarker.Output.Contains('force-stopped') -or
        $wrongMarker.Output.Contains('sent graceful CTRL_BREAK') -or
        -not $noDelivery.Wrapper.WaitForExit(5000) -or
        (Test-Path -LiteralPath $noDelivery.Sentinel) -or
        (Test-Path -LiteralPath $other.Sentinel)) {
        throw 'shipped stop script did not reject the unrelated group marker'
    }
    Assert-OwnedListener -Port $other.Port -ExpectedPid $other.Child.Id
    Write-Output 'Negative control rejected: unrelated group marker'
    Write-Output 'Windows grouped stop smoke passed.'
} finally {
    $cleanupErrors = [System.Collections.Generic.List[string]]::new()
    foreach ($fixture in $fixtures) {
        # These Process objects refer to processes created by this harness.
        try {
            if ($null -ne $fixture.Child -and -not $fixture.Child.HasExited) {
                $fixture.Child.Kill()
                if (-not $fixture.Child.WaitForExit(10000)) { throw 'listener timeout' }
            }
        } catch { $cleanupErrors.Add("listener cleanup failed in $($fixture.Dir)") }
        try {
            if (-not $fixture.Wrapper.HasExited) {
                $fixture.Wrapper.Kill($true)
                if (-not $fixture.Wrapper.WaitForExit(10000)) { throw 'wrapper timeout' }
            }
        } catch { $cleanupErrors.Add("wrapper cleanup failed in $($fixture.Dir)") }
    }
    $env:RAGAPP_MARKER_DIR = $priorMarker
    $env:BACKEND_PYTHON = $priorPython
    try {
        if (Test-Path -LiteralPath $scratch) {
            $resolvedScratch = (Resolve-Path -LiteralPath $scratch).Path
            if (-not $resolvedScratch.StartsWith($tempRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
                throw 'scratch path escaped the temporary directory'
            }
            Remove-Item -LiteralPath $resolvedScratch -Recurse -Force
        }
    } catch { $cleanupErrors.Add('scratch cleanup failed') }
    if ($cleanupErrors.Count -gt 0) { throw ($cleanupErrors -join '; ') }
}
