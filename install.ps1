<#
.SYNOPSIS
Sets up this Windows PC to run CI jobs while it is on (README.md).

.DESCRIPTION
Creates a WSL distro kept for CI alone, provisions it with Docker, registers
GitHub runners, each to run in a container of its own behind a firewall that
keeps it off your home network, and sets up the tasks below.

Runners for a repository in -Org are registered once, with the organization,
as one pool its private repositories share (-Pool of them; by default as many
as this PC can run at once). Every other repository gets -RunnersPerRepo of
its own (by default, as many as can run beside the other repositories' one
each): one of them runs all the time, and the others are started only while
jobs wait for them and stopped when idle. With more repositories than this
PC can run at once, the last get none here, and their jobs stay on GitHub's
runners. Leave public repositories out: GitHub's runners are free for them,
and a runner here would run anyone's fork's pull request; setup refuses one.

How many runners run at once, and how much memory and CPU each job's
container may use, follow from what WSL gets of this PC (2 CPUs and 3 GB a
job, 2 GB kept back, by default); -Cpus and -Memory change a job's share.
That is the ceiling: resize.ps1 changes, while they run and without
running this again, how much of it the runners may use.
WSL gets half the PC's memory unless .wslconfig says otherwise
(README.md).

  home-runner          Task. When the PC starts (or at logon, with
                       -StartAt Logon), and on waking from sleep: start the
                       runners and point each repository's CI_RUNNER at them.
  home-runner-stop     Task. On going to sleep or starting to shut down: in
                       the distro, point CI_RUNNER back at GitHub, then stop.
  home-runner-release  Task, as SYSTEM. On starting to shut down: the same
                       from Windows (release.ps1), without the distro.

Windows does not wait for the two shutdown tasks, so a hand-back can be cut
short; jobs then wait for the PC (README.md).

A fine-grained token has one owner, so it asks for tokens per owner: the
organization, and the personal account that owns the other repositories.
For each it asks for (the prompts say which permissions):

  Running token  Saved, for serve and stop in the distro and for release.ps1.
                 It can see whether the runners are online and set
                 CI_RUNNER, and, for a repository's own runners, read
                 its workflow runs to see jobs waiting; nothing more.
  Setup token    Registers (or, with -Uninstall, removes) runners, then is
                 dropped: never saved. Asked for only when there are runners
                 to register (or ones registered before to remove), so give
                 it a short expiry.

The distro's Ubuntu should be the one GitHub's ubuntu-latest runs
(-Ubuntu, 26.04 since November 2026), so that a job behaves the same on
either. When GitHub moves on: -Uninstall, wsl --unregister, then run this
again with the new -Ubuntu.

Run it as Administrator. Run it again after pulling a change: it
updates everything in place. -Uninstall takes it all away again.

.EXAMPLE
PS> .\install.ps1

.EXAMPLE
PS> .\install.ps1 -Org my-org -Repos my-org/app, my-org/site, my-account/notes
#>
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [string]$Distro = 'ci-runner',
    [string]$Ubuntu = '26.04',
    [string]$Label = 'home-pc',
    # Runners registered for each repository outside -Org; 0 registers as
    # many as can run beside the others' one each. One runs; the rest start
    # for jobs.
    [ValidateRange(0, 64)]
    [int]$RunnersPerRepo = 0,
    # The organization whose repositories share one pool; none by default.
    [ValidatePattern('^([A-Za-z0-9][A-Za-z0-9_.-]*)?$')]
    [string]$Org = '',
    # Runners registered with -Org; 0 sizes it from this PC.
    [ValidateRange(0, 64)]
    [int]$Pool = 0,
    # This PC's name on GitHub: its runners are named after it, so it must be
    # unique among the machines that serve the same repositories.
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]*$')]
    [string]$Machine = ($env:COMPUTERNAME.ToLower() -replace '[^a-z0-9_.-]', '-'),
    # Each job's share: CPUs (0 for the default, 2) and memory (e.g. 4g; ''
    # for the default, 3g).
    [ValidateRange(0, 64)]
    [double]$Cpus = 0,
    [ValidatePattern('^(\d+[mMgG])?$')]
    [string]$Memory = '',
    # The private repositories to run CI for, as owner/name. Needed the first
    # time; later runs reuse the last install's list unless given.
    [string[]]$Repos = @(),
    [ValidateSet('Boot', 'Logon')]
    [string]$StartAt = 'Boot',
    [switch]$NewToken,
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
# What PowerShell encodes text piped to a program with: plain ASCII, so a
# token reaches the distro as typed, with no byte-order mark before it.
$OutputEncoding = [Text.ASCIIEncoding]::new()
$wsl = Join-Path $env:WINDIR 'System32\wsl.exe'
$tool = '/opt/home-runner/home_runner.py'
$dataDir = Join-Path $env:ProgramData 'home-runner'
$release = Join-Path $dataDir 'release.ps1'
$tasks = 'home-runner', 'home-runner-stop', 'home-runner-release'

