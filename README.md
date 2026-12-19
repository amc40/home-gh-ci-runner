# Home runner

Run your private repositories' GitHub Actions CI on a Windows PC (or another
home machine) while it is on, and on GitHub's runners while it is off. You
name the repositories when you install it (`-Repos owner/name, ...`).

The PC runs it in a WSL distro kept for CI alone, with each runner in a
Docker container of its own, behind a firewall that keeps jobs off your home
network. Nothing else needs to be running.

Runners can be registered two ways, and one machine can do both at once:

- **Per repository**, for a repository on a personal account, where GitHub
  only lets a runner serve one repository. Each repository keeps one running
  and more start while its jobs wait; see [Sharing the PC between
  repositories](#sharing-the-pc-between-repositories).
- **One organisation pool**, for repositories in a GitHub organisation: the
  runners are registered once, with the organisation, and every private
  repository in it shares them. See [Organisation pool](#organisation-pool).

Only private repositories belong here. GitHub's runners are free for a public
repository, and a runner here would run code from anyone's fork's pull
request; `setup` and `set-token` refuse a public repository.

## How jobs choose where to run

A job that can run on the PC says:

```yaml
runs-on: ${{ vars.CI_RUNNER || 'ubuntu-latest' }}
```

`CI_RUNNER` is a repository variable, and `home_runner.py serve` sets it:

- While GitHub sees any runner labelled `home-pc` online for that repository
  (its own runners, or for a repository in the organisation, the
  organisation's pool), it is set to `home-pc`. That runner can be this PC's
  or [another machine's](#more-than-one-machine).
- Otherwise it is set to `ubuntu-latest`.

It stays a repository variable in the organisation too: on GitHub Free, an
organisation's variables are not visible to its private repositories
("Organization-level secrets and variables are not accessible by private
repositories for GitHub Free", [Store information in
variables](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-variables)).
A repository variable also wins over an organisation variable of the same
name, so an organisation-level `CI_RUNNER` would change nothing; don't make
one.

`serve` checks every 25 seconds. Windows starts and stops it:

| What | When | Does |
|---|---|---|
| `home-runner` task | The PC starts, before anyone logs on, or it wakes from sleep | `serve`: starts the runners |
| `home-runner-stop` task | Sleep, or shutdown starting | `stop`, in the distro: sets every `CI_RUNNER` to `ubuntu-latest`, unless another machine's runners serve it, then ends `serve` |
| `home-runner-release` task | Shutdown starting | `release.ps1`, as SYSTEM: the same from Windows, without the distro |

The task starts at boot without your password being stored: it runs as you,
with no logon session (S4U), because a WSL distro belongs to a user. To start
at logon instead, run `install.ps1 -StartAt Logon`.

A graceful shutdown sets the variables back twice, once from the distro and
once from Windows, each taking a second or two. Windows does not wait for
either, so both can be cut short; then jobs wait for the PC, as below.

If the variable is unset or empty, jobs run on GitHub. So does a repository
whose runner is not registered.

### When the PC goes away without warning

A power cut, a crash or a dropped connection gives `stop` no chance to run.
`CI_RUNNER` then still says `home-pc`, and new jobs wait in the queue.

Nothing is lost:

- GitHub keeps a queued job for 24 hours.
- When `serve` starts again, the PC's runner takes the job.

A job that was running on the PC when it went fails. Re-run it.

To hand a repository back to GitHub while the PC is off, set `CI_RUNNER` to
`ubuntu-latest` under Settings → Secrets and variables → Actions → Variables,
then re-run the waiting jobs. Going to sleep is the same case if Windows
sleeps before the `home-runner-stop` task finishes. Waking starts `serve`
again, and the PC takes the waiting jobs.

## Which jobs stay on GitHub

These jobs keep `runs-on: ubuntu-latest`:

- **Jobs that read a repository or environment secret**: deploys, signing,
  publishing, and any token for another repository.

  A runner's container lasts until the PC restarts, so anything an earlier
  job leaves behind runs alongside later jobs until then. Keeping secrets off it means a bad dependency in one
  pull request cannot collect them. The automatic `GITHUB_TOKEN` expires when
  its job ends, so jobs that only use that can still run on the PC.
- **Jobs that need Docker**: service containers and devcontainer builds.
  A job that can run containers can escape its own, so runners' containers
  get no Docker.

## Setup

You need:

- Windows 10 22H2 or 11, with WSL up to date (`wsl --update`).
- A checkout of this repository on Windows.
- Fine-grained personal access tokens. When the installer needs one, it
  opens GitHub's form already filled in: name, owner, expiry (a year for a
  running token, a day for a setup token) and permissions. GitHub cannot take
  the repositories from a URL, so choose *Only select repositories* and tick
  the ones it lists. `home_runner.py token-url <owner> running|setup`
  prints the same link. A fine-grained
  token has one resource owner, so each owner (your account, and the
  organisation if you use one) has tokens of its own, each with access to
  only that owner's repositories here. For your account's repositories:
  - **Setup token:** Administration *Read and write*, Variables *Read and
    write*. It registers the runners and is never saved, so give it a short
    expiry. The installer asks for one only when there are runners to
    register, or ones registered before to remove (or, with `-Uninstall`,
    to remove them all).
  - **Running token:** Administration *Read-only*, Variables *Read and
    write*, and Actions *Read-only*. It is saved, and can only see whether
    the runners are online, see which jobs are waiting for them, and set
    `CI_RUNNER`. Actions is needed only to start more than a repository's
    one runner for waiting jobs: a token without it is saved all the same,
    with a warning, and each repository then runs its one runner here. (A
    repository with only one runner here is not checked for it.)

  For the organisation's, see [Organisation pool](#organisation-pool). The
  installer says what each token needs as it asks for it.

  You can edit a token's repositories and permissions later without its
  value changing; only its expiry is fixed. A running token made before
  runners were started for waiting jobs lacks Actions *Read-only*: add it on
  GitHub, and `serve` picks it up within half an hour (until then each
  repository keeps its one runner, and the log says why once), or run
  `install.ps1 -NewToken` to paste it again and have it checked now.

In PowerShell **as Administrator**, from the checkout, run:

```powershell
.\install.ps1
```

It does the following:

1. Creates the `ci-runner` distro, Ubuntu 26.04: the release GitHub's
   `ubuntu-latest` runs, so a job behaves the same in either place
   (`-Ubuntu` picks another).
2. Runs `provision.sh` in the distro. That installs Docker and nftables from
   Ubuntu's archive. The image runners' containers start from (`Dockerfile`)
   has only the basics (git, curl, make, jq, compilers, zip, python3, sudo);
   jobs install anything else they need, as they would on a bare machine.
   `serve` rebuilds the image on the latest Ubuntu each time it starts.
   Jobs run in `/home/runner/work`, as on GitHub's runners, inside the
   container: a cache saved there restores to the same place here, and each
   start of the runners begins with a clean workspace.
3. Asks for each owner's running token, then, for each owner with runners
   to register, its setup token.
4. Registers, for each repository, as many runners as can run beside the
   other repositories' one each (and the organisation's pool, with
   `-Org`), named after the PC
   (`-Machine`, its computer name: `desk-1`, `desk-2`) and labelled
   `home-pc` and the machine's name, so a workflow's parallel jobs run side
   by side. `-RunnersPerRepo` sets another number. Only some of them run at
   a time: see [Sharing the PC between
   repositories](#sharing-the-pc-between-repositories).
   Runners registered before runners were named after the machine keep
   their names (`home-pc-1`).
5. Saves the running tokens for `release.ps1` too, in
   `C:\ProgramData\home-runner\tokens`, a folder only SYSTEM and
   Administrators can open. That folder's permissions are what protect them:
   they are encrypted for this machine, which only stops a copied file being
   read elsewhere.
6. Adds the three scheduled tasks and starts serving.

Running it again after pulling changes updates the distro in place.

To replace the running token, run `.\install.ps1 -NewToken`.

When GitHub moves `ubuntu-latest` to a new Ubuntu, rebuild the distro:
`.\install.ps1 -Uninstall`, `wsl --unregister ci-runner`, then
`.\install.ps1 -Ubuntu <new version>`.

To undo it all, run `.\install.ps1 -Uninstall`. That unregisters the
runners, deletes the variables and removes the tasks; it asks for each
owner's setup token.

## How many runners, and how big

`serve` sizes itself from the machine each time it starts: from the CPUs it
may use and its memory (`/proc/meminfo`; in WSL, that is WSL's share of the
PC, not the whole PC). Each job is counted as:

- **2 CPUs** (`-Cpus`), and
- **3 GB of memory** (`-Memory`, as `4g` or `512m`).

It keeps 2 GB back for the OS and Docker, and runs as many runners at once
as fit both: `min(CPUs ÷ 2, (memory − 2 GB) ÷ 3 GB)`, at least one. These are
limits, not reservations: an idle runner uses little.

Memory is a hard limit on each job's container, with no swap past it: a job
that needs more fails as soon as it goes over, rather than swapping until it
times out. CPU is shared by weight instead: a job alone may use the whole
machine, and busy jobs split it evenly. A job still sees every CPU (`nproc`),
as a hard CPU cap would not change that either, so a tool that starts a
worker per CPU should also go by the memory it has (`/sys/fs/cgroup/memory.max`).

That is the most that can run at once: the ceiling, which decides how many
runners are registered. How many do run is a budget below it that you can
change at any time (see [Resizing](#resizing)). `status` says how many are
registered, the budget, and the most that run at once.

WSL gets half the PC's memory unless `%UserProfile%\.wslconfig` says
otherwise. On a 6-core, 12-thread PC with 32 GB, that is 16 GB, so four
runners at once. Give WSL a high ceiling once, and move the budget instead:

```ini
[wsl2]
memory=28GB
```

then `wsl --shutdown` and start the `home-runner` task again. With 28 GB
(WSL reports a little less) and 12 threads, memory has room for eight
runners ((28 − 2) ÷ 3) and the CPUs for six (12 ÷ 2), so six. WSL takes memory from Windows
only as jobs use it, though it is slow to give it back; `autoMemoryReclaim`
in `.wslconfig`'s `[experimental]` section makes it quicker (not tried
here). Browser jobs take 1 to 2 GB each, so 3 GB leaves room.

## Resizing

The budget caps how much of the ceiling the runners use, and `serve` takes
a new one in within a round (25 seconds), with no reinstall and no job cut
off. From the checkout, as the Windows user who ran `install.ps1` (it
needs no Administrator, as it only writes the budget in the distro):

```powershell
.\resize.ps1 -Memory 12GB -Cpus 6   # all the runners together
.\resize.ps1 -Max                   # the whole ceiling again
.\resize.ps1 -Pause                 # take no new jobs here
.\resize.ps1 -Resume                # take jobs again
.\resize.ps1                        # the ceiling, the budget, what runs
```

In the distro the same is `home_runner.py resize` with `--memory 12g`,
`--cpus 6`, `--max`, `--pause`, `--resume` and `--status`. The budget is
kept in `/etc/home-runner/budget.json`, and running the installer again
keeps it. Run the installer once after pulling this change, so that the
distro has the `resize` command.

- **How many run.** A budget is sized like the machine: as many runners as
  fit its CPUs and its memory past the 2 GB kept back, at least one, at most
  the ceiling's. With the 28 GB ceiling above: `-Memory 8GB` runs 2 (the
  PC in use), `-Memory 14GB` 4, `-Cpus 4` 2, `-Max` 6 (the PC idle). A
  budget above the ceiling is cut down to it, and `resize` says so.
- **Growing** starts more runners as jobs queue, as before; no token is
  needed, as runners are registered for the ceiling.
- **Shrinking** never stops a runner with a job: a runner stops only once
  GitHub, asked just before, says it has none (one GitHub did not list that
  round stays). Runners over the budget drain: they stop counting for
  `CI_RUNNER`, and each stops as soon as it has no job, even with jobs
  waiting, if its repository keeps a runner within the budget to take
  them; if not, once none waits for it, so that none is left stranded. A
  job given to it in the second between that check and the stop is cut off,
  as in [Sharing the PC](#sharing-the-pc-between-repositories).
  If the budget has room for fewer runners than there are repositories,
  only the first repositories (in `-Repos` order) keep their one runner;
  the rest's `CI_RUNNER` goes to `ubuntu-latest`, unless another machine's
  runners serve them.
- **Pausing** is a budget of none. Within a round every repository's
  `CI_RUNNER` goes to `ubuntu-latest`, unless another machine's runners
  serve it; jobs running here, and ones already waiting for this PC, finish
  here, then every runner stops. `-Resume` starts them again.
- **Weekly keepalive over the budget.** A runner the budget leaves stopped
  still has to come online weekly, or GitHub removes it. When the budget is
  full, the keepalive may run one runner over it, only while nothing waits
  for its repository, until GitHub shows it online (usually under a
  minute). It does not count for `CI_RUNNER`, but a job queued in that
  moment can still be given to it, and then runs to the end: one job's
  share over the budget, for that job's length.

## Sharing the PC between repositories

On a personal account a runner serves one repository, so the PC's room is
shared by starting and stopping runners, not by sharing them. `serve`
decides which run:

- **One per repository runs all the time**, so a job starts on it at once.
  These count against the room. If there are more repositories than room,
  only as many as there is room for (in the order of `-Repos`) get one here;
  the rest get no runner on this PC, so their `CI_RUNNER` stays
  `ubuntu-latest` and their jobs run on GitHub's runners (or on another
  machine's, if one serves them). `serve` names them when it starts.
- **More start for waiting jobs.** Every 25 seconds `serve` asks GitHub
  which of each repository's jobs are queued for `home-pc`, and how many of
  its runners (on any machine) are online and idle. For jobs that no idle
  runner will take, it starts stopped runners, the repository whose job has
  waited longest first, while fewer than the most it can run at once are
  running (one still stopping counts). A job waits up to 25 seconds to be
  seen, then a few seconds more while its runner's container starts and
  the runner connects to GitHub.
- **Extra runners stop when idle.** A started runner stops once it has had
  no job for 5 minutes and its repository has had no job for `home-pc`
  queued or running for those 5 minutes (a running job can start more).
  Just before, `serve` reads the repository's jobs again, without the
  cached answer, and asks GitHub whether that runner has a job; either
  says no, or it stays. If the jobs cannot be read, it stays. A
  repository's one runner is never stopped. Stopping happens beside the
  polling, which never waits for it.
- **Each runner comes online at least weekly.** GitHub removes a runner that
  has been offline for 14 days. When there is room, `serve` starts, one at a
  time, any runner not seen online for a week, and stops it once GitHub
  shows it online and no job is queued (or after 5 minutes if it never comes
  online; it is tried again 6 hours later). When each runner was last seen
  online is kept in `/opt/home-runner/state.json`, which `serve` and the
  installer both add to. If GitHub has removed one anyway (the PC was off
  for a fortnight), `serve` stops it, logs which, and lets another take its
  place; run the installer again to register it.

**A job can still be cut off, rarely.** GitHub gives a waiting job to any
idle runner with its labels, and there is no way to tell one runner to take
no more jobs short of removing it, which the running token may not do. The
runner, on being stopped, cancels the job it has (the runner's own source:
its listener's shutdown cancels the running job; there is no drain). So if
GitHub hands a stopping runner a job in the second between `serve`'s last
check and the stop, that job is cancelled, and needs re-running from the
Actions tab. The checks above make that a matter of a job queued in that
second, after five quiet minutes.

**Only what can run is registered.** Each repository gets its one runner,
and as many more as fit beside every other repository's one: with room for
6 and four repositories, 3 each (`-RunnersPerRepo` asks for fewer). So
every registered runner can run, and come online often enough that GitHub
keeps it. Running the installer again unregisters runners registered
before that no longer fit (it asks for the setup token then).

The log has one line each time a runner starts or stops, with the
repository, the runner and why.

Each registered runner keeps a copy of the runner program (a few hundred
MB), so registering many takes disk space even while they are stopped.

### What it costs in GitHub requests

The running token may make 5,000 requests an hour. Each round, `serve` reads
each repository's runners and its latest 20 workflow runs (and the jobs of
any run not finished), and every third round its `CI_RUNNER`. It sends each
read with the `ETag` GitHub gave the last answer, and GitHub answers `304
Not Modified` to one that has not changed, which does not count against the
limit. With the four repositories idle for an hour, the tests count about 20
requests; were every 304 to count, about 1,350. Each stop adds a few, read
without the ETag. A repository with only its one runner here has nothing to
start, so its jobs are not read at all. Should fewer than 1,000 be left in
the hour, `serve` polls three times less often until they recover, and logs
both. GitHub answers 403 both for a permission the token lacks and for a
rate limit; `serve` takes one that says the limit (no requests left, or a
"secondary rate limit") as that, and waits as long as GitHub asks before
reading that owner's jobs again.

## Organisation pool

> **Not in use: it needs GitHub Team.** On transferring a private repository
> to an organisation on GitHub Free, GitHub warns that it will lose Code
> owners, wikis, most Insights, **Draft PRs**, multiple assignees and
> reviewers, and **branch and tag protection rules** unless the
> organisation is on Team (about $4 per user a month). This setup depends
> on draft pull requests and branch protection, so the repositories stay on
> the personal account, sharing the PC as in [Sharing the PC between
> repositories](#sharing-the-pc-between-repositories). The code for an
> organisation's pool stays, for an organisation on Team.

On a personal account, a runner serves one repository, so the PC's room is
shared by starting and stopping each repository's runners as jobs wait. In an organisation, runners registered with the
organisation go into its Default runner group, which every private
repository in the organisation can use: one pool for all of them. Runner
groups are on every plan, Free included, and by default only private
repositories may use a group's runners ([Managing access to self-hosted
runners](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access)).
Keep it that way.

### Moving to an organisation

1. **Create an organisation on Team** at
   https://github.com/organizations/plan (see the warning above).
2. **Hand the repositories back to GitHub's runners first**, with your
   account's setup token: `.\install.ps1 -Uninstall`. That
   unregisters the per-repository runners and deletes the variables, so
   nothing waits for a runner that no longer serves it. (Skipping this
   works too: the old runners stop being started, and GitHub removes a
   runner that has not connected for 14 days; or remove them under each
   repository's Settings → Actions → Runners.)
3. **Transfer each repository**: its Settings → General → Danger zone →
   Transfer, to the organisation. What moves with it: issues, pull
   requests, wiki, stars, watchers, webhooks, secrets, deploy keys and
   collaborators (you stay one); web and git URLs to the old name redirect,
   until a repository is created at the old name. Check afterwards:
   variables and environments (the docs don't say), GitHub Apps (install
   them, Renovate among them, on the organisation), container packages,
   GitHub Pages (not redirected), and tokens: a fine-grained token's owner
   is fixed, so one owned by your account no longer reaches a repository
   the organisation owns. [Transferring a
   repository](https://docs.github.com/en/repositories/creating-and-managing-repositories/transferring-a-repository);
   Check each repository for anything that names the old owner: workflow
   URLs, pinned dependencies, deploy configuration.
4. **Allow fine-grained tokens** in the organisation (Settings → Personal
   access tokens; on by default) and note whether it requires approval.
5. **Create the organisation's two tokens**, with the organisation as
   Resource owner and access to only its repositories here:
   - **Running token:** Organization permissions → *Self-hosted runners:
     Read-only*; Repository permissions → *Variables: Read and write*.
     It reads the pool's status and sets `CI_RUNNER`; nothing more.
   - **Setup token:** Organization permissions → *Self-hosted runners: Read
     and write*; Repository permissions → *Variables: Read and write*. It
     registers (or removes) the pool and is never saved.

   Neither has Administration. If the organisation requires approval,
   approve each under its Settings → Personal access tokens → Pending
   requests before pasting it.
6. **Run the installer** with the organisation, listing each repository by
   its new name (and any that stay on your account):

   ```powershell
   .\install.ps1 -Org my-org -Repos my-org/app, my-org/site, my-account/notes
   ```

7. **Check** `status`: each repository shows the pool, and `CI_RUNNER` says
   `home-pc` once the pool is online.

The endpoints each token needs, and the permission each needs, are from
[Permissions required for fine-grained personal access
tokens](https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens):
the organisation's runners (`GET /orgs/{org}/actions/runners`, and the
registration and remove tokens) take *Self-hosted runners*; a repository's
variable takes the repository's *Variables*; a repository's own runners take
its *Administration*.

### Security

The PC holds no token that can change a repository's settings, code or
administration: the organisation's running token reads the pool and sets one
variable, and the per-repository running token reads runners and sets one
variable. The setup tokens, which register runners, are never saved.

A pool's runner can take a job from any private repository in the
organisation, so keep only repositories you trust there, as you would on a
per-repository runner.

## More than one machine

Several machines can serve the same repositories: run the installer on each
(or, on Linux, see below), each with its own `-Machine` name, since runners'
names must be unique in the organisation or repository. Setup refuses a name
another machine has already registered there. They share the
`home-pc` label, and `CI_RUNNER` names that label, so a job runs on
whichever machine's runner is free.

`CI_RUNNER` stays `home-pc` while any machine's runner is online. Each
round, `serve` reads the variable before setting it, so a value another
machine (or a release that was cut short) left is put right within 30
seconds. When a
machine sleeps or shuts down, it sets a repository back to `ubuntu-latest`
only if no other machine's runner with the label is online for it; it
leaves its own runners out of that count. If two machines go at once, each
may see the other still online and leave `CI_RUNNER` as it was; jobs then
wait, as after a power cut, until a machine is back.

Each runner is also labelled with its machine's name, and GitHub adds its
architecture (`X64`, `ARM64`), so a workflow can ask for one machine.

### An arm64 machine (a Raspberry Pi)

The runner follows the machine's architecture, but workflows that say
`runs-on: ${{ vars.CI_RUNNER || 'ubuntu-latest' }}` expect x64, so an arm64
machine must not join the `home-pc` pool: `home_runner.py` refuses to. Give
it a label and variable of its own (`"label": "home-arm64"`,
`"variable": "CI_RUNNER_ARM64"` in its config.json), and have only the jobs
that can run on arm64 say `runs-on: ${{ vars.CI_RUNNER_ARM64 ||
'ubuntu-24.04-arm' }}`. Two machines routing the same repository must use
different variables, or each would set the other's.

### On a Linux machine

`serve` works on a Linux machine without WSL. Use one kept for CI: the
firewall and Docker's `userns-remap` are machine-wide, and `provision.sh`
refuses to overwrite a Docker `daemon.json` that is set up for something
else. As root, on Ubuntu, from a checkout's `runner/`:

```sh
./provision.sh --machine pi5 --org my-org --repos "my-org/app my-org/site"
printf %s "$RUNNING_TOKEN" | python3 -I /opt/home-runner/home_runner.py set-token my-org
printf %s "$SETUP_TOKEN" | python3 -I /opt/home-runner/home_runner.py setup my-org
systemctl enable --now home-runner
```

(Type the tokens in with `read -rs` rather than leaving them in the shell's
history.) `provision.sh` restarts Docker for `userns-remap` and installs
`home-runner.service`, which runs `serve`; stopping the service hands the
repositories back, as the Windows tasks do. Run `provision.sh` again after
pulling a change to `runner/`, then `systemctl restart home-runner`.

## Day to day

```powershell
wsl -d ci-runner -u root -- python3 -I /opt/home-runner/home_runner.py status
wsl -d ci-runner -u root -- tail -f /var/log/home-runner.log
```

`status` shows how many runners this machine runs, the budget and each job's
share, then, for each repository, where its jobs go, whether runners for it
are online (on any machine), and how many of this machine's are online and
have a job.

To free the PC without cutting jobs off, `.\resize.ps1 -Pause` (see
[Resizing](#resizing)).

To stop at once, cutting off any job running here, run:

```powershell
wsl -d ci-runner -u root -- python3 -I /opt/home-runner/home_runner.py stop
```

That sets the variables back first, then ends `serve`. To start again, run
`Start-ScheduledTask home-runner`.

Windows' side logs to `C:\ProgramData\home-runner\release.log`.

## What a job can do on the PC

Each runner, and every job it takes, runs in a Docker container of its own,
in the `ci-runner` distro. The container sees only that runner's directory.

**Root in the container, not outside it.** Jobs run as the container's root,
so `sudo apt-get install` works as it does on GitHub. Docker maps that root
to an unprivileged user outside the container (`userns-remap`, uid 100000 or
so), and gives it none of the capabilities that change networking or mount
things. Containers can't reach each other either.

**Windows is out of reach.** `provision.sh` turns off the distro's Windows
drive mounts and its ability to start Windows programs, and the containers
see neither anyway. A job cannot see `C:\` or run `cmd.exe`.

**The home network is out of reach.** Jobs reach the internet, but not your
router, NAS, printer, other PCs or Windows itself. Before any container
starts, `serve` loads an nftables table, `inet home_runner`, in the distro,
outside every container. It covers only traffic from the containers' bridge,
`hr0`:

- going out, IPv6 is refused, because a home device's IPv6 address can't be
  told apart from the internet's;
- going out, private, CGNAT (Tailscale), link-local, multicast and reserved
  IPv4 are refused, which covers the LAN and WSL's address for Windows;
- going out, the rest, the internet, is allowed;
- to the distro itself, only replies.

DNS still works: Docker answers it inside each container and asks the
resolver itself. If the table can't be loaded, `serve` starts no container,
and it loads the table again every 25 seconds in case something removed it.
Check it with `wsl -d ci-runner nft list table inet home_runner`.

No job can change the table: it lives outside the container, and the
container has no capability to change it. Getting past it means escaping the
container, which takes a Linux kernel bug. Two things outside it can change
it: root in any of your WSL distros, since they all share one network stack,
which is you; and Docker Desktop's WSL engine, if you run it, which keeps
its own Docker in that same network stack. If containers here lose their
network while Docker Desktop is running, quit Docker Desktop.

The image is built on Docker's default bridge, which the table doesn't
cover; only the `Dockerfile`'s own steps run there, never a job.

**Each container may use only a job's share of memory** (`docker run
--memory --memory-swap`), and an equal weight of CPU (`--cpu-shares`), so
one heavy job cannot starve the others or take the PC's memory.

**The running tokens stay out of jobs' reach.** In the distro they are in
`/etc/home-runner/tokens/`, one per owner, readable by root only (a token
saved before tokens were per owner stays at `/etc/home-runner/token`, and
still serves for your account). On Windows they are in
`C:\ProgramData\home-runner\tokens\`, in a folder only SYSTEM and
Administrators can open. Jobs can reach neither. Any program running as you
on Windows could still read the distro's copy (`wsl -u root`), which is why
those tokens can do so little.

## Not yet tested

Everything that runs in the distro is tested in this repository's CI.
The Docker side was checked end to end on Linux, with the settings
`provision.sh` writes: the image builds on Ubuntu 26.04; a container started
as `serve` starts one runs as root inside and uid 100000 outside, can't reach
192.168.x, 10.x, 100.64.x or the distro (it can with the table removed), can
reach the internet and resolve names, and has no capability to change
networking or mount; Ctrl+C reaches the runner inside, and stopping leaves no
container behind. Per-repository mode, with a fixed number of runners per
repository, has run real jobs on a Windows 11 PC. If the runners don't come
online, look at `/var/log/home-runner.log` and `docker logs` first.

Starting runners for waiting jobs has not been tried against GitHub: it
reads each job's `labels` as the labels in its `runs-on`, as GitHub's
documentation describes. Neither the organisation pool nor a second machine
has been tried against a real organisation: the calls are the documented endpoints, and the tests
check what is sent. The Linux-machine path (`provision.sh` outside WSL, the
systemd unit) has not been run on a real machine.

The Windows side has only been parsed and linted (PSScriptAnalyzer),
`resize.ps1` run under PowerShell 7 on Linux with `wsl.exe` faked (to check
the arguments it passes), and `release.ps1`'s decisions run under
PowerShell 7 with GitHub's answers faked, because the rest needs Windows. Three things depend on the Windows and WSL versions:

- **`wsl --install --name`** needs a recent WSL.
  - If your version rejects `--name`, create the distro yourself:
    `wsl --install Ubuntu-26.04`, then
    `wsl --export Ubuntu-26.04 ubuntu.tar`, then
    `wsl --import ci-runner C:\wsl\ci-runner ubuntu.tar`.
  - Then run `install.ps1` again.
- **WSL at boot, with no one logged on (S4U).** Recent WSL versions
  support it; older ones fail to start the distro.
  - Check after a restart, before logging on: open the repository's Actions
    settings on your phone, or look at `/var/log/home-runner.log` later.
  - If it did not start, use `install.ps1 -StartAt Logon`.
- **The tasks at shutdown and sleep.** Windows gives event-triggered tasks
  little time.
  - After a restart, check `release.log` and the distro's log for
    `CI_RUNNER=ubuntu-latest` lines.
