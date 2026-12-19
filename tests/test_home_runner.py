"""home_runner: the home PC's runners, and the variable that sends jobs to them."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import runpy
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import home_runner
from home_runner import API, Budget, Config, GitHub, Host, Slot, Stopping

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Sequence

POC = "octo/poc"
PI = "octo/pi"
ORG = "family"
CONFIG = Config(repos=(POC, PI), per_repo=1, machine="home-pc", capacity=8)
X64 = Host(cpus=12, memory_mib=20 * 1024, arch="x64")


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(API, code, "error", Message(), None)


def limit_error(
    code: int = 403, body: bytes = b"", **headers: str
) -> urllib.error.HTTPError:
    """GitHub's answer when a rate limit is reached: headers as keywords."""
    message = Message()
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    return urllib.error.HTTPError(API, code, "error", message, io.BytesIO(body))


class FakeSend:
    """Answers requests from a table keyed by (method, path), and records them.

    Like GitHub, it tags each GET's answer with an ETag and answers 304 to a
    request that sends the ETag of an answer that has not changed.
    """

    def __init__(self, routes: dict[tuple[str, str], Any] | None = None) -> None:
        """Answer from routes; anything else gets no runners, or an empty response.

        Remembers each variable a PATCH sets, and answers a GET for one not
        in routes with it, or 404.
        """
        self.routes = routes or {}
        self.variables: dict[str, str] = {}
        self.calls: list[tuple[str, str, Any]] = []
        self.requests: list[urllib.request.Request] = []
        self.not_modified = 0
        self.remaining = "4999"

    def __call__(self, request: urllib.request.Request) -> home_runner.Response:
        """Record the request, then answer it, or raise an answer that is an error."""
        path = request.full_url.removeprefix(API)
        data = request.data
        body = json.loads(data) if isinstance(data, bytes) else None
        method = request.get_method()
        self.calls.append((method, path, body))
        self.requests.append(request)
        empty: Any = b""
        if "/actions/runners?" in path:
            empty = {"runners": []}
        elif "/actions/runs?" in path:
            empty = {"workflow_runs": []}
        elif "/actions/variables/" in path and method == "GET":
            stored = self.variables.get(path)
            empty = http_error(404) if stored is None else {"value": stored}
        answer = self.routes.get((method, path), empty)
        if callable(answer):
            answer = answer()
        if isinstance(answer, BaseException):
            raise answer
        if method == "PATCH" and "/actions/variables/" in path and body:
            self.variables[path] = body["value"]
        raw = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        headers = {"x-ratelimit-remaining": self.remaining}
        if method == "GET" and raw:
            etag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
            if request.get_header("If-none-match") == etag:
                self.not_modified += 1
                raise urllib.error.HTTPError(API, 304, "Not Modified", Message(), None)
            headers["etag"] = etag
        return home_runner.Response(raw, headers)


def github(routes: dict[tuple[str, str], Any] | None = None) -> tuple[GitHub, FakeSend]:
    send = FakeSend(routes)
    return GitHub("tok", send), send


def runner(name: str, status: str, label: str = "home-pc") -> dict[str, Any]:
    return {"name": name, "status": status, "labels": [{"name": label}]}


def runners(status: str, name: str = "home-pc-1") -> dict[str, Any]:
    # Another runner is online, but without the label.
    return {"runners": [runner("other", "online", "elsewhere"), runner(name, status)]}


def runners_path(scope: str, page: int = 1) -> tuple[str, str]:
    return (
        "GET",
        f"{home_runner.scope_path(scope)}/actions/runners?per_page=100&page={page}",
    )


def register(*slots: Slot, name: str | None = None) -> None:
    """Make each slot's runner look registered, under name if given."""
    for slot in slots:
        directory = home_runner.runner_dir(slot)
        directory.mkdir(parents=True, exist_ok=True)
        settings = {"agentName": name} if name else {}
        (directory / ".runner").write_text(json.dumps(settings))


def variable_path(repo: str) -> tuple[str, str]:
    return ("PATCH", f"/repos/{repo}/actions/variables/CI_RUNNER")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(home_runner, "HOME", tmp_path / "opt")
    return tmp_path / "opt"


# --- log, config -----------------------------------------------------------


def test_log_prints_and_appends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(home_runner, "LOG", tmp_path / "log")
    home_runner.log("hello")
    home_runner.log("again")
    assert capsys.readouterr().err.count("Z hello\n") == 1
    assert (tmp_path / "log").read_text().splitlines()[1].endswith("Z again")


def test_log_without_a_writable_file_still_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(home_runner, "LOG", tmp_path / "missing" / "log")
    home_runner.log("hello")
    assert "hello" in capsys.readouterr().err


def write_config(tmp_path: Path, **data: Any) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data))
    return path


def test_config_loads_sized_for_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: "desk.lan")
    path = write_config(tmp_path, repos=[POC], label="desk", fallback="none")
    assert Config.load(path, X64) == Config(
        repos=(POC,),
        label="desk",
        machine="desk",
        fallback="none",
        # As many per repository as the machine runs at once.
        per_repo=6,
        pool=6,
        capacity=6,
    )


def test_config_reads_this_machine_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Host, "read", classmethod(lambda _cls: X64))
    config = Config.load(write_config(tmp_path, repos=[POC], machine="desk"))
    assert (config.machine, config.capacity) == ("desk", 6)


def test_config_takes_an_org_and_overrides(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        repos=[f"{ORG}/a", POC],
        org=ORG,
        machine="desk",
        pool=10,
        per_repo=3,
        cpus=4,
        memory="6g",
    )
    config = Config.load(path, X64)
    assert (config.org, config.pool, config.per_repo) == (ORG, 10, 3)
    # 12 CPUs / 4 and (20 - 2) GiB / 6: three at once, though ten are registered.
    assert (config.cpus, config.memory_mib, config.capacity) == (4.0, 6144, 3)


@pytest.mark.parametrize(
    ("data", "says"),
    [
        ({"per_repo": 0}, "per_repo"),
        ({"per_repo": "2"}, "per_repo"),
        ({"pool": 0}, "pool"),
        ({"cpus": 0}, "cpus"),
        ({"cpus": "2"}, "cpus"),
        ({"memory": "4x"}, "memory"),
        ({"memory": "0g"}, "memory"),
        ({"org": "a/b"}, "org must be a name"),
        ({"machine": "-x"}, "machine must be a name"),
        ({"repos": []}, "owner/name"),
        ({"repos": ["poc"]}, "owner/name"),
        ({"repos": ["octo/poc; rm"]}, "owner/name"),
        ({"repos": 5}, "not iterable"),
    ],
)
def test_config_refuses(tmp_path: Path, data: dict[str, Any], says: str) -> None:
    path = write_config(tmp_path, **{"repos": [POC], **data})
    with pytest.raises(ValueError, match=f"config.json: .*{says}"):
        Config.load(path, X64)


