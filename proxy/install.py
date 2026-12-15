#!/usr/bin/env python3
"""Build the release binary and install it as a macOS LaunchAgent."""

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

LABEL = "local.codex-overload-retry-proxy"
BINARY = "overload-retry-proxy"
HOME = Path.home()
SOURCE = Path(__file__).resolve().parent
INSTALL_DIR = HOME / ".local/share/codex-customized" / BINARY
PLIST = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"
LOG = HOME / ".local/state/codex-customized" / f"{BINARY}.log"
DOMAIN = f"gui/{os.getuid()}"


def install_binary() -> Path:
    target = SOURCE / "target"
    subprocess.run(
        [
            "cargo", "build", "--locked", "--release",
            "--manifest-path", str(SOURCE / "Cargo.toml"),
            "--target-dir", str(target), "--bin", BINARY,
        ],
        cwd=SOURCE,
        check=True,
    )

    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    binary = INSTALL_DIR / BINARY
    with tempfile.TemporaryDirectory(dir=INSTALL_DIR) as temp:
        candidate = Path(temp) / BINARY
        shutil.copy2(target / "release" / BINARY, candidate)
        candidate.replace(binary)

    return binary


def render_plist(binary: Path, host: str, port: int, upstream: str) -> bytes:
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [
            str(binary), "--host", host, "--port", str(port), "--upstream", upstream,
        ],
        "ProcessType": "Interactive",
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    })


def reload_agent() -> None:
    subprocess.run(
        ["launchctl", "bootout", f"{DOMAIN}/{LABEL}"],
        stderr=subprocess.DEVNULL,
    )

    deadline = time.monotonic() + 10
    while subprocess.run(["launchctl", "bootstrap", DOMAIN, str(PLIST)]).returncode:
        if time.monotonic() >= deadline:
            raise SystemExit(f"launchctl bootstrap {DOMAIN} {PLIST} failed")
        time.sleep(0.5)


def wait_for_health(host: str, port: int) -> dict:
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    if ":" in host:
        host = f"[{host}]"
    url = f"http://{host}:{port}/_proxy/health"

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                payload = json.load(response)
                if isinstance(payload, dict) and payload.get("status") == "ok":
                    return payload
        except (OSError, ValueError):
            pass
        time.sleep(0.25)

    raise SystemExit(f"proxy health check failed at {url}; see {LOG}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18787)
    parser.add_argument("--upstream", default="https://chatgpt.com")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")

    binary = install_binary()

    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(render_plist(binary, args.host, args.port, args.upstream))
    reload_agent()

    print(f"Installed {LABEL}, health={wait_for_health(args.host, args.port)}")


if __name__ == "__main__":
    main()
