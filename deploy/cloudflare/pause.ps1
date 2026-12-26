<#
.SYNOPSIS
    The pause switch (spec 09 F9.19): stops all writes to GitHub without a deploy.

.EXAMPLE
    .\pause.ps1 on
    .\pause.ps1 off
#>
param([Parameter(Mandatory)][ValidateSet('on', 'off')][string]$State)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

Push-Location (Join-Path $PSScriptRoot 'worker')
try {
    $all = (& npx cf kv namespaces list --per-page 100) -join "`n" | ConvertFrom-Json
    $found = @($all | Where-Object { $_.title -like '*guardian*' })
    if ($found.Count -ne 1) { throw "Expected one guardian KV namespace, found $($found.Count)" }
    $value = if ($State -eq 'on') { '1' } else { '0' }
    & npx cf kv keys put paused --namespace-id $found[0].id --body $value
    if ($LASTEXITCODE -ne 0) { throw 'The switch was not changed' }
    Write-Host "Pause is $State. It takes effect within about a minute."
} finally {
    Pop-Location
}
