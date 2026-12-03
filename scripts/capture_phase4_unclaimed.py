"""Phase 4 Step 1: capture today's unclaimed check-in page PNG + XML without clicking."""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import load_config
from flows.skland import SklandFlow, SklandFlowError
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

    if not manager.is_device_connected():
        print(f"ERROR: Target iPhone ({cfg.device_udid}) is not connected via USB.")
        return 1

    lock_info = manager.get_devicectl_lock_state()
    print(f"devicectl lockState: {lock_info}")

    try:
        with manager as wda:
            if wda.is_locked():
                print("NEEDS_USER_ACTION: iPhone is currently locked. Please unlock it and retry.")
                return 3

            out_dir = cfg.snapshots_dir / "phase4"
            flow = SklandFlow(wda, snapshot_dir=out_dir)

            print("[1/2] Cold-starting 森空岛 and preparing home screen...")
            _, launch_snapshots = flow.launch_and_prepare_home(
                force_cold_start=True,
                save_snapshots=True,
                snapshot_prefix="unclaimed_",
            )

            print("[2/2] Navigating to check-in page (inspection only, no click)...")
            result = flow.inspect_checkin_state(
                save_snapshots=True,
                snapshot_prefix="unclaimed_",
            )

            all_snapshots = {**launch_snapshots, **result.snapshots}
            info = result.page_info
            print("\nUnclaimed Check-in Inspection:")
            print(f"  - status:          {result.status.value}")
            print(f"  - reason:          {result.reason}")
            print(f"  - title:           {info.title!r}")
            print(f"  - account_name:    {info.account_name!r}")
            print(f"  - cumulative_days: {info.cumulative_days}")
            print(f"  - claimed_days:    {list(info.claimed_days)}")
            print(f"  - cards ({len(info.cards)}):")
            for card in info.cards:
                print(
                    f"      day={card.day:2d} claimed={card.claimed} "
                    f"overlay_img={card.has_overlay_image} "
                    f"reward={card.reward_text!r}(vis={card.reward_text_visible}) "
                    f"card_rect=({card.card_rect.x:.0f},{card.card_rect.y:.0f},{card.card_rect.width:.0f}x{card.card_rect.height:.0f}) "
                    f"label_rect=({card.label_rect.x:.0f},{card.label_rect.y:.0f},{card.label_rect.width:.0f}x{card.label_rect.height:.0f})"
                )
            print("  - snapshots:")
            for key, path in sorted(all_snapshots.items()):
                print(f"      {key}: {path}")
            return 0
    except WDAUntrustedDeveloperError as exc:
        print(f"NEEDS_USER_ACTION (Untrusted Developer):\n{exc}")
        return 2
    except WDADeviceLockedError as exc:
        print(f"NEEDS_USER_ACTION (Device Locked):\n{exc}")
        return 3
    except WDADeviceNotConnectedError as exc:
        print(f"ERROR (Device Not Connected):\n{exc}")
        return 1
    except (WDAError, SklandFlowError) as exc:
        print(f"ERROR (Phase 4 capture):\n{exc}")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
