<#
.SYNOPSIS
  Creates (or updates) the CircuitProof site on Azure Container Apps, sized for an Azure for Students
  subscription: 1 vCPU / 2 GiB, scales to zero when nobody is using it, at most 1 copy running.

.DESCRIPTION
  Run it from the repository folder in PowerShell (Windows PowerShell 5.1 or PowerShell 7):

    az login
    Set-ExecutionPolicy -Scope Process Bypass
    .\deploy\azure\setup.ps1 -Image ghcr.io/<your-github-name>/circuitproof:latest -GitHubRepo <your-github-name>/<repo>

  It is safe to run again: existing resources are updated, not duplicated.
  It asks for your NVIDIA API key without showing it, and never writes secrets to disk.
  Step-by-step guide: DEPLOY.md, "Option 4: Azure for Students".

.PARAMETER Image
  The container image to run. Build it first with the GitHub Actions workflow (.github/workflows/deploy-azure.yml),
  which pushes ghcr.io/<owner>/circuitproof:latest.
.PARAMETER Location
  Azure region. Azure for Students only allows a few regions; the script prints yours. centralindia is closest
  to users in India.
.PARAMETER AccessMode
  Code (default): generation needs an access code that the script creates (CP_ACCESS_TOKEN).
  Open:          no access code (CP_OPEN_ACCESS=1); rate limits and free-try limits still apply.
.PARAMETER ExtraEnv
  More non-secret settings, for example @{ CP_FREE_GENERATIONS_PER_DAY = '30' }. See .env.example for all.
.PARAMETER GitHubRepo
  owner/repo. When set, the script also creates a managed identity that GitHub Actions can log in as (OIDC, no
  password stored anywhere) and prints the values to put in the repository's secrets and variables.
.PARAMETER RegistryUser
  Only if your GHCR image is private: your GitHub user name. The script then asks for a GitHub token
  (classic, scope read:packages only) without showing it.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Image,
    [string]$Location = 'centralindia',
    [string]$ResourceGroup = 'rg-circuitproof',
    [string]$EnvironmentName = 'cae-circuitproof',
    [string]$AppName = 'circuitproof',
    [string]$LlmProvider = 'nvidia',
    [string]$LlmModel = 'nvidia/llama-3.3-nemotron-super-49b-v1',
    [ValidateSet('Code', 'Open')][string]$AccessMode = 'Code',
    [switch]$WithAdminToken,
    [hashtable]$ExtraEnv = @{},
    [string]$GitHubRepo = '',
    [string]$RegistryUser = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2
# Windows PowerShell 5.1 may default to old TLS versions; Azure endpoints need TLS 1.2.
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

# ---------------------------------------------------------------- helpers
function Invoke-Az {
    # Runs the Azure CLI. On failure it throws with a short description only: the arguments may hold secrets.
    param([Parameter(Mandatory = $true)][string]$What, [Parameter(Mandatory = $true)][string[]]$AzArgs)
    Write-Host "  - $What"
    $out = & az @AzArgs
    if ($LASTEXITCODE -ne 0) { throw "Azure CLI failed while trying to: $What (see the error above)" }
    return $out
}

function Test-Az {
    # True when the az command succeeds; its error output is hidden (used for "does this exist?" checks).
    param([Parameter(Mandatory = $true)][string[]]$AzArgs)
    $ErrorActionPreference = 'Continue'
    & az @AzArgs 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
}

function ConvertTo-Plain([Security.SecureString]$Secure) {
    if ($null -eq $Secure) { return '' }
    return (New-Object System.Net.NetworkCredential('', $Secure)).Password
}

function New-Token {
    $bytes = New-Object byte[] 24
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($bytes)
    $rng.Dispose()
    return ([Convert]::ToBase64String($bytes)).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    throw 'The Azure CLI (az) is not installed. Install it with:  winget install -e --id Microsoft.AzureCLI  then open a new terminal and run  az login'
}

