#!/usr/bin/env python3
"""Build and install the Codex API proxy as a macOS LaunchAgent."""

import argparse
import fcntl
import filecmp
import http.client
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


ROOT = Path(__file__).resolve().parent
PROXY_NAME = "codex-api-proxy"
LAUNCH_AGENT_LABEL = f"local.{PROXY_NAME}"
LAUNCH_AGENT_TEMPLATE = ROOT / "launch-agents" / f"{LAUNCH_AGENT_LABEL}.plist"
HOST = "127.0.0.1"
PORT = 20000
LAUNCHD_DOMAIN = f"gui/{os.getuid()}"
LAUNCHD_SERVICE_TARGET = f"{LAUNCHD_DOMAIN}/{LAUNCH_AGENT_LABEL}"


def build():
    target = ROOT / "target"
    subprocess.run(
        ["cargo", "build", "--locked", "--release", "--target-dir", target],
        cwd=ROOT,
        check=True,
    )
    return target / "release" / PROXY_NAME


def install_binary(source, destination):
    if not source.is_file() or not os.access(source, os.X_OK):
        raise ValueError(f"missing built executable: {source}")
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise ValueError(f"unexpected install destination: {destination}")
    if os.access(destination, os.X_OK) and filecmp.cmp(
        source, destination, shallow=False
    ):
        return

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / PROXY_NAME
        shutil.copyfile(source, staged)
        staged.chmod(0o755)
        staged.replace(destination)


def write_launch_agent_plist(destination, binary, proxy_log):
    with LAUNCH_AGENT_TEMPLATE.open("rb") as template:
        config = plistlib.load(template)
    config["ProgramArguments"][0] = str(binary)
    config["StandardErrorPath"] = str(proxy_log)

    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise ValueError(f"unexpected plist destination: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / destination.name
        staged.write_bytes(plistlib.dumps(config))
        staged.replace(destination)


def read_launch_agent_status():
    result = subprocess.run(
        ["launchctl", "print", LAUNCHD_SERVICE_TARGET],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout if result.returncode == 0 else ""


def is_proxy_ready(job):
    pid = re.search(r"^\s*pid = (\d+)$", job, re.MULTILINE)
    if not pid:
        return False

    listener = subprocess.run(
        [
            "/usr/sbin/lsof",
            "-nP",
            "-a",
            "-p",
            pid[1],
            f"-iTCP@{HOST}:{PORT}",
            "-sTCP:LISTEN",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if listener.returncode != 0:
        return False

    connection = http.client.HTTPConnection(HOST, PORT, timeout=1)
    try:
        connection.request("GET", "/_proxy/health")
        response = connection.getresponse()
        return response.status == 200 and json.load(response).get("status") == "ok"
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()


def load_launch_agent(launch_agent_plist, proxy_log):
    if read_launch_agent_status():
        subprocess.run(["launchctl", "bootout", LAUNCHD_SERVICE_TARGET], check=True)

    deadline = time.monotonic() + 10
    while True:
        result = subprocess.run(
            ["launchctl", "bootstrap", LAUNCHD_DOMAIN, launch_agent_plist],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"could not load {LAUNCHD_SERVICE_TARGET}: {result.stderr.strip()}"
            )
        time.sleep(0.25)

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if is_proxy_ready(read_launch_agent_status()):
            return
        time.sleep(0.25)
    raise RuntimeError(
        f"{LAUNCH_AGENT_LABEL} did not start on {HOST}:{PORT}; see {proxy_log}"
    )


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    if sys.platform != "darwin":
        sys.exit("install.py: macOS required")

    home = Path.home()
    binary = home / ".local/share/codex-customized" / PROXY_NAME / PROXY_NAME
    launch_agent_plist = home / "Library/LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"
    proxy_log = home / ".local/state/codex-customized" / f"{PROXY_NAME}.log"

    try:
        proxy_log.parent.mkdir(parents=True, exist_ok=True)
        with proxy_log.with_suffix(".install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            install_binary(build(), binary)
            write_launch_agent_plist(launch_agent_plist, binary, proxy_log)
            load_launch_agent(launch_agent_plist, proxy_log)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"install.py: {error}")

    print(f"{LAUNCH_AGENT_LABEL} is running at http://{HOST}:{PORT}")


if __name__ == "__main__":
    main()
