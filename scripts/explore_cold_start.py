"""Phase 3 observation script: capture cold-start splash ad and home popup sequence."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from lxml import etree

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import load_config
from flows.skland import UIElement, detect_page_state, parse_xml_elements
from wda_manager import (
    WDADeviceLockedError,
    WDADeviceNotConnectedError,
    WDAError,
    WDAManager,
    WDAUntrustedDeveloperError,
)

KEYWORDS = (
    "跳过",
    "广告",
    "关闭",
    "取消",
    "我知道了",
    "不再提示",
    "确定",
    "版区",
    "推荐",
    "关注",
)


def _is_interesting(el: UIElement) -> bool:
    if not el.visible or el.rect.width <= 0 or el.rect.height <= 0:
        return False
    texts = (el.name, el.label, el.value)
    if any(kw in t for t in texts if t for kw in KEYWORDS):
        return True
    if el.tag in ("XCUIElementTypeButton", "XCUIElementTypeImage"):
        if el.rect.x >= 260 and el.rect.y <= 150:
            return True
    if el.tag == "XCUIElementTypeButton":
        return True
    return False


def _format_element(el: UIElement) -> str:
    cx, cy = el.rect.center
    return (
        f"    - {el.tag} name={el.name!r} label={el.label!r} value={el.value!r} "
        f"rect=({el.rect.x:.0f},{el.rect.y:.0f},{el.rect.width:.0f}x{el.rect.height:.0f}) "
        f"center=({cx:.1f},{cy:.1f}) accessible={el.accessible}"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Observe Skland cold-start splash ad & popups")
    parser.add_argument(
        "--duration",
        type=float,
        default=9.5,
        help="Observation window in seconds after launch (default: 9.5)",
    )
    parser.add_argument(
        "--max-frames",
        type=int,
        default=8,
        help="Maximum frames to capture (default: 8)",
    )
    parser.add_argument(
        "--prefix",
        default="cold",
        help="Snapshot filename prefix under snapshots/phase3/ (default: cold)",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    cfg = load_config()
    manager = WDAManager(cfg)

    if not manager.is_device_connected():
        print(f"ERROR: Target iPhone ({cfg.device_udid}) is not connected via USB.")
        return 1

    try:
        with manager as wda:
            if wda.is_locked():
                print("NEEDS_USER_ACTION: iPhone is currently locked. Please unlock it and retry.")
                return 3

            out_dir = cfg.snapshots_dir / "phase3"
            out_dir.mkdir(parents=True, exist_ok=True)

            print(f"[1/3] Terminating {cfg.skland_bundle_id}...")
            terminated = wda.terminate_app(cfg.skland_bundle_id)
            time.sleep(1.0)
            state_after_term = wda.get_app_state(cfg.skland_bundle_id)
            print(f"  terminated={terminated}, app_state={state_after_term}")

            print(f"[2/3] Launching {cfg.skland_bundle_id} (cold start)...")
            t0 = time.monotonic()
            wda.launch_app(
                cfg.skland_bundle_id,
                should_wait_for_quiescence=False,
                as_app_under_test=False,
            )

            print(f"[3/3] Observing up to {args.max_frames} frames over {args.duration:.1f}s...")
            captured = 0
            for idx in range(1, args.max_frames + 1):
                time.sleep(0.4 if idx == 1 else 0.6)
                elapsed = time.monotonic() - t0
                if elapsed > args.duration:
                    break

                stem = f"{args.prefix}_{idx:02d}_t{elapsed:.1f}s"
                try:
                    png_path, xml_path, xml_text = wda.capture_snapshot(out_dir, stem)
                except WDAError as exc:
                    print(f"Frame {idx} (t={elapsed:.1f}s): transient WDAError: {exc}")
                    continue

                captured += 1
                root = etree.fromstring(xml_text.encode("utf-8"))
                bundle_id = root.attrib.get("bundleId", "")
                page_state = detect_page_state(xml_text)
                interesting = [el for el in parse_xml_elements(xml_text) if _is_interesting(el)]

                print(
                    f"Frame {idx} (t={elapsed:.1f}s): bundleId={bundle_id!r} "
                    f"page_state={page_state.value} files=({png_path.name}, {xml_path.name})"
                )
                for el in interesting:
                    print(_format_element(el))

            print(f"Done. Captured {captured} frame(s) under {out_dir}")
            return 0 if captured > 0 else 5
    except WDAUntrustedDeveloperError as exc:
        print(f"NEEDS_USER_ACTION (Untrusted Developer):\n{exc}")
        return 2
    except WDADeviceLockedError as exc:
        print(f"NEEDS_USER_ACTION (Device Locked):\n{exc}")
        return 3
    except WDADeviceNotConnectedError as exc:
        print(f"ERROR (Device Not Connected):\n{exc}")
        return 1
    except WDAError as exc:
        print(f"ERROR (WDA):\n{exc}")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