# Every wsl.exe call here uses --exec, which runs the command itself. With
# `--`, wsl.exe hands the line to the distro's shell, which reads quotes,
# backslashes and $ in it again: sed's 's/\r$//' became 's/r$//'.
function Invoke-Distro {
    # Runs a command as root in the distro; stops on failure. Takes the command
    # as one array, as in `Invoke-Distro @('mkdir', '-p', $path)`: passed as
    # loose words, PowerShell would take `-p` for one of its own parameters.
    param([Parameter(Mandatory)][string[]]$Command)
    & $wsl -d $Distro -u root --exec @Command
    if ($LASTEXITCODE -ne 0) { throw "In ${Distro}: '$($Command -join ' ')' exited $LASTEXITCODE" }
}

function Read-Token {
    # Reads a token without echoing it, asking again until what arrives looks
    # like one. In the classic console, Ctrl+V types a control character
    # instead of pasting: right-click pastes there.
    param([string]$Prompt)
    while ($true) {
        $secure = Read-Host -AsSecureString $Prompt
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        try {
            $token = ([Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)).Trim()
        } finally {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
        }
        if ($token -cmatch '^[A-Za-z0-9_]{20,}$') { return $token }
        Write-Warning "That was $($token.Length) characters, not a token. Paste it with right-click (Ctrl+V does not paste in this window), then press Enter."
    }
}

function Get-OwnerState {
    # Each owner the config names, from home_runner.py owners: its name,
    # whether its running token is saved in the distro, and how many of its
    # runners are not registered yet.
    $lines = & $wsl -d $Distro -u root --exec /usr/bin/python3 -I $tool owners
    if ($LASTEXITCODE -ne 0) { throw "owners exited $LASTEXITCODE" }
    foreach ($line in $lines) {
        $name, $saved, $pending = $line -split ' '
        [pscustomobject]@{ Name = $name; Saved = ($saved -eq 'saved'); Pending = [int]$pending }
    }
}

function Get-OwnerRepository {
    param([string]$Owner)
    return @($Repos | Where-Object { $_.Split('/')[0] -eq $Owner })
}