# ---------------------------------------------------------------- 1. account and region
Write-Host "`n[1/7] Checking your Azure login" -ForegroundColor Cyan
if (-not (Test-Az @('account', 'show', '-o', 'none'))) { throw 'Not logged in. Run  az login  first.' }
$subId = (Invoke-Az 'read subscription' @('account', 'show', '--query', 'id', '-o', 'tsv')) | Select-Object -First 1
$tenantId = (Invoke-Az 'read tenant' @('account', 'show', '--query', 'tenantId', '-o', 'tsv')) | Select-Object -First 1
$subName = (Invoke-Az 'read subscription name' @('account', 'show', '--query', 'name', '-o', 'tsv')) | Select-Object -First 1
Write-Host "  Subscription: $subName"

Write-Host '  Regions your subscription may use (Azure for Students limits this; empty = no limit found):'
$ErrorActionPreference = 'Continue'
& az policy assignment list --disable-scope-strict-search `
    --query "[?contains(displayName, 'region') || contains(displayName, 'location')].parameters.listOfAllowedLocations.value" `
    -o tsv 2>$null
$ErrorActionPreference = 'Stop'
Write-Host "  Using region: $Location  (if creation fails with RequestDisallowedByAzure, rerun with -Location <one of the above>)"

Invoke-Az 'install/update the containerapp CLI extension' @('extension', 'add', '--name', 'containerapp', '--upgrade', '--only-show-errors') | Out-Null
foreach ($ns in @('Microsoft.App', 'Microsoft.ManagedIdentity')) {
    Invoke-Az "register resource provider $ns (first time takes a minute)" @('provider', 'register', '--namespace', $ns, '--wait') | Out-Null
}

# ---------------------------------------------------------------- 2. resource group + environment
Write-Host "`n[2/7] Resource group and Container Apps environment" -ForegroundColor Cyan
Invoke-Az "create resource group $ResourceGroup" @('group', 'create', '--name', $ResourceGroup, '--location', $Location, '-o', 'none') | Out-Null
if (-not (Test-Az @('containerapp', 'env', 'show', '--name', $EnvironmentName, '--resource-group', $ResourceGroup, '-o', 'none'))) {
    # --logs-destination none: no Log Analytics workspace, so no log-ingestion charges.
    # Live logs still work with:  deploy\azure\manage.ps1 -Action logs
    Invoke-Az "create environment $EnvironmentName (takes 2-5 minutes)" @(
        'containerapp', 'env', 'create', '--name', $EnvironmentName, '--resource-group', $ResourceGroup,
        '--location', $Location, '--logs-destination', 'none', '-o', 'none') | Out-Null
} else { Write-Host "  - environment $EnvironmentName already exists" }

# ---------------------------------------------------------------- 3. secrets
Write-Host "`n[3/7] Secrets (kept in the Container App, never written to disk)" -ForegroundColor Cyan
$llmKeyPlain = ConvertTo-Plain (Read-Host -AsSecureString 'Paste your NVIDIA API key (nvapi-...), or press Enter to keep the current one / skip')
$secretPairs = @()
$envPairs = @('CP_PUBLIC=1', 'CP_TRUST_PROXY=1', "CP_LLM_PROVIDER=$LlmProvider", "CP_LLM_MODEL=$LlmModel")
if ($llmKeyPlain) {
    $secretPairs += "llm-api-key=$llmKeyPlain"
    $envPairs += 'CP_LLM_API_KEY=secretref:llm-api-key'
}
$accessCode = ''
$existingApp = Test-Az @('containerapp', 'show', '--name', $AppName, '--resource-group', $ResourceGroup, '-o', 'none')
if ($AccessMode -eq 'Code') {
    $hasCode = $false
    if ($existingApp) {
        $names = & az containerapp secret list --name $AppName --resource-group $ResourceGroup --query '[].name' -o tsv
        $hasCode = ($LASTEXITCODE -eq 0) -and (@($names) -contains 'cp-access-token')
    }
    if (-not $hasCode) {
        $accessCode = New-Token
        $secretPairs += "cp-access-token=$accessCode"
    }
    $envPairs += 'CP_ACCESS_TOKEN=secretref:cp-access-token'
    $envPairs += 'CP_OPEN_ACCESS=0'
} else {
    $envPairs += 'CP_OPEN_ACCESS=1'
}
$adminCode = ''
if ($WithAdminToken) {
    $adminCode = New-Token
    $secretPairs += "cp-admin-token=$adminCode"
    $envPairs += 'CP_ADMIN_TOKEN=secretref:cp-admin-token'
}
foreach ($k in $ExtraEnv.Keys) {
    if ($k -notmatch '^[A-Z][A-Z0-9_]*$') { throw "ExtraEnv name '$k' is not a valid variable name" }
    if ($k -match 'KEY|TOKEN|SECRET|PASSWORD') { throw "ExtraEnv '$k' looks secret; add it as a secret instead (see DEPLOY.md)" }
    $envPairs += "$k=$($ExtraEnv[$k])"
}