@pytest.mark.parametrize("text", ["null", "[]", "5"])
def test_config_must_be_an_object(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config.json"
    path.write_text(text)
    with pytest.raises(ValueError, match=r"config.json: must be a JSON object"):
        Config.load(path, X64)


def test_config_keeps_arm64_out_of_the_x64_pool(tmp_path: Path) -> None:
    arm = Host(cpus=4, memory_mib=8 * 1024, arch="arm64")
    with pytest.raises(ValueError, match="arm64, and the home-pc label"):
        Config.load(write_config(tmp_path, repos=[POC]), arm)
    config = Config.load(write_config(tmp_path, repos=[POC], label="home-arm"), arm)
    assert (config.arch, config.capacity) == ("arm64", 2)
    with pytest.raises(ValueError, match=r"no runner for .* riscv64"):
        Config.load(write_config(tmp_path, repos=[POC]), Host(4, 8192, "riscv64"))


def test_host_reads_cpus_memory_and_arch(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemFree: 1 kB\nMemTotal:       16303724 kB\n")
    host = Host.read(meminfo, cpus=lambda: 12, machine=lambda: "x86_64")
    assert host == Host(cpus=12, memory_mib=15921, arch="x64")
    assert Host.read(meminfo, machine=lambda: "AARCH64").arch == "arm64"
    assert Host.read(meminfo).cpus == len(os.sched_getaffinity(0))


@pytest.mark.parametrize(
    ("host", "cpus", "memory", "sizing"),
    [
        # The Ryzen 3600X's WSL at its default half of 32 GB, and at 22 GB.
        (Host(12, 16 * 1024, "x64"), None, None, (2.0, 3072, 4)),
        (Host(12, 22 * 1024, "x64"), None, None, (2.0, 3072, 6)),
        # A Raspberry Pi with 4 GB: one job, cut down to what there is.
        (Host(4, 4 * 1024, "arm64"), None, None, (2.0, 2048, 1)),
        (Host(1, 2 * 1024, "x64"), None, None, (1.0, 1024, 1)),
        (Host(12, 16 * 1024, "x64"), 1.5, 2048, (1.5, 2048, 7)),
    ],
)
def test_size(
    host: Host, cpus: float | None, memory: int | None, sizing: tuple[Any, ...]
) -> None:
    assert home_runner.size(host, cpus, memory) == sizing


def test_parse_memory() -> None:
    assert home_runner.parse_memory(None) is None
    assert home_runner.parse_memory("4G") == 4096
    assert home_runner.parse_memory("512m") == 512


# --- GitHub ----------------------------------------------------------------


def test_send_reads_the_response(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[urllib.request.Request, float]] = []

    @contextlib.contextmanager
    def urlopen(
        request: urllib.request.Request, timeout: float
    ) -> Iterator[io.BytesIO]:
        seen.append((request, timeout))
        response = io.BytesIO(b"body")
        message = Message()
        message["ETag"] = '"e"'
        response.headers = message  # type: ignore[attr-defined]
        yield response

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    request = urllib.request.Request(API)  # noqa: S310 - never opened
    assert home_runner._send(request) == (b"body", {"etag": '"e"'})
    assert seen == [(request, 30)]


def test_get_is_conditional_and_a_304_costs_nothing() -> None:
    client, send = github({("GET", "/x"): {"n": 1}})
    assert client.call("GET", "/x") == {"n": 1}
    assert client.call("GET", "/x") == {"n": 1}
    assert send.not_modified == 1
    assert client.counted == 1
    assert client.remaining == 4999
    send.routes[("GET", "/x")] = {"n": 2}
    assert client.call("GET", "/x") == {"n": 2}
    assert client.counted == 2
    # Errors count; an answer without a rate header leaves what was known.
    send.routes[("GET", "/y")] = http_error(500)
    with pytest.raises(urllib.error.HTTPError):
        client.call("GET", "/y")
    assert client.counted == 3
    send.remaining = "lots"
    client.call("POST", "/z")
    assert client.remaining == 4999


def test_the_etag_cache_drops_the_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(home_runner, "ETAG_CACHE", 2)
    client, send = github({("GET", f"/{n}"): {"n": n} for n in range(3)})
    for n in (0, 1, 2, 0):
        client.call("GET", f"/{n}")
    # /0 was dropped when /2 came, so it was asked for whole again.
    assert send.not_modified == 0
    assert client.counted == 4


def test_call_sends_json_with_the_token() -> None:
    client, send = github({("POST", "/x"): {"ok": True}})
    assert client.call("POST", "/x", {"a": 1}) == {"ok": True}
    assert client.call("GET", "/empty") is None
    request = send.requests[0]
    assert request.get_header("Authorization") == "Bearer tok"
    assert send.calls == [("POST", "/x", {"a": 1}), ("GET", "/empty", None)]


def test_download_sends_no_token() -> None:
    client, send = github()
    client.download("https://example.invalid/runner.tar.gz")
    assert send.requests[0].get_header("Authorization") is None


def test_set_variable_updates_one_that_exists() -> None:
    client, send = github()
    home_runner.set_variable(client, POC, "CI_RUNNER", "home-pc")
    assert send.calls == [
        (
            "PATCH",
            f"/repos/{POC}/actions/variables/CI_RUNNER",
            {"name": "CI_RUNNER", "value": "home-pc"},
        )
    ]


def test_set_variable_creates_one_that_does_not() -> None:
    client, send = github({variable_path(POC): http_error(404)})
    home_runner.set_variable(client, POC, "CI_RUNNER", "home-pc")
    assert send.calls[1] == (
        "POST",
        f"/repos/{POC}/actions/variables",
        {"name": "CI_RUNNER", "value": "home-pc"},
    )


def test_set_variable_raises_other_errors() -> None:
    client, _ = github({variable_path(POC): http_error(403)})
    with pytest.raises(urllib.error.HTTPError):
        home_runner.set_variable(client, POC, "CI_RUNNER", "home-pc")


def test_get_variable() -> None:
    path = ("GET", f"/repos/{POC}/actions/variables/CI_RUNNER")
    assert (
        home_runner.get_variable(
            github({path: {"value": "home-pc"}})[0], POC, "CI_RUNNER"
        )
        == "home-pc"
    )
    assert (
        home_runner.get_variable(github({path: http_error(404)})[0], POC, "CI_RUNNER")
        is None
    )
    with pytest.raises(urllib.error.HTTPError):
        home_runner.get_variable(github({path: http_error(500)})[0], POC, "CI_RUNNER")


def test_delete_variable() -> None:
    path = ("DELETE", f"/repos/{POC}/actions/variables/CI_RUNNER")
    home_runner.delete_variable(github()[0], POC, "CI_RUNNER")
    home_runner.delete_variable(github({path: http_error(404)})[0], POC, "CI_RUNNER")
    with pytest.raises(urllib.error.HTTPError):
        home_runner.delete_variable(
            github({path: http_error(500)})[0], POC, "CI_RUNNER"
        )


def test_runner_status_counts_runners_with_the_label() -> None:
    client, _ = github({runners_path(POC): runners("offline")})
    assert home_runner.runner_status(client, POC, "home-pc") == "offline"
    assert home_runner.runner_status(client, POC, "elsewhere") == "online"
    assert home_runner.runner_status(client, POC, "nowhere") == "missing"
    # This machine's runners left out: none with the label remain.
    assert home_runner.runner_status(client, POC, "home-pc", {"home-pc-1"}) == (
        "missing"
    )


def test_runner_status_reads_every_page_of_an_organizations_runners() -> None:
    full = {"runners": [runner(f"pc-{n}", "offline") for n in range(100)]}
    client, send = github(
        {
            runners_path(ORG): full,
            runners_path(ORG, 2): {"runners": [runner("pi-1", "online")]},
        }
    )
    assert home_runner.runner_status(client, ORG, "home-pc") == "online"
    assert [path for _, path, _ in send.calls] == [
        f"/orgs/{ORG}/actions/runners?per_page=100&page=1",
        f"/orgs/{ORG}/actions/runners?per_page=100&page=2",
    ]


def test_runner_token() -> None:
    path = ("POST", f"/repos/{POC}/actions/runners/remove-token")
    assert (
        home_runner.runner_token(github({path: {"token": "T"}})[0], POC, "remove")
        == "T"
    )
    path = ("POST", f"/orgs/{ORG}/actions/runners/registration-token")
    client = github({path: {"token": "O"}})[0]
    assert home_runner.runner_token(client, ORG, "registration") == "O"


def test_release_points_every_repo_at_the_fallback_past_failures() -> None:
    client, send = github(
        {
            variable_path(POC): http_error(403),
            runners_path(POC): runners("online"),
            runners_path(PI): OSError("network"),
        }
    )
    said: list[str] = []
    home_runner.release(CONFIG, {"octo": client}, said.append, {"home-pc-1"})
    assert send.calls[-1] == (
        "PATCH",
        f"/repos/{PI}/actions/variables/CI_RUNNER",
        {"name": "CI_RUNNER", "value": "ubuntu-latest"},
    )
    assert said[0].startswith(f"{POC}: could not set CI_RUNNER")
    # Unreadable runners: back to GitHub rather than wait.
    assert said[1] == f"{PI}: could not read the runners' status: network"
    assert said[2] == f"{PI}: CI_RUNNER=ubuntu-latest"


def test_release_leaves_repos_that_another_machine_serves() -> None:
    config = Config(repos=(f"{ORG}/a", f"{ORG}/b", POC), org=ORG, machine="desk")
    org, org_send = github(
        {
            runners_path(ORG): {
                "runners": [runner("desk-1", "online"), runner("pi-1", "online")]
            },
        }
    )
    mine, _ = github({runners_path(POC): {"runners": [runner("desk-1", "online")]}})
    said: list[str] = []
    home_runner.release(config, {ORG: org, "octo": mine}, said.append, {"desk-1"})
    assert said == [
        f"{ORG}/a: CI_RUNNER stays home-pc: other machines' runners are online",
        f"{ORG}/b: CI_RUNNER stays home-pc: other machines' runners are online",
        f"{POC}: CI_RUNNER=ubuntu-latest",
    ]
    # The organization's runners were read once, for both its repositories.
    assert len(org_send.calls) == 1


# --- runner processes ------------------------------------------------------


HYBRID = Config(
    repos=(f"{ORG}/a", POC, f"{ORG}/b", PI),
    org=ORG,
    machine="desk",
    pool=3,
    per_repo=2,
    capacity=4,
)


def test_slots_and_names() -> None:
    config = Config(repos=(POC, PI), machine="desk")
    assert home_runner.slots(config) == [
        Slot(POC, 1),
        Slot(POC, 2),
        Slot(PI, 1),
        Slot(PI, 2),
    ]
    assert home_runner.runner_name(config, 2) == "desk-2"


def test_only_runners_that_can_run_are_registered() -> None:
    four = Config(repos=(POC, PI, "octo/ko", "octo/inv"), per_repo=6, capacity=6)
    # Each one, and 3 more: with the other three's one, 6 at once.
    assert [home_runner.runner_count(four, scope) for scope in four.repos] == [3] * 4
    # Room for only two: the first two scopes get one each, the rest none.
    two = replace(four, capacity=2)
    assert [home_runner.runner_count(two, scope) for scope in two.repos] == [
        1,
        1,
        0,
        0,
    ]
    assert home_runner.slots(two) == [Slot(POC, 1), Slot(PI, 1)]
    # Asked for fewer than fit: as asked.
    assert home_runner.runner_count(replace(four, per_repo=2), POC) == 2


def test_a_hybrid_config_pools_the_organizations_repos() -> None:
    assert home_runner.scopes(HYBRID) == [ORG, POC, PI]
    assert home_runner.owners(HYBRID) == [ORG, "octo"]
    assert home_runner.serving_scope(HYBRID, f"{ORG}/b") == ORG
    assert home_runner.serving_scope(HYBRID, PI) == PI
    # Each scope's one, and as many more as fit beside the others' one: the
    # pool asks for 3, but only 2 fit.
    assert home_runner.slots(HYBRID) == [
        Slot(ORG, 1),
        Slot(ORG, 2),
        Slot(POC, 1),
        Slot(POC, 2),
        Slot(PI, 1),
        Slot(PI, 2),
    ]
    # An organization with none of its repositories here still needs a token.
    assert home_runner.owners(Config(repos=(POC,), org=ORG)) == [ORG, "octo"]


@pytest.mark.usefixtures("home")
def test_registered_lists_what_has_a_runner_file() -> None:
    register(Slot(ORG, 2), Slot(PI, 1))
    assert home_runner.registered(HYBRID) == [Slot(ORG, 2), Slot(PI, 1)]


def test_seen_is_kept_in_a_file(tmp_path: Path) -> None:
    path = tmp_path / "opt" / "state.json"
    assert home_runner.load_seen(path) == {}
    home_runner.save_seen(path, {"b": 2.0, "a": 1.5})
    assert home_runner.load_seen(path) == {"a": 1.5, "b": 2.0}
    path.write_text('{"last_online": []}')
    assert home_runner.load_seen(path) == {}


@pytest.mark.usefixtures("home")
def test_own_names_include_names_given_before_machines_had_names() -> None:
    register(Slot(POC, 1), name="home-pc-1")
    register(Slot(POC, 2))
    config = Config(repos=(POC,), machine="desk")
    assert home_runner.own_names(config) == {"home-pc-1", "desk-1", "desk-2"}


def test_runner_dir_and_container_name(home: Path) -> None:
    assert home_runner.runner_dir(Slot(POC, 2)) == home / "runners" / "octo--poc--2"
    assert home_runner.container_name(Slot(POC, 2)) == "home-runner-octo--poc--2"
    assert home_runner.runner_dir(Slot(ORG, 1)) == home / "runners" / "family--1"


def test_quiet_says_whether_a_command_succeeded() -> None:
    assert home_runner._quiet(["true"])
    assert not home_runner._quiet(["false"])


def test_in_container_mounts_only_the_runner_on_the_firewalled_network() -> None:
    command = home_runner.in_container(CONFIG, Path("/opt/r"), ["./run.sh"], "name")
    assert command[:2] == ["/usr/bin/docker", "run"]
    assert command[command.index("--network") + 1] == "home-runner"
    assert (
        command[command.index("--volume") + 1] == "/opt/r:/home/runner/actions-runner"
    )
    assert command[command.index("--name") + 1] == "name"
    assert command[-2:] == ["home-runner", "./run.sh"]
    # Nothing that would widen what the container may do.
    assert not {"--privileged", "--cap-add", "--userns"} & set(command)
    assert command.count("--volume") == 1
    # A hard memory limit with no swap past it; CPU by weight, not capped.
    memory = command[command.index("--memory") + 1]
    assert memory == "3072m"
    assert command[command.index("--memory-swap") + 1] == memory
    assert command[command.index("--cpu-shares") + 1] == "1024"
    assert "--cpus" not in command


def recorder(seen: list[Any]) -> Callable[[Sequence[str]], bool]:
    def quiet(command: Sequence[str]) -> bool:
        seen.append(list(command))
        return True

    return quiet


def test_start_runner_starts_a_fresh_container(home: Path) -> None:
    removed: list[list[str]] = []
    seen: dict[str, Any] = {}

    def popen(command: list[str], **options: Any) -> FakeProcess:
        seen.update(options, command=command)
        return FakeProcess()

    process = home_runner.start_runner(
        CONFIG, Slot(POC, 1), popen=popen, quiet=recorder(removed)
    )
    assert isinstance(process, FakeProcess)
    assert removed == [["/usr/bin/docker", "rm", "--force", "home-runner-octo--poc--1"]]
    assert seen["command"] == home_runner.in_container(
        CONFIG,
        home / "runners" / "octo--poc--1",
        ["./run.sh"],
        "home-runner-octo--poc--1",
    )
    assert seen["process_group"] == 0
    assert seen["stdin"] == subprocess.DEVNULL


def test_start_runner_points_the_runner_at_the_work_folder(home: Path) -> None:
    directory = home / "runners" / "octo--poc--1"
    (directory / "_work" / "poc").mkdir(parents=True)
    settings = directory / ".runner"
    settings.write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"agentId": 7, "workFolder": "_work"}).encode()
    )
    home_runner.start_runner(
        CONFIG, Slot(POC, 1), popen=lambda *_a, **_k: FakeProcess(), quiet=recorder([])
    )
    assert json.loads(settings.read_text()) == {
        "agentId": 7,
        "workFolder": "/home/runner/work",
    }
    assert not (directory / "_work").exists()


def test_use_work_folder_leaves_one_already_there(home: Path) -> None:
    directory = home / "runners" / "octo--poc--1"
    (directory / "_work").mkdir(parents=True)
    settings = directory / ".runner"
    settings.write_text('{"workFolder": "/home/runner/work"}')
    home_runner.use_work_folder(directory)
    assert settings.read_text() == '{"workFolder": "/home/runner/work"}'
    assert (directory / "_work").exists()


def test_stop_runner_stops_it_then_removes_its_container() -> None:
    steps: list[Any] = []
    home_runner.stop_runner(
        Slot(POC, 1),
        FakeProcess(),
        stop=lambda _process: steps.append("stopped"),
        quiet=recorder(steps),
    )
    assert steps == [
        "stopped",
        ["/usr/bin/docker", "rm", "--force", "home-runner-octo--poc--1"],
    ]


def test_stop_runner_by_default_interrupts_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped: list[Any] = []
    monkeypatch.setattr(home_runner, "stop_process", stopped.append)
    process = FakeProcess()
    home_runner.stop_runner(Slot(POC, 1), process, quiet=lambda _c: True)
    assert stopped == [process]


class FakeProcess:
    """A process that exits at once, or after one wait, or never on its own."""

    pid = 2**22 + 12345  # no such process group, so killpg finds nothing

    def __init__(self, code: int | None = None, *, lingers: bool = False) -> None:
        """Exited with code, or running; lingering past its first wait."""
        self.code = code
        self.lingers = lingers
        self.waits: list[float | None] = []

    def poll(self) -> int | None:
        """The exit code it was given."""
        return self.code

    def wait(self, timeout: float | None = None) -> int:
        """Record the wait; time out on the first if it lingers."""
        self.waits.append(timeout)
        if self.lingers and len(self.waits) == 1:
            raise subprocess.TimeoutExpired(["./run.sh"], timeout or 0)
        return 0


def test_stop_process_leaves_an_exited_one() -> None:
    process = FakeProcess(0)
    home_runner.stop_process(process)
    assert process.waits == []


def test_stop_process_waits_then_kills_one_that_lingers() -> None:
    gone = FakeProcess()
    home_runner.stop_process(gone, grace=1)
    lingering = FakeProcess(lingers=True)
    home_runner.stop_process(lingering, grace=1)
    assert gone.waits == [1]
    assert lingering.waits == [1, None]


def test_stop_process_interrupts_a_real_process_group() -> None:
    process = subprocess.Popen(["sleep", "30"], process_group=0)  # noqa: S607 - coreutils
    home_runner.stop_process(process, grace=5)
    assert process.returncode == -signal.SIGINT


def test_stop_process_kills_a_real_one_that_ignores_interrupts() -> None:
    process = subprocess.Popen(
        ["/bin/sh", "-c", "trap '' INT; echo ready; exec sleep 30"],
        process_group=0,
        stdout=subprocess.PIPE,
    )
    assert process.stdout is not None
    assert process.stdout.readline() == b"ready\n"
    home_runner.stop_process(process, grace=0.5)
    process.stdout.close()
    assert process.returncode == -signal.SIGKILL