function Write-TokenHelp {
    # What a token for an owner needs, and where to create it.
    param([string]$Owner, [string]$Kind)
    $repoList = (Get-OwnerRepository $Owner) -join ', '
    if ($Owner -eq $Org) {
        $runners = if ($Kind -eq 'Running') { 'Read-only      ' } else { 'Read and write ' }
        Write-Host @"
A $Kind token for the organization $Owner is needed: fine-grained, with
  Resource owner:  $Owner
  Repository access: only $repoList
  Organization permissions:
    Self-hosted runners: $runners (to see the pool; setup: to register it)
  Repository permissions:
    Variables:           Read and write  (to set CI_RUNNER)
No Administration permission. If $Owner requires approval for fine-grained
tokens, approve it under the organization's Settings, Personal access
tokens, Pending requests, before pasting it here.
"@
    } else {
        $admin = if ($Kind -eq 'Running') { 'Read-only      ' } else { 'Read and write ' }
        Write-Host @"
A $Kind token for $Owner is needed: fine-grained, with
  Resource owner:    $Owner
  Repository access: only $repoList
  Repository permissions:
    Administration: $admin (to see the runners; setup: to register them)
    Variables:      Read and write  (to set CI_RUNNER)
"@
        if ($Kind -eq 'Running') {
            Write-Host @"
    Actions:        Read-only       (to see jobs waiting, and start more runners for them)
Without Actions the token is still saved, with a warning, and each repository
runs only its one runner here. To add it to a token saved before, edit the
token on GitHub, which keeps its value: serve picks it up within half an
hour, or run this again with -NewToken to have it checked now.
"@
        }
    }
    if ($Kind -eq 'Setup') {
        Write-Host 'It is used now and not saved, so it can expire tomorrow.'
    } else {
        Write-Host 'It is saved on this PC.'
    }
    # GitHub's form, filled in from the URL: all but which repositories the
    # token reaches, which GitHub cannot take from a URL.
    $url = & $wsl -d $Distro -u root --exec /usr/bin/python3 -I $tool token-url $Owner $Kind.ToLower()
    if ($LASTEXITCODE -ne 0 -or -not $url) {
        $url = 'https://github.com/settings/personal-access-tokens/new'
    }
    Write-Host @"
Opening GitHub's form for it, filled in except Repository access: choose
'Only select repositories' and tick $repoList.
Then Generate token, and copy it. If no browser opens, go to:
  $url
"@
    try { Start-Process $url } catch { Write-Verbose "No browser: $_" }
}

function Invoke-WithSetupToken {
    # Asks for an owner's setup token and hands it to
    # `home_runner.py setup|remove <owner>` on stdin.
    param([string]$Command, [string]$Owner)
    Write-TokenHelp $Owner 'Setup'
    $token = Read-Token "Setup token for $Owner"
    $token | & $wsl -d $Distro -u root --exec /usr/bin/python3 -I $tool $Command $Owner
    if ($LASTEXITCODE -ne 0) { throw "$Command $Owner exited $LASTEXITCODE" }
}

function Copy-Source {
    # Copies this checkout's runner files into the distro's /opt/home-runner/src.
    Invoke-Distro @('mkdir', '-p', '/opt/home-runner/src')
    $share = "\\wsl.localhost\$Distro\opt\home-runner\src"
    foreach ($file in 'home_runner.py', 'provision.sh', 'Dockerfile', 'home-runner.service') {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $share -Force
    }
    # A checkout on Windows may have CRLF line endings, which bash refuses.
    Invoke-Distro @('sed', '-i', 's/\r$//', '/opt/home-runner/src/home_runner.py',
        '/opt/home-runner/src/provision.sh', '/opt/home-runner/src/Dockerfile')
}

function Test-Distro {
    # wsl.exe lists distros in UTF-16, which PowerShell reads with NULs between letters.
    $names = (& $wsl --list --quiet) -replace "`0", '' | ForEach-Object { $_.Trim() }
    return $names -contains $Distro
}

function New-EventTrigger {
    # A task trigger on a System log event (New-ScheduledTaskTrigger has no such kind).
    param([string]$Provider, [int]$EventId)
    $class = Get-CimClass -Namespace 'Root/Microsoft/Windows/TaskScheduler' -ClassName 'MSFT_TaskEventTrigger'
    $trigger = New-CimInstance -CimClass $class -ClientOnly
    $trigger.Enabled = $true
    $trigger.Subscription = "<QueryList><Query Id=`"0`" Path=`"System`"><Select Path=`"System`">" +
        "*[System[Provider[@Name='$Provider'] and EventID=$EventId]]</Select></Query></QueryList>"
    return $trigger
}

function New-DistroAction {
    # Runs home_runner.py in the distro, with no console window at logon.
    param([string]$Command)
    $conhost = Join-Path $env:WINDIR 'System32\conhost.exe'
    return New-ScheduledTaskAction -Execute $conhost `
        -Argument "--headless `"$wsl`" -d $Distro -u root --exec /usr/bin/python3 -I $tool $Command"
}

