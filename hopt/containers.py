"""Per-language sandbox containers: the checkout is the only host path mounted, no secrets in env."""

import functools
import ipaddress
import os
import socket
import subprocess
import sys

PREFIX = "hopt-"
# Every command runs as `sh -lc`, and Debian's /etc/profile resets PATH, which drops /usr/local/cargo/bin and
# /usr/local/go/bin: cargo and go were not found. Restore the image's own PATH for login shells.
KEEP_PATH = "RUN echo \"export PATH=\\\"$PATH\\\"\" > /etc/profile.d/00-image-path.sh\n"
# The home folder of a container that runs as the host user (who has no passwd entry there): caches go here.
HOME = "/tmp/hopt-home"
DOCKERFILES = {
    "node": "FROM node:22-bookworm-slim\n"
            "RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates python3 libatomic1 "
            "&& rm -rf /var/lib/apt/lists/* && npm install -g bun pnpm\n",
    "python": "FROM python:3.12-slim-bookworm\n"
              "RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates "
              "&& rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir uv\n",
    "go": "FROM golang:1-bookworm\n"
          "RUN apt-get update && apt-get install -y --no-install-recommends python3 "
          "&& rm -rf /var/lib/apt/lists/*\n" + KEEP_PATH,
    "rust": "FROM rust:1-slim-bookworm\n"
            "RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates python3 "
            "&& rm -rf /var/lib/apt/lists/*\n" + KEEP_PATH,
}
IMAGE_VERSION = {"node": 2, "python": 1, "go": 2, "rust": 2}  # bump when a Dockerfile changes, so it is rebuilt
LANGUAGE_IMAGE = {"TypeScript": "node", "JavaScript": "node", "Python": "python", "Rust": "rust", "Go": "go"}
LIMITS = ["--memory", "6g", "--cpus", "6", "--pids-limit", "2048"]
# Debug info made goose's test binary OOM at link time under the 6g limit, and an agent's retry with a
# different profile rebuilt every dependency into a second 19 GB target dir; incremental caches also
# crashed rustc once. Build Rust without either.
BUILD_ENV = {"rust": {"CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_PROFILE_TEST_DEBUG": "0", "CARGO_INCREMENTAL": "0"}}


def _docker(args, check=True, stdin=None):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, input=stdin)


def image_for(language):
    kind = LANGUAGE_IMAGE.get(language)
    if kind is None:
        raise ValueError(f"No sandbox image for language {language!r}")
    return f"{PREFIX}{kind}:{IMAGE_VERSION[kind]}", kind


def ensure_image(language):
    tag, kind = image_for(language)
    if _docker(["image", "inspect", tag], check=False).returncode != 0:
        _docker(["build", "-t", tag, "-"], stdin=DOCKERFILES[kind])
    return tag


@functools.cache
def daemon():
    """"desktop" (Docker Desktop, or any Docker on macOS), "rootless" or "rootful"."""
    if sys.platform == "darwin":
        return "desktop"
    info = _docker(["info", "--format", "{{.OperatingSystem}}|{{json .SecurityOptions}}"], check=False)
    if info.returncode != 0:
        raise RuntimeError(f"docker info failed: {info.stderr.strip()}")
    if "Docker Desktop" in info.stdout:
        return "desktop"
    return "rootless" if "name=rootless" in info.stdout else "rootful"


def user_args():
    """Run as the host user where a container's root would otherwise own what it writes to the mounted checkout.
    Under rootful Linux Docker, files a container created as root (an install's __pycache__, git objects) were
    unreadable to the host loop, whose copies and `git add` then failed. Docker Desktop maps ownership itself, and
    rootless Docker maps container root to the host user, so both keep root and lose nothing. An image's tools stay
    usable as another user: pip falls back to a user install under HOME, and the toolchain folders are writable."""
    try:
        kind = daemon()
    except RuntimeError:
        return []  # `docker run` reports the daemon problem itself
    if kind != "rootful":
        return []
    return ["--user", f"{os.getuid()}:{os.getgid()}", "-e", f"HOME={HOME}"]


@functools.cache
def host_endpoint():
    """How a sandbox container reaches a listener on this host, as (address to bind, host for the container's URL,
    networks a container's connection may come from, or None for no check). Measured per setup:
    - Docker Desktop (and any Docker on macOS) forwards host.docker.internal to the host's loopback, so the listener
      stays on 127.0.0.1.
    - Rootful Linux Docker: host.docker.internal does not resolve, and a 127.0.0.1 listener is unreachable; containers
      on the default bridge reach the host at the bridge gateway (docker0, normally 172.17.0.1), and their connections
      come from the bridge subnet.
    - Rootless Docker (rootlesskit with slirp4netns and --disable-host-loopback, the default): the bridge gateway (and
      host-gateway) lies inside rootlesskit's own namespace and 10.0.2.2 does not reach the host's loopback, but
      slirp4netns opens a connection from the host itself to any host address outside that namespace. The listener
      binds the host's primary address, which the network can also reach, so it accepts only connections whose source
      is that same address (Linux drops outside packets claiming a local source)."""
    kind = daemon()
    if kind == "desktop":
        return "127.0.0.1", "host.docker.internal", None
    if kind == "rootless":
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("198.51.100.1", 9))  # picks the source address of the default route; sends nothing
            address = probe.getsockname()[0]
        return address, address, (ipaddress.ip_network(address),)
    bridge = _docker(["network", "inspect", "bridge", "--format",
                      "{{range .IPAM.Config}}{{.Gateway}} {{.Subnet}}\n{{end}}"]).stdout
    gateway, subnet = next(line.split() for line in bridge.splitlines() if "." in line)  # the IPv4 entry
    return gateway, gateway, (ipaddress.ip_network(subnet),)


def container_name(harness):
    return f"{PREFIX}{harness}"


def start(harness, repo, language, mounts=(), read_only=False):
    """(Re)start the harness container with the checkout at /work (and any extra (host, path) mounts); returns its
    name."""
    name = container_name(harness)
    stop(harness)
    env = [arg for key, value in BUILD_ENV.get(image_for(language)[1], {}).items() for arg in ("-e", f"{key}={value}")]
    extra = [arg for host, path in mounts for arg in ("-v", f"{host}:{path}")]
    _docker(["run", "-d", "--name", name, *LIMITS, *user_args(), *env, "-v", f"{repo}:/work" + (":ro" if read_only else ""), *extra, "-w", "/work",
             ensure_image(language), "sleep", "infinity"])
    return name


def stop(harness):
    _docker(["rm", "-f", container_name(harness)], check=False)
