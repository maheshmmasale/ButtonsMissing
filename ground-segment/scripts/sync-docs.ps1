<#
.SYNOPSIS
    10:30 AM Kickoff Helper: verifies your Space Race token, downloads all offline ICD specs
    into ..\spacerace-docs\, and writes a gitignored ..\.mcp.json for Claude Code / VS Code.
#>

param(
    [string]$ApiUrl = $env:SPACERACE_API_URL,
    [string]$ApiToken = $env:SPACERACE_API_TOKEN
)

$ErrorActionPreference = "Stop"
if (-not $ApiUrl -or -not $ApiToken) {
    throw "Set SPACERACE_API_URL and SPACERACE_API_TOKEN (or pass -ApiUrl and -ApiToken)."
}
$ApiUrl = $ApiUrl.TrimEnd("/")

$RepoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$DocsDir = Join-Path $RepoRoot "spacerace-docs"
New-Item -ItemType Directory -Force -Path $DocsDir | Out-Null

$headers = @{
    "Authorization" = "Bearer $ApiToken"
}

Write-Host "==> Checking /v1/company/whoami..." -ForegroundColor Cyan
$whoami = Invoke-RestMethod -Uri "$ApiUrl/v1/company/whoami" -Headers $headers
$whoami | ConvertTo-Json -Depth 5 | Write-Host

$downloads = @(
    @{ Path = "/SKILL.md";        Out = "SKILL.md" },
    @{ Path = "/docs/protocol";   Out = "PROTOCOL_ICD.md" },
    @{ Path = "/docs/physics";    Out = "PHYSICS_SPEC.md" },
    @{ Path = "/docs/flight-vm";  Out = "FLIGHT_VM_SPEC.md" },
    @{ Path = "/docs/actions";    Out = "ACTIONS_REF.md" },
    @{ Path = "/v1/openapi.json"; Out = "openapi.json" },
    @{ Path = "/v1/schema";       Out = "schema.json" },
    @{ Path = "/v1/catalog";      Out = "catalog.json" }
)

foreach ($item in $downloads) {
    $dest = Join-Path $DocsDir $item.Out
    Write-Host "==> Downloading $($item.Path) -> spacerace-docs\$($item.Out)" -ForegroundColor Gray
    Invoke-WebRequest -Uri "$ApiUrl$($item.Path)" -Headers $headers -OutFile $dest -UseBasicParsing
}

$mcpPath = Join-Path $RepoRoot ".mcp.json"
$mcpObj = @{
    mcpServers = @{
        spacerace = @{
            type = "http"
            url = "$ApiUrl/mcp"
            headers = @{
                Authorization = "Bearer $ApiToken"
            }
        }
    }
}
$mcpObj | ConvertTo-Json -Depth 6 | Set-Content -Path $mcpPath -Encoding UTF8
Write-Host "==> Synced spacerace-docs\ and wrote gitignored .mcp.json!" -ForegroundColor Green
