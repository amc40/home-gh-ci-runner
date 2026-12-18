# The image every runner's container starts from: Ubuntu of the release
# GitHub's ubuntu-latest runs, the basics jobs assume, and the libraries the
# runner needs. The runner itself is not in it: each container mounts its
# runner's directory, so registration and the runner's own updates last.
# home_runner.py builds it, with the latest Ubuntu, each time it starts.
#
# Jobs run as the container's root, so `sudo apt-get install` works as it does
# on GitHub. Anything else a job needs, it installs: setup-node, a Firefox
# download, or apt-get.
FROM ubuntu:26.04

RUN apt-get update -q \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
      build-essential ca-certificates curl git jq make python3 sudo unzip \
      xz-utils zip \
      libicu78 libkrb5-3 liblttng-ust1t64 libssl3t64 zlib1g

# A container lasts across jobs, so a job cancelled mid-install can leave
# apt-get running. Every apt-get here, Playwright's included, waits for it
# rather than failing at once, as each job on GitHub has a machine of its own.
RUN echo 'DPkg::Lock::Timeout "600";' > /etc/apt/apt.conf.d/90home-runner-wait-for-lock

# The runner refuses to run as root without this; root here is not root
# outside the container (userns-remap, provision.sh).
# HOME as on GitHub's image, with the runner mounted under it
# (home_runner.py, IN_CONTAINER): some actions assume the workspace is in it.
ENV HOME=/home/runner \
    LANG=C.UTF-8 \
    RUNNER_ALLOW_RUNASROOT=1

WORKDIR /home/runner/actions-runner
