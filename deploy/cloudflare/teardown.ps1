<#
.SYNOPSIS
    Removes the Cloudflare deployment (spec 09 F9.13).

.DESCRIPTION
    Deletes both Workers, their containers, the Workflow and the secrets. The stored data
    stays: the R2 bucket, the KV namespace and the Neon database. Delete those in their
    dashboards if you want them gone.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

Push-Location (Join-Path $PSScriptRoot 'worker')
try {
    & npx cf auth whoami --no-json
    Write-Host 'This deletes guardian-webhook and guardian-worker from that account.'
    if ((Read-Host 'Type guardian to confirm') -ne 'guardian') { Write-Host 'Nothing was deleted.'; return }
    & npx cf workers delete guardian-webhook --force
    if ($LASTEXITCODE -ne 0) { throw 'Could not delete guardian-webhook' }
    & npx cf workers delete guardian-worker --delete-containers --force
    if ($LASTEXITCODE -ne 0) { throw 'Could not delete guardian-worker' }
    Write-Host 'Deleted. R2 (guardian-blobs), KV and Neon still hold their data.'
} finally {
    Pop-Location
}
