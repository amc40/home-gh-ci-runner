<#
.SYNOPSIS
Changes how much of this PC the CI runners may use, while they run
(README.md, "Resizing").

.DESCRIPTION
Sets the budget the runners' serve reads every round: how much memory and
how many CPUs all the runners together may use, within what WSL has (the
ceiling, set in .wslconfig). serve takes a new budget in within half a
minute. Jobs that are running are never cut off: runners over a smaller
budget stop once their job is done.

With no parameters, it shows the ceiling, the budget, and what runs.

It writes only the budget file in the ci-runner distro. Run it as the
Windows user who ran install.ps1; it does not need Administrator.

.EXAMPLE
PS> .\resize.ps1 -Memory 12GB -Cpus 6

.EXAMPLE
PS> .\resize.ps1 -Max

.EXAMPLE
PS> .\resize.ps1 -Pause

.EXAMPLE
PS> .\resize.ps1 -Resume
#>
[CmdletBinding(DefaultParameterSetName = 'Status')]
param(
    # Memory for all the runners together, as 12GB or 8192MB.
    [Parameter(ParameterSetName = 'Set')]
    [ValidateRange(1GB, 1TB)]
    [long]$Memory = 0,
    # CPUs for all the runners together.
    [Parameter(ParameterSetName = 'Set')]
    [ValidateRange(0.5, 1024)]
    [double]$Cpus = 0,
    # The whole of what WSL has again.
    [Parameter(ParameterSetName = 'Max', Mandatory)]
    [switch]$Max,
    # Take no new jobs: jobs running here, and ones already waiting for this
    # PC, finish, then every runner stops, and jobs go to GitHub's runners
    # (or another machine's).
    [Parameter(ParameterSetName = 'Pause', Mandatory)]
    [switch]$Pause,
    # Take jobs again, within the budget.
    [Parameter(ParameterSetName = 'Resume', Mandatory)]
    [switch]$Resume,
    # The ceiling, the budget, and, for each repository, its runners here
    # that are online and those with a job.
    [Parameter(ParameterSetName = 'Status')]
    [switch]$Status,
    [string]$Distro = 'ci-runner'
)
$ErrorActionPreference = 'Stop'
$wsl = Join-Path $env:WINDIR 'System32\wsl.exe'

$arguments = @('resize')
switch ($PSCmdlet.ParameterSetName) {
    'Set' {
        if ($Memory -eq 0 -and $Cpus -eq 0) {
            throw 'Give -Memory, -Cpus or both (or -Max, -Pause, -Resume, -Status).'
        }
        if ($Memory -gt 0) {
            $arguments += @('--memory', ('{0}m' -f [math]::Floor($Memory / 1MB)))
        }
        if ($Cpus -gt 0) {
            $arguments += @('--cpus', $Cpus.ToString([Globalization.CultureInfo]::InvariantCulture))
        }
    }
    'Max' { $arguments += '--max' }
    'Pause' { $arguments += '--pause' }
    'Resume' { $arguments += '--resume' }
    'Status' { $arguments += '--status' }
}
& $wsl -d $Distro -u root --exec /usr/bin/python3 -I /opt/home-runner/home_runner.py @arguments
exit $LASTEXITCODE
