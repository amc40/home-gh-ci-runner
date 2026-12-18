<#
.SYNOPSIS
Hands every repository's CI back to GitHub's runners, then stops serving.

.DESCRIPTION
Sets each repository's CI_RUNNER variable to the fallback (ubuntu-latest)
straight from Windows, without the WSL distro, so it works however far
shutdown has got. Then it stops the home-runner task.

A repository that another machine's runners still serve is left alone:
before setting a repository's variable, it asks GitHub whether any runner
with the shared label is online for it, leaving out this PC's own runners
(their names are in config.json). A repository in the organization is served
by the organization's pool, so it asks about that. If it cannot tell, it sets
the fallback: jobs then run on GitHub rather than wait.

It runs as SYSTEM, from the home-runner-release task, as Windows starts to
shut down or restart. Windows does not wait for it, so it may be cut short.
Going to sleep is handled inside the distro instead (home_runner.py stop), so
that serve stops cleanly and starts again on waking.

Reads $env:ProgramData\home-runner\config.json, and tokens\<owner>.bin, each
owner's running token encrypted for this machine (token.bin, from before
tokens were per owner, stands in for a personal account's). Only SYSTEM and
Administrators can read that folder. Logs to release.log there.
#>
$ErrorActionPreference = 'Stop'
$dir = Join-Path $env:ProgramData 'home-runner'
$log = Join-Path $dir 'release.log'

function Add-ReleaseLog([string]$Message) {
    $line = '{0:yyyy-MM-ddTHH:mm:ssZ} {1}' -f (Get-Date).ToUniversalTime(), $Message
    Add-Content -LiteralPath $log -Value $line
}

Add-Type -AssemblyName System.Security
$config = Get-Content -Raw -LiteralPath (Join-Path $dir 'config.json') | ConvertFrom-Json
$label = if ($config.label) { $config.label } else { 'home-pc' }
$ownNames = @($config.names)

function Get-RequestHeader([string]$Owner) {
    # The owner's running token, as request headers; $null if there is none.
    $path = Join-Path $dir "tokens\$Owner.bin"
    if (-not (Test-Path -LiteralPath $path) -and $Owner -ne $config.org) {
        $path = Join-Path $dir 'token.bin'
    }
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    $sealed = [IO.File]::ReadAllBytes($path)
    $token = [Text.Encoding]::UTF8.GetString(
        [Security.Cryptography.ProtectedData]::Unprotect($sealed, $null, 'LocalMachine'))
    return @{
        Authorization          = "Bearer $token"
        Accept                 = 'application/vnd.github+json'
        'X-GitHub-Api-Version' = '2022-11-28'
        'User-Agent'           = 'home-runner'
    }
}

function Test-OthersOnline([string]$Scope, $Headers) {
    # Whether any runner with the label, other than this PC's, is online for
    # a repository (owner/name) or an organization; every page read.
    $base = if ($Scope.Contains('/')) { "repos/$Scope" } else { "orgs/$Scope" }
    $page = 1
    while ($true) {
        $uri = "https://api.github.com/$base/actions/runners?per_page=100&page=$page"
        $found = Invoke-RestMethod -Method Get -Uri $uri -Headers $Headers -TimeoutSec 10 -UseBasicParsing
        foreach ($runner in $found.runners) {
            if ($runner.status -eq 'online' -and $ownNames -notcontains $runner.name -and
                ($runner.labels | Where-Object { $_.name -eq $label })) {
                return $true
            }
        }
        if (@($found.runners).Count -lt 100) { return $false }
        $page += 1
    }
}

$body = @{ name = $config.variable; value = $config.fallback } | ConvertTo-Json -Compress
$served = @{}
foreach ($repo in $config.repos) {
    $owner = $repo.Split('/')[0]
    $scope = if ($config.org -and $owner -eq $config.org) { $config.org } else { $repo }
    try {
        $headers = Get-RequestHeader $owner
        if ($null -eq $headers) { throw "no running token for $owner" }
        if (-not $served.ContainsKey($scope)) {
            try {
                $served[$scope] = Test-OthersOnline $scope $headers
            } catch {
                Add-ReleaseLog "${scope}: could not read the runners' status: $($_.Exception.Message)"
                $served[$scope] = $false
            }
        }
        if ($served[$scope]) {
            Add-ReleaseLog "${repo}: $($config.variable) stays ${label}: other machines' runners are online"
            continue
        }
        $uri = "https://api.github.com/repos/$repo/actions/variables/$($config.variable)"
        Invoke-RestMethod -Method Patch -Uri $uri -Headers $headers -Body $body `
            -ContentType 'application/json' -TimeoutSec 10 -UseBasicParsing | Out-Null
        Add-ReleaseLog "${repo}: $($config.variable)=$($config.fallback)"
    } catch {
        # Carry on: one repository failing must not keep the rest on this PC.
        Add-ReleaseLog "${repo}: could not set $($config.variable): $($_.Exception.Message)"
    }
}

# The variables come first, so nothing new is sent here while this runs.
$task = Get-ScheduledTask -TaskName 'home-runner' -ErrorAction SilentlyContinue
if ($task -and $task.State -eq 'Running') {
    Stop-ScheduledTask -TaskName 'home-runner'
    Add-ReleaseLog 'stopped the home-runner task'
}
