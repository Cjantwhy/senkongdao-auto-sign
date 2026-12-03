"""Phase 3 verification script: offline state/XML/resign checks, notifier test, and live cold-start."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import load_config
from flows.skland import (
    CheckinStatus,
    SklandFlow,
    find_popup_dismiss_element,
    find_splash_skip_element,
)
from main import StateStore
from notifier import PromptAction, notify, prompt_checkin_countdown
from wda_manager import WDAManager


def _make_synthetic_xml(body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<XCUIElementTypeApplication type="XCUIElementTypeApplication" name="森空岛" label="森空岛" '
        'enabled="true" visible="true" accessible="false" x="0" y="0" width="428" height="926" '
        'bundleId="com.hypergryph.skland">\n'
        '  <XCUIElementTypeWindow type="XCUIElementTypeWindow" enabled="true" visible="true" '
        'accessible="false" x="0" y="0" width="428" height="926">\n'
        f"{body}\n"
        "  </XCUIElementTypeWindow>\n"
        "</XCUIElementTypeApplication>\n"
    )


def run_offline_checks() -> int:
    cfg = load_config()
    phase2_dir = cfg.snapshots_dir / "phase2"
    phase3_dir = cfg.snapshots_dir / "phase3"

    # 1. Splash skip detection (synthetic positive + real negative)
    splash_xml = _make_synthetic_xml(
        '    <XCUIElementTypeButton type="XCUIElementTypeButton" name="跳过 4" label="跳过 4" '
        'enabled="true" visible="true" accessible="true" x="342" y="58" width="68" height="30"/>'
    )
    skip_el = find_splash_skip_element(splash_xml)
    assert skip_el is not None and skip_el.name == "跳过 4", f"Expected splash skip, got {skip_el}"

    splash_plain_xml = _make_synthetic_xml(
        '    <XCUIElementTypeStaticText type="XCUIElementTypeStaticText" name="跳过" label="跳过" '
        'value="跳过" enabled="true" visible="true" accessible="true" x="350" y="60" width="52" height="26"/>'
    )
    skip_el2 = find_splash_skip_element(splash_plain_xml)
    assert skip_el2 is not None and skip_el2.name == "跳过", f"Expected plain splash skip, got {skip_el2}"

    for xml_path in (
        phase2_dir / "01_home.xml",
        phase2_dir / "02_board.xml",
        phase2_dir / "03_checkin.xml",
        phase3_dir / "cold_01_t1.7s.xml",
    ):
        xml_text = xml_path.read_text(encoding="utf-8")
        assert find_splash_skip_element(xml_text) is None, f"Unexpected splash match in {xml_path}"

    # 2. Popup dismiss detection (synthetic positive + real negative)
    modal_ack_xml = _make_synthetic_xml(
        '    <XCUIElementTypeButton type="XCUIElementTypeButton" name="我知道了" label="我知道了" '
        'enabled="true" visible="true" accessible="true" x="130" y="620" width="168" height="42"/>'
    )
    ack_el = find_popup_dismiss_element(modal_ack_xml)
    assert ack_el is not None and ack_el.name == "我知道了", f"Expected modal ack, got {ack_el}"

    modal_close_xml = _make_synthetic_xml(
        '    <XCUIElementTypeButton type="XCUIElementTypeButton" name="icon close 16" label="icon close 16" '
        'enabled="true" visible="true" accessible="true" x="196" y="710" width="36" height="36"/>'
    )
    close_el = find_popup_dismiss_element(modal_close_xml)
    assert close_el is not None and close_el.name == "icon close 16", f"Expected modal close, got {close_el}"

    alert_xml = _make_synthetic_xml(
        '    <XCUIElementTypeAlert type="XCUIElementTypeAlert" name="通知权限" label="通知权限" '
        'enabled="true" visible="true" accessible="false" x="79" y="340" width="270" height="180">\n'
        '      <XCUIElementTypeButton type="XCUIElementTypeButton" name="稍后再说" label="稍后再说" '
        'enabled="true" visible="true" accessible="true" x="85" y="470" width="120" height="44"/>\n'
        '      <XCUIElementTypeButton type="XCUIElementTypeButton" name="允许" label="允许" '
        'enabled="true" visible="true" accessible="true" x="220" y="470" width="120" height="44"/>\n'
        "    </XCUIElementTypeAlert>"
    )
    alert_el = find_popup_dismiss_element(alert_xml)
    assert alert_el is not None and alert_el.name == "稍后再说", f"Expected alert dismiss, got {alert_el}"

    for xml_path in (
        phase2_dir / "01_home.xml",
        phase2_dir / "02_board.xml",
        phase2_dir / "03_checkin.xml",
    ):
        xml_text = xml_path.read_text(encoding="utf-8")
        assert find_popup_dismiss_element(xml_text) is None, f"Unexpected popup match in {xml_path}"

    # 3. StateStore transitions
    tz = timezone(timedelta(hours=8))
    base_now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=tz)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        store = StateStore(tmp_path / "state.json")

        eligible, _ = store.should_trigger(now=base_now)
        assert eligible, "Fresh StateStore should trigger"

        store.record_snooze(15, now=base_now)
        assert not store.should_trigger(now=base_now + timedelta(minutes=5))[0]
        assert store.should_trigger(now=base_now + timedelta(minutes=16))[0]

        store.record_skip_today(now=base_now)
        assert not store.should_trigger(now=base_now + timedelta(hours=2))[0]
        assert store.should_trigger(now=base_now + timedelta(days=1))[0]

        store.record_checkin_success("already_checked_in", now=base_now)
        assert not store.should_trigger(now=base_now + timedelta(hours=3))[0]
        assert store.should_trigger(now=base_now + timedelta(days=1))[0]

        store.record_error("test err", cooldown_minutes=10, now=base_now + timedelta(days=1))
        assert not store.should_trigger(now=base_now + timedelta(days=1, minutes=5))[0]
        assert store.should_trigger(now=base_now + timedelta(days=1, minutes=11))[0]

        # 4. WDAManager.needs_resign()
        derived = tmp_path / "derived"
        products = derived / "Build" / "Products"
        products.mkdir(parents=True)
        (products / "WebDriverAgentRunner_iphoneos.xctestrun").write_text("<plist/>", encoding="utf-8")

        temp_cfg = replace(cfg, wda_derived_data_dir=derived)
        wda = WDAManager(temp_cfg)
        assert wda.needs_resign(), "Missing stamp should require resign"

        stamp_path = wda.get_build_stamp_path()
        fresh_meta = {
            "built_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
            "team_id": cfg.team_id,
            "bundle_prefix": cfg.wda_bundle_prefix,
            "device_udid": cfg.device_udid,
        }
        stamp_path.write_text(json.dumps(fresh_meta), encoding="utf-8")
        assert not wda.needs_resign(), "2-day-old stamp should not require resign"

        stale_meta = dict(fresh_meta)
        stale_meta["built_at"] = (datetime.now(timezone.utc) - timedelta(days=6.5)).isoformat()
        stamp_path.write_text(json.dumps(stale_meta), encoding="utf-8")
        assert wda.needs_resign(), "6.5-day-old stamp should require resign"

    print("Offline Phase 3 checks PASSED (splash skip, popup dismiss, StateStore, needs_resign).")
    return 0


def run_notifier_test() -> int:
    notify("森空岛自动签到（阶段 3 测试）", "通知通道与倒计时弹窗测试启动")
    action = prompt_checkin_countdown(
        countdown_seconds=2,
        title="森空岛自动签到（阶段 3 测试）",
        message="正在验证 macOS 倒计时弹窗（2 秒后自动选择立即签到）。",
    )
    print(f"Notifier prompt returned: {action.value}")
    assert action == PromptAction.RUN_NOW, f"Expected RUN_NOW after 2s auto-countdown, got {action}"
    return 0


def run_live_cold_start() -> int:
    cfg = load_config()
    manager = WDAManager(cfg)
    if not manager.is_device_connected():
        print(f"ERROR: Target iPhone ({cfg.device_udid}) is not connected via USB.")
        return 1

    with manager as wda:
        if wda.is_locked():
            print("NEEDS_USER_ACTION: iPhone is currently locked. Please unlock it and retry.")
            return 3
        flow = SklandFlow(wda, snapshot_dir=cfg.snapshots_dir / "phase3")
        result = flow.run_checkin(
            save_snapshots=True,
            snapshot_prefix="verify_cold_",
            ensure_launched=True,
            force_cold_start=True,
        )
        print("Live cold-start Phase 3 verification PASSED:")
        print(f"  - status:          {result.status.value}")
        print(f"  - reason:          {result.reason}")
        print(f"  - cumulative_days: {result.page_info.cumulative_days}")
        for key, path in sorted(result.snapshots.items()):
            print(f"  - snapshot[{key}]: {path}")
        return 0 if result.status == CheckinStatus.ALREADY_CHECKED_IN else 6


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify Phase 3 modules")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--offline", action="store_true", help="Run offline unit checks")
    group.add_argument("--test-notifier", action="store_true", help="Test macOS notification + 2s dialog")
    group.add_argument("--live-cold-start", action="store_true", help="Test live cold-start -> checkin")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.offline:
        return run_offline_checks()
    if args.test_notifier:
        return run_notifier_test()
    return run_live_cold_start()


if __name__ == "__main__":
    raise SystemExit(main())
