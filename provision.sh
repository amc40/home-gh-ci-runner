#!/usr/bin/env bash
# Turns a fresh Ubuntu, of the release GitHub's ubuntu-latest runs, into a CI
# runner host (README.md): a WSL distro kept for CI alone, which
# install.ps1 makes, or a Linux machine kept for it. Run as root, from this
# directory; install.ps1 does.
# Safe to run again: it changes only what differs.
#
#   provision.sh --repos "owner/a org/b" [--org org] [--pool N]
#                [--per-repo N] [--machine name] [--label home-pc]
#                [--cpus 2] [--memory 3g]
#
# --pool, --per-repo, --cpus and --memory are left to home_runner.py, which
# sizes them from the machine, unless given.
set -euo pipefail

label=home-pc
repos=""
per_repo=""
org="" pool="" machine="" cpus="" memory=""
while [ $# -gt 0 ]; do
  case "$1" in
    --label) label="$2"; shift 2 ;;
    --repos) repos="$2"; shift 2 ;;
    --per-repo) per_repo="$2"; shift 2 ;;
    --org) org="$2"; shift 2 ;;
    --pool) pool="$2"; shift 2 ;;
    --machine) machine="$2"; shift 2 ;;
    --cpus) cpus="$2"; shift 2 ;;
    --memory) memory="$2"; shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
[ -n "$repos" ] || { echo "name the repositories: --repos \"owner/a owner/b\"" >&2; exit 2; }
here="$(cd "$(dirname "$0")" && pwd)"
export DEBIAN_FRONTEND=noninteractive

# Jobs run code from pull requests, Renovate's updates included. In WSL, keep
# them away from Windows: no C:\ mounted, no running Windows programs. Takes
# effect when the distro restarts (install.ps1 restarts it).
wsl=false
if grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then wsl=true; fi
if $wsl; then
cat > /etc/wsl.conf <<'EOF'
[boot]
systemd = false

[automount]
enabled = false
mountFsTab = false

[interop]
enabled = false
appendWindowsPath = false

[user]
default = root
EOF
fi

# userns-remap is the Docker daemon's whole setting, not one container's: on a
# Linux machine that already runs containers of its own, it would change them
# all. Refuse rather than overwrite a daemon.json that says something else.
daemon='{
  "userns-remap": "default",
  "log-driver": "local"
}'
if ! $wsl && [ -s /etc/docker/daemon.json ] \
    && [ "$(cat /etc/docker/daemon.json)" != "$daemon" ]; then
  echo "/etc/docker/daemon.json is already set up for something else; use a" >&2
  echo "machine (or VM) kept for CI alone (README.md)" >&2
  exit 1
fi

# What runs the runners: Docker, from Ubuntu's own archive, and nftables for
# the firewall that keeps their containers off the home network
# (home_runner.py, firewall_rules). What jobs need is in the image (Dockerfile).
apt-get update -q
apt-get install -y -q --no-install-recommends \
  ca-certificates docker.io nftables python3

# A container's root is an unprivileged user outside it (userns-remap). The
# runners' containers use home_runner.py's firewalled network; Docker's
# default bridge is left for building the image (home_runner.py, build_image).
install -d -m 0755 /etc/docker
daemon_changed=false
if [ "$(cat /etc/docker/daemon.json 2>/dev/null)" != "$daemon" ]; then
  printf '%s\n' "$daemon" > /etc/docker/daemon.json
  daemon_changed=true
fi

install -d -m 0755 /opt/home-runner /opt/home-runner/runners /opt/home-runner/image
install -m 0644 "$here/home_runner.py" /opt/home-runner/home_runner.py
install -m 0644 "$here/Dockerfile" /opt/home-runner/image/Dockerfile

# An earlier version ran jobs as a `runner` user here, with a `sudo` of its
# own. Containers replaced both.
rm -f /usr/local/bin/sudo /etc/sudoers.d/home-runner
if id runner >/dev/null 2>&1; then userdel --remove runner 2>/dev/null || userdel runner; fi

install -d -m 0700 /etc/home-runner /etc/home-runner/tokens
read -r -a repo_list <<< "$repos"
umask 077
python3 - "$label" "$per_repo" "$org" "$pool" "$machine" "$cpus" "$memory" \
  "${repo_list[@]}" > /etc/home-runner/config.json.new <<'EOF'
import json, sys
label, per_repo, org, pool, machine, cpus, memory, *repos = sys.argv[1:]
config = {"repos": repos, "label": label}
# Left out when not given, so that home_runner.py sizes them from the machine.
for key, value in (("org", org), ("machine", machine), ("memory", memory)):
    if value:
        config[key] = value
if pool:
    config["pool"] = int(pool)
if per_repo:
    config["per_repo"] = int(per_repo)
if cpus:
    config["cpus"] = float(cpus)
print(json.dumps(config, indent=2))
EOF
mv /etc/home-runner/config.json.new /etc/home-runner/config.json
# Refuse a config home_runner.py would refuse now, rather than at serve.
python3 -I /opt/home-runner/home_runner.py owners > /dev/null

# On a Linux machine with systemd, Docker runs as a service: restart it for
# userns-remap, and install the unit that runs serve (home-runner.service).
if ! $wsl && [ -d /run/systemd/system ]; then
  if $daemon_changed; then systemctl restart docker; fi
  install -m 0644 "$here/home-runner.service" /etc/systemd/system/home-runner.service
  systemctl daemon-reload
fi

echo "Provisioned. Next: home_runner.py set-token and setup, for each owner (install.ps1 does both)."
