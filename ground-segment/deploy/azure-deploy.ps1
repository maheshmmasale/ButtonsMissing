<#
.SYNOPSIS
    Deploys or updates the Space Race Ground Segment on Azure Container Apps inside hack-rg.

.DESCRIPTION
    Follows Proc3 rules:
      - Uses existing resource group (default: hack-rg) and detects its region automatically.
      - Builds linux/amd64 images locally via Docker + pushes to ACR by default (since ACR Tasks
        are paused on free-trial subscriptions), with -UseAcrBuild available if supported.
      - Optionally provisions Azure Database for PostgreSQL Flexible Server (Standard_B1ms).
      - Pins --min-replicas 1 --max-replicas 1 so scale-to-zero never drops the WebSocket cursor.
      - Supports fast 10:30 AM secret injection (-Action update-secrets) without rebuilding Docker.

.EXAMPLE
    # 1. Deploy before 10:30 AM in Standby Mode (with managed Postgres):
    .\deploy\azure-deploy.ps1 -Action deploy -AcrName acrteamspacerace01 -CreatePostgres -PgServerName pg-team-sr01 -PgPassword "<STRONG_PASS>"

    # 2. At 10:30 AM when match URL & sr-... token drop in Discord:
    $env:SPACERACE_API_URL = "https://<MATCH_SERVER>"
    $env:SPACERACE_API_TOKEN = "sr-..."
    .\deploy\azure-deploy.ps1 -Action update-secrets

    # 3. Redeploy code changes during the hackathon:
    .\deploy\azure-deploy.ps1 -Action redeploy -AcrName acrteamspacerace01 -ImageTag v2
#>

