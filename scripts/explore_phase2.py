"""Phase 2 exploration helper: tap by text/coordinates and capture snapshots under snapshots/phase2/."""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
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

INTERESTING_TAGS = {
    "XCUIElementTypeButton",
    "XCUIElementTypeLink",
    "XCUIElementTypeWebView",
    "XCUIElementTypeTabBar",
}


@dataclass(frozen=True)
class UIElement:
    tag: str
    name: str
    label: str
    value: str
    x: float
    y: float
    width: float
    height: float
    accessible: str
    visible: str

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2.0, self.y + self.height / 2.0)

    def format_line(self) -> str:
        cx, cy = self.center
        return (
            f"  - {self.tag} name={self.name!r} label={self.label!r} value={self.value!r} "
            f"rect=({self.x:.0f},{self.y:.0f},{self.width:.0f}x{self.height:.0f}) "
            f"center=({cx:.1f},{cy:.1f}) accessible={self.accessible}"
        )


def _parse_float(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _collect_elements(root: etree._Element) -> list[UIElement]:
    elements: list[UIElement] = []
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        attrib = node.attrib
        elements.append(
            UIElement(
                tag=node.tag,
                name=attrib.get("name", ""),
                label=attrib.get("label", ""),
                value=attrib.get("value", ""),
                x=_parse_float(attrib.get("x")),
                y=_parse_float(attrib.get("y")),
                width=_parse_float(attrib.get("width")),
                height=_parse_float(attrib.get("height")),
                accessible=attrib.get("accessible", ""),
                visible=attrib.get("visible", ""),
            )
        )
    return elements


def _find_text_matches(xml_text: str, query: str) -> tuple[list[UIElement], str]:
    root = etree.fromstring(xml_text.encode("utf-8"))
    visible_items = [
        el
        for el in _collect_elements(root)
        if el.visible == "true" and el.width > 0 and el.height > 0
    ]

    exact = [el for el in visible_items if query in (el.name, el.label, el.value)]
    if exact:
        return exact, "exact"

    substr = [
        el
        for el in visible_items
        if query in el.name or query in el.label or query in el.value
    ]
    return substr, "substring"


def _pick_best_match(matches: list[UIElement]) -> UIElement:
    # Prefer smaller/more-specific interactive elements (e.g. Button/StaticText over huge containers)
    def sort_key(el: UIElement) -> tuple[int, float]:
        is_container = 1 if el.tag in ("XCUIElementTypeOther", "XCUIElementTypeCell") else 0
        area = el.width * el.height
        return (is_container, area)

    return min(matches, key=sort_key)


def _print_summary(png_path: Path, xml_path: Path, xml_text: str) -> None:
    with Image.open(png_path) as img:
        px_w, px_h = img.size

    root = etree.fromstring(xml_text.encode("utf-8"))
    app_name = root.attrib.get("name", "")
    bundle_id = root.attrib.get("bundleId", "")
    logical_w = root.attrib.get("width", "?")
    logical_h = root.attrib.get("height", "?")

    print(f"Snapshot saved:")
    print(f"  - PNG: {png_path} ({px_w}x{px_h} px)")
    print(f"  - XML: {xml_path} ({len(xml_text)} chars)")
    print(f"  - App: name={app_name!r} bundleId={bundle_id!r} logical={logical_w}x{logical_h} pt")

    visible_interesting = [
        el
        for el in _collect_elements(root)
        if el.visible == "true"
        and el.width > 0
        and el.height > 0
        and (
            bool(el.name or el.label or el.value)
            or el.tag in INTERESTING_TAGS
        )
    ]
    print(f"Visible interesting elements ({len(visible_interesting)}):")
    for el in visible_interesting:
        print(el.format_line())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Phase 2 WDA exploration helper")
    parser.add_argument(
        "--capture",
        required=True,
        help="Snapshot stem saved to snapshots/phase2/<stem>.{png,xml}",
    )
    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        "--tap-text",
        help="Find visible element matching text in current /source XML and tap its center",
    )
    action_group.add_argument(
        "--tap-xy",
        nargs=2,
        type=float,
        metavar=("X", "Y"),
        help="Tap logical point coordinates (X, Y) before capturing",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=2.0,
        help="Seconds to wait after tapping before capturing (default: 2.0)",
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

            if args.tap_text:
                current_xml = wda.get_source()
                matches, match_kind = _find_text_matches(current_xml, args.tap_text)
                if not matches:
                    print(f"ERROR: No visible element found matching text {args.tap_text!r}.")
                    return 5
                print(f"Matched {len(matches)} element(s) ({match_kind}) for {args.tap_text!r}:")
                for m in matches:
                    print(m.format_line())
                chosen = _pick_best_match(matches)
                cx, cy = chosen.center
                print(f"Tapping chosen element center ({cx:.1f}, {cy:.1f})...")
                wda.tap(cx, cy)
                time.sleep(args.wait)
            elif args.tap_xy:
                x, y = args.tap_xy
                print(f"Tapping logical coordinates ({x:.1f}, {y:.1f})...")
                wda.tap(x, y)
                time.sleep(args.wait)

            out_dir = cfg.snapshots_dir / "phase2"
            png_path, xml_path, xml_text = wda.capture_snapshot(out_dir, args.capture)
            _print_summary(png_path, xml_path, xml_text)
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
    except WDAError as exc:
        print(f"ERROR (WDA):\n{exc}")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