$registryArgs = @()
$registryTokenPlain = ''
if ($RegistryUser) {
    $registryTokenPlain = ConvertTo-Plain (Read-Host -AsSecureString "GitHub token for $RegistryUser (read:packages)")
}
if ($RegistryUser -and $registryTokenPlain) {
    $registryArgs = @('--registry-server', 'ghcr.io', '--registry-username', $RegistryUser, '--registry-password', $registryTokenPlain)
}

# ---------------------------------------------------------------- 4. the app
Write-Host "`n[4/7] Container App $AppName" -ForegroundColor Cyan
# 1 vCPU / 2 GiB (KiCad symbol index + PCB routing need ~2 GB). min 0 = scale to zero when idle (no charge);
# max 1 = generation jobs, rate limits and free-try counters live in memory, so there must be exactly one copy.
$sizing = @('--cpu', '1.0', '--memory', '2.0Gi', '--min-replicas', '0', '--max-replicas', '1')
if (-not $existingApp) {
    $createArgs = @('containerapp', 'create', '--name', $AppName, '--resource-group', $ResourceGroup,
        '--environment', $EnvironmentName, '--image', $Image, '--target-port', '8000', '--ingress', 'external',
        '--transport', 'auto') + $sizing + $registryArgs
    if ($secretPairs.Count -gt 0) { $createArgs += @('--secrets') + $secretPairs }
    $createArgs += @('--env-vars') + $envPairs + @('-o', 'none')
    Invoke-Az "create app $AppName (pulls the multi-GB image; can take several minutes)" $createArgs | Out-Null
} else {
    if ($secretPairs.Count -gt 0) {
        Invoke-Az 'update secrets' (@('containerapp', 'secret', 'set', '--name', $AppName, '--resource-group', $ResourceGroup, '--secrets') + $secretPairs + @('-o', 'none')) | Out-Null
    }
    if ($registryArgs.Count -gt 0) {
        Invoke-Az 'update registry login' (@('containerapp', 'registry', 'set', '--name', $AppName, '--resource-group', $ResourceGroup,
            '--server', 'ghcr.io', '--username', $RegistryUser, '--password', $registryTokenPlain, '-o', 'none')) | Out-Null
    }
    Invoke-Az "update app $AppName" (@('containerapp', 'update', '--name', $AppName, '--resource-group', $ResourceGroup,
        '--image', $Image) + $sizing + @('--set-env-vars') + $envPairs + @('-o', 'none')) | Out-Null
}
$llmKeyPlain = ''; $registryTokenPlain = ''; $secretPairs = @()

$fqdn = (Invoke-Az 'read the public address' @('containerapp', 'show', '--name', $AppName, '--resource-group', $ResourceGroup,
        '--query', 'properties.configuration.ingress.fqdn', '-o', 'tsv')) | Select-Object -First 1

# ---------------------------------------------------------------- 5. wait for it
Write-Host "`n[5/7] Waiting for https://$fqdn/api/health (first start pulls the image: 1-5 minutes)" -ForegroundColor Cyan
$healthy = $false
for ($i = 1; $i -le 40 -and -not $healthy; $i++) {
    try {
        $r = Invoke-WebRequest -Uri "https://$fqdn/api/health" -UseBasicParsing -TimeoutSec 60
        if ($r.StatusCode -eq 200) { $healthy = $true; Write-Host "  - online: $($r.Content.Substring(0, [Math]::Min(200, $r.Content.Length)))..." }
    } catch { Write-Host "  - not ready yet ($i/40)"; Start-Sleep -Seconds 10 }
}
if (-not $healthy) { Write-Warning 'Not healthy yet. Look at the logs:  deploy\azure\manage.ps1 -Action logs   (and -Action syslogs)' }

