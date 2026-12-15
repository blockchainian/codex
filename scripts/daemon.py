#!/usr/bin/env python3
"""Install the launchd agent for the official Codex app-server daemon."""

import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

LABEL = "local.codex-app-server-daemon"
HOME = Path.home()
PLIST = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"
DEFAULT_BINARY = HOME / ".codex/packages/app-server-daemon/current/bin/codex"
LOG = HOME / ".local/state/codex-customized/daemon.log"
DOMAIN = f"gui/{os.getuid()}"
DEFAULT_PATH = (str(HOME / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


def render_plist(binary: Path) -> bytes:
    path = ":".join(dict.fromkeys((str(binary.parent), *DEFAULT_PATH)))

    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [str(binary), "app-server", "daemon", "start"],
        "WorkingDirectory": str(HOME / "Code"),
        "EnvironmentVariables": {"PATH": path},
        "SoftResourceLimits": {"NumberOfFiles": 65536},
        "HardResourceLimits": {"NumberOfFiles": 65536},
        "RunAtLoad": True,
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    })


def install(binary: Path) -> None:
    content = render_plist(binary)
    if PLIST.exists() and PLIST.read_bytes() == content:
        return

    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(content)

    subprocess.run(["launchctl", "bootout", f"{DOMAIN}/{LABEL}"], stderr=subprocess.DEVNULL)

    deadline = time.monotonic() + 10
    while subprocess.run(["launchctl", "bootstrap", DOMAIN, str(PLIST)]).returncode != 0:
        if time.monotonic() >= deadline:
            sys.exit(f"launchctl bootstrap {DOMAIN} {PLIST} failed")
        time.sleep(0.5)


if __name__ == "__main__":
    install(Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else DEFAULT_BINARY)