function Protect-Folder {
    # SYSTEM and Administrators only, nothing inherited.
    param([string]$Path)
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($who in 'S-1-5-18', 'S-1-5-32-544') {  # SYSTEM, Administrators
        $sid = New-Object Security.Principal.SecurityIdentifier $who
        $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
            $sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

if ($Uninstall) {
    foreach ($task in $tasks) {
        if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName $task
            Unregister-ScheduledTask -TaskName $task -Confirm:$false
        }
    }
    if (Test-Distro) {
        # This checkout's home_runner.py, which knows each owner, in place of
        # whatever version the distro has; the config stays as it is.
        Copy-Source
        Invoke-Distro @('install', '-m', '0644', '/opt/home-runner/src/home_runner.py', $tool)
        Invoke-Distro @('/usr/bin/python3', '-I', $tool, 'stop')
        foreach ($owner in Get-OwnerState) { Invoke-WithSetupToken 'remove' $owner.Name }
    }
    Remove-Item -LiteralPath $dataDir -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host @"
Runners removed, variables deleted, tasks removed.
To delete the distro: wsl --unregister $Distro
"@
    return
}

if (-not $Repos) {
    $saved = Join-Path $dataDir 'config.json'
    if (Test-Path -LiteralPath $saved) {
        $Repos = @((Get-Content -LiteralPath $saved -Raw | ConvertFrom-Json).repos)
    }
    if (-not $Repos) {
        throw 'Name the repositories to run CI for: -Repos owner/name, owner/other'
    }
}

# Every WSL distro shares one network stack. Docker Desktop's WSL engine runs a
# dockerd of its own in it, which this one's can disagree with.
$names = (& $wsl --list --quiet) -replace "`0", '' | ForEach-Object { $_.Trim() }
if ($names -contains 'docker-desktop') {
    Write-Warning "Docker Desktop's WSL engine is installed. Its Docker and this distro's share WSL's network; if either's containers lose their network, quit Docker Desktop (README.md)."
}

if ($Org -and -not ($Repos | Where-Object { $_.Split('/')[0] -eq $Org })) {
    Write-Warning "None of -Repos is in $Org, so its pool would serve nothing here. Name its repositories as $Org/<name>."
}

# 1. The distro. Needs a recent WSL: run `wsl --update` if --name is not known.
if (-not (Test-Distro)) {
    & $wsl --install "Ubuntu-$Ubuntu" --name $Distro --no-launch
    if ($LASTEXITCODE -ne 0) { throw "wsl --install exited $LASTEXITCODE" }
}

# 2. Provision it with this checkout's files, then restart it so that its
#    wsl.conf (no Windows drives, no Windows programs) takes effect.
Copy-Source
$provision = @('bash', '/opt/home-runner/src/provision.sh', '--label', $Label,
    '--repos', ($Repos -join ' '), '--machine', $Machine)
if ($RunnersPerRepo -gt 0) { $provision += @('--per-repo', "$RunnersPerRepo") }
if ($Org) { $provision += @('--org', $Org) }
if ($Pool -gt 0) { $provision += @('--pool', "$Pool") }
if ($Cpus -gt 0) { $provision += @('--cpus', [string]$Cpus) }
if ($Memory) { $provision += @('--memory', $Memory) }
Invoke-Distro $provision
& $wsl --terminate $Distro

# 3. Windows' side: release.ps1 and what it reads, for SYSTEM and Administrators
#    only: the repositories, and this PC's runners' names, so that it hands a
#    repository back only when no other machine's runners serve it.
$tokenDir = Join-Path $dataDir 'tokens'
New-Item -ItemType Directory -Force -Path $tokenDir | Out-Null
Protect-Folder $dataDir
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'release.ps1') -Destination $release -Force
$ownNames = & $wsl -d $Distro -u root --exec /usr/bin/python3 -I $tool names
if ($LASTEXITCODE -ne 0) { throw "names exited $LASTEXITCODE" }
@{
    repos = $Repos; org = $Org; label = $Label; names = @($ownNames)
    variable = 'CI_RUNNER'; fallback = 'ubuntu-latest'
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $dataDir 'config.json') -Encoding UTF8
$owners = @(Get-OwnerState)

