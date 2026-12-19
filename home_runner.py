"""Run CI on home machines while they are on, and on GitHub's runners while not.

Each workflow job that can run here says `runs-on: ${{ vars.CI_RUNNER ||
'ubuntu-latest' }}`. This keeps that repository variable pointing at the home
runners only while some are online, and back at GitHub's otherwise:

- `serve` starts this machine's runners and every 25 seconds sets each
  repository's variable to match: the shared label while GitHub sees any
  runner with that label online for it (this machine's or another's), the
  fallback when it sees none.
- `stop` sets every variable back to the fallback, unless another machine's
  runners are still online, then stops `serve`. Windows runs it as it shuts
  down or sleeps (install.ps1).
- When a machine dies without either (a power cut, a crash), the variable can
  still name the label, and jobs queue until a runner is back: GitHub keeps a
  queued job for 24 hours.

Runners are registered with a repository (one owned by a personal account)
or, for repositories in an organization, once with the organization, where
they form one pool that all its private repositories share. A repository's
own runners share the machine by turns: one each runs all the time, and
`serve` starts more while the repository's jobs wait and stops them when
idle (Scheduler). A fine-grained
token has one owner, so the config's owners (the organization, and each
personal account) each have a token of their own.

This runs as root, in a WSL distro kept for CI alone (provision.sh) or
on a Linux machine kept for it. Each runner, and so each job, runs in a Docker
container of its own, as the container's root, which Docker maps to an
unprivileged user outside it. An nftables table outside every container lets
the containers reach the internet but not the home network. How many run at
once, and with how much memory and CPU each, follows from the machine. Stdlib
only, for Ubuntu's python3; see README.md.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import hashlib
import io
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from email.message import Message
    from types import FrameType

API = "https://api.github.com"
ETC = Path("/etc/home-runner")
HOME = Path("/opt/home-runner")
LOG = Path("/var/log/home-runner.log")
PIDFILE = Path("/run/home-runner.pid")
MEMINFO = Path("/proc/meminfo")
DOCKER = "/usr/bin/docker"
DOCKERD = "/usr/bin/dockerd"
DOCKERD_LOG = Path("/var/log/dockerd.log")
IMAGE = "home-runner"
NETWORK = "home-runner"
# The network's bridge, named so the firewall can tell its traffic apart.
BRIDGE = "hr0"
SUBUID = Path("/etc/subuid")
# Where a runner sits in its container: under the job's home, as on GitHub's
# image (/home/runner/work), which some actions assume (gitleaks-action
# uploads its report only from under $HOME).
IN_CONTAINER = "/home/runner/actions-runner"
# Where jobs run: GitHub's own runners' path, inside the container and not on
# its volume. actions/cache stores a path outside the workspace relative to the
# workspace, so a cache saved on GitHub's runners (gitleaks, npm, uv) restores
# to the same place here only at the same depth; and each start begins clean.
WORK = "/home/runner/work"
DOCKER_WAIT_SECONDS = 60.0
STOP_GRACE_SECONDS = 30.0
STOP_WAIT_SECONDS = 20.0
# The label every x64 machine's runners share, which CI_RUNNER names.
LABEL = "home-pc"
# What one job gets, unless the config says otherwise, and what is kept back
# for the OS and dockerd. A job takes at most this; it is not set aside.
JOB_CPUS = 2.0
JOB_MEMORY_MIB = 3 * 1024
CPU_SHARES = 1024  # docker's default weight: every runner the same
RESERVE_MIB = 2 * 1024
MIN_JOB_MEMORY_MIB = 1024
# The runner's own name for each machine architecture this supports.
ARCHES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
PAGE = 100
# The answers GitHub keeps an ETag of, the oldest dropped first.
ETAG_CACHE = 512
# How often serve looks for queued jobs and runners' state; once every
# ROUTE_EVERY rounds it also reads each CI_RUNNER, as well as whenever
# whether runners are online changes.
POLL_SECONDS = 25.0
ROUTE_EVERY = 3
# Below this many requests left in GitHub's hour, serve polls SLOW_FACTOR
# times less often.
LOW_REMAINING = 1000
SLOW_FACTOR = 3
# An extra runner stops after this long without a job; one started only so
# that GitHub keeps it is started again after KEEPALIVE_SECONDS offline (GitHub
# removes a runner offline for 14 days).
IDLE_SECONDS = 5 * 60.0
KEEPALIVE_SECONDS = 7 * 24 * 3600.0
# How long before a runner that did not come online is tried again.
KEEPALIVE_RETRY_SECONDS = 6 * 3600.0
# How far a runner's last-online time moves before serve writes it down.
SAVE_SECONDS = 3600.0
# How many recent workflow runs serve reads for queued jobs, and which of
# their states can still have jobs waiting for a runner.
RUNS_PAGE = 20
ACTIVE_RUNS = frozenset({"queued", "in_progress", "requested", "pending"})
_SUMMARY = "Run CI on home machines while they are on, and on GitHub's while not."
_NAME = r"[A-Za-z0-9][\w.-]*"
_REPO = re.compile(rf"{_NAME}/{_NAME}")
_OWNER = re.compile(_NAME)
_MEMORY = re.compile(r"(\d+)([mg])", re.IGNORECASE)


def log(message: str) -> None:
    """Print a line, and append it to LOG when that can be written."""
    line = f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} {message}"
    print(line, file=sys.stderr, flush=True)
    with contextlib.suppress(OSError), LOG.open("a") as file:
        file.write(line + "\n")


# --- the machine, and what it can run --------------------------------------


@dataclass(frozen=True)
class Host:
    """What this machine has: in WSL, the share of the PC that WSL gets."""

    cpus: int
    memory_mib: int
    arch: str

    @classmethod
    def read(
        cls,
        meminfo: Path = MEMINFO,
        cpus: Callable[[], int] = lambda: len(os.sched_getaffinity(0)),
        machine: Callable[[], str] = platform.machine,
    ) -> Host:
        """The CPUs this process may use, MemTotal, and the runner's arch name."""
        total = next(
            int(line.split()[1])
            for line in meminfo.read_text().splitlines()
            if line.startswith("MemTotal:")
        )
        name = machine().lower()
        return cls(cpus=cpus(), memory_mib=total // 1024, arch=ARCHES.get(name, name))


class Sizing(NamedTuple):
    """What each job's container may take, and how many this machine runs."""

    cpus: float
    memory_mib: int
    capacity: int


def size(host: Host, cpus: float | None, memory_mib: int | None) -> Sizing:
    """Each job's share, the config's or the default, and how many fit.

    As many jobs run at once as the machine has CPUs and memory, past a
    reserve, for each job's share; at least one. A share bigger than the
    machine is cut down to it.
    """
    usable = max(host.memory_mib - RESERVE_MIB, MIN_JOB_MEMORY_MIB)
    job_cpus = min(cpus or JOB_CPUS, float(host.cpus))
    job_memory = min(memory_mib or JOB_MEMORY_MIB, usable)
    capacity = min(int(host.cpus // job_cpus), usable // job_memory)
    return Sizing(job_cpus, job_memory, max(1, capacity))


@dataclass(frozen=True)
class Budget:
    """How much of the machine serve may use now: budget.json, set by resize.

    The machine's size (its ceiling) decides how many runners are
    registered; the budget, which can change while serve runs, how many of
    them run. None is the whole ceiling; paused runs none.
    """

    memory_mib: int | None = None
    cpus: float | None = None
    paused: bool = False

    def describe(self) -> str:
        """The budget in words."""
        parts = []
        if self.memory_mib is not None:
            parts.append(f"{self.memory_mib} MiB")
        if self.cpus is not None:
            parts.append(f"{self.cpus:g} CPUs")
        size = ", ".join(parts) or "the whole machine"
        return f"paused ({size} when resumed)" if self.paused else size

    def room(self, config: Config) -> int:
        """How many runners may run at once: as size works it out, within capacity.

        At least one unless paused, as with size; at most the ceiling's.
        """
        if self.paused:
            return 0
        fits = [config.capacity]
        if self.cpus is not None:
            fits.append(int(self.cpus // config.cpus))
        if self.memory_mib is not None:
            fits.append((self.memory_mib - RESERVE_MIB) // config.memory_mib)
        return max(1, min(fits))


def budget_path() -> Path:
    """Where resize writes the budget, and serve reads it."""
    return ETC / "budget.json"


def load_budget(path: Path) -> Budget:
    """The budget in path; the whole machine if there is none."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return Budget()
    data = json.loads(text)
    if not isinstance(data, dict):
        msg = f"{path}: must be a JSON object, not {type(data).__name__}"
        raise ValueError(msg)  # noqa: TRY004 - read as a bad value, as the rest
    memory = data.get("memory_mib")
    if memory is not None and (type(memory) is not int or memory < 1):
        msg = f"{path}: memory_mib must be a whole number of MiB, not {memory!r}"
        raise ValueError(msg)
    paused = data.get("paused", False)
    if type(paused) is not bool:
        msg = f"{path}: paused must be true or false, not {paused!r}"
        raise ValueError(msg)
    return Budget(memory, _cpus(data.get("cpus")), paused)


def save_budget(path: Path, budget: Budget) -> None:
    """Write the budget whole, so serve never reads half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, new = tempfile.mkstemp(dir=path.parent, prefix=".budget-")
    with os.fdopen(handle, "w") as file:
        json.dump(
            {
                "memory_mib": budget.memory_mib,
                "cpus": budget.cpus,
                "paused": budget.paused,
            },
            file,
            indent=2,
        )
    Path(new).replace(path)


def parse_memory(value: object) -> int | None:
    """A memory amount from the config, `4g` or `512m`, in MiB; None for none."""
    if value is None:
        return None
    match = _MEMORY.fullmatch(str(value))
    if not match or int(match[1]) == 0:
        msg = f"memory must be like 4g or 512m, not {value!r}"
        raise ValueError(msg)
    return int(match[1]) * (1024 if match[2].lower() == "g" else 1)


def _count(data: dict[str, Any], key: str, default: int | None) -> int | None:
    value = data.pop(key, default)
    if value is not None and (type(value) is not int or value < 1):
        msg = f"{key} must be a whole number of at least 1"
        raise ValueError(msg)
    return value


def _cpus(value: object) -> float | None:
    if value is None:
        return None
    if type(value) not in {int, float} or cast("float", value) <= 0:
        msg = f"cpus must be a number above 0, not {value!r}"
        raise ValueError(msg)
    return float(cast("float", value))


def owner_of(scope: str) -> str:
    """Who owns a repository (owner/name), or an organization itself."""
    return scope.split("/", maxsplit=1)[0]


@dataclass(frozen=True)
class Config:
    """What /etc/home-runner/config.json says, sized for this machine."""

    # Every repository whose CI_RUNNER this machine sets.
    repos: tuple[str, ...]
    # The organization whose repositories share one pool, if any; the
    # other repositories each get runners of their own.
    org: str | None = None
    label: str = LABEL
    # This machine's name: its runners' names start with it.
    machine: str = "home"
    fallback: str = "ubuntu-latest"
    variable: str = "CI_RUNNER"
    # Runners registered for each repository outside the organization: as
    # many as the machine runs at once, by default. One runs all the time;
    # the rest start when jobs queue (Scheduler).
    per_repo: int = 2
    # Runners registered with the organization.
    pool: int = 1
    # Each job's container's share, and how many run at once.
    cpus: float = JOB_CPUS
    memory_mib: int = JOB_MEMORY_MIB
    # Set from the machine by load; unlimited for a Config made by hand.
    capacity: int = 1000
    arch: str = "x64"

    @classmethod
    def load(cls, path: Path, host: Host | None = None) -> Config:
        """Read a config file, sized for host (this machine, by default)."""
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            msg = f"{path}: must be a JSON object, not {type(data).__name__}"
            raise ValueError(msg)  # noqa: TRY004 - read as a bad value, as the rest
        try:
            return cls._parse(data, host or Host.read())
        except (ValueError, KeyError, TypeError) as error:
            msg = f"{path}: {error}"
            raise ValueError(msg) from error

    @classmethod
    def _parse(cls, data: dict[str, Any], host: Host) -> Config:
        repos = tuple(data.pop("repos"))
        bad = [repo for repo in repos if not _REPO.fullmatch(str(repo))]
        if not repos or bad:
            msg = f"repos must be a list of owner/name, not {bad or 'empty'}"
            raise ValueError(msg)
        org = data.pop("org", None) or None
        machine = data.pop("machine", None) or socket.gethostname().split(".")[0]
        for name, value in (("org", org), ("machine", machine)):
            if value is not None and not _OWNER.fullmatch(str(value)):
                msg = f"{name} must be a name of letters, digits, . _ -, not {value!r}"
                raise ValueError(msg)
        if host.arch not in set(ARCHES.values()):
            msg = f"GitHub has no runner for this machine's architecture, {host.arch}"
            raise ValueError(msg)
        label = data.pop("label", LABEL)
        if host.arch != "x64" and label == LABEL:
            msg = (
                f"this machine is {host.arch}, and the {LABEL} label is the x64 "
                "machines' pool, which workflows expect x64 from: give it a label "
                "of its own (README.md)"
            )
            raise ValueError(msg)
        sizing = size(
            host, _cpus(data.pop("cpus", None)), parse_memory(data.pop("memory", None))
        )
        per_repo = _count(data, "per_repo", None)
        pool = _count(data, "pool", None)
        return cls(
            repos=repos,
            org=org,
            label=label,
            machine=machine,
            per_repo=per_repo or sizing.capacity,
            pool=pool or sizing.capacity,
            cpus=sizing.cpus,
            memory_mib=sizing.memory_mib,
            capacity=sizing.capacity,
            arch=host.arch,
            **data,
        )


def serving_scope(config: Config, repo: str) -> str:
    """Whose runners take a repository's jobs: its organization's pool, or its own."""
    return config.org if config.org and owner_of(repo) == config.org else repo


def scopes(config: Config) -> list[str]:
    """Where this machine registers runners: the organization, then each repo."""
    own = [repo for repo in config.repos if serving_scope(config, repo) == repo]
    return ([config.org] if config.org else []) + own


def owners(config: Config) -> list[str]:
    """Each owner that needs a token of its own, the organization first."""
    found = [owner_of(scope) for scope in [*scopes(config), *config.repos]]
    return list(dict.fromkeys(found))


class Response(NamedTuple):
    """A response's body, and its headers by lower-case name."""

    body: bytes
    headers: Mapping[str, str]


def _send(request: urllib.request.Request) -> Response:
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - always https://api.github.com or a release asset
        headers = {name.lower(): value for name, value in response.headers.items()}
        return Response(cast("bytes", response.read()), headers)


class GitHub:
    """The few REST calls this needs, authenticated with a fine-grained token.

    A GET is conditional: it sends the ETag of the last answer to the same
    path, and GitHub answers 304 if nothing changed, which costs nothing of
    the token's 5000 requests an hour. So polling an unchanged list is free.
    """

    def __init__(
        self, token: str, send: Callable[[urllib.request.Request], Response] = _send
    ) -> None:
        """Keep the token and the function that sends a request."""
        self._token = token
        self._send = send
        self._etags: dict[str, tuple[str, Any]] = {}
        # Requests that counted against the rate limit (not 304s), and what
        # GitHub last said is left of it.
        self.counted = 0
        self.remaining: int | None = None

    def call(
        self, method: str, path: str, body: object = None, *, fresh: bool = False
    ) -> Any:  # noqa: ANN401 - JSON
        """Send one request; return its JSON, or None for an empty response.

        A GET answered 304 returns what the last answer said: shared, so not
        to be changed. A fresh GET is sent without the ETag, so is answered
        in full, and counts.
        """
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "home-runner",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        cached = self._etags.get(path) if method == "GET" and not fresh else None
        if cached:
            headers["If-None-Match"] = cached[0]
        request = urllib.request.Request(  # noqa: S310 - the URL is API's
            API + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers=headers,
        )
        try:
            response = self._send(request)
        except urllib.error.HTTPError as error:
            if cached and error.code == HTTPStatus.NOT_MODIFIED:
                error.close()  # nothing to read; Python 3.14 warns if left open
                return cached[1]
            self.counted += 1
            self._note_remaining(error.headers)
            raise
        self.counted += 1
        self._note_remaining(response.headers)
        found = json.loads(response.body) if response.body else None
        etag = response.headers.get("etag")
        if method == "GET" and etag:
            self._etags.pop(path, None)
            self._etags[path] = (etag, found)
            if len(self._etags) > ETAG_CACHE:
                del self._etags[next(iter(self._etags))]
        return found

    def _note_remaining(self, headers: Mapping[str, str] | Message | None) -> None:
        value = headers.get("x-ratelimit-remaining") if headers else None
        if value is not None:
            with contextlib.suppress(ValueError):
                self.remaining = int(value)

    def download(self, url: str) -> bytes:
        """Fetch a public file, such as a release asset, without the token."""
        request = urllib.request.Request(url, headers={"User-Agent": "home-runner"})  # noqa: S310 - a URL from the API's answer
        return self._send(request).body


# Each owner's GitHub, with that owner's token.
Clients = dict[str, GitHub]


def rate_limited(error: urllib.error.HTTPError, now: float) -> float | None:
    """How many seconds GitHub asks to wait, if error is its rate limit; else None.

    GitHub answers 403 both for a permission the token lacks and for a rate
    limit: the limit says no requests remain, or, for a secondary limit,
    says so in its message. It may say when to try again.
    """
    if error.code not in {HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS}:
        return None
    headers: Mapping[str, str] | Message = error.headers or {}
    try:
        text = error.read().decode(errors="replace").lower()
    except (OSError, ValueError, AttributeError):
        text = ""
    limited = (
        error.code == HTTPStatus.TOO_MANY_REQUESTS
        or headers.get("x-ratelimit-remaining") == "0"
        or "rate limit" in text
    )
    if not limited:
        return None
    with contextlib.suppress(TypeError, ValueError):
        return max(float(headers.get("retry-after")), POLL_SECONDS)  # type: ignore[arg-type]
    with contextlib.suppress(TypeError, ValueError):
        return max(float(headers.get("x-ratelimit-reset")) - now, POLL_SECONDS)  # type: ignore[arg-type]
    return 60.0


def _not_found(error: urllib.error.HTTPError) -> bool:
    return error.code == HTTPStatus.NOT_FOUND


def set_variable(github: GitHub, repo: str, name: str, value: str) -> None:
    """Set a repository variable, creating it if it does not exist yet."""
    try:
        github.call(
            "PATCH",
            f"/repos/{repo}/actions/variables/{name}",
            {"name": name, "value": value},
        )
    except urllib.error.HTTPError as error:
        if not _not_found(error):
            raise
        github.call(
            "POST", f"/repos/{repo}/actions/variables", {"name": name, "value": value}
        )


def get_variable(github: GitHub, repo: str, name: str) -> str | None:
    """A repository variable's value, or None when it is not set."""
    try:
        found = github.call("GET", f"/repos/{repo}/actions/variables/{name}")
    except urllib.error.HTTPError as error:
        if not _not_found(error):
            raise
        return None
    return cast("str", found["value"])


def delete_variable(github: GitHub, repo: str, name: str) -> None:
    """Remove a repository variable; one already gone is fine."""
    try:
        github.call("DELETE", f"/repos/{repo}/actions/variables/{name}")
    except urllib.error.HTTPError as error:
        if not _not_found(error):
            raise


def scope_path(scope: str) -> str:
    """The API's path for a repository (owner/name) or an organization."""
    return f"/repos/{scope}" if "/" in scope else f"/orgs/{scope}"


def list_runners(github: GitHub, scope: str) -> list[dict[str, Any]]:
    """Every runner registered with a scope, every page read."""
    runners: list[dict[str, Any]] = []
    page = 1
    while True:
        found = github.call(
            "GET", f"{scope_path(scope)}/actions/runners?per_page={PAGE}&page={page}"
        )
        batch = found["runners"]
        runners += batch
        if len(batch) < PAGE:
            return runners
        page += 1


def labelled_status(
    runners: Sequence[dict[str, Any]], label: str, exclude: Collection[str] = ()
) -> str:
    """`online` if any runner with the label is, else `offline`, or `missing`.

    Runners named in exclude, this machine's when it is going away, do not
    count.
    """
    states = [
        runner["status"]
        for runner in runners
        if runner["name"] not in exclude
        and any(each["name"] == label for each in runner.get("labels", ()))
    ]
    if "online" in states:
        return "online"
    return "offline" if states else "missing"


def runner_status(
    github: GitHub, scope: str, label: str, exclude: Collection[str] = ()
) -> str:
    """A scope's labelled_status, as GitHub sees it now."""
    return labelled_status(list_runners(github, scope), label, exclude)


def runner_token(github: GitHub, scope: str, purpose: str) -> str:
    """A short-lived token to register (`registration`) or `remove` a runner."""
    found = github.call("POST", f"{scope_path(scope)}/actions/runners/{purpose}-token")
    return cast("str", found["token"])


def release(
    config: Config,
    clients: Mapping[str, GitHub],
    say: Callable[[str], None],
    exclude: Collection[str] = (),
) -> None:
    """Point every repository at the fallback, unless other machines serve it.

    Runners named in exclude, this machine's, do not count. A repository
    whose runners cannot be read is pointed at the fallback: its jobs then
    run on GitHub rather than wait. Carries on past any that fail.
    """
    others: dict[str, bool] = {}
    for repo in config.repos:
        scope = serving_scope(config, repo)
        if scope not in others:
            try:
                state = runner_status(
                    clients[owner_of(scope)], scope, config.label, exclude
                )
            except (OSError, ValueError) as error:
                say(f"{scope}: could not read the runners' status: {error}")
                state = "unknown"
            others[scope] = state == "online"
        if others[scope]:
            say(
                f"{repo}: {config.variable} stays {config.label}: "
                "other machines' runners are online"
            )
            continue
        try:
            set_variable(
                clients[owner_of(repo)], repo, config.variable, config.fallback
            )
        except (OSError, ValueError) as error:
            say(f"{repo}: could not set {config.variable}: {error}")
        else:
            say(f"{repo}: {config.variable}={config.fallback}")


class Slot(NamedTuple):
    """One of this machine's runners for a scope (repo or organization), from 1."""

    scope: str
    number: int


def runner_count(config: Config, scope: str) -> int:
    """How many runners this machine registers for a scope: only what can run.

    Each scope, in turn, gets one that runs all the time, while the machine
    has room for it; a scope past that gets none here, and its jobs go to
    GitHub's runners (or another machine's). The rest of the room is for
    extras, started as jobs queue: a scope registers as many as can run
    beside the other scopes' one each, so that every runner registered can
    run, and so come online often enough that GitHub keeps it.
    """
    own = scopes(config)
    if own.index(scope) >= config.capacity:
        return 0
    asked = config.pool if scope == config.org else config.per_repo
    return max(1, min(asked, config.capacity - len(own) + 1))


def slots(config: Config) -> list[Slot]:
    """Every runner this machine registers, scope by scope.

    Registered is not running: Scheduler keeps one per scope running and
    starts the rest as jobs queue.
    """
    return [
        Slot(scope, number)
        for scope in scopes(config)
        for number in range(1, runner_count(config, scope) + 1)
    ]


def leftover(config: Config) -> list[Slot]:
    """Runners registered before that this machine no longer runs: too many."""
    wanted = set(slots(config))
    found: list[Slot] = []
    for scope in scopes(config):
        prefix = f"{scope.replace('/', '--')}--"
        for directory in sorted((HOME / "runners").glob(f"{prefix}*")):
            number = directory.name.removeprefix(prefix)
            if not number.isdigit() or not (directory / ".runner").exists():
                continue
            slot = Slot(scope, int(number))
            if slot not in wanted:
                found.append(slot)
    return sorted(found)


def runner_name(config: Config, number: int) -> str:
    """A runner's name on GitHub: this machine's name, numbered."""
    return f"{config.machine}-{number}"


def runner_dir(slot: Slot) -> Path:
    """Where a runner lives."""
    return HOME / "runners" / f"{slot.scope.replace('/', '--')}--{slot.number}"


def container_name(slot: Slot) -> str:
    """The name of a runner's container."""
    return f"home-runner-{slot.scope.replace('/', '--')}--{slot.number}"


def _settings(directory: Path) -> dict[str, Any] | None:
    """A registered runner's .runner file, or None for one not registered."""
    path = directory / ".runner"
    if not path.exists():
        return None
    return cast("dict[str, Any]", json.loads(path.read_text(encoding="utf-8-sig")))


def registered_name(config: Config, slot: Slot) -> str:
    """The name a runner is registered under: its .runner file's, or the usual."""
    settings = _settings(runner_dir(slot)) or {}
    return cast("str", settings.get("agentName") or runner_name(config, slot.number))


def own_names(config: Config) -> set[str]:
    """This machine's runners' names, as registered or as they would be.

    Runners registered before names began with the machine's name keep the
    name they were given (home-pc-1), which their .runner file says.
    """
    names = {runner_name(config, slot.number) for slot in slots(config)}
    return names | {registered_name(config, slot) for slot in slots(config)}


def unregistered(config: Config) -> list[Slot]:
    """The runners not yet registered with GitHub, which setup would register."""
    return [
        slot for slot in slots(config) if not (runner_dir(slot) / ".runner").exists()
    ]


def registered(config: Config) -> list[Slot]:
    """The runners registered with GitHub, scope by scope."""
    missing = set(unregistered(config))
    return [slot for slot in slots(config) if slot not in missing]


def state_path() -> Path:
    """Where serve and setup note when each runner was last online."""
    return HOME / "state.json"


def load_seen(path: Path) -> dict[str, float]:
    """When each runner (by its directory's name) was last online, as GitHub saw."""
    try:
        data = json.loads(path.read_text())
        return {str(key): float(value) for key, value in data["last_online"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def save_seen(path: Path, seen: Mapping[str, float]) -> dict[str, float]:
    """Add seen to load_seen's file, the later time of each; return the whole.

    serve and setup both write it, maybe at once: a lock keeps one's write
    from dropping the other's, and the file is replaced whole, so a crash
    leaves the old one or the new.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        merged = load_seen(path)
        for key, value in seen.items():
            merged[key] = max(value, merged.get(key, value))
        handle, new = tempfile.mkstemp(dir=path.parent, prefix=".state-")
        with os.fdopen(handle, "w") as file:
            json.dump({"last_online": dict(sorted(merged.items()))}, file, indent=2)
        Path(new).replace(path)
    return merged


class Process(Protocol):
    """The part of subprocess.Popen that serve uses."""

    pid: int

    def poll(self) -> int | None:
        """The exit code, or None while it runs."""

    def wait(self, timeout: float | None = None) -> int:
        """Wait for it to exit."""


def _quiet(command: Sequence[str]) -> bool:
    """Run a command, hiding its output; whether it succeeded."""
    done = subprocess.run(  # noqa: S603 - fixed commands
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
    )
    return done.returncode == 0


def in_container(
    config: Config, directory: Path, command: Sequence[str], name: str
) -> list[str]:
    """The docker run that runs a command in a runner's container.

    The container sees only the runner's own directory. It is on the
    firewalled network, gets no capability beyond Docker's defaults, and its
    root is an unprivileged user outside it (userns-remap, provision.sh).

    Memory is a hard limit, a job's share, with no swap past it: a job that
    outgrows it fails at once rather than swapping until it times out. CPU
    is not: each container has the same weight, so a job alone may use the
    whole machine and busy ones split it evenly. A hard CPU cap would not
    change what a job sees (nproc, os.cpu_count), so tools that start one
    worker per CPU would start more than the cap could run.
    """
    return [
        DOCKER,
        "run",
        "--rm",
        "--init",
        "--name",
        name,
        "--network",
        NETWORK,
        "--memory",
        f"{config.memory_mib}m",
        "--memory-swap",
        f"{config.memory_mib}m",
        "--cpu-shares",
        str(CPU_SHARES),
        "--volume",
        f"{directory}:{IN_CONTAINER}",
        "--workdir",
        IN_CONTAINER,
        IMAGE,
        *command,
    ]


def start_runner(
    config: Config,
    slot: Slot,
    *,
    popen: Callable[..., Process] = subprocess.Popen,
    quiet: Callable[[Sequence[str]], bool] = _quiet,
) -> Process:
    """Start a runner in a fresh container, its docker run in a group of its own."""
    use_work_folder(runner_dir(slot))
    name = container_name(slot)
    quiet([DOCKER, "rm", "--force", name])  # one a crash left behind
    return popen(
        in_container(config, runner_dir(slot), ["./run.sh"], name),
        stdin=subprocess.DEVNULL,
        process_group=0,
    )


def use_work_folder(directory: Path) -> None:
    """Point a registered runner at WORK, and drop the folder it used before.

    A runner registered before WORK kept its jobs in _work on its volume.
    """
    data = _settings(directory)
    if data is None or data.get("workFolder") == WORK:
        return
    data["workFolder"] = WORK
    (directory / ".runner").write_text(json.dumps(data, indent=2), encoding="utf-8")
    shutil.rmtree(directory / "_work", ignore_errors=True)


def stop_runner(
    slot: Slot,
    process: Process,
    *,
    stop: Callable[[Process], None] | None = None,
    quiet: Callable[[Sequence[str]], bool] = _quiet,
) -> None:
    """Stop a runner, then its container, should docker run have left it."""
    (stop or stop_process)(process)
    quiet([DOCKER, "rm", "--force", container_name(slot)])


def stop_process(process: Process, grace: float = STOP_GRACE_SECONDS) -> None:
    """Interrupt a runner's process group, as Ctrl+C would; kill it if it lingers."""
    if process.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGINT)
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


# --- the firewall: jobs reach the internet, not the home network -------------

NFT = "/usr/sbin/nft"
# Private, shared (CGNAT, so Tailscale), link-local, multicast and reserved
# IPv4: everything on the home network, and the Windows host, which WSL puts
# on a private address. IPv6 is refused outright: a home network's devices
# can have global IPv6 addresses, which no range here could tell apart from
# the internet's, and everything these jobs fetch is reachable over IPv4.
BLOCKED_IPV4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
)


def firewall_rules(bridge: str = BRIDGE) -> str:
    """An nftables ruleset that keeps the runners' containers off the home network.

    It covers only traffic from the containers' bridge. Through the distro,
    to the outside: IPv6 and the blocked IPv4 ranges are refused, and the
    rest, the internet, is allowed. To the distro itself: replies only. DNS
    still works, because Docker answers it inside each container and asks the
    resolver itself. Containers run with no capability to change this, and a
    reject here stands whatever Docker's own tables accept. Loading it
    replaces any earlier copy.
    """
    blocked = ", ".join(BLOCKED_IPV4)
    return (
        "table inet home_runner\n"
        "delete table inet home_runner\n"
        "table inet home_runner {\n"
        "    chain forward {\n"
        "        type filter hook forward priority filter - 10; policy accept;\n"
        f'        iifname != "{bridge}" accept\n'
        "        meta nfproto ipv6 reject\n"
        f"        ip daddr {{ {blocked} }} reject\n"
        "    }\n"
        "    chain input {\n"
        "        type filter hook input priority filter - 10; policy accept;\n"
        f'        iifname != "{bridge}" accept\n'
        "        ct state established,related accept\n"
        "        reject\n"
        "    }\n"
        "}\n"
    )


def load_firewall() -> None:
    """Load the firewall, replacing the copy already loaded."""
    subprocess.run(  # noqa: S603 - a fixed command
        [NFT, "-f", "-"], input=firewall_rules(), text=True, check=True
    )


# --- Docker: the daemon, the network and the image -------------------------


def _output(command: Sequence[str]) -> str:
    """A command's output; CalledProcessError if it fails."""
    return subprocess.run(  # noqa: S603 - fixed commands
        command, capture_output=True, text=True, check=True
    ).stdout


def start_docker(
    *,
    quiet: Callable[[Sequence[str]], bool] = _quiet,
    popen: Callable[..., object] = subprocess.Popen,
    sleep: Callable[[float], None] = time.sleep,
    wait: float = DOCKER_WAIT_SECONDS,
) -> None:
    """Start dockerd unless it runs; the distro has no systemd to start it."""
    if quiet([DOCKER, "info"]):
        return
    with DOCKERD_LOG.open("a") as output:
        popen(
            [DOCKERD],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    for _ in range(int(wait)):
        sleep(1.0)
        if quiet([DOCKER, "info"]):
            return
    msg = f"dockerd did not start; see {DOCKERD_LOG}"
    raise SystemExit(msg)


def ensure_network(
    *,
    output: Callable[[Sequence[str]], str] = _output,
    run: Callable[..., None] | None = None,
) -> None:
    """Create the runners' network, or check the one there is the firewalled one."""
    run = run or _run
    template = (
        '{{index .Options "com.docker.network.bridge.name"}} '
        '{{index .Options "com.docker.network.bridge.enable_icc"}}'
    )
    try:
        found = output([DOCKER, "network", "inspect", "--format", template, NETWORK])
    except subprocess.CalledProcessError:
        run(
            [
                DOCKER,
                "network",
                "create",
                "--driver",
                "bridge",
                "--opt",
                f"com.docker.network.bridge.name={BRIDGE}",
                # Runners do not reach each other's containers either.
                "--opt",
                "com.docker.network.bridge.enable_icc=false",
                NETWORK,
            ]
        )
        return
    if found.split() != [BRIDGE, "false"]:
        msg = (
            f"the {NETWORK} Docker network is not the one this makes (bridge "
            f"{BRIDGE}, no traffic between containers): remove it with "
            f"`docker network rm {NETWORK}` and start again"
        )
        raise SystemExit(msg)


def build_image(
    *,
    run: Callable[..., None] | None = None,
    quiet: Callable[[Sequence[str]], bool] = _quiet,
    say: Callable[[str], None] = log,
) -> None:
    """Build the runners' image on the latest Ubuntu, or keep the last one."""
    run = run or _run
    try:
        # On Docker's default bridge, which the firewall does not cover: the
        # steps run are the Dockerfile's, not a job's.
        run([DOCKER, "build", "--pull", "--tag", IMAGE, str(HOME / "image")])
    except (OSError, subprocess.SubprocessError) as error:
        if not quiet([DOCKER, "image", "inspect", IMAGE]):
            msg = f"could not build the {IMAGE} image: {error}"
            raise SystemExit(msg) from error
        say(f"could not rebuild the {IMAGE} image, so the last one stays: {error}")


def container_root(subuid: Path = SUBUID) -> int:
    """The uid that a container's root is outside it (userns-remap's range)."""
    for line in subuid.read_text().splitlines():
        name, first, _count = line.split(":")
        if name == "dockremap":
            return int(first)
    msg = f"{subuid} has no dockremap range: is dockerd running with userns-remap?"
    raise SystemExit(msg)


def _chown_tree(path: Path, uid: int) -> None:
    os.lchown(path, uid, uid)
    for parent, dirs, files in os.walk(path):
        for name in dirs + files:
            os.lchown(Path(parent) / name, uid, uid)


def prepare(  # noqa: PLR0913 - each a seam the tests replace
    config: Config,
    *,
    firewall: Callable[[], None] = load_firewall,
    docker: Callable[[], None] = start_docker,
    network: Callable[[], None] = ensure_network,
    image: Callable[[], None] = build_image,
    root: Callable[[], int] = container_root,
    chown: Callable[[Path, int], None] = _chown_tree,
) -> None:
    """Everything a runner's container needs, firewall first, before any starts.

    The runners' directories go to the containers' root, which is who the
    runner (and its updates) write them as.
    """
    try:
        firewall()
    except (OSError, subprocess.SubprocessError) as error:
        msg = f"could not load the firewall, so no runner started: {error}"
        raise SystemExit(msg) from error
    docker()
    network()
    image()
    uid = root()
    for slot in slots(config):
        if runner_dir(slot).exists():
            chown(runner_dir(slot), uid)


class Stopping(Exception):  # noqa: N818 - a signal, not an error
    """Raised by a signal handler to end serve."""


def _raise_stopping(_signum: int, _frame: FrameType | None) -> None:
    raise Stopping


_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def _set_signals(handler: Any) -> None:  # noqa: ANN401 - a handler or SIG_IGN
    for number in _SIGNALS:
        signal.signal(number, handler)


def _scan(
    config: Config, clients: Mapping[str, GitHub], say: Callable[[str], None]
) -> dict[str, list[dict[str, Any]]]:
    """Each scope's runners, as GitHub lists them.

    A scope whose runners cannot be read is left out, so its repositories'
    variables, and its runners, stay as they are this round.
    """
    found: dict[str, list[dict[str, Any]]] = {}
    for scope in scopes(config):
        try:
            found[scope] = list_runners(clients[owner_of(scope)], scope)
        except (OSError, ValueError) as error:
            say(f"{scope}: could not read the runners' status: {error}")
    return found


def _route(
    config: Config,
    clients: Mapping[str, GitHub],
    repo: str,
    online: bool,  # noqa: FBT001 - the scope's state
    say: Callable[[str], None],
) -> bool:
    """Point a repository's variable at the label while runners serve it.

    Reads the variable first rather than trusting what this machine set last:
    other machines, and this one's release.ps1, set it too. Whether it is
    now as it should be.
    """
    value = config.label if online else config.fallback
    github = clients[owner_of(repo)]
    try:
        if get_variable(github, repo, config.variable) == value:
            return True
        set_variable(github, repo, config.variable, value)
    except (OSError, ValueError) as error:
        say(f"{repo}: could not set {config.variable}: {error}")
        return False
    say(f"{repo}: {config.variable}={value}")
    return True


class Jobs(NamedTuple):
    """A repository's jobs for a label: when each queued one was, and the rest.

    running counts each not done and not queued: running, or about to be.
    """

    queued: list[str]
    running: int


def queued_jobs(github: GitHub, repo: str, label: str, *, fresh: bool = False) -> Jobs:
    """A repository's jobs for runners with label that wait, or run.

    Reads the recent workflow runs, then the jobs of each that is not done:
    a run that has started can still have jobs waiting. Both are
    conditional requests, free while nothing has changed, unless fresh.
    """
    runs = github.call(
        "GET", f"/repos/{repo}/actions/runs?per_page={RUNS_PAGE}", fresh=fresh
    )
    queued: list[str] = []
    running = 0
    for run in runs["workflow_runs"]:
        if run["status"] not in ACTIVE_RUNS:
            continue
        jobs = github.call(
            "GET",
            f"/repos/{repo}/actions/runs/{run['id']}/jobs?per_page={PAGE}",
            fresh=fresh,
        )
        for job in jobs["jobs"]:
            if label not in job.get("labels", ()):
                continue
            if job["status"] == "queued":
                queued.append(job["created_at"])
            elif job["status"] != "completed":
                running += 1
    return Jobs(queued, running)


# Why a runner of this machine's is running.
WARM = "warm"  # one per scope, all the time, so that CI_RUNNER names the label
DEMAND = "demand"  # started for queued jobs; stops once idle IDLE_SECONDS
KEEPALIVE = "keepalive"  # started so GitHub keeps it; stops once it is online


@dataclass
class Running:
    """A runner of this machine's that serve has started."""

    process: Process
    purpose: str
    # When it last had a job, or was started.
    idle_since: float
    online: bool = False
    # Over the budget: stops once it has no job and none waits for it.
    draining: bool = False


class Joinable(Protocol):
    """The part of threading.Thread that Scheduler uses."""

    def is_alive(self) -> bool:
        """Whether it is still running."""

    def join(self, timeout: float | None = None) -> None:
        """Wait for it to end."""


def in_thread(work: Callable[[], None]) -> Joinable:
    """Run work in a thread of its own, so that the caller need not wait."""
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return thread


class Scheduler:
    """Which of this machine's registered runners run, round by round.

    One runner per scope (each repository, or the organization) runs all the
    time, for as many scopes as the machine has room for (runner_count): it
    costs little idle, and while it is online CI_RUNNER names the label.
    When jobs wait for the label, it starts more of the scope's runners,
    oldest queued job's scope first, while the machine has room. One stops
    once it, and its scope, have had no job for IDLE_SECONDS, never while it
    has one. A runner that has not been online for KEEPALIVE_SECONDS is
    started until GitHub sees it, so that GitHub does not remove it.

    How many run at once is the budget's room (Budget.room), read again
    from budget.json whenever it changes: within it, the first scopes keep
    their one runner up; runners over it drain, each stopping once it has no
    job and none waits for its scope, and no longer count for CI_RUNNER, so
    no new job comes to them. Only a keepalive may go over it, by one.

    A runner is stopped in a thread of its own (spawn), as stopping can take
    STOP_GRACE_SECONDS, so that a round never waits for one.
    """

    def __init__(  # noqa: PLR0913 - each a seam the tests replace
        self,
        config: Config,
        clients: Mapping[str, GitHub],
        *,
        start: Callable[[Slot], Process],
        stop: Callable[[Slot, Process], None],
        say: Callable[[str], None],
        clock: Callable[[], float] = time.time,
        state: Path | None = None,
        spawn: Callable[[Callable[[], None]], Joinable] = in_thread,
        budget: Path | None = None,
    ) -> None:
        """Nothing runs until begin."""
        self.config = config
        self.clients = clients
        self._start = start
        self._stop = stop
        self._spawn = spawn
        self.say = say
        self.clock = clock
        self.state = state or state_path()
        self.budget_file = budget or budget_path()
        self.budget = Budget()
        self.limit = config.capacity
        self._budget_mark: tuple[int, int, int] | None = None
        self.running: dict[Slot, Running] = {}
        self.stopping: dict[Slot, Joinable] = {}
        self.seen = load_seen(self.state)
        self._saved = dict(self.seen)
        self._routed: dict[str, bool] = {}
        # Per repository: the round its token was refused its runs, and the
        # last failure said.
        self._denied: dict[str, int] = {}
        self._failed: dict[str, str] = {}
        # Per owner: until when GitHub's rate limit asks to wait.
        self._paused: dict[str, float] = {}
        # Per scope: when it last had a job for the label queued or running.
        self._active: dict[str, float] = {}
        self._tried: dict[Slot, float] = {}
        self._slow = False
        self.rounds = 0

    # --- starting and stopping ---------------------------------------------

    def _run(self, slot: Slot, purpose: str, reason: str | None = None) -> None:
        if reason:
            self.say(
                f"{slot.scope}: starting runner {slot.number} "
                f"({registered_name(self.config, slot)}): {reason}"
            )
        self.running[slot] = Running(self._start(slot), purpose, self.clock())

    def _halt(self, slot: Slot, reason: str | None = None) -> None:
        if reason:
            self.say(
                f"{slot.scope}: stopping runner {slot.number} "
                f"({registered_name(self.config, slot)}): {reason}"
            )
        process = self.running.pop(slot).process
        self.stopping[slot] = self._spawn(lambda: self._stop(slot, process))

    def _stopped(self, scope: str) -> list[Slot]:
        return [
            slot
            for slot in registered(self.config)
            if slot.scope == scope
            and slot not in self.running
            and slot not in self.stopping
        ]

    def _room(self) -> int:
        """How many more may start: one still stopping takes room until it has."""
        return self.limit - len(self.running) - len(self.stopping)

    def _allowed(self) -> list[str]:
        """The scopes whose one runner the budget has room for, in turn."""
        have = {slot.scope for slot in registered(self.config)}
        own = [scope for scope in scopes(self.config) if scope in have]
        return own[: self.limit]

    def _read_budget(self) -> None:
        """Take in budget.json if it changed since it was last read; say so.

        Looks at the file's size, time and inode only, unless they changed.
        A budget that cannot be read is said, and the last one kept.
        """
        try:
            stat = self.budget_file.stat()
            mark: tuple[int, int, int] | None = (
                stat.st_mtime_ns,
                stat.st_size,
                stat.st_ino,
            )
        except FileNotFoundError:
            mark = None
        if mark == self._budget_mark:
            return
        self._budget_mark = mark
        try:
            budget = load_budget(self.budget_file)
        except (OSError, ValueError) as error:
            self.say(f"could not read the budget, so keeping the last: {error}")
            return
        old, limit = self.limit, budget.room(self.config)
        if budget != self.budget:
            self.say(
                f"budget: {self.budget.describe()} -> {budget.describe()}: room "
                f"for {limit} of this machine's {self.config.capacity} runner(s) "
                f"at once (was {old})"
            )
        self.budget, self.limit = budget, limit

    def begin(self) -> None:
        """Start each scope's one runner that always runs."""
        self._read_budget()
        config = self.config
        own = scopes(config)
        none = [scope for scope in own if not runner_count(config, scope)]
        if none:
            self.say(
                f"{config.machine}: room for {config.capacity} runner(s) at once, "
                f"fewer than the {len(own)} scopes, so none here for "
                f"{', '.join(none)}: their jobs go to GitHub's runners "
                f"({config.variable}={config.fallback}) unless another machine's "
                "runners serve them. Give the machine more memory, or serve fewer "
                "repositories here."
            )
        self.say(
            f"{config.machine}: one runner up for each of {len(self._allowed())} "
            f"scope(s), up to {self.limit} at once, each up to "
            f"{config.memory_mib} MiB, counted as {config.cpus:g} CPUs"
        )
        self._keep_warm()

    def _keep_warm(self) -> None:
        """Start a scope's first stopped runner if none of its runs all the time.

        Only for the scopes the budget has room for, and only into room.
        """
        for scope in self._allowed():
            warm = [
                s
                for s, r in self.running.items()
                if s.scope == scope and r.purpose == WARM
            ]
            stopped = self._stopped(scope)
            if not warm and stopped and self._room() > 0:
                self._run(stopped[0], WARM)

    def end(self) -> None:
        """Stop every runner this machine started, and wait until each has."""
        for slot in list(self.running):
            self._halt(slot)
        for thread in self.stopping.values():
            thread.join()
        self.stopping.clear()

    # --- a round -------------------------------------------------------------

    def tick(self) -> None:
        """One round: what GitHub lists decides what runs, and where jobs go."""
        self.rounds += 1
        now = self.clock()
        self._read_budget()
        self._reap()
        self._restart()
        found = _scan(self.config, self.clients, self.say)
        self._forget(found)
        mine = self._observe(found, now)
        self._fit(mine)
        self._keep_warm()
        self._route(found)
        demand = self._demand(now)
        self._scale_down(mine, demand, now)
        self._scale_up(found, demand)
        self._keepalive(now, demand)
        self._save()

    def _fit(self, mine: Mapping[Slot, Mapping[str, Any]]) -> None:
        """Mark the runners over the budget to drain: idle ones first.

        A scope the budget has no room for drains its one; then, while more
        run than the budget allows, runners started for jobs drain, those
        without a job first. A keepalive is not counted: it may go over.
        """
        allowed = set(self._allowed())
        for slot, entry in self.running.items():
            entry.draining = entry.purpose == WARM and slot.scope not in allowed
        counted = [
            (slot, entry)
            for slot, entry in self.running.items()
            if entry.purpose != KEEPALIVE and not entry.draining
        ]
        extras = sorted(
            ((slot, entry) for slot, entry in counted if entry.purpose == DEMAND),
            key=lambda pair: bool((mine.get(pair[0]) or {}).get("busy")),
        )
        for _slot, entry in extras[: max(0, len(counted) - self.limit)]:
            entry.draining = True

    def _reap(self) -> None:
        for slot, thread in list(self.stopping.items()):
            if not thread.is_alive():
                del self.stopping[slot]

    def _restart(self) -> None:
        for slot, entry in list(self.running.items()):
            if entry.process.poll() is None:
                continue
            if entry.purpose == WARM and slot.scope in self._allowed():
                self.say(f"{slot.scope}: runner {slot.number} exited; restarting it")
                entry.process = self._start(slot)
            else:
                self.say(f"{slot.scope}: runner {slot.number} exited")
                del self.running[slot]

    def _forget(self, found: Mapping[str, list[dict[str, Any]]]) -> None:
        """Stop, and mark for setup, each runner GitHub no longer lists."""
        for slot in registered(self.config):
            if slot.scope not in found:
                continue
            name = registered_name(self.config, slot)
            if name in {runner["name"] for runner in found[slot.scope]}:
                continue
            self.say(
                f"{slot.scope}: runner {slot.number} ({name}) is no longer "
                "registered with GitHub, which removes a runner offline for 14 "
                "days; run install.ps1 (or home_runner.py setup "
                f"{owner_of(slot.scope)}) to register it again"
            )
            if slot in self.running:
                self._halt(slot)
            (runner_dir(slot) / ".runner").unlink(missing_ok=True)

    def _observe(
        self, found: Mapping[str, list[dict[str, Any]]], now: float
    ) -> dict[Slot, dict[str, Any]]:
        """This machine's runners as GitHub lists them; note online and busy ones."""
        mine: dict[Slot, dict[str, Any]] = {}
        for slot in registered(self.config):
            name = registered_name(self.config, slot)
            for runner in found.get(slot.scope, ()):
                if runner["name"] == name:
                    mine[slot] = runner
        for slot, runner in mine.items():
            if runner["status"] != "online":
                continue
            self.seen[runner_dir(slot).name] = now
            entry = self.running.get(slot)
            if entry:
                entry.online = True
                if runner.get("busy"):
                    entry.idle_since = now
        return mine

    def _route(self, found: Mapping[str, list[dict[str, Any]]]) -> None:
        """Set each CI_RUNNER when its runners' state changes, and once a minute.

        Of this machine's runners, only those it keeps up count: not one
        draining, stopping or stopped (which GitHub may show online for a
        moment yet), nor a keepalive, up only for GitHub to see. No new job
        should come to those.
        """
        serving = {
            slot
            for slot, entry in self.running.items()
            if not entry.draining and entry.purpose != KEEPALIVE
        }
        for repo in self.config.repos:
            scope = serving_scope(self.config, repo)
            if scope not in found:
                continue
            going = {
                registered_name(self.config, slot)
                for slot in registered(self.config)
                if slot.scope == scope and slot not in serving
            }
            status = labelled_status(found[scope], self.config.label, going)
            online = status == "online"
            if self._routed.get(repo) == online and self.rounds % ROUTE_EVERY:
                continue
            if _route(self.config, self.clients, repo, online, self.say):
                self._routed[repo] = online

    # --- jobs ----------------------------------------------------------------

    def _demand(self, now: float, scope: str | None = None) -> dict[str, Jobs]:
        """Each scope's jobs for the label, for scopes with runners to start.

        A scope with only its one runner here, up within the budget, has
        nothing to start or drain, so its jobs are not read. A scope with a
        repository that could not be read is left out: not known this round.
        Given a scope, reads that one's afresh, not trusting an unchanged
        answer's ETag.
        """
        read: dict[str, Jobs] = {}
        unknown: set[str] = set()
        allowed = set(self._allowed())
        for repo in self.config.repos:
            serving = serving_scope(self.config, repo)
            count = runner_count(self.config, serving)
            if scope not in {None, serving} or not count:
                continue
            if count == 1 and serving in allowed:
                continue
            jobs = self._read_jobs(repo, now, fresh=scope is not None)
            if jobs is None:
                unknown.add(serving)
                continue
            had = read.get(serving, Jobs([], 0))
            read[serving] = Jobs(
                sorted([*had.queued, *jobs.queued]), had.running + jobs.running
            )
        for each in unknown:
            read.pop(each, None)
        for each, jobs in read.items():
            if jobs.queued or jobs.running:
                self._active[each] = now
        return read

    def _read_jobs(self, repo: str, now: float, *, fresh: bool) -> Jobs | None:
        """A repository's jobs, or None if they cannot be read now.

        One whose token may not read its runs is said once, and tried again
        every so often. While GitHub's rate limit asks its owner's token to
        wait, none of the owner's is read. Another failure is said once
        until it changes or a read succeeds.
        """
        owner = owner_of(repo)
        if now < self._paused.get(owner, now):
            return None
        denied = self._denied.get(repo)
        if denied is not None and self.rounds - denied < ROUTE_EVERY * 20:
            return None
        try:
            jobs = queued_jobs(
                self.clients[owner], repo, self.config.label, fresh=fresh
            )
        except urllib.error.HTTPError as error:
            wait = rate_limited(error, now)
            if wait is not None:
                self._paused[owner] = now + wait
                self._fail(repo, f"GitHub's rate limit; waiting {wait:.0f}s")
            elif error.code == HTTPStatus.FORBIDDEN:
                if denied is None:
                    self.say(
                        f"{repo}: the running token cannot read its workflow runs, "
                        "so only one runner runs for it: give the token the "
                        "repository permission Actions (Read-only)"
                    )
                self._denied[repo] = self.rounds
            else:
                self._fail(repo, error)
            return None
        except (OSError, ValueError, KeyError) as error:
            self._fail(repo, error)
            return None
        self._denied.pop(repo, None)
        self._failed.pop(repo, None)
        return jobs

    def _fail(self, repo: str, error: object) -> None:
        line = f"{repo}: could not read queued jobs: {error}"
        if self._failed.get(repo) != line:
            self.say(line)
        self._failed[repo] = line

    def _busy_now(self, slot: Slot, runner: Mapping[str, Any]) -> bool:
        """Whether GitHub says the runner has a job now; yes if it cannot say."""
        github = self.clients[owner_of(slot.scope)]
        try:
            found = github.call(
                "GET",
                f"{scope_path(slot.scope)}/actions/runners/{runner['id']}",
                fresh=True,
            )
        except (OSError, ValueError):
            return True
        return bool(found["busy"])

    # --- scaling ---------------------------------------------------------------

    def _scale_down(
        self,
        mine: Mapping[Slot, Mapping[str, Any]],
        demand: Mapping[str, Jobs],
        now: float,
    ) -> None:
        """Stop each extra runner that is done: never one with a job.

        GitHub can hand an idle runner a job at any moment, and stopping a
        runner cancels its job, so one started for jobs stops only once its
        scope has had none queued or running for IDLE_SECONDS, read afresh
        just before. One over the budget stops as soon as it has no job,
        queued jobs or not, if its scope keeps a runner within the budget to
        take them; if not (paused, or the scope has no room), only once none
        waits for it, so that none is stranded. Whatever the reason, a runner
        stops only once GitHub, asked just before, says it has no job: one
        that GitHub did not list this round, or that cannot be asked, stays.
        """
        for slot, entry in list(self.running.items()):
            runner = mine.get(slot)
            if runner is None or runner.get("busy"):
                continue
            reason = self._done(slot, entry, demand.get(slot.scope), now)
            if reason is None:
                continue
            if self._busy_now(slot, runner):
                entry.idle_since = now
                continue
            self._halt(slot, reason)

    def _kept(self, scope: str) -> bool:
        """Whether the scope has a runner here within the budget, to take its jobs."""
        return any(
            slot.scope == scope and not entry.draining and entry.purpose != KEEPALIVE
            for slot, entry in self.running.items()
        )

    def _done(
        self, slot: Slot, entry: Running, jobs: Jobs | None, now: float
    ) -> str | None:
        """Why a runner with no job may stop now, or None if it may not."""
        idle = now - entry.idle_since >= IDLE_SECONDS
        if entry.draining or entry.purpose == KEEPALIVE:
            reason = None
            if entry.draining:
                reason = "paused" if self.budget.paused else "over the budget"
            elif entry.online:
                reason = "GitHub has seen it, so keeps it registered"
            elif idle:
                reason = "it did not come online"
            if reason is None:
                return None
            if entry.draining and self._kept(slot.scope):
                return reason
            waits = jobs is not None and (
                bool(jobs.queued) or not self._quiet(slot.scope, now, running=False)
            )
            return None if waits else reason
        quiet = now - self._active.get(slot.scope, 0.0) >= IDLE_SECONDS
        if entry.purpose == WARM or jobs is None or not idle or not quiet:
            return None
        if not self._quiet(slot.scope, now, running=True):
            return None
        return f"no job for {IDLE_SECONDS / 60:g} minutes"

    def _quiet(self, scope: str, now: float, *, running: bool) -> bool:
        """Whether, read afresh, the scope has no job queued (or running)."""
        jobs = self._demand(now, scope).get(scope)
        return jobs is not None and not jobs.queued and not (running and jobs.running)

    def _scale_up(
        self,
        found: Mapping[str, list[dict[str, Any]]],
        demand: Mapping[str, Jobs],
    ) -> None:
        """Start stopped runners for queued jobs, the oldest job's scope first."""
        room = self._room()
        waiting = {scope: jobs.queued for scope, jobs in demand.items() if jobs.queued}
        for scope in sorted(waiting, key=lambda scope: waiting[scope][0]):
            idle = sum(
                1
                for runner in found.get(scope, ())
                if runner["status"] == "online"
                and not runner.get("busy")
                and any(
                    each["name"] == self.config.label
                    for each in runner.get("labels", ())
                )
            )
            starting = sum(
                1
                for slot, entry in self.running.items()
                if slot.scope == scope and not entry.online
            )
            need = len(waiting[scope]) - idle - starting
            for slot in self._stopped(scope)[: max(0, min(need, room))]:
                self._run(slot, DEMAND, f"{len(waiting[scope])} job(s) queued")
                room -= 1

    def _keepalive(self, now: float, demand: Mapping[str, Jobs]) -> None:
        """Start the runner longest offline, if a week or more.

        Into room if there is some; if the budget is just full, one over it,
        for a scope with nothing queued, so that runners the budget leaves
        stopped are kept too. It stops once GitHub shows it online.
        """
        if any(entry.purpose == KEEPALIVE for entry in self.running.values()):
            return
        room = self._room()
        if room < 0:
            return
        due = [
            slot
            for scope in scopes(self.config)
            if room > 0 or (scope in demand and not demand[scope].queued)
            for slot in self._stopped(scope)
            if now - self.seen.get(runner_dir(slot).name, 0.0) >= KEEPALIVE_SECONDS
            and now - self._tried.get(slot, -KEEPALIVE_RETRY_SECONDS)
            >= KEEPALIVE_RETRY_SECONDS
        ]
        if due:
            slot = min(due, key=lambda slot: self.seen.get(runner_dir(slot).name, 0.0))
            self._tried[slot] = now
            self._run(
                slot, KEEPALIVE, "offline a week or more; GitHub removes one at 14 days"
            )

    def _save(self) -> None:
        """Note when each runner was last online, when that moved by an hour.

        Takes in what setup wrote meanwhile, and writes it back with this.
        """
        for key, value in load_seen(self.state).items():
            if value > self.seen.get(key, value - 1):
                self.seen[key] = self._saved[key] = value
        moved = any(
            value - self._saved.get(key, -KEEPALIVE_SECONDS) >= SAVE_SECONDS
            for key, value in self.seen.items()
        )
        if moved:
            self.seen = save_seen(self.state, self.seen)
            self._saved = dict(self.seen)

    def interval(self) -> float:
        """How long until the next round: longer when the hour's requests run low."""
        low = any(
            github.remaining is not None and github.remaining < LOW_REMAINING
            for github in self.clients.values()
        )
        if low != self._slow:
            self._slow = low
            self.say(
                "few GitHub requests left this hour: polling less often"
                if low
                else "GitHub requests recovered: polling as usual"
            )
        return POLL_SECONDS * (SLOW_FACTOR if low else 1)


def serve(  # noqa: PLR0913 - each a seam the tests replace
    config: Config,
    clients: Mapping[str, GitHub],
    start: Callable[[Slot], Process],
    *,
    sleep: Callable[[float], None] = time.sleep,
    say: Callable[[str], None] = log,
    set_signals: Callable[[Any], None] = _set_signals,
    prepare: Callable[[], None] = lambda: None,
    guard: Callable[[], None] = lambda: None,
    stop: Callable[[Slot, Process], None] = lambda _slot, process: stop_process(
        process
    ),
    clock: Callable[[], float] = time.time,
) -> None:
    """Run this machine's runners until a signal, then hand jobs back.

    prepare (the firewall, then Docker) runs before any runner starts, and
    ends serve if it fails. guard loads the firewall again each round, in
    case something has removed it. Scheduler decides which runners run.
    """
    prepare()
    scheduler = Scheduler(config, clients, start=start, stop=stop, say=say, clock=clock)
    scheduler.begin()
    set_signals(_raise_stopping)
    try:
        while True:
            try:
                guard()
            except (OSError, subprocess.SubprocessError) as error:
                say(f"could not reload the firewall: {error}")
            scheduler.tick()
            sleep(scheduler.interval())
    except Stopping:
        say("stopping")
    finally:
        set_signals(signal.SIG_IGN)
        release(config, clients, say, own_names(config))
        scheduler.end()


def _alive(pid: int, kill: Callable[[int, int], None]) -> bool:
    try:
        kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def stop(  # noqa: PLR0913 - each a seam the tests replace
    config: Config,
    clients: Mapping[str, GitHub],
    *,
    pidfile: Path = PIDFILE,
    kill: Callable[[int, int], None] = os.kill,
    sleep: Callable[[float], None] = time.sleep,
    say: Callable[[str], None] = log,
) -> None:
    """Hand every repository back to GitHub first, then end serve."""
    release(config, clients, say, own_names(config))
    try:
        pid = int(pidfile.read_text())
    except (OSError, ValueError):
        return
    if not _alive(pid, kill):
        return
    kill(pid, signal.SIGTERM)
    waited = 0.0
    while _alive(pid, kill):
        if waited >= STOP_WAIT_SECONDS:
            say(f"serve (pid {pid}) is still running after {waited:.0f}s")
            return
        sleep(0.5)
        waited += 0.5


def status(
    config: Config,
    clients: Mapping[str, GitHub],
    say: Callable[[str], None],
    budget: Budget | None = None,
) -> None:
    """Say what this machine runs, and where each repository's jobs go.

    For each repository, also how many of this machine's runners for it
    GitHub shows online, and how many of those have a job.
    """
    budget = budget or Budget()
    say(
        f"{config.machine} ({config.arch}): {len(registered(config))} of "
        f"{len(slots(config))} runner(s) registered; one per scope runs all the "
        f"time, more as jobs queue, up to {budget.room(config)} at once (the "
        f"budget: {budget.describe()}; the machine has room for "
        f"{config.capacity}), each up to {config.memory_mib} MiB, counted as "
        f"{config.cpus:g} CPUs"
    )
    for repo in config.repos:
        scope = serving_scope(config, repo)
        value = get_variable(clients[owner_of(repo)], repo, config.variable)
        listed = list_runners(clients[owner_of(scope)], scope)
        runners = labelled_status(listed, config.label)
        own = {
            registered_name(config, slot)
            for slot in slots(config)
            if slot.scope == scope
        }
        online = [r for r in listed if r["name"] in own and r["status"] == "online"]
        busy = sum(1 for runner in online if runner.get("busy"))
        where = f" ({scope}'s pool)" if scope != repo else ""
        say(
            f"{repo}: {config.variable}={value or '(unset)'}, runners {runners}"
            f"{where}; here {len(online)} online, {busy} with a job"
        )


def describe_ceiling(config: Config, host: Host, budget: Budget) -> str:
    """The machine's size, the budget, and how many runners each has room for."""
    return (
        f"ceiling: {host.cpus} CPUs, {host.memory_mib} MiB, room for "
        f"{config.capacity} runner(s) at once; budget: {budget.describe()}, room "
        f"for {budget.room(config)}"
    )


def _within[T: (int, float)](
    asked: T | None, ceiling: int, unit: str, say: Callable[[str], None]
) -> T | None:
    """asked, or None (the whole machine) for as much as the ceiling or more."""
    if asked is None or asked < ceiling:
        return asked
    if asked > ceiling:
        say(f"{asked:g} {unit} is more than this machine's {ceiling}: using all of it")
    return None


def resize(  # noqa: PLR0913 - each what resize may be told
    config: Config,
    host: Host,
    *,
    memory: str | None = None,
    cpus: float | None = None,
    whole: bool = False,
    paused: bool | None = None,
    path: Path | None = None,
    say: Callable[[str], None] = print,
) -> Budget:
    """Set how much of this machine the runners may use; serve takes it in.

    A budget past the machine's ceiling is cut down to it, and said. Only
    what is given changes; whole sets the budget back to the whole machine.
    It is always written, so that what serve reads is what this says, even
    if the file was unreadable.
    """
    path = path or budget_path()
    unreadable = False
    try:
        budget = load_budget(path)
    except ValueError as error:
        say(f"the budget is unreadable, so starting from the whole machine: {error}")
        budget, unreadable = Budget(), True
    memory_mib, cpu_count = (None, None) if whole else (budget.memory_mib, budget.cpus)
    if memory is not None:
        memory_mib = _within(parse_memory(memory), host.memory_mib, "MiB", say)
    if cpus is not None:
        cpu_count = _within(_cpus(cpus), host.cpus, "CPUs", say)
    new = Budget(memory_mib, cpu_count, budget.paused if paused is None else paused)
    save_budget(path, new)
    say(describe_ceiling(config, host, new))
    if new.paused:
        say(
            "paused: no new job comes here; jobs running here, and ones already "
            "waiting for a runner here, finish, then every runner here stops"
        )
    elif new != budget or unreadable:
        say("serve takes it in within half a minute")
    return new


def _runner_release(github: GitHub, arch: str) -> tuple[str, bytes]:
    """The latest runner for linux and arch, checked against GitHub's digest."""
    # Public, so asked for without the token, which need not cover that repo.
    latest = json.loads(github.download(f"{API}/repos/actions/runner/releases/latest"))
    version = latest["tag_name"].removeprefix("v")
    name = f"actions-runner-linux-{arch}-{version}.tar.gz"
    asset = next(asset for asset in latest["assets"] if asset["name"] == name)
    data = github.download(asset["browser_download_url"])
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    if digest != asset.get("digest"):
        msg = f"{name}: digest {digest} is not the {asset.get('digest')} GitHub gives"
        raise ValueError(msg)
    return version, data


def _run(command: Sequence[str], **options: Any) -> None:  # noqa: ANN401 - Popen's
    subprocess.run(command, check=True, **options)  # noqa: S603 - fixed commands


def setup(  # noqa: PLR0913 - each a seam the tests replace
    config: Config,
    github: GitHub,
    owner: str,
    *,
    run: Callable[..., None] = _run,
    say: Callable[[str], None] = log,
    ready: Callable[[Config], None] = prepare,
    root: Callable[[], int] = container_root,
    chown: Callable[[Path, int], None] = _chown_tree,
    clock: Callable[[], float] = time.time,
) -> None:
    """Install and register, in its container, each of owner's runners not yet.

    Notes each as just online: GitHub counts the 14 days a runner may stay
    offline from its registration, so serve's keepalive counts from it too.
    Unregisters first each runner registered before that this machine no
    longer runs (leftover), which GitHub would otherwise remove in 14 days.
    """
    missing = [slot for slot in unregistered(config) if owner_of(slot.scope) == owner]
    extra = [slot for slot in leftover(config) if owner_of(slot.scope) == owner]
    if not missing and not extra:
        say(f"{owner}: every runner is registered")
        return
    taken: dict[str, set[str]] = {}
    for slot in missing:
        if slot.scope not in taken:
            listed = list_runners(github, slot.scope)
            taken[slot.scope] = {runner["name"] for runner in listed}
        name = runner_name(config, slot.number)
        if name in taken[slot.scope]:
            msg = (
                f"{slot.scope} already has a runner named {name}, which this "
                "machine did not register: give this machine a name of its own "
                "(install.ps1 -Machine <name>, or machine in config.json), or, if "
                "it is this machine's from before, remove it under Settings, "
                "Actions, Runners"
            )
            raise SystemExit(msg)
    ready(config)
    for slot in extra:
        _unregister(config, github, slot, run)
        say(
            f"{slot.scope}: runner {slot.number} removed: more than this machine "
            "can run"
        )
    if not missing:
        return
    version, data = _runner_release(github, config.arch)
    say(f"runner {version} ({config.arch})")
    for slot in missing:
        directory = runner_dir(slot)
        directory.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            archive.extractall(directory, filter="data")
        chown(directory, root())
        command = [
            "./config.sh",
            "--unattended",
            "--url",
            f"https://github.com/{slot.scope}",
            "--token",
            runner_token(github, slot.scope, "registration"),
            "--name",
            runner_name(config, slot.number),
            # The runner adds self-hosted, Linux and its arch (X64, ARM64).
            "--labels",
            f"{config.label},{config.machine}",
            "--work",
            WORK,
        ]
        run(in_container(config, directory, command, container_name(slot)))
        save_seen(state_path(), {directory.name: clock()})
        say(f"{slot.scope}: runner {slot.number} registered")


def remove(  # noqa: PLR0913 - each a seam the tests replace
    config: Config,
    github: GitHub,
    owner: str,
    *,
    run: Callable[..., None] = _run,
    say: Callable[[str], None] = log,
    ready: Callable[[Config], None] = prepare,
) -> None:
    """Unregister owner's runners and delete its variables: back to GitHub."""
    for repo in config.repos:
        if owner_of(repo) == owner:
            delete_variable(github, repo, config.variable)
            say(f"{repo}: {config.variable} deleted")
    mine = [
        slot
        for slot in [*slots(config), *leftover(config)]
        if owner_of(slot.scope) == owner
    ]
    if set(mine) - set(unregistered(config)):
        ready(config)
    for slot in mine:
        _unregister(config, github, slot, run)
        say(f"{slot.scope}: runner {slot.number} removed")


def _unregister(
    config: Config, github: GitHub, slot: Slot, run: Callable[..., None]
) -> None:
    """Unregister a runner, if registered, and delete its directory."""
    directory = runner_dir(slot)
    if (directory / ".runner").exists():
        token = runner_token(github, slot.scope, "remove")
        command = ["./config.sh", "remove", "--token", token]
        run(in_container(config, directory, command, container_name(slot)))
    shutil.rmtree(directory, ignore_errors=True)


_UNAUTHORIZED = (
    "GitHub refused the {which} token for {owner}: it was not pasted whole, or "
    "it has expired or been revoked. Paste it again (right-click pastes in a "
    "console)."
)
_ORG_ADVICE = {
    HTTPStatus.FORBIDDEN: (
        "The {which} token for {owner} cannot read the organization's "
        "self-hosted runners: give it the organization permission Self-hosted "
        "runners ({access}). The organization must allow fine-grained tokens, "
        "and an owner must approve the token if it asks for approval (the "
        "organization's Settings, Personal access tokens, Pending requests)."
    ),
    HTTPStatus.NOT_FOUND: (
        "The {which} token cannot see the organization {owner}: create it with "
        "{owner} as its Resource owner."
    ),
}
_REPO_RUNNERS_ADVICE = {
    HTTPStatus.FORBIDDEN: (
        "The {which} token cannot read {repo}'s runners: give it the "
        "Administration permission ({access})."
    ),
}
_VARIABLES_ADVICE = {
    HTTPStatus.FORBIDDEN: (
        "The {which} token cannot read {repo}'s variables: give it the "
        "repository permission Variables (Read and write)."
    ),
}
_ACTIONS_WARNING = (
    "Warning: the running token for {owner} cannot read {repo}'s workflow "
    "runs. It is saved all the same, and serve runs only {repo}'s one runner "
    "here, starting no more for queued jobs, until the token has the "
    "repository permission Actions (Read-only): edit the token on GitHub, "
    "which keeps its value."
)
_REPO_ADVICE = {
    HTTPStatus.NOT_FOUND: (
        "The {which} token cannot see {repo}: create it with {owner} as its "
        "Resource owner, and add {repo} under its Repository access."
    ),
}


def _check(
    github: GitHub, path: str, advice: Mapping[HTTPStatus, str], **words: str
) -> Any:  # noqa: ANN401 - JSON
    """GET path; stop, saying what to fix, if the token may not."""
    try:
        return github.call("GET", path)
    except urllib.error.HTTPError as error:
        found = {HTTPStatus.UNAUTHORIZED: _UNAUTHORIZED, **_REPO_ADVICE, **advice}
        text = found.get(HTTPStatus(error.code))
        if text is None:
            raise
        raise SystemExit(text.format(**words)) from error


def check_token(
    github: GitHub,
    config: Config,
    owner: str,
    which: str,
    *,
    refuse_public: bool = True,
) -> list[str]:
    """Stop, saying what to fix, unless the token covers what owner's runners need.

    Refuses a public repository too, unless told not to (to remove runners):
    GitHub's runners are free for one, and a runner here would run code from
    anyone's fork's pull request. Returns warnings: what the token lacks
    that serve can do without (reading runs, for a scope with runners to
    start as jobs queue).
    """
    warnings: list[str] = []
    words = {
        "which": which,
        "owner": owner,
        "access": "Read-only" if which == "running" else "Read and write",
    }
    if owner == config.org:
        _check(
            github,
            f"/orgs/{owner}/actions/runners?per_page=1",
            _ORG_ADVICE,
            **words,
            repo=owner,
        )
    for repo in config.repos:
        if owner_of(repo) != owner:
            continue
        found = _check(github, f"/repos/{repo}", {}, **words, repo=repo)
        if refuse_public and not found.get("private"):
            msg = (
                f"{repo} is public: leave its jobs on GitHub's runners, which are "
                "free for public repositories, and take it out of the list. A "
                "runner here would run code from anyone's fork's pull request."
            )
            raise SystemExit(msg)
        if serving_scope(config, repo) == repo:
            _check(
                github,
                f"/repos/{repo}/actions/runners?per_page=1",
                _REPO_RUNNERS_ADVICE,
                **words,
                repo=repo,
            )
        _check(
            github,
            f"/repos/{repo}/actions/variables?per_page=1",
            _VARIABLES_ADVICE,
            **words,
            repo=repo,
        )
        if which == "running" and runner_count(config, serving_scope(config, repo)) > 1:
            try:
                github.call("GET", f"/repos/{repo}/actions/runs?per_page=1")
            except urllib.error.HTTPError as error:
                if error.code != HTTPStatus.FORBIDDEN or rate_limited(
                    error, time.time()
                ):
                    raise
                warnings.append(_ACTIONS_WARNING.format(owner=owner, repo=repo))
    return warnings


def token_path(owner: str, etc: Path = ETC) -> Path:
    """Where an owner's running token is kept."""
    return etc / "tokens" / owner


def save_token(token: str, owner: str, etc: Path = ETC) -> None:
    """Keep an owner's running token where only root can read it."""
    token = token.strip()
    if not token:
        msg = "no token given"
        raise ValueError(msg)
    path = token_path(owner, etc)
    for directory in (etc, path.parent):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
    path.touch(mode=0o600)
    path.chmod(0o600)
    path.write_text(token + "\n")


def saved_token(config: Config, owner: str, etc: Path = ETC) -> str | None:
    """An owner's running token, or None.

    Before tokens were kept per owner, the one token was etc/token; it was
    always a personal account's, so it stands in for any owner but the
    organization.
    """
    legacy = etc / "token"
    for path in (token_path(owner, etc), legacy):
        if path == legacy and owner == config.org:
            continue
        with contextlib.suppress(FileNotFoundError):
            return path.read_text().strip() or None
    return None


# --- command line ------------------------------------------------------------


def _write_pidfile(pidfile: Path, kill: Callable[[int, int], None] = os.kill) -> None:
    with contextlib.suppress(OSError, ValueError):
        if _alive(int(pidfile.read_text()), kill):
            msg = f"already serving ({pidfile})"
            raise SystemExit(msg)
    pidfile.write_text(f"{os.getpid()}\n")


def _connect(etc: Path = ETC) -> tuple[Config, Clients]:
    """The config, and GitHub with each owner's saved running token."""
    config = Config.load(etc / "config.json")
    clients: Clients = {}
    for owner in owners(config):
        token = saved_token(config, owner, etc)
        if token is None:
            msg = (
                f"no running token for {owner}: run install.ps1 -NewToken, or "
                f"pipe one to home_runner.py set-token {owner}"
            )
            raise SystemExit(msg)
        clients[owner] = GitHub(token)
    return config, clients


_TOKEN = re.compile(r"[A-Za-z0-9_]+")


def read_token(raw: bytes, which: str) -> str:
    """A token as Windows piped it in: any encoding mark, NULs and newlines gone.

    Stops, without sending it anywhere, if what is left is not a token's
    letters, digits and underscores, saying only how many characters arrived
    and the code points of any that cannot be in a token.
    """
    if raw[:2] in {b"\xff\xfe", b"\xfe\xff"}:
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8", errors="replace")
    token = text.replace("\ufeff", "").replace("\x00", "").strip()
    if not token:
        msg = f"no {which} token given on stdin"
        raise SystemExit(msg)
    if not _TOKEN.fullmatch(token):
        odd = sorted({f"U+{ord(c):04X}" for c in token if not _TOKEN.fullmatch(c)})
        msg = (
            f"the {which} token arrived as {len(token)} characters, some of which "
            f"cannot be in a token ({', '.join(odd)}): it was changed on its way "
            "here, or is not a token"
        )
        raise SystemExit(msg)
    return token


def _owner(config: Config, given: str | None) -> str:
    """The owner a command names, or the only one there is."""
    known = owners(config)
    if given is None and len(known) == 1:
        return known[0]
    if given not in known:
        msg = f"say which owner, one of: {', '.join(known)}"
        raise SystemExit(msg)
    return given


NEW_TOKEN_PAGE = "https://github.com/settings/personal-access-tokens/new"  # noqa: S105 - a page, not a secret
# Days a token lasts: a setup token is used once, then dropped.
TOKEN_DAYS = {"running": 366, "setup": 1}


def token_url(config: Config, owner: str, which: str) -> str:
    """GitHub's new-token form, filled in for an owner's running or setup token.

    GitHub fills in the name, description, owner, expiry and permissions from
    the URL; which repositories the token reaches cannot be filled in, so the
    description names them, to tick by hand.
    """
    org = owner == config.org
    registering = "write" if which == "setup" else "read"
    permissions = (
        {"organization_self_hosted_runners": registering}
        if org
        else {"administration": registering}
    )
    permissions["actions_variables"] = "write"
    if which == "running" and not org:
        permissions["actions"] = "read"
    repos = ", ".join(repo for repo in config.repos if owner_of(repo) == owner)
    fields = {
        "name": f"home runner {which} {config.machine}"[:40],
        "description": f"home-gh-ci-runner. Repository access: only {repos}"[:1024],
        "target_name": owner,
        "expires_in": str(TOKEN_DAYS[which]),
        **permissions,
    }
    return f"{NEW_TOKEN_PAGE}?{urllib.parse.urlencode(fields)}"


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch a command; see the module docstring and README.md."""
    args = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="home_runner", description=_SUMMARY)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("serve", "run the runners until stopped, pointing jobs at them"),
        ("stop", "point jobs at GitHub, then stop serve"),
        ("status", "what this machine runs, and where each repository's jobs go"),
        (
            "owners",
            "each owner: whether its running token is saved, runners to register",
        ),
        ("names", "this machine's runners' names"),
    ):
        commands.add_parser(name, help=text)
    for name, text in (
        ("setup", "register an owner's runners, with its setup token from stdin"),
        ("remove", "unregister an owner's runners, with its setup token from stdin"),
        ("set-token", "save an owner's running token, read from stdin"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("owner", nargs="?", help="needed with more than one")
    command = commands.add_parser(
        "token-url", help="GitHub's new-token form, filled in for an owner's token"
    )
    command.add_argument("owner")
    command.add_argument("which", choices=("running", "setup"))
    _resize_parser(commands)
    parsed = parser.parse_args(args)
    if parsed.command == "token-url":
        config = Config.load(ETC / "config.json")
        print(token_url(config, _owner(config, parsed.owner), parsed.which))
        return 0
    if parsed.command == "resize":
        return _resize(parser, parsed)
    if parsed.command in {"setup", "remove", "set-token", "owners", "names"}:
        return _offline(parsed)
    config, clients = _connect()
    if parsed.command == "serve":
        _write_pidfile(PIDFILE)
        try:
            serve(
                config,
                clients,
                functools.partial(start_runner, config),
                prepare=lambda: prepare(config),
                guard=load_firewall,
                stop=stop_runner,
            )
        finally:
            PIDFILE.unlink(missing_ok=True)
    elif parsed.command == "stop":
        stop(config, clients)
    else:
        status(config, clients, print, _budget_or_whole())
    return 0


def _budget_or_whole() -> Budget:
    try:
        return load_budget(budget_path())
    except ValueError as error:
        print(
            f"the budget is unreadable, so the whole machine: {error}", file=sys.stderr
        )
        return Budget()


def _resize_parser(commands: Any) -> None:  # noqa: ANN401 - argparse's private type
    command = commands.add_parser(
        "resize", help="set how much of this machine the runners may use, live"
    )
    command.add_argument("--memory", help="memory for all runners, as 12g or 512m")
    command.add_argument("--cpus", type=float, help="CPUs for all runners")
    command.add_argument(
        "--max", dest="whole", action="store_true", help="the whole machine again"
    )
    pausing = command.add_mutually_exclusive_group()
    pausing.add_argument(
        "--pause", action="store_true", help="take no new jobs; stop once done"
    )
    pausing.add_argument("--resume", action="store_true", help="take jobs again")
    command.add_argument(
        "--status", action="store_true", help="and what runs, repository by repository"
    )


def _resize(parser: argparse.ArgumentParser, parsed: argparse.Namespace) -> int:
    """resize: set the budget, and with --status, say what runs."""
    if parsed.whole and (parsed.memory is not None or parsed.cpus is not None):
        parser.error("--max sets memory and CPUs to the whole machine: not with them")
    config = Config.load(ETC / "config.json")
    paused = True if parsed.pause else (False if parsed.resume else None)
    try:
        budget = resize(
            config,
            Host.read(),
            memory=parsed.memory,
            cpus=parsed.cpus,
            whole=parsed.whole,
            paused=paused,
        )
    except ValueError as error:
        parser.error(str(error))
    if parsed.status:
        _config, clients = _connect()
        status(config, clients, print, budget)
    return 0


def _offline(parsed: argparse.Namespace) -> int:
    """The commands that need no saved token: they take one, or none."""
    config = Config.load(ETC / "config.json")
    if parsed.command == "owners":
        # Runners to register, or to unregister: either needs a setup token.
        waiting = [
            owner_of(slot.scope) for slot in [*unregistered(config), *leftover(config)]
        ]
        for owner in owners(config):
            saved = "saved" if saved_token(config, owner, ETC) else "missing"
            print(owner, saved, waiting.count(owner))
        return 0
    if parsed.command == "names":
        print("\n".join(sorted(own_names(config))))
        return 0
    owner = _owner(config, parsed.owner)
    which = "running" if parsed.command == "set-token" else "setup"
    token = read_token(sys.stdin.buffer.read(), which)
    github = GitHub(token)
    for warning in check_token(
        github, config, owner, which, refuse_public=parsed.command != "remove"
    ):
        print(warning, file=sys.stderr)
    if parsed.command == "set-token":
        save_token(token, owner, ETC)
    else:
        (setup if parsed.command == "setup" else remove)(config, github, owner)
    return 0


if __name__ == "__main__":
    sys.exit(main())
