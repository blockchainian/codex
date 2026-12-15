#!/usr/bin/env python3
"""Install the overload-retry proxy and its macOS LaunchAgent."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

LABEL = "local.codex-overload-retry-proxy"
HOME = Path.home()
SCRIPTS_DIR = Path(__file__).resolve().parent
INSTALL_DIR = HOME / ".local/share/codex-customized/overload-retry-proxy"
PLIST = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"
LOG = HOME / ".local/state/codex-customized/overload-retry-proxy.log"
DOMAIN = f"gui/{os.getuid()}"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18787
DEFAULT_UPSTREAM = "https://chatgpt.com"


def copy_proxy_files(source_dir: Path, install_dir: Path) -> Path:
    """Copy the proxy entrypoint and package modules into install_dir."""
    source_entry = source_dir / "overload-retry-proxy.py"
    source_pkg = source_dir / "overload_retry_proxy"
    target_entry = install_dir / "overload-retry-proxy.py"
    target_pkg = install_dir / "overload_retry_proxy"

    install_dir.mkdir(parents=True, exist_ok=True)
    target_pkg.mkdir(parents=True, exist_ok=True)

    shutil.copy2(source_entry, target_entry)
    target_entry.chmod(0o755)

    for module_path in sorted(source_pkg.glob("*.py")):
        if module_path.is_file():
            shutil.copy2(module_path, target_pkg / module_path.name)

    return target_entry


def render_plist(
    python_bin: str,
    entrypoint: Path,
    *,
    host: str,
    port: int,
    upstream: str,
) -> bytes:
    """Render the LaunchAgent plist matching the live proxy configuration."""
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [
            python_bin,
            str(entrypoint),
            "--host",
            host,
            "--port",
            str(port),
            "--upstream",
            upstream,
        ],
        "ProcessType": "Interactive",
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    })


def reload_launch_agent(plist_path: Path, timeout_seconds: float = 10.0) -> None:
    """Bootout any existing agent instance and bootstrap the updated plist."""
    subprocess.run(
        ["launchctl", "bootout", f"{DOMAIN}/{LABEL}"],
        stderr=subprocess.DEVNULL,
    )

    deadline = time.monotonic() + timeout_seconds
    while subprocess.run(["launchctl", "bootstrap", DOMAIN, str(plist_path)]).returncode != 0:
        if time.monotonic() >= deadline:
            sys.exit(f"launchctl bootstrap {DOMAIN} {plist_path} failed")
        time.sleep(0.5)


def wait_for_health(host: str, port: int, timeout_seconds: float = 10.0) -> dict[str, object]:
    """Poll the proxy health endpoint until it reports status ok."""
    health_url = f"http://{host}:{port}/_proxy/health"
    deadline = time.monotonic() + timeout_seconds
    last_error = "no response"

    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as response:
                if response.status == 200:
                    payload = json.loads(response.read().decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("status") == "ok":
                        return payload
                    last_error = f"unexpected payload: {payload!r}"
                else:
                    last_error = f"HTTP {response.status}"
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            last_error = str(exc)

        time.sleep(0.25)

    sys.exit(f"proxy health check failed at {health_url}: {last_error}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Install the overload-retry proxy and reload its LaunchAgent.",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind host (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    parser.add_argument("--upstream", default=DEFAULT_UPSTREAM, help=f"Upstream URL (default: {DEFAULT_UPSTREAM})")
    parser.add_argument(
        "--python",
        default=str(Path(sys.executable).resolve()),
        help="Python interpreter path for LaunchAgent ProgramArguments",
    )
    return parser.parse_args(argv)


def install(host: str, port: int, upstream: str, python_bin: str) -> None:
    """Copy proxy files, write plist, reload LaunchAgent, and verify health."""
    entrypoint = copy_proxy_files(SCRIPTS_DIR, INSTALL_DIR)

    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(
        render_plist(
            python_bin,
            entrypoint,
            host=host,
            port=port,
            upstream=upstream,
        )
    )

    reload_launch_agent(PLIST)

    health = wait_for_health(host, port)
    print(f"Installed {LABEL} ({host}:{port} -> {upstream}); health={health}")


if __name__ == "__main__":
    args = parse_args()
    install(args.host, args.port, args.upstream, args.python)
