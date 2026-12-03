"""Phase 4 verification script: offline checks for claimed/highlighted/missed/offscreen states."""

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
    CheckinDayCard,
    CheckinPageInfo,
    CheckinStatus,
    UIRect,
    evaluate_checkin_status,
    parse_checkin_page,
)


def _dummy_card(day: int, claimed: bool = False, highlighted: bool = False) -> CheckinDayCard:
    rect = UIRect(30.0, 528.0, 84.0, 84.0)
    lrect = UIRect(57.0, 613.0, 32.0, 19.0)
    return CheckinDayCard(
        day=day,
        card_rect=rect,
        label_rect=lrect,
        claimed=claimed,
        highlighted=highlighted,
        has_overlay_image=claimed or highlighted,
        reward_text="2",
        reward_text_visible=not claimed,
    )


def run_offline_checks() -> int:
    cfg = load_config()
    p2_xml = (cfg.snapshots_dir / "phase2" / "03_checkin.xml").read_text(encoding="utf-8")
    p4_xml = (cfg.snapshots_dir / "phase4" / "unclaimed_03_checkin.xml").read_text(encoding="utf-8")

    # 1. Phase 2 claimed Day 1 snapshot
    p2_info = parse_checkin_page(p2_xml)
    assert p2_info.cumulative_days == 1, f"Expected 1, got {p2_info.cumulative_days}"
    assert p2_info.claimed_days == (1,), f"Expected (1,), got {p2_info.claimed_days}"
    assert p2_info.highlighted_days == (), f"Expected (), got {p2_info.highlighted_days}"
    st2, reason2 = evaluate_checkin_status(p2_info, today=date(2026, 12, 1))
    assert st2 == CheckinStatus.ALREADY_CHECKED_IN, f"Expected ALREADY_CHECKED_IN, got {st2}: {reason2}"

    # 2. Phase 4 unclaimed Day 2 snapshot
    p4_info = parse_checkin_page(p4_xml)
    assert p4_info.cumulative_days == 1, f"Expected 1, got {p4_info.cumulative_days}"
    assert p4_info.claimed_days == (1,), f"Expected (1,), got {p4_info.claimed_days}"
    assert p4_info.highlighted_days == (2,), f"Expected (2,), got {p4_info.highlighted_days}"
    st4, reason4 = evaluate_checkin_status(p4_info, today=date(2026, 12, 2))
    assert st4 == CheckinStatus.NOT_CHECKED_IN, f"Expected NOT_CHECKED_IN, got {st4}: {reason4}"

    # 3. Missed-day already-checked-in (cumulative=4 on Dec 5, days 1..4 claimed, day 5 not highlighted)
    missed_cards = tuple(_dummy_card(d, claimed=(d <= 4)) for d in range(1, 13))
    missed_info = CheckinPageInfo(
        title="《明日方舟：终末地》每日签到工具",
        account_name="Cjantwhy",
        cumulative_days=4,
        cards=missed_cards,
        claimed_days=(1, 2, 3, 4),
        highlighted_days=(),
        explicit_checked_in_text=None,
    )
    st_missed, reason_missed = evaluate_checkin_status(missed_info, today=date(2026, 12, 5))
    assert st_missed == CheckinStatus.ALREADY_CHECKED_IN, (
        f"Expected ALREADY_CHECKED_IN, got {st_missed}: {reason_missed}"
    )

    # 4. Day 13 hidden below viewport (cumulative=12 on Dec 13, only days 1..12 visible)
    hidden_cards = tuple(_dummy_card(d, claimed=True) for d in range(1, 13))
    hidden_info = CheckinPageInfo(
        title="《明日方舟：终末地》每日签到工具",
        account_name="Cjantwhy",
        cumulative_days=12,
        cards=hidden_cards,
        claimed_days=tuple(range(1, 13)),
        highlighted_days=(),
        explicit_checked_in_text=None,
    )
    st_hidden, reason_hidden = evaluate_checkin_status(hidden_info, today=date(2026, 12, 13))
    assert st_hidden == CheckinStatus.UNKNOWN, f"Expected UNKNOWN, got {st_hidden}: {reason_hidden}"

    print("Offline Phase 4 checks PASSED (claimed, highlighted, missed-day, offscreen-day13).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify Phase 4 check-in detection logic")
    parser.add_argument("--offline", action="store_true", help="Run offline unit checks")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.offline:
        return run_offline_checks()
    build_parser().print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
