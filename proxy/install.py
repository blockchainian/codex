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
NAME = "codex-api-proxy"
LABEL = f"local.{NAME}"
PLIST_TEMPLATE = ROOT / "launch-agents" / f"{LABEL}.plist"
HOST = "127.0.0.1"
PORT = 20000
DOMAIN = f"gui/{os.getuid()}"
SERVICE = f"{DOMAIN}/{LABEL}"


def build():
    target = ROOT / "target"
    subprocess.run(
        ["cargo", "build", "--locked", "--release", "--target-dir", target],
        cwd=ROOT,
        check=True,
    )
    return target / "release" / NAME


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
        staged = Path(directory) / NAME
        shutil.copyfile(source, staged)
        staged.chmod(0o755)
        staged.replace(destination)


def install_plist(destination, binary, log):
    with PLIST_TEMPLATE.open("rb") as template:
        config = plistlib.load(template)
    config["ProgramArguments"][0] = str(binary)
    config["StandardErrorPath"] = str(log)

    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise ValueError(f"unexpected plist destination: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / destination.name
        staged.write_bytes(plistlib.dumps(config))
        staged.replace(destination)


def read_job():
    result = subprocess.run(
        ["launchctl", "print", SERVICE], capture_output=True, text=True, check=False
    )
    return result.stdout if result.returncode == 0 else ""


def is_ready(job):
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


def start_service(plist, log):
    if read_job():
        subprocess.run(["launchctl", "bootout", SERVICE], check=True)

    deadline = time.monotonic() + 10
    while True:
        result = subprocess.run(
            ["launchctl", "bootstrap", DOMAIN, plist],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f"could not load {SERVICE}: {result.stderr.strip()}")
        time.sleep(0.25)

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if is_ready(read_job()):
            return
        time.sleep(0.25)
    raise RuntimeError(f"{LABEL} did not start on {HOST}:{PORT}; see {log}")


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    if sys.platform != "darwin":
        sys.exit("install.py: macOS required")

    home = Path.home()
    binary = home / ".local/share/codex-customized" / NAME / NAME
    plist = home / "Library/LaunchAgents" / f"{LABEL}.plist"
    log = home / ".local/state/codex-customized" / f"{NAME}.log"

    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.with_suffix(".install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            install_binary(build(), binary)
            install_plist(plist, binary, log)
            start_service(plist, log)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"install.py: {error}")

    print(f"{LABEL} is running at http://{HOST}:{PORT}")


if __name__ == "__main__":
    main()
