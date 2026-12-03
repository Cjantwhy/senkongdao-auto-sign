"""Install, uninstall, or inspect the macOS LaunchAgent for senkongdao-auto-sign."""

from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LABEL = "com.cjantwhy.senkongdao-auto-sign"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def build_plist_payload(poll_interval: float) -> dict[str, Any]:
    """Build LaunchAgent plist dictionary."""
    python_bin = PROJECT_ROOT / ".venv" / "bin" / "python"
    if not python_bin.exists():
        python_bin = Path(sys.executable).resolve()

    logs_dir = PROJECT_ROOT / "logs"
    return {
        "Label": LABEL,
        "ProgramArguments": [
            str(python_bin),
            str(PROJECT_ROOT / "main.py"),
            "--poll-interval",
            str(poll_interval),
        ],
        "WorkingDirectory": str(PROJECT_ROOT),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONUNBUFFERED": "1",
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(logs_dir / "launchagent.stdout.log"),
        "StandardErrorPath": str(logs_dir / "launchagent.stderr.log"),
    }


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def _run_launchctl(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/launchctl", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def cmd_install(poll_interval: float, dry_run: bool) -> int:
    payload = build_plist_payload(poll_interval)
    plist_bytes = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)

    if dry_run:
        print(f"[dry-run] Target plist path: {PLIST_PATH}")
        print(plist_bytes.decode("utf-8"), end="")
        return 0

    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    (PROJECT_ROOT / "logs").mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_bytes(plist_bytes)
    print(f"Wrote LaunchAgent plist: {PLIST_PATH}")

    domain = _gui_domain()
    _run_launchctl(["bootout", domain, str(PLIST_PATH)])
    boot = _run_launchctl(["bootstrap", domain, str(PLIST_PATH)])
    if boot.returncode != 0:
        print(
            f"ERROR: launchctl bootstrap 失败 (exit={boot.returncode}): "
            f"{boot.stderr.strip() or boot.stdout.strip()}"
        )
        return boot.returncode

    print(f"Loaded LaunchAgent {LABEL} into {domain}.")
    return 0


def cmd_uninstall() -> int:
    domain = _gui_domain()
    bootout = _run_launchctl(["bootout", domain, str(PLIST_PATH)])
    if bootout.returncode == 0:
        print(f"Unloaded LaunchAgent {LABEL} from {domain}.")
    else:
        print(f"LaunchAgent not currently loaded (exit={bootout.returncode}); continuing cleanup.")

    if PLIST_PATH.exists():
        PLIST_PATH.unlink()
        print(f"Removed plist: {PLIST_PATH}")
    else:
        print(f"Plist not found: {PLIST_PATH}")
    return 0


def cmd_status() -> int:
    print(f"Plist path: {PLIST_PATH} (exists={PLIST_PATH.exists()})")
    target = f"{_gui_domain()}/{LABEL}"
    res = _run_launchctl(["print", target])
    if res.returncode == 0:
        print(f"launchctl print {target}:")
        print(res.stdout.rstrip())
        return 0
    print(f"Service {target} is not loaded (exit={res.returncode}): {res.stderr.strip()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage macOS LaunchAgent for senkongdao-auto-sign")
    sub = parser.add_subparsers(dest="command", required=True)

    install_p = sub.add_parser("install", help="Generate plist and load LaunchAgent")
    install_p.add_argument(
        "--poll-interval",
        type=float,
        default=3.0,
        help="USB polling interval passed to main.py (default: 3.0)",
    )
    install_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print generated plist XML without modifying ~/Library/LaunchAgents",
    )

    sub.add_parser("uninstall", help="Unload LaunchAgent and remove plist")
    sub.add_parser("status", help="Show LaunchAgent plist and launchctl status")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "install":
        return cmd_install(poll_interval=args.poll_interval, dry_run=args.dry_run)
    if args.command == "uninstall":
        return cmd_uninstall()
    if args.command == "status":
        return cmd_status()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
