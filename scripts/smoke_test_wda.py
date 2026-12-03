"""Phase 1 smoke test: verify WDA startup, screenshot capture, and UI source XML."""

from __future__ import annotations

import sys
from pathlib import Path

from lxml import etree
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import load_config
from wda_manager import (
    WDADeviceLockedError,
    WDADeviceNotConnectedError,
    WDAError,
    WDAManager,
    WDAUntrustedDeveloperError,
)


def main() -> int:
    cfg = load_config()
    manager = WDAManager(cfg)

    print(f"[1/5] Checking USB connection for {cfg.device_name} ({cfg.device_udid})...")
    if not manager.is_device_connected():
        print("ERROR: Target iPhone is not connected via USB.")
        return 1
    print("OK: iPhone is connected.")

    lock_info = manager.get_devicectl_lock_state()
    print(f"[2/5] devicectl lockState: {lock_info}")

    print("[3/5] Ensuring WDA is built/signed and starting WDA + iproxy...")
    try:
        with manager:
            status = manager.get_status()
            locked = manager.is_locked()
            print(f"[4/5] WDA /status: ready={status.get('ready')} state={status.get('state')} locked={locked}")

            out_dir = cfg.snapshots_dir / "phase1"
            screenshot_path = manager.capture_screenshot(out_dir / "screenshot.png")
            xml_text = manager.get_source(out_dir / "source.xml")

            with Image.open(screenshot_path) as img:
                width, height = img.size

            root = etree.fromstring(xml_text.encode("utf-8"))
            print(
                f"[5/5] Snapshot captured!\n"
                f"  - Screenshot: {screenshot_path} ({width}x{height})\n"
                f"  - UI Source:  {out_dir / 'source.xml'} ({len(xml_text)} chars, root=<{root.tag}>)"
            )
            return 0
    except WDAUntrustedDeveloperError as exc:
        print(f"\nNEEDS_USER_ACTION (Untrusted Developer):\n{exc}")
        return 2
    except WDADeviceLockedError as exc:
        print(f"\nNEEDS_USER_ACTION (Device Locked):\n{exc}")
        return 3
    except WDADeviceNotConnectedError as exc:
        print(f"\nERROR (Device Not Connected):\n{exc}")
        return 1
    except WDAError as exc:
        print(f"\nERROR (WDA):\n{exc}")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
