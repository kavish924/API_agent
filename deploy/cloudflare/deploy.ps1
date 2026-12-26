<#
.SYNOPSIS
    Deploys API Change Guardian to Cloudflare (spec 09 F9.13).

.DESCRIPTION
    Creates the R2 bucket, then builds and deploys the worker (with its two containers)
    and the webhook. `cf` creates the KV namespace and the Workflow. The runner migrates
    the database when it first starts. Safe to run again: it updates what exists.

    Needs Docker running, `npm ci` done here, `npx cf auth login`, and Workers Paid.

    -SetSecrets asks for every secret and uploads it with the deploy. Needed the first
    time, and to change one. Values are never printed; they are held in a temporary file
    that is deleted when the script ends.
#>
param([switch]$SetSecrets, [switch]$DryRun)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$temp = @()

function Invoke-Cf([string]$Folder, [string[]]$Arguments) {
    Push-Location (Join-Path $here $Folder)
    try { & npx cf @Arguments | ForEach-Object { Write-Host $_; $_ } }
    finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { throw "cf $($Arguments[0]) failed in $Folder" }
}

function Read-Secret([string]$Prompt) {
    $secure = Read-Host $Prompt -AsSecureString
    $value = [Net.NetworkCredential]::new('', $secure).Password
    if (-not $value) { throw "$Prompt is required" }
    $value
}

function Save-Secrets([hashtable]$Values) {
    $path = [IO.Path]::GetTempFileName()  # in the user's own temp folder
    $script:temp += $path
    [IO.File]::WriteAllText($path, ($Values | ConvertTo-Json))  # UTF-8 without a BOM
    $path
}

try {
    $workerArgs = @('deploy')
    $webhookArgs = @('deploy')
    if ($DryRun) { $workerArgs += '--dry-run'; $webhookArgs += '--dry-run' }

    if ($SetSecrets) {
        $pem = Read-Host 'Path to the GitHub App private key (.pem)'
        if (-not (Test-Path -LiteralPath $pem -PathType Leaf)) { throw "No file at $pem" }
        $workerArgs += '--secrets-file', (Save-Secrets @{
            DATABASE_URL       = Read-Secret 'Neon connection string'
            GEMINI_API_KEY     = Read-Secret 'Gemini API key'
            GITHUB_APP_ID      = Read-Host 'GitHub App ID'
            GITHUB_PRIVATE_KEY = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $pem))
        })
        $webhookArgs += '--secrets-file', (Save-Secrets @{
            GITHUB_WEBHOOK_SECRET = Read-Secret 'GitHub webhook secret'
        })
    }

    if (-not $DryRun) {
        Write-Host 'Deploying to this Cloudflare account:'
        Invoke-Cf 'worker' @('auth', 'whoami', '--no-json') | Out-Null
        if ((Read-Host 'Continue? (yes/no)') -ne 'yes') { return }

        $buckets = (Invoke-Cf 'worker' @('r2', 'buckets', 'list')) -join "`n"
        if ($buckets -notmatch '"guardian-blobs"') {
            Invoke-Cf 'worker' @('r2', 'buckets', 'create', '--name', 'guardian-blobs') | Out-Null
        }
    }

    # The worker first: the webhook binds to it.
    Invoke-Cf 'worker' $workerArgs | Out-Null
    $output = (Invoke-Cf 'webhook' $webhookArgs) -join "`n"
    if ($DryRun) { return }

    if ($output -match 'https://guardian-webhook\.[\w.-]+\.workers\.dev') {
        $url = $Matches[0]
        $health = Invoke-RestMethod "$url/healthz" -TimeoutSec 30
        if ($health.status -ne 'ok') { throw "The health check at $url/healthz failed" }
        Write-Host "Deployed. GitHub App webhook URL: $url/webhook"
    } else {
        Write-Host 'Deployed. Check /healthz on the guardian-webhook address in the dashboard.'
    }
} finally {
    foreach ($path in $temp) { Remove-Item -LiteralPath $path -Force }
}