# 4. Each owner's running token: in the distro, where only root reads it, and
#    in ProgramData for release.ps1. There, what keeps it is the folder's
#    permissions: LocalMachine encryption lets any program on this PC decrypt
#    it, and only stops a copy of the file being read on another machine.
#    token.bin is where the one token was kept before tokens were per owner,
#    always a personal account's; release.ps1 still reads it.
$legacy = Join-Path $dataDir 'token.bin'
foreach ($owner in $owners) {
    $sealedPath = Join-Path $tokenDir "$($owner.Name).bin"
    $onWindows = (Test-Path -LiteralPath $sealedPath) -or
        ($owner.Name -ne $Org -and (Test-Path -LiteralPath $legacy))
    if (-not $NewToken -and $owner.Saved -and $onWindows) { continue }
    Write-TokenHelp $owner.Name 'Running'
    $plain = Read-Token "Running token for $($owner.Name)"
    try {
        $plain | & $wsl -d $Distro -u root --exec /usr/bin/python3 -I $tool set-token $owner.Name
        if ($LASTEXITCODE -ne 0) { throw "set-token $($owner.Name) exited $LASTEXITCODE" }
        Add-Type -AssemblyName System.Security
        $sealed = [Security.Cryptography.ProtectedData]::Protect(
            [Text.Encoding]::UTF8.GetBytes($plain), $null, 'LocalMachine')
        [IO.File]::WriteAllBytes($sealedPath, $sealed)
    } finally {
        Remove-Variable plain -ErrorAction SilentlyContinue
    }
}

# 5. The runners: only an owner with some not registered yet needs a setup
#    token.
foreach ($owner in $owners) {
    if ($owner.Pending -gt 0) {
        Write-Host "$($owner.Name): $($owner.Pending) runner(s) to register or remove."
        Invoke-WithSetupToken 'setup' $owner.Name
    }
}

# 6. The tasks. A distro belongs to a user, so the two that use it run as
#    you: at boot, without your password stored (S4U), so before anyone logs
#    on; with -StartAt Logon, in your session once you log on.
$asYou = if ($StartAt -eq 'Boot') {
    New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U
} else {
    New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive
}
$start = if ($StartAt -eq 'Boot') {
    New-ScheduledTaskTrigger -AtStartup
} else {
    New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
}
$shuttingDown = New-EventTrigger 'User32' 1074  # shutdown or restart started

$serving = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'home-runner' -Force -Settings $serving -Principal $asYou `
    -Action (New-DistroAction 'serve') `
    -Trigger @($start, (New-EventTrigger 'Microsoft-Windows-Power-Troubleshooter' 1)) |  # woke
    Out-Null

$brief = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 2) `
    -MultipleInstances Parallel -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'home-runner-stop' -Force -Settings $brief -Principal $asYou `
    -Action (New-DistroAction 'stop') `
    -Trigger @($shuttingDown, (New-EventTrigger 'Microsoft-Windows-Kernel-Power' 42)) |  # sleeping
    Out-Null

$powershell = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
$releaseAction = New-ScheduledTaskAction -Execute $powershell `
    -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$release`""
Register-ScheduledTask -TaskName 'home-runner-release' -Force -Settings $brief `
    -Principal (New-ScheduledTaskPrincipal -UserId 'S-1-5-18' -LogonType ServiceAccount -RunLevel Highest) `
    -Action $releaseAction -Trigger $shuttingDown | Out-Null

Start-ScheduledTask -TaskName 'home-runner'
Start-Sleep -Seconds 45
Invoke-Distro @('/usr/bin/python3', '-I', $tool, 'status')