# ---------------------------------------------------------------- 6. GitHub Actions login (OIDC)
Write-Host "`n[6/7] GitHub Actions deploy identity" -ForegroundColor Cyan
if ($GitHubRepo) {
    if ($GitHubRepo -notmatch '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$') { throw "-GitHubRepo must look like owner/repo" }
    $idName = "id-$AppName-deploy"
    Invoke-Az "create managed identity $idName" @('identity', 'create', '--name', $idName, '--resource-group', $ResourceGroup, '-o', 'none') | Out-Null
    $clientId = (Invoke-Az 'read identity client id' @('identity', 'show', '--name', $idName, '--resource-group', $ResourceGroup, '--query', 'clientId', '-o', 'tsv')) | Select-Object -First 1
    $principalId = (Invoke-Az 'read identity principal id' @('identity', 'show', '--name', $idName, '--resource-group', $ResourceGroup, '--query', 'principalId', '-o', 'tsv')) | Select-Object -First 1
    $rgId = (Invoke-Az 'read resource group id' @('group', 'show', '--name', $ResourceGroup, '--query', 'id', '-o', 'tsv')) | Select-Object -First 1
    # Only workflow jobs that run in the GitHub environment "production" of this repository can log in.
    if (-not (Test-Az @('identity', 'federated-credential', 'show', '--name', 'github-production', '--identity-name', $idName, '--resource-group', $ResourceGroup, '-o', 'none'))) {
        Invoke-Az 'trust GitHub Actions (environment: production)' @('identity', 'federated-credential', 'create',
            '--name', 'github-production', '--identity-name', $idName, '--resource-group', $ResourceGroup,
            '--issuer', 'https://token.actions.githubusercontent.com',
            '--subject', "repo:${GitHubRepo}:environment:production",
            '--audiences', 'api://AzureADTokenExchange', '-o', 'none') | Out-Null
    }
    # Contributor on this resource group only (not the whole subscription). A new identity can take a minute to
    # become visible to role assignments, so retry.
    $assigned = $false
    for ($i = 1; $i -le 8 -and -not $assigned; $i++) {
        $assigned = Test-Az @('role', 'assignment', 'create', '--assignee-object-id', $principalId,
            '--assignee-principal-type', 'ServicePrincipal', '--role', 'Contributor', '--scope', $rgId, '-o', 'none')
        if (-not $assigned) { Start-Sleep -Seconds 15 }
    }
    if (-not $assigned) { Write-Warning "Could not give $idName the Contributor role on $ResourceGroup. Do it in the portal: resource group > Access control (IAM) > Add role assignment > Contributor > Managed identity > $idName" }

    Write-Host "`n  In GitHub: repository > Settings > Secrets and variables > Actions" -ForegroundColor Yellow
    Write-Host '  Secrets tab:'
    Write-Host "    AZURE_CLIENT_ID        = $clientId"
    Write-Host "    AZURE_TENANT_ID        = $tenantId"
    Write-Host "    AZURE_SUBSCRIPTION_ID  = $subId"
    Write-Host '  Variables tab:'
    Write-Host "    AZURE_RESOURCE_GROUP   = $ResourceGroup"
    Write-Host "    AZURE_CONTAINERAPP_NAME= $AppName"
    Write-Host '  And: Settings > Environments > New environment > production (optionally: Deployment branches = main).'
} else {
    Write-Host '  skipped (pass -GitHubRepo owner/repo to let GitHub Actions deploy new versions automatically)'
}

# ---------------------------------------------------------------- 7. summary
Write-Host "`n[7/7] Done" -ForegroundColor Green
Write-Host "  Site:    https://$fqdn"
Write-Host "  Health:  https://$fqdn/api/health"
if ($accessCode) {
    Write-Host "  Access code (share only with people who may generate; it is shown ONCE, save it now):" -ForegroundColor Yellow
    Write-Host "    $accessCode"
}
if ($adminCode) {
    Write-Host "  Admin code (keep private; shown ONCE):" -ForegroundColor Yellow
    Write-Host "    $adminCode"
}
Write-Host '  Next: set a monthly budget alert ($8) in the portal (Cost Management > Budgets), see DEPLOY.md.'
Write-Host '  Stop everything: deploy\azure\manage.ps1 -Action pause   (or -Action delete to remove it all)'