param(
    [ValidateSet("deploy", "redeploy", "update-secrets", "status")]
    [string]$Action = "deploy",

    [string]$ResourceGroup = "hack-rg",
    [string]$Location = "",
    [string]$AcrName = "",
    [string]$EnvironmentName = "cae-ground-segment",
    [string]$AppName = "ground-segment",
    [string]$ImageTag = "v1",

    [switch]$CreatePostgres,
    [string]$PgServerName = "",
    [string]$PgAdminUser = "sradmin",
    [string]$PgPassword = "",
    [string]$PgDbName = "spacerace",

    [switch]$UseAcrBuild
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot

Write-Host "==> Checking Resource Group '$ResourceGroup'..." -ForegroundColor Cyan
$rgJson = az group show --name $ResourceGroup -o json | ConvertFrom-Json
if (-not $Location) {
    $Location = $rgJson.location
}
Write-Host "    Region: $Location" -ForegroundColor Gray

function Build-And-PushImage {
    param([string]$Registry, [string]$Tag)

    $existingAcr = az acr list -g $ResourceGroup --query "[?name=='$Registry'].name" -o tsv
    if (-not $existingAcr) {
        Write-Host "==> Creating Azure Container Registry '$Registry'..." -ForegroundColor Cyan
        az acr create -g $ResourceGroup -n $Registry --location $Location --sku Basic --admin-enabled true | Out-Null
    } else {
        az acr update -g $ResourceGroup -n $Registry --admin-enabled true | Out-Null
    }

    $loginServer = az acr show -g $ResourceGroup -n $Registry --query loginServer -o tsv
    $fullImage = "$loginServer/${AppName}:$Tag"

    Push-Location (Split-Path -Parent $ProjectRoot)   # repo root: image also needs astrokit/
    try {
        if ($UseAcrBuild) {
            Write-Host "==> Building image in ACR Tasks ($fullImage)..." -ForegroundColor Cyan
            az acr build -r $Registry -t "${AppName}:$Tag" -f ground-segment/Dockerfile .
        } else {
            Write-Host "==> Building linux/amd64 image locally via Docker ($fullImage)..." -ForegroundColor Cyan
            docker build --platform linux/amd64 -f ground-segment/Dockerfile --tag $fullImage .
            if ($LASTEXITCODE -ne 0) { throw "docker build failed" }

            Write-Host "==> Logging into ACR & pushing image..." -ForegroundColor Cyan
            az acr login --name $Registry
            if ($LASTEXITCODE -ne 0) { throw "az acr login failed" }

            docker push $fullImage
            if ($LASTEXITCODE -ne 0) { throw "docker push failed" }
        }
    } finally {
        Pop-Location
    }

    return $loginServer, $fullImage
}

if ($Action -eq "status") {
    $fqdn = az containerapp show -g $ResourceGroup -n $AppName --query "properties.configuration.ingress.fqdn" -o tsv
    Write-Host "==> GET https://$fqdn/status" -ForegroundColor Cyan
    Invoke-RestMethod -Uri "https://$fqdn/status" | ConvertTo-Json -Depth 8
    exit 0
}

if ($Action -eq "update-secrets") {
    Write-Host "==> Updating secrets & env vars on '$AppName'..." -ForegroundColor Cyan
    $srUrl   = if ($env:SPACERACE_API_URL)   { $env:SPACERACE_API_URL }   else { "" }
    $srToken = if ($env:SPACERACE_API_TOKEN) { $env:SPACERACE_API_TOKEN } else { "placeholder" }
    $antKey  = if ($env:ANTHROPIC_API_KEY)   { $env:ANTHROPIC_API_KEY }   else { "placeholder" }
    $durKey  = if ($env:DURABLE_API_KEY)     { $env:DURABLE_API_KEY }     else { "placeholder" }
    $intKey  = if ($env:INTERNAL_API_KEY)    { $env:INTERNAL_API_KEY }    else { "" }

    az containerapp secret set -g $ResourceGroup -n $AppName --secrets `
        "spacerace-token=$srToken" `
        "anthropic-key=$antKey" `
        "durable-key=$durKey" | Out-Null

    $envArgs = @(
        "SPACERACE_API_URL=$srUrl",
        "SPACERACE_API_TOKEN=secretref:spacerace-token",
        "ANTHROPIC_API_KEY=secretref:anthropic-key",
        "DURABLE_API_KEY=secretref:durable-key"
    )
    if ($intKey) {
        az containerapp secret set -g $ResourceGroup -n $AppName --secrets "internal-api-key=$intKey" | Out-Null
        $envArgs += "INTERNAL_API_KEY=secretref:internal-api-key"
    }
    if ($env:DATABASE_URL) {
        az containerapp secret set -g $ResourceGroup -n $AppName --secrets "database-url=$($env:DATABASE_URL)" | Out-Null
        $envArgs += "DATABASE_URL=secretref:database-url"
    }

    az containerapp update -g $ResourceGroup -n $AppName --set-env-vars @envArgs | Out-Null
    $fqdn = az containerapp show -g $ResourceGroup -n $AppName --query "properties.configuration.ingress.fqdn" -o tsv
    Write-Host "==> Updated! Live status: https://$fqdn/status" -ForegroundColor Green
    exit 0
}

if (-not $AcrName) {
    throw "Please pass -AcrName <uniquelowercaseacrname> for deploy/redeploy."
}

if ($Action -eq "redeploy") {
    $loginServer, $fullImage = Build-And-PushImage -Registry $AcrName -Tag $ImageTag
    Write-Host "==> Updating Container App '$AppName' to $fullImage..." -ForegroundColor Cyan
    az containerapp update -g $ResourceGroup -n $AppName --image $fullImage | Out-Null
    $fqdn = az containerapp show -g $ResourceGroup -n $AppName --query "properties.configuration.ingress.fqdn" -o tsv
    Write-Host "==> Redeployed! Live status: https://$fqdn/status" -ForegroundColor Green
    exit 0
}

# Full initial deploy
$dbUrl = if ($env:DATABASE_URL) { $env:DATABASE_URL } else { "" }

if ($CreatePostgres) {
    if (-not $PgServerName -or -not $PgPassword) {
        throw "When using -CreatePostgres, pass -PgServerName <unique-name> and -PgPassword <strong-password>."
    }
    $existingPg = az postgres flexible-server list -g $ResourceGroup --query "[?name=='$PgServerName'].name" -o tsv
    if (-not $existingPg) {
        Write-Host "==> Provisioning Azure PostgreSQL Flexible Server '$PgServerName' (Standard_B1ms)..." -ForegroundColor Cyan
        az postgres flexible-server create `
            -g $ResourceGroup -n $PgServerName -l $Location `
            --tier Burstable --sku-name Standard_B1ms `
            --storage-size 32 --version 16 `
            --admin-user $PgAdminUser --admin-password $PgPassword `
            --database-name $PgDbName `
            --public-access 0.0.0.0 | Out-Null
    }
    $escapedPass = [uri]::EscapeDataString($PgPassword)
    $dbUrl = "postgresql://${PgAdminUser}:${escapedPass}@${PgServerName}.postgres.database.azure.com:5432/${PgDbName}?sslmode=require"
    Write-Host "    PostgreSQL ready: $PgServerName.postgres.database.azure.com" -ForegroundColor Green
}

$loginServer, $fullImage = Build-And-PushImage -Registry $AcrName -Tag $ImageTag
$acrPass = az acr credential show -g $ResourceGroup -n $AcrName --query "passwords[0].value" -o tsv

$existingEnv = az containerapp env list -g $ResourceGroup --query "[?name=='$EnvironmentName'].name" -o tsv
if (-not $existingEnv) {
    Write-Host "==> Creating Container Apps Environment '$EnvironmentName'..." -ForegroundColor Cyan
    az containerapp env create -g $ResourceGroup -n $EnvironmentName -l $Location | Out-Null
}

$srUrl   = if ($env:SPACERACE_API_URL)   { $env:SPACERACE_API_URL }   else { "" }
$srToken = if ($env:SPACERACE_API_TOKEN) { $env:SPACERACE_API_TOKEN } else { "placeholder" }
$antKey  = if ($env:ANTHROPIC_API_KEY)   { $env:ANTHROPIC_API_KEY }   else { "placeholder" }
$durKey  = if ($env:DURABLE_API_KEY)     { $env:DURABLE_API_KEY }     else { "placeholder" }
$intKey  = if ($env:INTERNAL_API_KEY)    { $env:INTERNAL_API_KEY }    else { "" }
$dbSecret = if ($dbUrl)                  { $dbUrl }                    else { "placeholder" }

$envVars = @(
    "SPACERACE_API_URL=$srUrl",
    "SPACERACE_API_TOKEN=secretref:spacerace-token",
    "ANTHROPIC_API_KEY=secretref:anthropic-key",
    "DURABLE_API_KEY=secretref:durable-key"
)
if ($dbUrl) {
    $envVars += "DATABASE_URL=secretref:database-url"
}
$secretsList = @(
    "spacerace-token=$srToken",
    "anthropic-key=$antKey",
    "durable-key=$durKey",
    "database-url=$dbSecret"
)
if ($intKey) {
    $secretsList += "internal-api-key=$intKey"
    $envVars += "INTERNAL_API_KEY=secretref:internal-api-key"
}

Write-Host "==> Deploying Container App '$AppName' (--min-replicas 1 --max-replicas 1)..." -ForegroundColor Cyan
az containerapp create -g $ResourceGroup -n $AppName --environment $EnvironmentName `
    --image $fullImage `
    --registry-server $loginServer `
    --registry-username $AcrName `
    --registry-password $acrPass `
    --min-replicas 1 --max-replicas 1 `
    --cpu 1.0 --memory 2.0Gi `
    --ingress external --target-port 8080 `
    --secrets @secretsList `
    --env-vars @envVars | Out-Null

$fqdn = az containerapp show -g $ResourceGroup -n $AppName --query "properties.configuration.ingress.fqdn" -o tsv
Write-Host ""
Write-Host "==========================================================" -ForegroundColor Green
Write-Host " Ground Segment Deployed!" -ForegroundColor Green
Write-Host " Status URL: https://$fqdn/status" -ForegroundColor Green
Write-Host " Tail logs : az containerapp logs show -g $ResourceGroup -n $AppName --follow" -ForegroundColor Gray
Write-Host "==========================================================" -ForegroundColor Green
