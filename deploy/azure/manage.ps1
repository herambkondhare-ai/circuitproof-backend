<#
.SYNOPSIS
  Day-to-day control of the CircuitProof Container App: status, logs, restart, pause/resume, warm/cold, delete.

.EXAMPLE
  Set-ExecutionPolicy -Scope Process Bypass
  .\deploy\azure\manage.ps1 -Action status
  .\deploy\azure\manage.ps1 -Action logs          # live app output (Ctrl+C to stop)
  .\deploy\azure\manage.ps1 -Action syslogs       # Azure's view: image pulls, probe failures, restarts
  .\deploy\azure\manage.ps1 -Action restart
  .\deploy\azure\manage.ps1 -Action pause         # site offline, costs ~0
  .\deploy\azure\manage.ps1 -Action resume
  .\deploy\azure\manage.ps1 -Action warm          # keep 1 copy running (no cold starts) - costs ~$0.80/day
  .\deploy\azure\manage.ps1 -Action cold          # back to scale-to-zero (default, cheapest)
  .\deploy\azure\manage.ps1 -Action rotate-code   # new access code (old one stops working)
  .\deploy\azure\manage.ps1 -Action delete        # delete EVERYTHING in the resource group (asks first)
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('status', 'logs', 'syslogs', 'restart', 'pause', 'resume', 'warm', 'cold', 'rotate-code', 'delete')]
    [string]$Action,
    [string]$ResourceGroup = 'rg-circuitproof',
    [string]$AppName = 'circuitproof'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2

function Invoke-Az {
    param([Parameter(Mandatory = $true)][string]$What, [Parameter(Mandatory = $true)][string[]]$AzArgs)
    Write-Host "  - $What"
    $out = & az @AzArgs
    if ($LASTEXITCODE -ne 0) { throw "Azure CLI failed while trying to: $What (see the error above)" }
    return $out
}

$app = @('--name', $AppName, '--resource-group', $ResourceGroup)

switch ($Action) {
    'status' {
        & az containerapp show @app -o table --query "{url:properties.configuration.ingress.fqdn, state:properties.runningStatus, image:properties.template.containers[0].image, cpu:properties.template.containers[0].resources.cpu, memory:properties.template.containers[0].resources.memory, minReplicas:properties.template.scale.minReplicas, maxReplicas:properties.template.scale.maxReplicas}"
        Write-Host 'Running copies (none = scaled to zero, which is normal when idle):'
        $rev = (Invoke-Az 'find latest revision' (@('containerapp', 'show') + $app + @('--query', 'properties.latestRevisionName', '-o', 'tsv'))) | Select-Object -First 1
        & az containerapp replica list @app --revision $rev -o table
    }
    'logs' { & az containerapp logs show @app --type console --follow --tail 200 }
    'syslogs' { & az containerapp logs show @app --type system --follow --tail 100 }
    'restart' {
        $rev = (Invoke-Az 'find latest revision' (@('containerapp', 'show') + $app + @('--query', 'properties.latestRevisionName', '-o', 'tsv'))) | Select-Object -First 1
        Invoke-Az "restart revision $rev" (@('containerapp', 'revision', 'restart') + $app + @('--revision', $rev, '-o', 'none')) | Out-Null
    }
    'pause' {
        # No public ingress = no requests = the app stays scaled to zero, so compute costs stop.
        Invoke-Az 'scale to zero' (@('containerapp', 'update') + $app + @('--min-replicas', '0', '-o', 'none')) | Out-Null
        Invoke-Az 'turn off the public address' (@('containerapp', 'ingress', 'disable') + $app + @('-o', 'none')) | Out-Null
        Write-Host 'Paused. The site is offline; nothing is charged for compute. Resume with -Action resume.'
    }
    'resume' {
        Invoke-Az 'turn on the public address' (@('containerapp', 'ingress', 'enable') + $app + @('--type', 'external', '--target-port', '8000', '--transport', 'auto', '-o', 'none')) | Out-Null
        $fqdn = (Invoke-Az 'read address' (@('containerapp', 'show') + $app + @('--query', 'properties.configuration.ingress.fqdn', '-o', 'tsv'))) | Select-Object -First 1
        Write-Host "Back online: https://$fqdn  (first request wakes it up; allow 1-3 minutes)"
    }
    'warm' {
        Invoke-Az 'keep one copy running' (@('containerapp', 'update') + $app + @('--min-replicas', '1', '-o', 'none')) | Out-Null
        Write-Warning 'Warm mode costs about $0.80 per idle day (more while busy). Run -Action cold after your demo.'
    }
    'cold' {
        Invoke-Az 'allow scale to zero' (@('containerapp', 'update') + $app + @('--min-replicas', '0', '-o', 'none')) | Out-Null
    }
    'rotate-code' {
        $bytes = New-Object byte[] 24
        $rng = [Security.Cryptography.RandomNumberGenerator]::Create(); $rng.GetBytes($bytes); $rng.Dispose()
        $code = ([Convert]::ToBase64String($bytes)).TrimEnd('=').Replace('+', '-').Replace('/', '_')
        Invoke-Az 'store new access code' (@('containerapp', 'secret', 'set') + $app + @('--secrets', "cp-access-token=$code", '-o', 'none')) | Out-Null
        Invoke-Az 'make sure the app reads it' (@('containerapp', 'update') + $app + @('--set-env-vars', 'CP_ACCESS_TOKEN=secretref:cp-access-token', '-o', 'none')) | Out-Null
        $rev = (Invoke-Az 'find latest revision' (@('containerapp', 'show') + $app + @('--query', 'properties.latestRevisionName', '-o', 'tsv'))) | Select-Object -First 1
        Invoke-Az 'restart so the new code is used' (@('containerapp', 'revision', 'restart') + $app + @('--revision', $rev, '-o', 'none')) | Out-Null
        Write-Host 'New access code (shown once, save it now):' -ForegroundColor Yellow
        Write-Host "  $code"
    }
    'delete' {
        Write-Warning "This deletes the resource group '$ResourceGroup' and EVERYTHING in it (app, environment, identity). It cannot be undone."
        $typed = Read-Host "Type the resource group name to confirm"
        if ($typed -ne $ResourceGroup) { Write-Host 'Cancelled.'; break }
        Invoke-Az "delete $ResourceGroup (runs in the background)" @('group', 'delete', '--name', $ResourceGroup, '--yes', '--no-wait') | Out-Null
        Write-Host 'Deletion started. Check in the portal (Resource groups) that it is gone in a few minutes.'
    }
}