def test_signals_raise_stopping(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[tuple[int, Any]] = []
    monkeypatch.setattr(
        signal, "signal", lambda number, handler: installed.append((number, handler))
    )
    home_runner._set_signals(signal.SIG_IGN)
    assert installed == [(number, signal.SIG_IGN) for number in home_runner._SIGNALS]
    with pytest.raises(Stopping):
        home_runner._raise_stopping(signal.SIGTERM, None)


# --- serve -----------------------------------------------------------------


class Script:
    """Feeds serve one round of runner states per sleep, then stops it."""

    def __init__(self, rounds: list[dict[str, Any]]) -> None:
        """One dict of repo to runner state (or error) per round."""
        self.rounds = rounds
        self.round = 0

    def status(self, repo: str) -> Callable[[], Any]:
        """The runners API's answer for repo, this round."""

        def answer() -> Any:
            # After the last round, as serve releases: the last round's state.
            last = min(self.round, len(self.rounds) - 1)
            state = self.rounds[last].get(repo, "online")
            return state if isinstance(state, BaseException) else runners(state)

        return answer

    def sleep(self, _seconds: float) -> None:
        """Move to the next round, stopping serve after the last."""
        self.round += 1
        if self.round == len(self.rounds):
            raise Stopping


@pytest.mark.usefixtures("home")
def test_serve_points_each_repo_at_whichever_runner_runs_its_jobs() -> None:
    register(*home_runner.slots(CONFIG))
    script = Script(
        [
            {POC: "offline", PI: "online"},  # unknown at first: both set
            {POC: "online", PI: "online"},  # POC comes up; PI unchanged
            {POC: "online", PI: OSError("network")},  # status unreadable
            {POC: "dead", PI: "offline"},  # POC's runner exits; PI's goes offline
            {POC: "online", PI: "online"},  # setting PI's variable fails
        ]
    )
    fail_pi = {"count": 0}

    def set_pi() -> Any:
        fail_pi["count"] += 1
        return http_error(500) if script.round == 4 else b""

    client, send = github(
        {
            runners_path(POC): script.status(POC),
            runners_path(PI): script.status(PI),
            variable_path(PI): set_pi,
        }
    )
    started: list[Slot] = []
    processes: dict[Slot, FakeProcess] = {}

    def start(slot: Slot) -> FakeProcess:
        started.append(slot)
        dies = slot.scope == POC and len(started) == 1
        process = FakeProcess()
        process.poll = lambda: 1 if dies and script.round == 3 else None  # type: ignore[method-assign]
        processes[slot] = process
        return process

    said: list[str] = []
    signals: list[Any] = []
    home_runner.serve(
        CONFIG,
        {"octo": client},
        start,
        sleep=script.sleep,
        say=said.append,
        set_signals=signals.append,
    )
    sets = [
        (path.split("/")[3], body["value"])
        for method, path, body in send.calls
        if method == "PATCH"
    ]
    assert sets == [
        ("poc", "ubuntu-latest"),
        ("pi", "home-pc"),
        ("poc", "home-pc"),
        ("poc", "ubuntu-latest"),  # its runner exited
        ("pi", "ubuntu-latest"),
        ("poc", "home-pc"),
        ("pi", "home-pc"),  # fails
        ("poc", "ubuntu-latest"),  # released on stopping
        ("pi", "ubuntu-latest"),
    ]
    assert started == [Slot(POC, 1), Slot(PI, 1), Slot(POC, 1)]
    assert f"{POC}: runner 1 exited; restarting it" in said
    assert f"{PI}: could not read the runners' status: network" in said
    assert any(line.startswith(f"{PI}: could not set CI_RUNNER") for line in said)
    assert "stopping" in said
    assert signals == [home_runner._raise_stopping, signal.SIG_IGN]
    assert all(process.waits for process in processes.values())


@pytest.mark.usefixtures("home")
def test_serve_routes_an_organizations_repos_by_its_pool_and_leaves_others() -> None:
    config = Config(repos=(f"{ORG}/a", POC), org=ORG, machine="desk", capacity=8)
    register(*home_runner.slots(config))
    state = {"now": "mine"}

    def org_runners() -> Any:
        # Round one: this machine's runner is online. Round two, and at
        # shutdown: another machine's is too.
        others = [runner("pi-1", "online")] if state["now"] == "theirs" else []
        return {"runners": [runner("desk-1", "online"), *others]}

    org, org_send = github({runners_path(ORG): org_runners})
    mine, mine_send = github(
        {
            runners_path(POC): {
                "runners": [runner("desk-1", "online"), runner("desk-2", "online")]
            }
        }
    )

    def sleep(_seconds: float) -> None:
        if state["now"] == "theirs":
            raise Stopping
        state["now"] = "theirs"

    said: list[str] = []
    home_runner.serve(
        config,
        {ORG: org, "octo": mine},
        lambda _slot: FakeProcess(),
        sleep=sleep,
        say=said.append,
        set_signals=lambda _handler: None,
    )
    org_sets = [
        body["value"] for method, _, body in org_send.calls if method == "PATCH"
    ]
    mine_sets = [
        body["value"] for method, _, body in mine_send.calls if method == "PATCH"
    ]
    # The organization's repository stays on the label: another machine serves it.
    assert org_sets == ["home-pc"]
    assert mine_sets == ["home-pc", "ubuntu-latest"]
    assert said[0] == (
        "desk: one runner up for each of 2 scope(s), up to 8 at once, each up to "
        "3072 MiB, counted as 2 CPUs"
    )
    assert (
        f"{ORG}/a: CI_RUNNER stays home-pc: other machines' runners are online" in said
    )


@pytest.mark.usefixtures("home")
def test_serve_sets_the_variable_again_when_someone_else_changed_it() -> None:
    config = Config(repos=(POC,), per_repo=1, machine="home-pc")
    register(*home_runner.slots(config))
    client, send = github({runners_path(POC): runners("online")})
    rounds = {"count": 0}

    def sleep(_seconds: float) -> None:
        rounds["count"] += 1
        if rounds["count"] == 1:
            # Another machine's release, or this PC's release.ps1, hands it back.
            send.variables[variable_path(POC)[1]] = "ubuntu-latest"
        if rounds["count"] == 3:
            raise Stopping

    home_runner.serve(
        config,
        {"octo": client},
        lambda _slot: FakeProcess(),
        sleep=sleep,
        say=lambda _text: None,
        set_signals=lambda _handler: None,
    )
    sets = [body["value"] for method, _, body in send.calls if method == "PATCH"]
    # Set, set again after the change, left alone, then released.
    assert sets == ["home-pc", "home-pc", "ubuntu-latest"]


# --- the scheduler -----------------------------------------------------------


DESK = [f"desk-{number}" for number in range(1, 7)]


class World:
    """What GitHub says about POC's and PI's runners and queued jobs, as it changes."""

    def __init__(self) -> None:
        """No runners, no jobs."""
        self.runners: dict[str, list[dict[str, Any]]] = {POC: [], PI: []}
        self.queued: dict[str, list[str]] = {POC: [], PI: []}
        self.jobs_running: dict[str, int] = {POC: 0, PI: 0}
        self.busy_now: dict[str, bool | BaseException] = {}
        # Registered, all offline.
        self.online(POC)
        self.online(PI)

    def online(self, scope: str, *names: str, busy: Collection[str] = ()) -> None:
        """Those runners online (busy if in busy); the rest of desk-1 to 6 offline."""
        self.runners[scope] = [
            {
                **runner(name, "online" if name in names else "offline"),
                "id": name,
                "busy": name in busy,
            }
            for name in DESK
        ]

    def routes(self) -> dict[tuple[str, str], Any]:
        """FakeSend's routes, answering from this world as it is at the time."""
        found: dict[tuple[str, str], Any] = {}
        for repo in (POC, PI):
            found[runners_path(repo)] = lambda repo=repo: {
                "runners": self.runners[repo]
            }
            found[("GET", f"/repos/{repo}/actions/runs?per_page=20")] = (
                lambda repo=repo: {
                    "workflow_runs": [
                        {"id": 9, "status": "completed"},
                        *(
                            [{"id": 1, "status": "in_progress"}]
                            if self.queued[repo] or self.jobs_running.get(repo)
                            else []
                        ),
                    ]
                }
            )
            found[("GET", f"/repos/{repo}/actions/runs/1/jobs?per_page=100")] = (
                lambda repo=repo: {
                    "jobs": [
                        {
                            "status": "in_progress",
                            "labels": ["other"],
                            "created_at": "0",
                        },
                        {"status": "queued", "labels": ["other"], "created_at": "0"},
                        {
                            "status": "completed",
                            "labels": ["home-pc"],
                            "created_at": "0",
                        },
                        *(
                            {
                                "status": "in_progress",
                                "labels": ["home-pc"],
                                "created_at": "0",
                            }
                            for _ in range(self.jobs_running.get(repo, 0))
                        ),
                        *(
                            {
                                "status": "queued",
                                "labels": ["home-pc"],
                                "created_at": at,
                            }
                            for at in self.queued[repo]
                        ),
                    ]
                }
            )
            for name in DESK:
                found[("GET", f"/repos/{repo}/actions/runners/{name}")] = (
                    lambda name=name: self._busy(name)
                )
        return found

    def _busy(self, name: str) -> Any:
        answer = self.busy_now.get(name, False)
        return answer if isinstance(answer, BaseException) else {"busy": answer}


class Done:
    """A thread that has done its work by the time it is made."""

    def __init__(self, work: Callable[[], None]) -> None:
        """Do the work now."""
        work()

    def is_alive(self) -> bool:
        """Never: it is done."""
        return False

    def join(self, timeout: float | None = None) -> None:
        """Nothing to wait for."""


class Harness:
    """A Scheduler over World, with a clock the test moves."""

    def __init__(self, config: Config, world: World) -> None:
        """Register every runner just now, then make the scheduler; nothing runs."""
        register(*home_runner.slots(config))
        self.world = world
        self.now = 1_000_000.0
        # Registered just now, as setup notes.
        home_runner.save_seen(
            home_runner.state_path(),
            {
                home_runner.runner_dir(slot).name: self.now
                for slot in home_runner.slots(config)
            },
        )
        self.client, self.send = github(world.routes())
        self.said: list[str] = []
        self.started: list[Slot] = []
        self.stopped: list[Slot] = []
        self.processes: dict[Slot, FakeProcess] = {}
        self.scheduler = home_runner.Scheduler(
            config,
            {"octo": self.client},
            start=self.start,
            stop=lambda slot, _process: self.stopped.append(slot),
            say=self.said.append,
            clock=lambda: self.now,
            spawn=Done,
            budget=home_runner.HOME / "budget.json",
        )

    def start(self, slot: Slot) -> FakeProcess:
        """Record the start; a process that runs until the test says otherwise."""
        self.started.append(slot)
        self.processes[slot] = FakeProcess()
        return self.processes[slot]

    def tick(self, seconds: float = 20.0) -> list[str]:
        """Move the clock, run a round, and return what it said."""
        self.now += seconds
        before = len(self.said)
        self.scheduler.tick()
        return self.said[before:]

    def running(self) -> dict[Slot, str]:
        """Each running slot and why."""
        return {slot: entry.purpose for slot, entry in self.scheduler.running.items()}


SCALING = Config(repos=(POC, PI), per_repo=3, machine="desk", capacity=4)


@pytest.mark.usefixtures("home")
def test_one_runner_per_repo_runs_all_the_time() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    assert harness.said == [
        (
            "desk: one runner up for each of 2 scope(s), up to 4 at once, each up "
            "to 3072 MiB, counted as 2 CPUs"
        )
    ]
    assert harness.running() == {Slot(POC, 1): "warm", Slot(PI, 1): "warm"}
    world.online(POC, "desk-1")
    world.online(PI, "desk-1")
    # Nothing queued: nothing more starts, and nothing is said after routing.
    harness.tick()
    assert harness.tick() == []
    assert harness.started == [Slot(POC, 1), Slot(PI, 1)]


@pytest.mark.usefixtures("home")
def test_more_repos_than_room_runs_no_more_than_room() -> None:
    world = World()
    harness = Harness(replace(SCALING, capacity=1), world)
    harness.scheduler.begin()
    assert harness.said[0] == (
        f"desk: room for 1 runner(s) at once, fewer than the 2 scopes, so none "
        f"here for {PI}: their jobs go to GitHub's runners "
        "(CI_RUNNER=ubuntu-latest) unless another machine's runners serve them. "
        "Give the machine more memory, or serve fewer repositories here."
    )
    assert harness.running() == {Slot(POC, 1): "warm"}
    # PI has no runner here, so its jobs go to GitHub; with one runner each,
    # nothing reads either's jobs.
    world.online(POC, "desk-1")
    world.runners[PI] = []
    assert harness.tick() == [
        f"{POC}: CI_RUNNER=home-pc",
        f"{PI}: CI_RUNNER=ubuntu-latest",
    ]
    assert not any("/actions/runs" in call[1] for call in harness.send.calls)


@pytest.mark.usefixtures("home")
def test_queued_jobs_start_stopped_runners_oldest_first_while_there_is_room() -> None:
    world = World()
    harness = Harness(replace(SCALING, capacity=3), world)
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.online(PI, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["2026-12-18T10:05:00Z", "2026-12-18T10:06:00Z"]
    world.queued[PI] = ["2026-12-18T10:01:00Z"]
    said = harness.tick()
    # Room for one more: PI's job has waited longest.
    assert said[-1:] == [f"{PI}: starting runner 2 (desk-2): 1 job(s) queued"]
    assert harness.running()[Slot(PI, 2)] == "demand"
    # Still starting, so it is not started again; no room for POC's.
    assert harness.tick() == []
    assert len(harness.running()) == 3


@pytest.mark.usefixtures("home")
def test_an_idle_runner_takes_a_queued_job_before_another_starts() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    world.queued[POC] = ["2026-12-18T10:05:00Z", "2026-12-18T10:06:00Z"]
    said = harness.tick()
    assert said[-1] == f"{POC}: starting runner 2 (desk-2): 2 job(s) queued"
    assert Slot(POC, 3) not in harness.running()


@pytest.mark.usefixtures("home")
def test_an_extra_runner_stops_once_idle_five_minutes_never_with_a_job() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["2026-12-18T10:05:00Z"]
    harness.tick()
    world.queued[POC] = []
    # desk-2 takes the job, and keeps it for ten minutes.
    world.online(POC, "desk-1", "desk-2", busy={"desk-1", "desk-2"})
    for _ in range(30):
        assert not any("stopping" in line for line in harness.tick())
    world.online(POC, "desk-1", "desk-2")
    assert harness.tick(60) == []
    # Idle five minutes since its job, but a job lands as it is about to stop.
    world.busy_now["desk-2"] = True
    assert harness.tick(240) == []
    world.busy_now["desk-2"] = False
    assert harness.tick(240) == []
    said = harness.tick(60)
    assert said == [f"{POC}: stopping runner 2 (desk-2): no job for 5 minutes"]
    assert harness.stopped == [Slot(POC, 2)]
    # The warm runner is never stopped for being idle.
    assert harness.tick(3600) == []
    assert Slot(POC, 1) in harness.running()


@pytest.mark.usefixtures("home")
def test_an_extra_runner_waits_while_its_repo_has_jobs_queued() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["2026-12-18T10:05:00Z", "2026-12-18T10:06:00Z"]
    harness.tick()
    world.online(POC, "desk-1", "desk-2", "desk-3", busy={"desk-1", "desk-2"})
    # desk-3 is idle, but one job still waits (for another label's machine,
    # say): it stays.
    world.queued[POC] = ["2026-12-18T10:06:00Z"]
    assert harness.tick(600) == []
    # Unsure whether it has a job: it stays.
    world.queued[POC] = []
    world.busy_now["desk-3"] = OSError("network")
    assert harness.tick(600) == []
    assert Slot(POC, 3) in harness.running()


@pytest.mark.usefixtures("home")
def test_runners_that_exit_are_restarted_if_warm_and_let_go_if_not() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["2026-12-18T10:05:00Z"]
    harness.tick()
    world.queued[POC] = []
    harness.processes[Slot(POC, 1)].code = 1
    harness.processes[Slot(POC, 2)].code = 1
    said = harness.tick()
    assert said[:2] == [
        f"{POC}: runner 1 exited; restarting it",
        f"{POC}: runner 2 exited",
    ]
    assert harness.running()[Slot(POC, 1)] == "warm"
    assert Slot(POC, 2) not in harness.running()


@pytest.mark.usefixtures("home")
def test_a_runner_github_removed_is_stopped_and_marked_for_setup() -> None:
    world = World()
    config = Config(repos=(POC,), per_repo=2, machine="desk")
    harness = Harness(config, world)
    harness.scheduler.begin()
    # GitHub dropped desk-1, the runner that runs all the time.
    world.runners[POC] = [{**runner("desk-2", "offline"), "id": "desk-2"}]
    said = harness.tick()
    assert said[0].startswith(f"{POC}: runner 1 (desk-1) is no longer registered")
    assert "setup octo" in said[0]
    assert harness.stopped == [Slot(POC, 1)]
    assert home_runner.unregistered(config) == [Slot(POC, 1)]
    # desk-2 takes its place.
    assert harness.running() == {Slot(POC, 2): "warm"}


@pytest.mark.usefixtures("home")
def test_a_runner_offline_a_week_is_started_until_github_sees_it() -> None:
    world = World()
    harness = Harness(Config(repos=(POC,), per_repo=3, machine="desk"), world)
    state = home_runner.state_path()
    state.unlink()
    home_runner.save_seen(
        state, {"octo--poc--2": harness.now - 8 * 86400, "octo--poc--3": harness.now}
    )
    harness.scheduler = home_runner.Scheduler(
        harness.scheduler.config,
        {"octo": harness.client},
        start=harness.start,
        stop=lambda slot, _process: harness.stopped.append(slot),
        say=harness.said.append,
        clock=lambda: harness.now,
        spawn=Done,
    )
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    said = harness.tick()
    assert said[-1] == (
        f"{POC}: starting runner 2 (desk-2): offline a week or more; GitHub "
        "removes one at 14 days"
    )
    # One at a time.
    assert harness.tick() == []
    world.online(POC, "desk-1", "desk-2")
    said = harness.tick()
    assert said == [
        f"{POC}: stopping runner 2 (desk-2): GitHub has seen it, so keeps it registered"
    ]
    assert home_runner.load_seen(state)["octo--poc--2"] == harness.now
    # desk-3 is not due for a week.
    assert harness.tick() == []
    harness.now += 7 * 86400
    world.online(POC, "desk-1")
    said = harness.tick()
    assert said[-1].startswith(f"{POC}: starting runner 3 (desk-3)")
    # It never comes online: it is stopped after five minutes all the same,
    # and not tried again for six hours.
    said = harness.tick(300)
    assert said[0] == f"{POC}: stopping runner 3 (desk-3): it did not come online"
    # desk-2 is due again by now, so takes its turn.
    assert said[1].startswith(f"{POC}: starting runner 2 (desk-2)")
    world.online(POC, "desk-1", "desk-2")
    assert harness.tick()[0].startswith(f"{POC}: stopping runner 2 (desk-2)")
    world.online(POC, "desk-1")
    assert harness.tick() == []
    said = harness.tick(6 * 3600)
    assert said[-1].startswith(f"{POC}: starting runner 3 (desk-3)")


@pytest.mark.usefixtures("home")
def test_keepalive_waits_for_room() -> None:
    world = World()
    harness = Harness(replace(SCALING, capacity=2), world)
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    world.online(PI, "desk-1")
    # Nothing was ever seen of the stopped runners, but there is no room.
    assert not any("starting" in line for line in harness.tick())


@pytest.mark.usefixtures("home")
def test_routing_reads_the_variable_on_change_and_once_a_minute() -> None:
    world = World()
    config = Config(repos=(POC,), per_repo=1, machine="desk")
    harness = Harness(config, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    variable = f"/repos/{POC}/actions/variables/CI_RUNNER"

    def reads() -> int:
        return sum(
            1
            for method, path, _ in harness.send.calls
            if method == "GET" and path == variable
        )

    assert harness.tick() == [f"{POC}: CI_RUNNER=home-pc"]
    assert reads() == 1
    harness.tick()
    assert reads() == 1
    # Another machine's release.ps1 hands it back; the third round reads it.
    harness.send.variables[variable] = "ubuntu-latest"
    assert harness.tick() == [f"{POC}: CI_RUNNER=home-pc"]
    assert reads() == 2
    # Going offline is a change: read and set at once.
    world.runners[POC] = [runner("desk-1", "offline")]
    assert harness.tick() == [f"{POC}: CI_RUNNER=ubuntu-latest"]
    # A failed set is tried again next round.
    harness.send.routes[variable_path(POC)] = http_error(500)
    world.online(POC, "desk-1")
    assert harness.tick()[0].startswith(f"{POC}: could not set CI_RUNNER")
    del harness.send.routes[variable_path(POC)]
    assert harness.tick() == [f"{POC}: CI_RUNNER=home-pc"]


@pytest.mark.usefixtures("home")
def test_a_token_without_actions_read_is_said_once_and_tried_again_later() -> None:
    world = World()
    config = Config(repos=(POC,), per_repo=2, machine="desk")
    harness = Harness(config, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    runs = ("GET", f"/repos/{POC}/actions/runs?per_page=20")
    harness.send.routes[runs] = http_error(403)
    said = harness.tick()
    assert said[-1].endswith("repository permission Actions (Read-only)")
    asked = len([call for call in harness.send.calls if call[1] == runs[1]])
    for _ in range(59):
        assert harness.tick() == []
    assert len([call for call in harness.send.calls if call[1] == runs[1]]) == asked
    # Tried again after 60 rounds, without saying it again.
    assert harness.tick() == []
    assert len([call for call in harness.send.calls if call[1] == runs[1]]) == asked + 1
    # By the next try the token may, so it is read every round from then on.
    del harness.send.routes[runs]
    for _ in range(61):
        harness.tick()
    assert len([call for call in harness.send.calls if call[1] == runs[1]]) == asked + 3
    # Other failures are said once until they change.
    harness.send.routes[runs] = http_error(500)
    assert harness.tick()[-1].startswith(f"{POC}: could not read queued jobs")
    harness.send.routes[runs] = OSError("network")
    assert harness.tick()[-1] == f"{POC}: could not read queued jobs: network"
    assert harness.tick() == []


@pytest.mark.usefixtures("home")
def test_serve_polls_less_often_when_the_hours_requests_run_low() -> None:
    harness = Harness(SCALING, World())
    assert harness.scheduler.interval() == 25.0
    harness.client.remaining = 900
    assert harness.scheduler.interval() == 75.0
    assert harness.scheduler.interval() == 75.0
    harness.client.remaining = 4000
    assert harness.scheduler.interval() == 25.0
    assert harness.said == [
        "few GitHub requests left this hour: polling less often",
        "GitHub requests recovered: polling as usual",
    ]


@pytest.mark.usefixtures("home")
def test_an_hour_idle_costs_almost_none_of_the_hours_requests() -> None:
    world = World()
    config = Config(
        repos=(POC, PI, "octo/ko", "octo/inv"), per_repo=6, machine="desk", capacity=6
    )
    harness = Harness(config, world)
    for repo in config.repos:
        world.runners.setdefault(repo, [])
        world.queued.setdefault(repo, [])
    harness.send.routes.update(world.routes())
    harness.scheduler.begin()
    for repo in config.repos:
        world.online(repo, "desk-1")
    for _ in range(int(3600 // home_runner.POLL_SECONDS)):
        harness.tick()
    # Only the first round's lists and the variables' first reads and sets
    # count (20 when written); all else is answered 304 (over 1300).
    assert harness.client.counted < 50
    assert harness.send.not_modified > 1000


@pytest.mark.usefixtures("home")
def test_an_hour_without_etags_stays_under_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Were 304s to count after all: the steady state's requests an hour.
    monkeypatch.setattr(home_runner, "ETAG_CACHE", 0)
    world = World()
    # Three runners each: one up, two to start for jobs, so runs are read.
    config = Config(
        repos=(POC, PI, "octo/ko", "octo/inv"), per_repo=6, machine="desk", capacity=6
    )
    for repo in config.repos:
        world.runners.setdefault(repo, [])
        world.queued.setdefault(repo, [])
    harness = Harness(config, world)
    harness.send.routes.update(world.routes())
    harness.scheduler.begin()
    for repo in config.repos:
        world.online(repo, "desk-1")
    rounds = int(3600 // home_runner.POLL_SECONDS)
    for _ in range(rounds):
        harness.tick()
    # Per round: 4 runner lists and 4 run lists; each variable read every
    # third round, plus the first round's reads and sets.
    steady = rounds * 8 + rounds // home_runner.ROUTE_EVERY * 4
    assert steady <= harness.client.counted <= steady + 12
    # 1352 when written.
    assert harness.client.counted < 1500


def test_queued_jobs_counts_only_jobs_waiting_for_the_label() -> None:
    world = World()
    world.queued[POC] = ["b", "a"]
    client, _send = github(world.routes())
    world.jobs_running[POC] = 2
    assert home_runner.queued_jobs(client, POC, "home-pc") == (["b", "a"], 2)
    assert home_runner.queued_jobs(client, PI, "home-pc") == ([], 0)


@pytest.mark.usefixtures("home")
def test_an_extra_runner_stops_only_after_its_repo_has_been_quiet_five_minutes() -> (
    None
):
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["2026-12-18T10:05:00Z"]
    harness.tick()
    # desk-2 takes the job and is done with it at once, but desk-1's job
    # runs on: a job running in the repository can start more.
    world.queued[POC] = []
    world.jobs_running[POC] = 1
    world.online(POC, "desk-1", "desk-2", busy={"desk-1"})
    assert harness.tick(600) == []
    # It ends: five minutes more before desk-2 stops.
    world.jobs_running[POC] = 0
    world.online(POC, "desk-1", "desk-2")
    assert harness.tick(240) == []
    # Read afresh just before stopping, without the ETag, a job has been
    # queued since the round's own read: it stays.
    runs = ("GET", f"/repos/{POC}/actions/runs?per_page=20")
    usual = harness.send.routes[runs]
    reads: list[int] = []

    def late() -> Any:
        reads.append(1)
        if len(reads) == 2:
            world.queued[POC] = ["late"]
        return usual()

    harness.send.routes[runs] = late
    assert harness.tick(60) == []
    assert Slot(POC, 2) in harness.running()
    last = [r for r in harness.send.requests if r.full_url.endswith(runs[1])][-1]
    assert not last.get_header("If-none-match")
    # Five quiet minutes from that job, it stops.
    harness.send.routes[runs] = usual
    world.queued[POC] = []
    assert harness.tick(240) == []
    said = harness.tick(60)
    assert said == [f"{POC}: stopping runner 2 (desk-2): no job for 5 minutes"]


@pytest.mark.usefixtures("home")
def test_an_extra_runner_stays_while_its_repos_jobs_cannot_be_read() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["2026-12-18T10:05:00Z"]
    harness.tick()
    world.queued[POC] = []
    world.online(POC, "desk-1", "desk-2")
    runs = ("GET", f"/repos/{POC}/actions/runs?per_page=20")
    harness.send.routes[runs] = http_error(502)
    assert harness.tick(600) == [
        f"{POC}: could not read queued jobs: HTTP Error 502: error"
    ]
    assert Slot(POC, 2) in harness.running()


@pytest.mark.usefixtures("home")
def test_stopping_runs_beside_the_rounds_and_takes_room_until_done() -> None:
    world = World()
    threads: list[Pending] = []

    def spawn(work: Callable[[], None]) -> Pending:
        threads.append(Pending(work))
        return threads[-1]

    harness = Harness(replace(SCALING, capacity=3), world)
    harness.scheduler._spawn = spawn
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["a"]
    harness.tick()
    world.queued[POC] = []
    world.online(POC, "desk-1", "desk-2")
    harness.tick(240)
    said = harness.tick(60)
    assert said == [f"{POC}: stopping runner 2 (desk-2): no job for 5 minutes"]
    # The round did not wait for it to stop.
    assert harness.stopped == []
    assert harness.scheduler.stopping == {Slot(POC, 2): threads[0]}
    # While it stops it takes room: of 3, two warm and it.
    world.queued[POC] = ["b"]
    world.online(POC, "desk-1", busy={"desk-1"})
    assert harness.tick() == []
    threads[0].finish()
    # Once stopped, its room is free again; desk-2 is stopped, so may start.
    assert harness.tick() == [f"{POC}: starting runner 2 (desk-2): 1 job(s) queued"]
    # end waits for every stop: the three running.
    harness.scheduler.end()
    assert len(threads) == 4
    assert all(thread.joined for thread in threads[1:])
    threads[0].join()  # done already: nothing more to do
    assert harness.scheduler.stopping == {}


class Pending:
    """A thread that does its work when the test says."""

    def __init__(self, work: Callable[[], None]) -> None:
        """Hold the work."""
        self.work: Callable[[], None] | None = work
        self.joined = False

    def finish(self) -> None:
        """Do the work: the thread ends."""
        if self.work:
            self.work()
        self.work = None

    def is_alive(self) -> bool:
        """Until finished."""
        return self.work is not None

    def join(self, timeout: float | None = None) -> None:
        """Finish."""
        del timeout
        self.finish()
        self.joined = True


def test_in_thread_runs_the_work_beside_the_caller() -> None:
    done = threading.Event()
    thread = home_runner.in_thread(done.set)
    thread.join()
    assert done.is_set()
    assert not thread.is_alive()


@pytest.mark.usefixtures("home")
def test_a_rate_limit_is_waited_out_not_taken_for_a_missing_permission() -> None:
    world = World()
    harness = Harness(replace(SCALING, repos=(POC,)), world)
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    runs = ("GET", f"/repos/{POC}/actions/runs?per_page=20")
    harness.send.routes[runs] = limit_error(
        x_ratelimit_remaining="0", x_ratelimit_reset=str(int(harness.now) + 20 + 120)
    )
    said = harness.tick()
    assert said[-1] == (
        f"{POC}: could not read queued jobs: GitHub's rate limit; waiting 120s"
    )
    assert harness.client.remaining == 0
    asked = len([call for call in harness.send.calls if call[1] == runs[1]])
    # Not read again until then.
    for _ in range(4):
        harness.tick()
    assert len([call for call in harness.send.calls if call[1] == runs[1]]) == asked
    del harness.send.routes[runs]
    harness.tick(60)
    assert len([call for call in harness.send.calls if call[1] == runs[1]]) == asked + 1


def test_rate_limited_tells_a_limit_from_a_refusal() -> None:
    now = 1000.0
    assert home_runner.rate_limited(http_error(500), now) is None
    assert home_runner.rate_limited(http_error(403), now) is None
    assert (
        home_runner.rate_limited(limit_error(body=b"Resource not accessible"), now)
        is None
    )
    # Out of requests: until the hour resets, or at least a round.
    assert (
        home_runner.rate_limited(
            limit_error(x_ratelimit_remaining="0", x_ratelimit_reset="1300"), now
        )
        == 300.0
    )
    assert (
        home_runner.rate_limited(
            limit_error(x_ratelimit_remaining="0", x_ratelimit_reset="1001"), now
        )
        == home_runner.POLL_SECONDS
    )
    # A secondary limit says so; Retry-After says how long.
    secondary = b'{"message": "You have exceeded a secondary rate limit."}'
    assert (
        home_runner.rate_limited(limit_error(body=secondary, retry_after="90"), now)
        == 90.0
    )
    assert home_runner.rate_limited(limit_error(body=secondary), now) == 60.0
    assert home_runner.rate_limited(limit_error(429), now) == 60.0
    # One whose body cannot be read is a refusal.
    closed = io.BytesIO()
    closed.close()
    unreadable = urllib.error.HTTPError(API, 403, "error", Message(), closed)
    assert home_runner.rate_limited(unreadable, now) is None


def test_save_seen_keeps_the_later_time_of_each(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    assert home_runner.save_seen(path, {"a": 5.0, "b": 1.0}) == {"a": 5.0, "b": 1.0}
    assert home_runner.save_seen(path, {"a": 3.0, "c": 2.0}) == {
        "a": 5.0,
        "b": 1.0,
        "c": 2.0,
    }
    assert home_runner.load_seen(path) == {"a": 5.0, "b": 1.0, "c": 2.0}
    # Nothing left behind but the lock.
    assert sorted(entry.name for entry in tmp_path.iterdir()) == [
        "state.json",
        "state.lock",
    ]


@pytest.mark.usefixtures("home")
def test_serve_keeps_what_setup_notes_while_it_runs() -> None:
    world = World()
    harness = Harness(replace(SCALING, repos=(POC,)), world)
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    harness.tick()
    state = home_runner.state_path()
    # setup registers a runner as serve runs.
    home_runner.save_seen(state, {"octo--poc--9": harness.now + 5})
    harness.tick(3600)
    seen = home_runner.load_seen(state)
    assert seen["octo--poc--9"] == harness.now - 3600 + 5
    assert seen["octo--poc--1"] == harness.now
    assert harness.scheduler.seen["octo--poc--9"] == harness.now - 3600 + 5


@pytest.mark.usefixtures("home")
def test_a_keepalive_runner_waits_for_jobs_or_without_actions_trusts_github() -> None:
    world = World()
    config = Config(repos=(POC,), per_repo=2, machine="desk")
    harness = Harness(config, world)
    state = home_runner.state_path()
    state.unlink()
    home_runner.save_seen(state, {"octo--poc--2": harness.now - 8 * 86400})
    harness.scheduler = home_runner.Scheduler(
        config,
        {"octo": harness.client},
        start=harness.start,
        stop=lambda slot, _process: harness.stopped.append(slot),
        say=harness.said.append,
        clock=lambda: harness.now,
        spawn=Done,
    )
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    assert harness.tick()[-1].startswith(f"{POC}: starting runner 2 (desk-2)")
    # Online, but a job waits that it may be about to take: it stays.
    world.online(POC, "desk-1", "desk-2", busy={"desk-1"})
    world.queued[POC] = ["a"]
    assert harness.tick() == []
    # Read afresh just before stopping, a job waits: it stays.
    runs = ("GET", f"/repos/{POC}/actions/runs?per_page=20")
    usual = harness.send.routes[runs]
    reads: list[int] = []

    def late() -> Any:
        reads.append(1)
        world.queued[POC] = ["b"] if len(reads) == 2 else []
        return usual()

    harness.send.routes[runs] = late
    assert harness.tick() == []
    assert Slot(POC, 2) in harness.running()
    # With a token that may not read runs, GitHub's word on the runner is all
    # there is.
    harness.send.routes[runs] = http_error(403)
    said = harness.tick()
    assert said[0].endswith("repository permission Actions (Read-only)")
    assert said[1] == (
        f"{POC}: stopping runner 2 (desk-2): GitHub has seen it, so keeps it registered"
    )


@pytest.mark.usefixtures("home")
def test_setup_unregisters_runners_this_machine_no_longer_runs() -> None:
    config = Config(repos=(POC,), per_repo=1, machine="desk")
    register(Slot(POC, 1), Slot(POC, 2), Slot(POC, 3))
    # Not a runner's directory, or not registered: not touched.
    (home_runner.HOME / "runners" / "octo--poc--x").mkdir()
    (home_runner.HOME / "runners" / "octo--poc--7").mkdir()
    assert home_runner.leftover(config) == [Slot(POC, 2), Slot(POC, 3)]
    client, _send = github(
        {("POST", f"/repos/{POC}/actions/runners/remove-token"): {"token": "r"}}
    )
    ran: list[list[str]] = []
    said: list[str] = []
    home_runner.setup(
        config,
        client,
        "octo",
        run=ran.append,
        say=said.append,
        ready=lambda _config: None,
    )
    assert said == [
        f"{POC}: runner 2 removed: more than this machine can run",
        f"{POC}: runner 3 removed: more than this machine can run",
    ]
    assert [command[-3:] for command in ran] == [["remove", "--token", "r"]] * 2
    assert home_runner.leftover(config) == []
    assert (home_runner.HOME / "runners" / "octo--poc--7").exists()


@pytest.mark.usefixtures("home")
def test_remove_unregisters_leftover_runners_too() -> None:
    config = Config(repos=(POC,), per_repo=1, machine="desk")
    register(Slot(POC, 1), Slot(POC, 2))
    client, _send = github(
        {("POST", f"/repos/{POC}/actions/runners/remove-token"): {"token": "r"}}
    )
    said: list[str] = []
    home_runner.remove(
        config,
        client,
        "octo",
        run=lambda _c: None,
        say=said.append,
        ready=lambda _c: None,
    )
    assert said[-2:] == [f"{POC}: runner 1 removed", f"{POC}: runner 2 removed"]


# --- the budget: how much of the machine the runners may use, live ---------


def set_budget(**fields: Any) -> None:
    home_runner.save_budget(
        home_runner.HOME / "budget.json", home_runner.Budget(**fields)
    )


ROOM_FOR_2 = 2 * 3072 + 2048  # MiB: two jobs' share, and what is kept back


def test_budget_room_and_words() -> None:
    config = Config(repos=(POC,), capacity=6)
    assert Budget().room(config) == 6
    assert Budget().describe() == "the whole machine"
    assert Budget(memory_mib=ROOM_FOR_2).room(config) == 2
    assert Budget(cpus=6).room(config) == 3
    assert Budget(memory_mib=ROOM_FOR_2, cpus=6).describe() == "8192 MiB, 6 CPUs"
    assert Budget(cpus=0.5).describe() == "0.5 CPUs"
    # At least one, unless paused; never more than the machine.
    assert Budget(memory_mib=1024).room(config) == 1
    assert Budget(memory_mib=10**6).room(config) == 6
    assert Budget(cpus=6, paused=True).room(config) == 0
    assert Budget(cpus=6, paused=True).describe() == "paused (6 CPUs when resumed)"


def test_load_budget(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    assert home_runner.load_budget(path) == home_runner.Budget()
    home_runner.save_budget(path, home_runner.Budget(4096, 2.5, paused=True))
    assert home_runner.load_budget(path) == home_runner.Budget(4096, 2.5, paused=True)
    assert [entry.name for entry in tmp_path.iterdir()] == ["budget.json"]
    for text, says in (
        ('{"memory_mib": "4g"}', "memory_mib must be a whole number"),
        ('{"memory_mib": 0}', "memory_mib must be a whole number"),
        ('{"paused": "yes"}', "paused must be true or false"),
        ('{"cpus": -1}', "cpus must be a number above 0"),
        ("{", "Expecting"),
        ("null", "must be a JSON object, not NoneType"),
        ("[]", "must be a JSON object, not list"),
        ("5", "must be a JSON object, not int"),
    ):
        path.write_text(text)
        with pytest.raises(ValueError, match=says):
            home_runner.load_budget(path)


@pytest.mark.usefixtures("home")
def test_a_smaller_budget_drains_runners_without_cutting_a_job_off() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["a", "b"]
    harness.tick()
    assert set(harness.running()) == {
        Slot(POC, 1),
        Slot(PI, 1),
        Slot(POC, 2),
        Slot(POC, 3),
    }
    # Room for two now: desk-2 has a job, desk-3 none.
    set_budget(memory_mib=ROOM_FOR_2)
    world.queued[POC] = []
    world.online(POC, "desk-1", "desk-2", "desk-3", busy={"desk-1", "desk-2"})
    assert harness.tick() == [
        (
            "budget: the whole machine -> 8192 MiB: room for 2 of this machine's 4 "
            "runner(s) at once (was 4)"
        ),
        f"{POC}: stopping runner 3 (desk-3): over the budget",
    ]
    # desk-2 finishes its job, then stops; the budget is said only once.
    world.online(POC, "desk-1", "desk-2", busy={"desk-1"})
    assert harness.tick() == [f"{POC}: stopping runner 2 (desk-2): over the budget"]
    assert set(harness.running()) == {Slot(POC, 1), Slot(PI, 1)}
    # Room again: jobs start runners as before.
    set_budget()
    world.queued[POC] = ["c"]
    world.online(POC, "desk-1", busy={"desk-1"})
    said = harness.tick()
    assert said[0].startswith("budget: 8192 MiB -> the whole machine: room for 4")
    assert said[1] == f"{POC}: starting runner 2 (desk-2): 1 job(s) queued"


@pytest.mark.usefixtures("home")
def test_pausing_sends_new_jobs_elsewhere_and_stops_once_jobs_are_done() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    world.online(PI, "desk-1")
    harness.tick()
    set_budget(paused=True)
    # A job already waits for POC's runner: it runs here, then the runner stops.
    world.queued[POC] = ["a"]
    assert harness.tick() == [
        (
            "budget: the whole machine -> paused (the whole machine when "
            "resumed): room for 0 of this machine's 4 runner(s) at once (was 4)"
        ),
        f"{POC}: CI_RUNNER=ubuntu-latest",
        f"{PI}: CI_RUNNER=ubuntu-latest",
        f"{PI}: stopping runner 1 (desk-1): paused",
    ]
    world.queued[POC] = []
    assert harness.tick() == [f"{POC}: stopping runner 1 (desk-1): paused"]
    assert harness.running() == {}
    assert harness.tick() == []
    set_budget()
    said = harness.tick()
    assert said[1:] == [f"{POC}: CI_RUNNER=home-pc", f"{PI}: CI_RUNNER=home-pc"]
    assert harness.running() == {Slot(POC, 1): "warm", Slot(PI, 1): "warm"}


@pytest.mark.usefixtures("home")
def test_a_budget_below_one_each_keeps_the_first_scopes_one() -> None:
    world = World()
    harness = Harness(SCALING, world)
    set_budget(memory_mib=5120)
    harness.scheduler.begin()
    assert harness.said[-1].startswith(
        "desk: one runner up for each of 1 scope(s), up to 1"
    )
    assert harness.running() == {Slot(POC, 1): "warm"}
    set_budget(memory_mib=ROOM_FOR_2)
    harness.tick()
    assert harness.running() == {Slot(POC, 1): "warm", Slot(PI, 1): "warm"}
    # Down to one again: PI's drains, and is not restarted when it exits.
    set_budget(memory_mib=5120)
    world.online(POC, "desk-1")
    world.online(PI, "desk-1", busy={"desk-1"})
    harness.tick()
    harness.processes[Slot(PI, 1)].code = 0
    said = harness.tick()
    assert f"{PI}: runner 1 exited" in said
    assert harness.running() == {Slot(POC, 1): "warm"}


@pytest.mark.usefixtures("home")
def test_a_budget_that_cannot_be_read_is_said_and_the_last_kept() -> None:
    harness = Harness(SCALING, World())
    set_budget(memory_mib=ROOM_FOR_2)
    harness.scheduler.begin()
    (home_runner.HOME / "budget.json").write_text("{")
    said = harness.tick()
    assert said[0].startswith("could not read the budget, so keeping the last:")
    assert not any("budget" in line for line in harness.tick())
    assert harness.scheduler.limit == 2
    # Written again, the same: nothing to say.
    set_budget(memory_mib=ROOM_FOR_2)
    set_budget(memory_mib=ROOM_FOR_2)
    assert not any("budget" in line for line in harness.tick())
    # Gone: the whole machine.
    (home_runner.HOME / "budget.json").unlink()
    assert harness.tick()[0].startswith("budget: 8192 MiB -> the whole machine")


@pytest.mark.usefixtures("home")
def test_a_keepalive_may_go_one_over_a_full_budget_while_nothing_waits() -> None:
    world = World()
    config = Config(repos=(POC,), per_repo=2, machine="desk")
    harness = Harness(config, world)
    state = home_runner.state_path()
    state.unlink()
    home_runner.save_seen(state, {"octo--poc--2": harness.now - 8 * 86400})
    set_budget(memory_mib=5120)
    harness.scheduler = home_runner.Scheduler(
        config,
        {"octo": harness.client},
        start=harness.start,
        stop=lambda slot, _process: harness.stopped.append(slot),
        say=harness.said.append,
        clock=lambda: harness.now,
        spawn=Done,
        budget=home_runner.HOME / "budget.json",
    )
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    # A job waits: not now.
    world.queued[POC] = ["a"]
    assert not any("starting" in line for line in harness.tick())
    world.queued[POC] = []
    said = harness.tick()
    assert said[-1].startswith(f"{POC}: starting runner 2 (desk-2): offline a week")
    assert len(harness.running()) == 2
    # It does not count for CI_RUNNER, and stops once GitHub sees it.
    world.online(POC, "desk-1", "desk-2")
    assert harness.tick() == [
        f"{POC}: stopping runner 2 (desk-2): GitHub has seen it, so keeps it registered"
    ]


@pytest.mark.usefixtures("home")
def test_no_keepalive_while_runners_drain_past_the_budget() -> None:
    world = World()
    harness = Harness(SCALING, world)
    state = home_runner.state_path()
    state.unlink()
    harness.scheduler = home_runner.Scheduler(
        SCALING,
        {"octo": harness.client},
        start=harness.start,
        stop=lambda slot, _process: harness.stopped.append(slot),
        say=harness.said.append,
        clock=lambda: harness.now,
        spawn=Done,
        budget=home_runner.HOME / "budget.json",
    )
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.online(PI, "desk-1", busy={"desk-1"})
    set_budget(memory_mib=5120)
    # Both warm runners have jobs: one drains, and nothing else starts.
    said = harness.tick()
    assert not any("starting" in line for line in said)


@pytest.mark.usefixtures("home")
def test_a_runner_over_the_budget_waits_for_a_job_seen_on_a_fresh_read() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1")
    world.online(PI, "desk-1")
    harness.tick()
    set_budget(paused=True)
    runs = ("GET", f"/repos/{PI}/actions/runs?per_page=20")
    usual = harness.send.routes[runs]
    reads: list[int] = []

    def late() -> Any:
        reads.append(1)
        world.queued[PI] = ["b"] if len(reads) == 2 else []
        return usual()

    harness.send.routes[runs] = late
    said = harness.tick()
    assert f"{PI}: stopping runner 1 (desk-1): paused" not in said
    assert f"{POC}: stopping runner 1 (desk-1): paused" in said


@pytest.mark.usefixtures("home")
def test_a_runner_over_the_budget_stops_under_steady_load_once_free() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["a", "b"]
    harness.tick()
    set_budget(memory_mib=ROOM_FOR_2)
    # Jobs keep coming, but desk-1, within the budget, takes them: desk-3,
    # free, stops at once; desk-2 once its job is done.
    world.queued[POC] = ["c"]
    world.online(POC, "desk-1", "desk-2", "desk-3", busy={"desk-1", "desk-2"})
    said = harness.tick()
    assert said[1:] == [f"{POC}: stopping runner 3 (desk-3): over the budget"]
    world.online(POC, "desk-1", "desk-2", busy={"desk-1"})
    world.busy_now["desk-2"] = True
    # GitHub, asked afresh, says it has just taken one: it stays.
    assert harness.tick() == []
    world.busy_now["desk-2"] = False
    assert harness.tick() == [f"{POC}: stopping runner 2 (desk-2): over the budget"]


@pytest.mark.usefixtures("home")
def test_a_runner_github_did_not_list_this_round_is_never_stopped() -> None:
    world = World()
    harness = Harness(SCALING, world)
    harness.scheduler.begin()
    world.online(POC, "desk-1", busy={"desk-1"})
    world.queued[POC] = ["a"]
    harness.tick()
    world.queued[POC] = []
    set_budget(memory_mib=ROOM_FOR_2)
    harness.send.routes[runners_path(POC)] = http_error(502)
    said = harness.tick()
    assert not any("stopping" in line for line in said)
    assert Slot(POC, 2) in harness.running()


@pytest.mark.usefixtures("home")
def test_budget_room_goes_to_scopes_with_a_runner_registered() -> None:
    harness = Harness(SCALING, World())
    for slot in home_runner.slots(SCALING):
        if slot.scope == POC:
            (home_runner.runner_dir(slot) / ".runner").unlink()
    set_budget(memory_mib=5120)
    harness.scheduler.begin()
    assert harness.running() == {Slot(PI, 1): "warm"}


def test_resize_sets_the_budget_and_cuts_it_to_the_machine(tmp_path: Path) -> None:
    config = Config(repos=(POC,), capacity=6)
    host = Host(cpus=12, memory_mib=28 * 1024, arch="x64")
    path = tmp_path / "budget.json"
    said: list[str] = []

    def resize(**given: Any) -> home_runner.Budget:
        said.clear()
        return home_runner.resize(config, host, path=path, say=said.append, **given)

    assert resize(memory="12g", cpus=6) == home_runner.Budget(12288, 6.0)
    assert said == [
        (
            "ceiling: 12 CPUs, 28672 MiB, room for 6 runner(s) at once; budget: "
            "12288 MiB, 6 CPUs, room for 3"
        ),
        "serve takes it in within half a minute",
    ]
    # Only what is given changes.
    assert resize(cpus=4) == home_runner.Budget(12288, 4.0)
    assert resize(paused=True) == home_runner.Budget(12288, 4.0, paused=True)
    assert said[-1].startswith("paused: no new job comes here")
    assert resize() == home_runner.Budget(12288, 4.0, paused=True)
    assert resize(paused=False, whole=True) == home_runner.Budget()
    # Past the machine: all of it.
    assert resize(memory="64g", cpus=16) == home_runner.Budget()
    assert said[:2] == [
        "65536 MiB is more than this machine's 28672: using all of it",
        "16 CPUs is more than this machine's 12: using all of it",
    ]
    assert resize(memory="28g") == home_runner.Budget()
    assert len(said) == 1  # exactly the machine: said as is, nothing changed
    with pytest.raises(ValueError, match="memory must be like 4g"):
        resize(memory="12GB")
    with pytest.raises(ValueError, match="cpus must be a number above 0"):
        resize(cpus=0.0)
    # An unreadable budget is written over, even with the whole machine,
    # which would otherwise be no change: serve must not keep the old.
    path.write_text("{")
    assert resize() == home_runner.Budget()
    assert home_runner.load_budget(path) == home_runner.Budget()
    assert said[-1] == "serve takes it in within half a minute"
    path.write_text("{")
    assert resize(cpus=2) == home_runner.Budget(cpus=2.0)
    assert said[0].startswith("the budget is unreadable, so starting from the whole")


@pytest.mark.usefixtures("home")
def test_main_resizes(
    etc: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert home_runner.main(["resize", "--memory", "8g", "--pause"]) == 0
    assert home_runner.load_budget(etc / "budget.json") == home_runner.Budget(
        8192, None, paused=True
    )
    assert "budget: paused (8192 MiB when resumed), room for 0" in (
        capsys.readouterr().out
    )
    assert home_runner.main(["resize", "--resume", "--max"]) == 0
    assert home_runner.load_budget(etc / "budget.json") == home_runner.Budget()
    for wrong in (
        ["--max", "--cpus", "2"],
        ["--memory", "8GB"],
        ["--pause", "--resume"],
    ):
        with pytest.raises(SystemExit):
            home_runner.main(["resize", *wrong])
    shown: list[home_runner.Budget | None] = []
    monkeypatch.setattr(home_runner, "_connect", lambda: (None, {}))
    monkeypatch.setattr(
        home_runner,
        "status",
        lambda _config, _clients, _say, budget=None: shown.append(budget),
    )
    assert home_runner.main(["resize", "--cpus", "4", "--status"]) == 0
    assert shown == [home_runner.Budget(cpus=4.0)]
    # status reads the budget; one it cannot read is said, and the whole used.
    (etc / "budget.json").write_text("{")
    assert home_runner.main(["status"]) == 0
    assert shown[-1] == home_runner.Budget()
    assert "the budget is unreadable" in capsys.readouterr().err


# --- stop, status ----------------------------------------------------------


class Pids:
    """os.kill for one pid that exits after a number of checks, or never."""

    def __init__(self, pid: int, checks_alive: int) -> None:
        """Pid is alive for checks_alive signal-0 checks."""
        self.pid = pid
        self.checks_alive = checks_alive
        self.sent: list[int] = []

    def kill(self, pid: int, number: int) -> None:
        """Check or signal pid; any other pid does not exist."""
        if pid != self.pid:
            raise ProcessLookupError
        if number == 0:
            if self.checks_alive == 0:
                raise ProcessLookupError
            self.checks_alive -= 1
        else:
            self.sent.append(number)


def test_stop_releases_even_with_nothing_serving(tmp_path: Path) -> None:
    client, send = github()
    home_runner.stop(
        CONFIG, {"octo": client}, pidfile=tmp_path / "pid", say=lambda _: None
    )
    assert [method for method, _, _ in send.calls] == ["GET", "PATCH", "GET", "PATCH"]
    (tmp_path / "pid").write_text("7\n")
    pids = Pids(8, 0)
    home_runner.stop(
        CONFIG,
        {"octo": client},
        pidfile=tmp_path / "pid",
        kill=pids.kill,
        say=lambda _: None,
    )
    assert pids.sent == []


def test_stop_ends_serve(tmp_path: Path) -> None:
    (tmp_path / "pid").write_text("7\n")
    pids = Pids(7, 3)
    slept: list[float] = []
    home_runner.stop(
        CONFIG,
        {"octo": github()[0]},
        pidfile=tmp_path / "pid",
        kill=pids.kill,
        sleep=slept.append,
        say=lambda _: None,
    )
    assert pids.sent == [signal.SIGTERM]
    assert slept == [0.5, 0.5]


def test_stop_gives_up_on_serve_that_will_not_end(tmp_path: Path) -> None:
    (tmp_path / "pid").write_text("7\n")
    said: list[str] = []
    home_runner.stop(
        CONFIG,
        {"octo": github()[0]},
        pidfile=tmp_path / "pid",
        kill=Pids(7, 1000).kill,
        sleep=lambda _: None,
        say=said.append,
    )
    assert said[-1] == "serve (pid 7) is still running after 20s"


@pytest.mark.usefixtures("home")
def test_status() -> None:
    config = Config(repos=(f"{ORG}/a", POC, PI), org=ORG, machine="desk", pool=2)
    register(Slot(ORG, 1), Slot(ORG, 2))
    org, _ = github(
        {
            ("GET", f"/repos/{ORG}/a/actions/variables/CI_RUNNER"): {"value": "x"},
            runners_path(ORG): {
                "runners": [
                    {**runner("desk-1", "online"), "busy": True},
                    runner("desk-2", "online"),
                    runner("pi-1", "online"),
                ]
            },
        }
    )
    client, _ = github(
        {
            ("GET", f"/repos/{POC}/actions/variables/CI_RUNNER"): {"value": "home-pc"},
            ("GET", f"/repos/{PI}/actions/variables/CI_RUNNER"): http_error(404),
            runners_path(POC): runners("online"),
        }
    )
    said: list[str] = []
    home_runner.status(
        config,
        {ORG: org, "octo": client},
        said.append,
        home_runner.Budget(memory_mib=8 * 1024),
    )
    assert said == [
        (
            "desk (x64): 2 of 6 runner(s) registered; one per scope runs all the "
            "time, more as jobs queue, up to 2 at once (the budget: 8192 MiB; the "
            "machine has room for 1000), each up to 3072 MiB, counted as 2 CPUs"
        ),
        (
            f"{ORG}/a: CI_RUNNER=x, runners online ({ORG}'s pool); here 2 online, "
            "1 with a job"
        ),
        f"{POC}: CI_RUNNER=home-pc, runners online; here 0 online, 0 with a job",
        f"{PI}: CI_RUNNER=(unset), runners missing; here 0 online, 0 with a job",
    ]


# --- setup, remove, token --------------------------------------------------


def runner_tarball() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in (
            ("config.sh", "#!/bin/sh\n"),
            ("bin/installdependencies.sh", "#!/bin/sh\n"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(text)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(text.encode()))
    return buffer.getvalue()


def release_routes(
    data: bytes, digest: str | None = None, arch: str = "x64"
) -> dict[tuple[str, str], Any]:
    url = f"https://github.com/actions/runner/releases/download/v2.330.0/{arch}.tgz"
    return {
        ("GET", "/repos/actions/runner/releases/latest"): {
            "tag_name": "v2.330.0",
            "assets": [
                {"name": "actions-runner-osx-x64-2.330.0.tar.gz"},
                {
                    "name": f"actions-runner-linux-{arch}-2.330.0.tar.gz",
                    "browser_download_url": url,
                    "digest": digest or "sha256:" + hashlib.sha256(data).hexdigest(),
                },
            ],
        },
        ("GET", url.removeprefix(API)): data,
        ("POST", f"/repos/{PI}/actions/runners/registration-token"): {"token": "REG"},
        ("POST", "/repos/octo/ko/actions/runners/registration-token"): {"token": "KO"},
        ("POST", f"/orgs/{ORG}/actions/runners/registration-token"): {"token": "ORG"},
    }


def test_runner_release_checks_the_digest() -> None:
    data = runner_tarball()
    assert home_runner._runner_release(github(release_routes(data))[0], "x64") == (
        "2.330.0",
        data,
    )
    arm = github(release_routes(data, arch="arm64"))[0]
    assert home_runner._runner_release(arm, "arm64") == ("2.330.0", data)
    with pytest.raises(ValueError, match="is not the sha256:0 GitHub gives"):
        home_runner._runner_release(github(release_routes(data, "sha256:0"))[0], "x64")


def test_chown_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "c").write_text("")
    owned: list[str] = []
    monkeypatch.setattr(
        "os.lchown", lambda path, uid, gid: owned.append(f"{path}:{uid}:{gid}")
    )
    home_runner._chown_tree(tmp_path / "a", 100000)
    assert sorted(owned) == sorted(
        f"{tmp_path}/a{rest}:100000:100000" for rest in ("", "/b", "/b/c")
    )


def test_run_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(
        subprocess, "run", lambda command, **options: seen.append((command, options))
    )
    home_runner._run(["true"], cwd="/")
    assert seen == [(["true"], {"check": True, "cwd": "/"})]


def registered_as(command: list[str], directory: Path, name: str) -> list[str]:
    """The config.sh arguments of a docker run that registers a runner."""
    prefix = home_runner.in_container(CONFIG, directory, [], name)
    assert command[: len(prefix)] == prefix
    return command[len(prefix) :]


def test_setup_registers_repos_without_a_runner(home: Path) -> None:
    register(Slot(POC, 1))
    ran: list[list[str]] = []
    said: list[str] = []
    readied: list[Config] = []
    owned: list[tuple[Path, int]] = []
    config = Config(repos=(POC, PI, "octo/ko"), per_repo=1, machine="home-pc")
    home_runner.setup(
        config,
        github(release_routes(runner_tarball()))[0],
        "octo",
        run=ran.append,
        say=said.append,
        ready=readied.append,
        root=lambda: 100000,
        chown=lambda path, uid: owned.append((path, uid)),
    )
    assert readied == [config]
    directory = home / "runners" / "octo--pi--1"
    assert (directory / "config.sh").exists()
    assert owned[0] == (directory, 100000)
    command = registered_as(ran[0], directory, "home-runner-octo--pi--1")
    assert command[0] == "./config.sh"
    assert command[command.index("--token") + 1] == "REG"
    assert command[command.index("--url") + 1] == f"https://github.com/{PI}"
    assert command[command.index("--name") + 1] == "home-pc-1"
    assert command[command.index("--labels") + 1] == "home-pc,home-pc"
    assert command[command.index("--work") + 1] == "/home/runner/work"
    # Never takes over a runner of the same name: setup checks there is none.
    assert "--replace" not in command
    assert len(ran) == 2
    assert said == [
        "runner 2.330.0 (x64)",
        f"{PI}: runner 1 registered",
        "octo/ko: runner 1 registered",
    ]


def test_setup_registers_the_organizations_pool_with_its_token(home: Path) -> None:
    config = Config(repos=(f"{ORG}/a", PI), org=ORG, machine="desk", pool=2)
    ran: list[list[str]] = []
    said: list[str] = []
    home_runner.setup(
        config,
        github(release_routes(runner_tarball()))[0],
        ORG,
        run=ran.append,
        say=said.append,
        ready=lambda _c: None,
        root=lambda: 100000,
        chown=lambda _path, _uid: None,
    )
    command = registered_as(
        ran[1], home / "runners" / "family--2", "home-runner-family--2"
    )
    assert command[command.index("--url") + 1] == f"https://github.com/{ORG}"
    assert command[command.index("--token") + 1] == "ORG"
    assert command[command.index("--name") + 1] == "desk-2"
    assert command[command.index("--labels") + 1] == "home-pc,desk"
    # PI's runners wait for its own owner's setup token.
    assert said[1:] == [f"{ORG}: runner 1 registered", f"{ORG}: runner 2 registered"]


@pytest.mark.usefixtures("home")
def test_setup_refuses_a_name_another_machine_registered() -> None:
    config = Config(repos=(f"{ORG}/a",), org=ORG, machine="desk", pool=2)
    register(Slot(ORG, 1))
    client, _send = github(
        {runners_path(ORG): {"runners": [runner("desk-2", "offline")]}}
    )
    with pytest.raises(
        SystemExit, match=f"{ORG} already has a runner named desk-2.*-Machine"
    ):
        home_runner.setup(
            config,
            client,
            ORG,
            run=lambda _c: pytest.fail("ran"),
            ready=lambda _c: pytest.fail("readied"),
        )


@pytest.mark.usefixtures("home")
def test_setup_with_every_runner_registered() -> None:
    register(*home_runner.slots(CONFIG))
    said: list[str] = []
    home_runner.setup(CONFIG, github()[0], "octo", say=said.append)
    assert said == ["octo: every runner is registered"]


@pytest.mark.usefixtures("home")
def test_remove_unregisters_and_deletes_an_owners_runners() -> None:
    config = Config(repos=(f"{ORG}/a", POC, PI), org=ORG, per_repo=1, pool=1)
    registered = home_runner.runner_dir(Slot(POC, 1))
    register(Slot(POC, 1), Slot(ORG, 1))
    client, send = github(
        {
            ("POST", f"/repos/{POC}/actions/runners/remove-token"): {"token": "RM"},
            ("DELETE", f"/repos/{PI}/actions/variables/CI_RUNNER"): http_error(404),
        }
    )
    ran: list[list[str]] = []
    readied: list[Config] = []
    home_runner.remove(
        config,
        client,
        "octo",
        run=ran.append,
        say=lambda _: None,
        ready=readied.append,
    )
    assert readied == [config]
    assert ran == [
        home_runner.in_container(
            config,
            registered,
            ["./config.sh", "remove", "--token", "RM"],
            "home-runner-octo--poc--1",
        )
    ]
    assert not registered.exists()
    # The organization's are left for its own setup token.
    assert home_runner.runner_dir(Slot(ORG, 1)).exists()
    assert [path for method, path, _ in send.calls if method == "DELETE"] == [
        f"/repos/{POC}/actions/variables/CI_RUNNER",
        f"/repos/{PI}/actions/variables/CI_RUNNER",
    ]


@pytest.mark.usefixtures("home")
def test_remove_with_nothing_registered_needs_no_docker() -> None:
    client, _send = github()
    home_runner.remove(
        CONFIG,
        client,
        "octo",
        run=lambda _c: pytest.fail("ran"),
        say=lambda _: None,
        ready=lambda _c: pytest.fail("readied"),
    )


def test_save_token_keeps_one_per_owner(tmp_path: Path) -> None:
    etc = tmp_path / "etc"
    home_runner.save_token("  secret\n", ORG, etc)
    path = etc / "tokens" / ORG
    assert path.read_text() == "secret\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert etc.stat().st_mode & 0o777 == 0o700
    assert (etc / "tokens").stat().st_mode & 0o777 == 0o700
    with pytest.raises(ValueError, match="no token"):
        home_runner.save_token("\n", ORG, etc)


def test_saved_token_falls_back_to_the_one_kept_before_owners(tmp_path: Path) -> None:
    config = Config(repos=(POC,), org=ORG)
    assert home_runner.saved_token(config, "octo", tmp_path) is None
    (tmp_path / "token").write_text("old\n")
    assert home_runner.saved_token(config, "octo", tmp_path) == "old"
    # It was a personal account's, so never the organization's.
    assert home_runner.saved_token(config, ORG, tmp_path) is None
    home_runner.save_token("new", "octo", tmp_path)
    assert home_runner.saved_token(config, "octo", tmp_path) == "new"


def test_write_pidfile(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    home_runner._write_pidfile(pidfile)
    assert pidfile.read_text() == f"{os.getpid()}\n"
    with pytest.raises(SystemExit, match="already serving"):
        home_runner._write_pidfile(pidfile)
    pidfile.write_text("7\n")
    home_runner._write_pidfile(pidfile, Pids(8, 0).kill)
    assert pidfile.read_text() == f"{os.getpid()}\n"


def test_connect_gives_each_owner_its_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Host, "read", classmethod(lambda _cls: X64))
    (tmp_path / "config.json").write_text(
        json.dumps({"repos": [POC, f"{ORG}/a"], "org": ORG})
    )
    (tmp_path / "token").write_text("tok\n")
    with pytest.raises(SystemExit, match=f"no running token for {ORG}"):
        home_runner._connect(tmp_path)
    home_runner.save_token("org", ORG, tmp_path)
    config, clients = home_runner._connect(tmp_path)
    assert config.repos == (POC, f"{ORG}/a")
    assert {owner: client._token for owner, client in clients.items()} == {
        ORG: "org",
        "octo": "tok",
    }


@pytest.fixture
def connected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    clients = {"octo": github()[0]}
    monkeypatch.setattr(home_runner, "_connect", lambda: (CONFIG, clients))
    monkeypatch.setattr(home_runner, "PIDFILE", tmp_path / "pid")
    called: dict[str, Any] = {}
    for name in ("stop",):
        monkeypatch.setattr(
            home_runner,
            name,
            lambda *args, name=name, **_: called.setdefault(name, args),
        )
    return called


def test_main_dispatches(
    connected: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert home_runner.main(["stop"]) == 0
    assert connected["stop"][1]["octo"]._token == "tok"
    monkeypatch.setattr(
        home_runner, "status", lambda *args: connected.setdefault("status", args)
    )
    home_runner.main(["status"])
    assert connected["status"][2] is print

    def serve(
        _config: Config,
        _clients: dict[str, GitHub],
        start: Callable[[Slot], Any],
        **seams: Any,
    ) -> None:
        connected["serve"] = start
        connected.update(seams)
        seams["prepare"]()
        assert (tmp_path / "pid").exists()

    monkeypatch.setattr(home_runner, "serve", serve)
    monkeypatch.setattr(
        home_runner, "prepare", lambda config: connected.setdefault("prepared", config)
    )
    home_runner.main(["serve"])
    assert connected["serve"].func is home_runner.start_runner
    assert connected["serve"].args == (CONFIG,)
    assert connected["prepared"] == CONFIG
    assert connected["guard"] is home_runner.load_firewall
    assert connected["stop"] is home_runner.stop_runner
    assert not (tmp_path / "pid").exists()


@pytest.fixture
def etc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "config.json").write_text(
        json.dumps({"repos": [POC, f"{ORG}/a"], "org": ORG, "pool": 2, "per_repo": 2})
    )
    monkeypatch.setattr(home_runner, "ETC", tmp_path)
    monkeypatch.setattr(Host, "read", classmethod(lambda _cls: X64))
    return tmp_path


@pytest.mark.usefixtures("etc", "home")
def test_main_registers_and_removes_with_an_owners_setup_token_from_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, str]] = []
    checked: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(
        home_runner,
        "check_token",
        checker(
            lambda _client, _config, owner, which, **kw: checked.append(
                (owner, which, kw["refuse_public"])
            ),
            [],
        ),
    )
    for name in ("setup", "remove"):
        monkeypatch.setattr(
            home_runner,
            name,
            lambda _config, client, owner, name=name: seen.append(
                (name, owner, client._token)
            ),
        )
    for command, owner in (("setup", ORG), ("remove", "octo")):
        monkeypatch.setattr(sys, "stdin", stdin(b" setup_token\r\n"))
        assert home_runner.main([command, owner]) == 0
    assert seen == [("setup", ORG, "setup_token"), ("remove", "octo", "setup_token")]
    # Removing runners from a repository since made public is allowed.
    assert checked == [(ORG, "setup", True), ("octo", "setup", False)]
    with pytest.raises(SystemExit, match=f"say which owner, one of: {ORG}, octo"):
        home_runner.main(["setup"])
    monkeypatch.setattr(sys, "stdin", stdin(b"\n"))
    with pytest.raises(SystemExit, match="no setup token"):
        home_runner.main(["setup", ORG])


def test_main_needs_no_owner_when_there_is_one(
    etc: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (etc / "config.json").write_text(json.dumps({"repos": [POC]}))
    seen: list[str] = []
    monkeypatch.setattr(
        home_runner,
        "check_token",
        checker(lambda _c, _config, owner, _w, **_kw: seen.append(owner), []),
    )
    monkeypatch.setattr(
        home_runner, "save_token", lambda _t, owner, _etc: seen.append(owner)
    )
    monkeypatch.setattr(sys, "stdin", stdin(b"tok"))
    assert home_runner.main(["set-token"]) == 0
    assert seen == ["octo", "octo"]


@pytest.mark.usefixtures("etc", "home")
def test_main_lists_owners_and_names(capsys: pytest.CaptureFixture[str]) -> None:
    register(Slot(POC, 2), name="home-pc-2")
    register(Slot(ORG, 1))
    home_runner.save_token("tok", ORG, home_runner.ETC)
    assert home_runner.main(["owners"]) == 0
    assert capsys.readouterr().out == f"{ORG} saved 1\nocto missing 1\n"
    assert home_runner.main(["names"]) == 0
    machine = socket.gethostname().split(".")[0]
    assert capsys.readouterr().out.split() == sorted(
        {"home-pc-2", f"{machine}-1", f"{machine}-2"}
    )


@pytest.mark.usefixtures("etc")
def test_main_checks_then_saves_the_token_from_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    steps: list[Any] = []
    monkeypatch.setattr(
        home_runner,
        "check_token",
        checker(
            lambda client, config, owner, which, **_kw: steps.append(
                (client._token, config.org, owner, which)
            ),
            ["lacks X"],
        ),
    )
    monkeypatch.setattr(
        home_runner,
        "save_token",
        lambda token, owner, _etc: steps.append((token, owner)),
    )
    monkeypatch.setattr(sys, "stdin", stdin(b"\xef\xbb\xbftok\r\n"))
    assert home_runner.main(["set-token", ORG]) == 0
    assert steps == [("tok", ORG, ORG, "running"), ("tok", ORG)]
    # What it lacks but serve can do without is said, and it is saved.
    assert capsys.readouterr().err == "lacks X\n"


def checker(
    record: Callable[..., None], warnings: list[str]
) -> Callable[..., list[str]]:
    """A check_token that records its call and returns warnings."""

    def check(*args: Any, **kwargs: Any) -> list[str]:
        record(*args, **kwargs)
        return warnings

    return check


def stdin(raw: bytes) -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(raw))


@pytest.mark.parametrize(
    "raw",
    [
        b"github_pat_AB12\n",
        b"\xef\xbb\xbfgithub_pat_AB12\r\n",  # UTF-8 with a byte-order mark
        "github_pat_AB12\r\n".encode("utf-16"),  # UTF-16, marked
        "github_pat_AB12".encode("utf-16-le"),  # UTF-16, unmarked: NULs
    ],
)
def test_read_token_undoes_what_windows_does_to_it(raw: bytes) -> None:
    assert home_runner.read_token(raw, "running") == "github_pat_AB12"


def test_read_token_refuses_what_cannot_be_a_token() -> None:
    with pytest.raises(
        SystemExit, match=r"7 characters.*\(U\+0016, U\+002D, U\+00E9\)"
    ):
        home_runner.read_token(b"\x16ab-cd\xc3\xa9", "setup")
    with pytest.raises(SystemExit, match="no running token"):
        home_runner.read_token(b" \r\n", "running")


def repo_routes(repo: str, *, private: bool = True) -> dict[tuple[str, str], Any]:
    return {("GET", f"/repos/{repo}"): {"private": private}}


def test_check_token_covers_what_each_owner_needs() -> None:
    config = Config(repos=(f"{ORG}/a", POC, PI), org=ORG, pool=2, per_repo=1)
    client, send = github(
        {**repo_routes(f"{ORG}/a"), **repo_routes(POC), **repo_routes(PI)}
    )
    home_runner.check_token(client, config, ORG, "running")
    assert [path for _, path, _ in send.calls] == [
        f"/orgs/{ORG}/actions/runners?per_page=1",
        f"/repos/{ORG}/a",
        f"/repos/{ORG}/a/actions/variables?per_page=1",
        f"/repos/{ORG}/a/actions/runs?per_page=1",
    ]
    send.calls.clear()
    home_runner.check_token(client, config, "octo", "setup")
    assert [path for _, path, _ in send.calls] == [
        f"/repos/{POC}",
        f"/repos/{POC}/actions/runners?per_page=1",
        f"/repos/{POC}/actions/variables?per_page=1",
        f"/repos/{PI}",
        f"/repos/{PI}/actions/runners?per_page=1",
        f"/repos/{PI}/actions/variables?per_page=1",
    ]
    # With one runner each, nothing is started for queued jobs: the running
    # token need not read the runs.
    send.calls.clear()
    assert home_runner.check_token(client, config, "octo", "running") == []
    assert not any("/actions/runs" in path for _, path, _ in send.calls)


def test_a_running_token_without_actions_is_saved_with_a_warning() -> None:
    runs = ("GET", f"/repos/{PI}/actions/runs?per_page=1")
    client, _send = github(
        {**repo_routes(POC), **repo_routes(PI), runs: http_error(403)}
    )
    warning = (
        f"Warning: the running token for octo cannot read {PI}'s workflow runs. "
        f"It is saved all the same, and serve runs only {PI}'s one runner here, "
        "starting no more for queued jobs, until the token has the repository "
        "permission Actions (Read-only): edit the token on GitHub, which keeps "
        "its value."
    )
    assert home_runner.check_token(
        client, replace(CONFIG, per_repo=2), "octo", "running"
    ) == [warning]
    # A 403 that is GitHub's rate limit is not a permission the token lacks.
    client, _send = github(
        {
            **repo_routes(POC),
            **repo_routes(PI),
            runs: limit_error(x_ratelimit_remaining="0"),
        }
    )
    with pytest.raises(urllib.error.HTTPError):
        home_runner.check_token(client, replace(CONFIG, per_repo=2), "octo", "running")
    client, _send = github(
        {**repo_routes(POC), **repo_routes(PI), runs: http_error(500)}
    )
    with pytest.raises(urllib.error.HTTPError):
        home_runner.check_token(client, replace(CONFIG, per_repo=2), "octo", "running")


def test_check_token_refuses_a_public_repo() -> None:
    client, _send = github({**repo_routes(POC), **repo_routes(PI, private=False)})
    with pytest.raises(SystemExit, match=f"{PI} is public: leave its jobs on GitHub"):
        home_runner.check_token(client, CONFIG, "octo", "running")


def test_check_token_lets_runners_be_removed_from_a_public_repo() -> None:
    client, _send = github({**repo_routes(POC), **repo_routes(PI, private=False)})
    home_runner.check_token(client, CONFIG, "octo", "setup", refuse_public=False)


@pytest.mark.parametrize(
    ("path", "code", "owner", "which", "says"),
    [
        (
            f"/repos/{PI}",
            401,
            "octo",
            "setup",
            "GitHub refused the setup token for octo",
        ),
        (
            f"/repos/{PI}/actions/runners?per_page=1",
            403,
            "octo",
            "running",
            "Administration permission \\(Read-only\\)",
        ),
        (
            f"/repos/{PI}/actions/runners?per_page=1",
            403,
            "octo",
            "setup",
            "Administration permission \\(Read and write\\)",
        ),
        (
            f"/repos/{PI}/actions/variables?per_page=1",
            403,
            "octo",
            "running",
            f"cannot read {PI}'s variables",
        ),
        (
            f"/repos/{PI}",
            404,
            "octo",
            "running",
            f"cannot see {PI}: create it with octo",
        ),
        (
            f"/orgs/{ORG}/actions/runners?per_page=1",
            403,
            ORG,
            "running",
            "organization permission Self-hosted runners \\(Read-only\\).*approve",
        ),
        (
            f"/orgs/{ORG}/actions/runners?per_page=1",
            404,
            ORG,
            "setup",
            f"cannot see the organization {ORG}: create it with {ORG} as its Resource",
        ),
    ],
)
def test_check_token_says_what_to_fix(
    path: str, code: int, owner: str, which: str, says: str
) -> None:
    config = Config(repos=(POC, PI), org=ORG)
    client, _send = github(
        {**repo_routes(POC), **repo_routes(PI), ("GET", path): http_error(code)}
    )
    with pytest.raises(SystemExit, match=says):
        home_runner.check_token(client, config, owner, which)


def test_check_token_raises_other_errors() -> None:
    client, _send = github({("GET", f"/repos/{POC}"): http_error(500)})
    with pytest.raises(urllib.error.HTTPError):
        home_runner.check_token(client, CONFIG, "octo", "running")


def test_runs_as_a_script(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["home_runner.py", "--help"])
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(home_runner.__file__, run_name="__main__")
    assert exited.value.code == 0
    assert "serve" in capsys.readouterr().out


# --- the firewall, Docker --------------------------------------------------


def test_firewall_rules_cover_only_the_containers_bridge() -> None:
    rules = home_runner.firewall_rules("hr0")
    # Replaces an earlier copy rather than adding to it.
    assert rules.startswith("table inet home_runner\ndelete table inet home_runner\n")
    forward, input_ = rules.split("chain input")
    lines = [line.strip() for line in forward.splitlines()]
    assert lines.index('iifname != "hr0" accept') < lines.index(
        "meta nfproto ipv6 reject"
    )
    blocked = next(line for line in lines if line.startswith("ip daddr {"))
    assert blocked.endswith("} reject")
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"):
        assert network in blocked
    # To the distro itself, only replies.
    assert [line.strip() for line in input_.splitlines()][2:5] == [
        'iifname != "hr0" accept',
        "ct state established,related accept",
        "reject",
    ]


def test_load_firewall_feeds_the_ruleset_to_nft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: seen.append((a, k)))
    home_runner.load_firewall()
    assert seen == [
        (
            (["/usr/sbin/nft", "-f", "-"],),
            {"input": home_runner.firewall_rules(), "text": True, "check": True},
        )
    ]


def test_output_returns_stdout_and_raises_on_failure() -> None:
    assert home_runner._output(["echo", "hi"]) == "hi\n"
    with pytest.raises(subprocess.CalledProcessError):
        home_runner._output(["false"])


def test_start_docker_leaves_one_running() -> None:
    home_runner.start_docker(
        quiet=lambda _c: True, popen=lambda *_a, **_k: pytest.fail("started")
    )


def test_start_docker_starts_dockerd_and_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(home_runner, "DOCKERD_LOG", tmp_path / "dockerd.log")
    answers = iter([False, False, True])
    started: list[Any] = []
    slept: list[float] = []
    home_runner.start_docker(
        quiet=lambda _c: next(answers),
        popen=lambda command, **options: started.append((command, options)),
        sleep=slept.append,
    )
    assert started[0][0] == ["/usr/bin/dockerd"]
    assert started[0][1]["start_new_session"] is True
    assert slept == [1.0, 1.0]


def test_start_docker_gives_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(home_runner, "DOCKERD_LOG", tmp_path / "dockerd.log")
    with pytest.raises(SystemExit, match="dockerd did not start"):
        home_runner.start_docker(
            quiet=lambda _c: False,
            popen=lambda *_a, **_k: None,
            sleep=lambda _s: None,
            wait=3,
        )


def test_ensure_network_creates_the_firewalled_network() -> None:
    def missing(_command: Sequence[str]) -> str:
        raise subprocess.CalledProcessError(1, "docker")

    ran: list[list[str]] = []
    home_runner.ensure_network(output=missing, run=ran.append)
    command = ran[0]
    assert command[-1] == "home-runner"
    assert "com.docker.network.bridge.name=hr0" in command
    assert "com.docker.network.bridge.enable_icc=false" in command


def test_ensure_network_accepts_its_own_network() -> None:
    home_runner.ensure_network(
        output=lambda _c: "hr0 false\n", run=lambda _c: pytest.fail("created")
    )


def test_ensure_network_refuses_another_network() -> None:
    with pytest.raises(SystemExit, match="docker network rm home-runner"):
        home_runner.ensure_network(output=lambda _c: "br-123 true\n")


def test_ensure_network_runs_commands_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(home_runner, "_run", ran.append)

    def missing(_command: Sequence[str]) -> str:
        raise subprocess.CalledProcessError(1, "docker")

    home_runner.ensure_network(output=missing)
    assert ran[0][:3] == ["/usr/bin/docker", "network", "create"]


def test_build_image_builds_on_the_latest_ubuntu(home: Path) -> None:
    ran: list[list[str]] = []
    home_runner.build_image(run=ran.append)
    assert ran == [
        [
            "/usr/bin/docker",
            "build",
            "--pull",
            "--tag",
            "home-runner",
            str(home / "image"),
        ]
    ]


def test_build_image_keeps_the_last_image(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_command: Sequence[str]) -> None:
        raise subprocess.CalledProcessError(1, "docker")

    monkeypatch.setattr(home_runner, "_run", fail)
    said: list[str] = []
    home_runner.build_image(quiet=lambda _c: True, say=said.append)
    assert "the last one stays" in said[0]
    with pytest.raises(SystemExit, match="could not build"):
        home_runner.build_image(quiet=lambda _c: False, say=said.append)


def test_container_root(tmp_path: Path) -> None:
    subuid = tmp_path / "subuid"
    subuid.write_text("someone:100000:65536\ndockremap:165536:65536\n")
    assert home_runner.container_root(subuid) == 165536
    subuid.write_text("someone:100000:65536\n")
    with pytest.raises(SystemExit, match="no dockremap range"):
        home_runner.container_root(subuid)


@pytest.mark.usefixtures("home")
def test_prepare_loads_the_firewall_before_docker() -> None:
    home_runner.runner_dir(Slot(POC, 1)).mkdir(parents=True)
    steps: list[str] = []
    home_runner.prepare(
        CONFIG,
        firewall=lambda: steps.append("firewall"),
        docker=lambda: steps.append("docker"),
        network=lambda: steps.append("network"),
        image=lambda: steps.append("image"),
        root=lambda: 100000,
        chown=lambda path, uid: steps.append(f"{path.name}:{uid}"),
    )
    assert steps == ["firewall", "docker", "network", "image", "octo--poc--1:100000"]


def test_prepare_starts_nothing_without_the_firewall() -> None:
    def firewall() -> None:
        raise subprocess.CalledProcessError(1, "nft")

    with pytest.raises(SystemExit, match="no runner started"):
        home_runner.prepare(
            CONFIG, firewall=firewall, docker=lambda: pytest.fail("docker")
        )


def test_serve_starts_no_runner_when_prepare_fails() -> None:
    client, _send = github()

    def prepare() -> None:
        message = "no firewall"
        raise SystemExit(message)

    with pytest.raises(SystemExit, match="no firewall"):
        home_runner.serve(
            CONFIG,
            {"octo": client},
            lambda _slot: pytest.fail("started"),
            sleep=Script([{}]).sleep,
            say=lambda _text: None,
            set_signals=lambda _handler: None,
            prepare=prepare,
        )


@pytest.mark.usefixtures("home")
def test_serve_keeps_the_old_rules_when_a_reload_fails() -> None:
    register(*home_runner.slots(CONFIG))
    script = Script([{}, {}])
    client, _send = github(
        {
            runners_path(POC): script.status(POC),
            runners_path(PI): script.status(PI),
        }
    )
    calls = {"count": 0}

    def guard() -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            message = "resolv.conf"
            raise OSError(message)

    said: list[str] = []
    home_runner.serve(
        CONFIG,
        {"octo": client},
        lambda _slot: FakeProcess(),
        sleep=script.sleep,
        say=said.append,
        set_signals=lambda _handler: None,
        guard=guard,
    )
    assert calls["count"] == 2  # one per round
    assert any("could not reload the firewall" in line for line in said)


@pytest.mark.usefixtures("home")
def test_serve_stops_each_runner_with_its_slot() -> None:
    register(*home_runner.slots(CONFIG))
    script = Script([{}])
    client, _send = github(
        {runners_path(POC): script.status(POC), runners_path(PI): script.status(PI)}
    )
    stopped: list[Slot] = []
    home_runner.serve(
        CONFIG,
        {"octo": client},
        lambda _slot: FakeProcess(),
        sleep=script.sleep,
        say=lambda _text: None,
        set_signals=lambda _handler: None,
        stop=lambda slot, _process: stopped.append(slot),
    )
    assert stopped == [Slot(POC, 1), Slot(PI, 1)]


def form(url: str) -> dict[str, str]:
    base, _, query = url.partition("?")
    assert base == "https://github.com/settings/personal-access-tokens/new"
    return dict(urllib.parse.parse_qsl(query))


def test_token_url_fills_in_a_personal_accounts_tokens() -> None:
    running = form(home_runner.token_url(HYBRID, "octo", "running"))
    assert running == {
        "name": "home runner running desk",
        "description": f"home-gh-ci-runner. Repository access: only {POC}, {PI}",
        "target_name": "octo",
        "expires_in": "366",
        "administration": "read",
        "actions_variables": "write",
        "actions": "read",
    }
    setup = form(home_runner.token_url(HYBRID, "octo", "setup"))
    assert setup["expires_in"] == "1"
    assert setup["administration"] == "write"
    assert "actions" not in setup


def test_token_url_fills_in_an_organizations_tokens() -> None:
    running = form(home_runner.token_url(HYBRID, ORG, "running"))
    assert running["target_name"] == ORG
    assert running["organization_self_hosted_runners"] == "read"
    assert running["actions_variables"] == "write"
    assert "administration" not in running
    assert "actions" not in running
    assert running["description"].endswith(f"only {ORG}/a, {ORG}/b")
    setup = form(home_runner.token_url(HYBRID, ORG, "setup"))
    assert setup["organization_self_hosted_runners"] == "write"


def test_token_url_keeps_the_name_within_githubs_limit() -> None:
    long = replace(HYBRID, machine="a-very-long-machine-name-indeed-1234")
    assert len(form(home_runner.token_url(long, "octo", "running"))["name"]) == 40


@pytest.mark.usefixtures("etc")
def test_main_prints_the_token_url(capsys: pytest.CaptureFixture[str]) -> None:
    assert home_runner.main(["token-url", "octo", "setup"]) == 0
    out = capsys.readouterr().out.strip()
    assert form(out)["target_name"] == "octo"
