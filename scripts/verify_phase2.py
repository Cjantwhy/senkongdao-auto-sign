"""Phase 2 verification script: offline XML unit checks + live Home -> Board -> Checkin test."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import load_config
from flows.skland import (
    CheckinResult,
    CheckinStatus,
    PageState,
    SklandFlow,
    SklandFlowError,
    detect_page_state,
    evaluate_checkin_status,
    find_visible_text_element,
    parse_checkin_page,
)
from wda_manager import (
    WDADeviceLockedError,
    WDADeviceNotConnectedError,
    WDAError,
    WDAManager,
    WDAUntrustedDeveloperError,
)


def _print_result(result: CheckinResult) -> None:
    info = result.page_info
    print("CheckinResult:")
    print(f"  - status:          {result.status.value}")
    print(f"  - reason:          {result.reason}")
    print(f"  - title:           {info.title!r}")
    print(f"  - account_name:    {info.account_name!r}")
    print(f"  - cumulative_days: {info.cumulative_days}")
    print(f"  - cards_count:     {len(info.cards)}")
    print(f"  - claimed_days:    {list(info.claimed_days)}")
    if result.snapshots:
        print("  - snapshots:")
        for key, path in sorted(result.snapshots.items()):
            print(f"      {key}: {path}")


def run_offline_checks(phase2_dir: Path) -> int:
    home_xml = (phase2_dir / "01_home.xml").read_text(encoding="utf-8")
    board_xml = (phase2_dir / "02_board.xml").read_text(encoding="utf-8")
    checkin_xml = (phase2_dir / "03_checkin.xml").read_text(encoding="utf-8")

    home_state = detect_page_state(home_xml)
    board_state = detect_page_state(board_xml)
    checkin_state = detect_page_state(checkin_xml)

    assert home_state == PageState.HOME, f"Expected HOME, got {home_state}"
    assert board_state == PageState.BOARD, f"Expected BOARD, got {board_state}"
    assert checkin_state == PageState.CHECKIN, f"Expected CHECKIN, got {checkin_state}"

    info = parse_checkin_page(checkin_xml)
    assert "终末地" in info.title and "每日签到工具" in info.title, f"Unexpected title: {info.title!r}"
    assert info.account_name == "Cjantwhy", f"Expected account_name='Cjantwhy', got {info.account_name!r}"
    assert info.cumulative_days == 1, f"Expected cumulative_days=1, got {info.cumulative_days}"
    assert len(info.cards) == 12, f"Expected 12 visible day cards, got {len(info.cards)}"
    assert info.claimed_days == (1,), f"Expected claimed_days=(1,), got {info.claimed_days}"
    assert info.cards[0].day == 1 and info.cards[0].claimed and not info.cards[0].reward_text_visible
    assert info.cards[1].day == 2 and not info.cards[1].claimed and info.cards[1].reward_text_visible

    status, reason = evaluate_checkin_status(info, today=date(2026, 12, 1))
    assert status == CheckinStatus.ALREADY_CHECKED_IN, f"Expected ALREADY_CHECKED_IN, got {status}: {reason}"

    result = CheckinResult(status=status, page_info=info, reason=reason, snapshots={})
    print("Offline Phase 2 checks PASSED:")
    print(f"  - page_states: 01_home={home_state.value}, 02_board={board_state.value}, 03_checkin={checkin_state.value}")
    _print_result(result)
    return 0


def _reset_to_home(wda: WDAManager, flow: SklandFlow) -> None:
    xml = wda.get_source()
    state = detect_page_state(xml)
    print(f"[reset] Initial screen state: {state.value}")

    if state == PageState.UNKNOWN:
        back_el = find_visible_text_element(xml, "icon back 16", exact=True)
        if back_el is not None:
            bx, by = back_el.rect.center
            print(f"[reset] Tapping native back button ({bx:.1f}, {by:.1f})...")
            wda.tap(bx, by)
            xml = flow._wait_for_page(PageState.BOARD, timeout=12.0)
            state = PageState.BOARD

    if state == PageState.CHECKIN:
        bx, by = SklandFlow.WEBVIEW_BACK_POINT
        print(f"[reset] Tapping WebView back button ({bx:.1f}, {by:.1f})...")
        wda.tap(bx, by)
        xml = flow._wait_for_page(PageState.BOARD, timeout=12.0)
        state = PageState.BOARD

    if state == PageState.BOARD:
        rec_el = find_visible_text_element(xml, "推荐", exact=True, max_y=120.0)
        if rec_el is None:
            raise SklandFlowError("在版区页未找到顶部 '推荐' 标签以重置回首页")
        cx, cy = rec_el.rect.center
        print(f"[reset] Tapping top '推荐' ({cx:.1f}, {cy:.1f})...")
        wda.tap(cx, cy)
        xml = flow._wait_for_page(PageState.HOME, timeout=12.0)
        state = PageState.HOME

    if state != PageState.HOME:
        raise SklandFlowError(f"无法将页面重置到首页，当前状态为: {state.value}")
    print("[reset] Confirmed at HOME.")


def run_live_checks(reset_to_home: bool) -> int:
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

            flow = SklandFlow(wda)
            if reset_to_home:
                _reset_to_home(wda, flow)

            result = flow.run_checkin(snapshot_prefix="verify_")
            print("Live Phase 2 verification PASSED:")
            _print_result(result)
            return 0 if result.status == CheckinStatus.ALREADY_CHECKED_IN else 6
    except WDAUntrustedDeveloperError as exc:
        print(f"NEEDS_USER_ACTION (Untrusted Developer):\n{exc}")
        return 2
    except WDADeviceLockedError as exc:
        print(f"NEEDS_USER_ACTION (Device Locked):\n{exc}")
        return 3
    except WDADeviceNotConnectedError as exc:
        print(f"ERROR (Device Not Connected):\n{exc}")
        return 1
    except (WDAError, SklandFlowError, NotImplementedError) as exc:
        print(f"ERROR (Phase 2 flow):\n{exc}")
        return 4


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify Phase 2 Skland check-in navigation & idempotency")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Run offline assertions against snapshots/phase2/*.xml without connecting to iPhone",
    )
    parser.add_argument(
        "--reset-to-home",
        action="store_true",
        help="In live mode, navigate back to HOME before running the full Home->Board->Checkin flow",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    cfg = load_config()
    if args.offline:
        return run_offline_checks(cfg.snapshots_dir / "phase2")
    return run_live_checks(reset_to_home=args.reset_to_home)


if __name__ == "__main__":
    raise SystemExit(main())
