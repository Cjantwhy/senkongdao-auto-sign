"""Entry point for USB-triggered iPhone auto check-in daemon (Phase 3)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from config import AppConfig, PROJECT_ROOT, load_config
from flows.skland import CheckinStatus, SklandFlow, SklandFlowError
from notifier import PromptAction, notify, prompt_checkin_countdown
from wda_manager import (
    WDADeviceLockedError,
    WDADeviceNotConnectedError,
    WDAError,
    WDAIDEConnectionError,
    WDAManager,
    WDAUntrustedDeveloperError,
)

LOGGER = logging.getLogger("skland_daemon")


@dataclass(frozen=True)
class CheckinState:
    """Persistent daily check-in and snooze/cooldown state stored in state.json."""

    last_checkin_date: str | None = None
    last_checkin_at: str | None = None
    last_status: str | None = None
    skipped_date: str | None = None
    snooze_until: str | None = None
    last_error: str | None = None
    last_error_at: str | None = None


def _local_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    if now.tzinfo is None:
        return now.astimezone()
    return now


def _parse_iso_datetime(raw: str | None, reference_tz: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=reference_tz)
    return dt


class StateStore:
    """Atomic JSON persistence and trigger eligibility rules for state.json."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> CheckinState:
        if not self.path.exists():
            return CheckinState()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("state.json 根节点不是对象")
            return CheckinState(
                last_checkin_date=raw.get("last_checkin_date"),
                last_checkin_at=raw.get("last_checkin_at"),
                last_status=raw.get("last_status"),
                skipped_date=raw.get("skipped_date"),
                snooze_until=raw.get("snooze_until"),
                last_error=raw.get("last_error"),
                last_error_at=raw.get("last_error_at"),
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            LOGGER.warning("读取 %s 失败，将使用空状态重建: %s", self.path, exc)
            return CheckinState()

    def save(self, state: CheckinState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(asdict(state), ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        finally:
            tmp_path = Path(tmp_name)
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def should_trigger(self, now: datetime | None = None) -> tuple[bool, str]:
        current = _local_now(now)
        today_str = current.date().isoformat()
        state = self.load()

        if state.last_checkin_date == today_str:
            return False, f"今日 ({today_str}) 已完成签到"
        if state.skipped_date == today_str:
            return False, f"今日 ({today_str}) 已选择跳过"

        snooze_dt = _parse_iso_datetime(state.snooze_until, current.tzinfo)
        if snooze_dt is not None and snooze_dt > current:
            return False, f"处于延后/冷却期内，截止 {snooze_dt.strftime('%Y-%m-%d %H:%M:%S')}"

        return True, f"今日 ({today_str}) 尚未签到且不在冷却期内"

    def record_checkin_success(
        self,
        status: str,
        now: datetime | None = None,
    ) -> CheckinState:
        current = _local_now(now)
        prev = self.load()
        updated = CheckinState(
            last_checkin_date=current.date().isoformat(),
            last_checkin_at=current.isoformat(),
            last_status=status,
            skipped_date=None if prev.skipped_date == current.date().isoformat() else prev.skipped_date,
            snooze_until=None,
            last_error=None,
            last_error_at=None,
        )
        self.save(updated)
        return updated

    def record_snooze(
        self,
        minutes: int,
        now: datetime | None = None,
    ) -> CheckinState:
        current = _local_now(now)
        prev = self.load()
        until = current + timedelta(minutes=minutes)
        updated = CheckinState(
            last_checkin_date=prev.last_checkin_date,
            last_checkin_at=prev.last_checkin_at,
            last_status=prev.last_status,
            skipped_date=prev.skipped_date,
            snooze_until=until.isoformat(),
            last_error=prev.last_error,
            last_error_at=prev.last_error_at,
        )
        self.save(updated)
        return updated

    def record_skip_today(self, now: datetime | None = None) -> CheckinState:
        current = _local_now(now)
        prev = self.load()
        updated = CheckinState(
            last_checkin_date=prev.last_checkin_date,
            last_checkin_at=prev.last_checkin_at,
            last_status=prev.last_status,
            skipped_date=current.date().isoformat(),
            snooze_until=None,
            last_error=prev.last_error,
            last_error_at=prev.last_error_at,
        )
        self.save(updated)
        return updated

    def record_error(
        self,
        message: str,
        cooldown_minutes: int = 10,
        now: datetime | None = None,
    ) -> CheckinState:
        current = _local_now(now)
        prev = self.load()
        until = current + timedelta(minutes=cooldown_minutes)
        updated = CheckinState(
            last_checkin_date=prev.last_checkin_date,
            last_checkin_at=prev.last_checkin_at,
            last_status=prev.last_status,
            skipped_date=prev.skipped_date,
            snooze_until=until.isoformat(),
            last_error=message,
            last_error_at=current.isoformat(),
        )
        self.save(updated)
        return updated


def _wait_until_unlocked(
    wda: WDAManager,
    timeout_seconds: float = 90.0,
    poll_interval: float = 2.0,
    use_wda: bool = False,
) -> bool:
    """Wait until the iPhone is unlocked, sending one macOS notification if locked."""
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    notified = False
    auto_unlock_tried = False

    while True:
        locked = wda.is_locked() if use_wda else wda.is_locked_before_wda()
        if not locked:
            return True

        if use_wda and not auto_unlock_tried:
            auto_unlock_tried = True
            if wda.try_unlock_without_passcode():
                LOGGER.info("iPhone 处于锁屏状态且未设置密码，已通过 WDA 自动解锁。")
                return True

        if not notified:
            LOGGER.info("检测到 iPhone 处于锁屏状态，已通知用户解锁...")
            notify("森空岛自动签到", "检测到 iPhone 处于锁屏状态，请解锁手机后继续自动签到。")
            notified = True

        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval)


def _configure_logging(cfg: AppConfig) -> None:
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = cfg.logs_dir / "daemon.log"

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    if root_logger.handlers:
        return

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(fmt)

    root_logger.addHandler(stream_handler)
    root_logger.addHandler(file_handler)


def _save_best_effort_error_snapshot(wda: WDAManager, cfg: AppConfig, ts: str) -> None:
    try:
        if wda._is_wda_ready():
            err_dir = cfg.snapshots_dir / "errors"
            png_p, xml_p, _ = wda.capture_snapshot(err_dir, f"{ts}_failure")
            LOGGER.info("已保存失败现场快照: %s / %s", png_p, xml_p)
    except (WDAError, OSError):
        pass


def run_checkin_cycle(
    cfg: AppConfig,
    store: StateStore,
    use_prompt: bool = True,
    force: bool = False,
    force_cold_start: bool = False,
    unlock_timeout: float = 90.0,
) -> int:
    """Execute one check-in trigger cycle (prompt, lock check, WDA, Skland flow, state)."""
    if not force:
        eligible, reason = store.should_trigger()
        if not eligible:
            LOGGER.info("跳过本次触发: %s", reason)
            return 0

    if use_prompt:
        action = prompt_checkin_countdown(countdown_seconds=cfg.countdown_seconds)
        LOGGER.info("用户在倒计时弹窗选择了: %s", action.value)
        if action == PromptAction.SNOOZE_15M:
            store.record_snooze(15)
            notify("森空岛自动签到", "已延后 15 分钟后再提醒。")
            return 0
        if action == PromptAction.SNOOZE_1H:
            store.record_snooze(60)
            notify("森空岛自动签到", "已延后 1 小时后再提醒。")
            return 0
        if action == PromptAction.SKIP_TODAY:
            store.record_skip_today()
            notify("森空岛自动签到", "已跳过今日自动签到。")
            return 0

    now = _local_now()
    today_str = now.date().isoformat()
    ts = now.strftime("%Y%m%d_%H%M%S")
    wda = WDAManager(cfg)
    snapshot_saved = False

    try:
        if not wda.is_device_connected():
            raise WDADeviceNotConnectedError(
                f"未检测到目标 iPhone ({cfg.device_udid}) 的 USB 连接。"
            )

        if not _wait_until_unlocked(
            wda,
            timeout_seconds=unlock_timeout,
            use_wda=False,
        ):
            raise WDADeviceLockedError("等待 iPhone 解锁超时，请解锁手机后重试。")

        if wda.needs_resign():
            if wda.uses_legacy_backend:
                LOGGER.info("手机上尚未安装可用的 legacy WDA，准备编译并伪签名安装...")
                notify("森空岛自动签到", "正在为旧版 iOS 编译并安装 WDA，请保持手机连接...")
            else:
                LOGGER.info("检测到 WDA 签名缺失或接近/超过 %s 天有效期，准备重新签名编译...", cfg.sign_max_age_days)
                notify(
                    "森空岛自动签到",
                    "WDA 签名即将到期或缺失，正在自动重新编译签名，请保持手机连接...",
                )

        with wda:
            if not _wait_until_unlocked(
                wda,
                timeout_seconds=unlock_timeout,
                use_wda=True,
            ):
                raise WDADeviceLockedError("WDA 就绪后检测到 iPhone 仍处于锁屏状态，请先解锁。")

            flow = SklandFlow(wda, snapshot_dir=cfg.snapshots_dir / "runs" / today_str)
            try:
                result = flow.run_checkin(
                    save_snapshots=True,
                    snapshot_prefix=f"{ts}_",
                    ensure_launched=True,
                    force_cold_start=force_cold_start,
                )
            except Exception:
                _save_best_effort_error_snapshot(wda, cfg, ts)
                snapshot_saved = True
                raise

        store.record_checkin_success(result.status.value)
        cum_days = result.page_info.cumulative_days
        cum_desc = f"本月累计 {cum_days} 天" if cum_days is not None else "状态已确认"
        LOGGER.info("签到流程完成: status=%s, %s", result.status.value, result.reason)
        if result.status == CheckinStatus.CHECKED_IN_NOW:
            notify("森空岛自动签到成功", f"今日《明日方舟：终末地》自动签到成功（{cum_desc}）。")
        else:
            notify("森空岛自动签到成功", f"今日《明日方舟：终末地》已完成签到（{cum_desc}）。")
        return 0

    except WDAIDEConnectionError as exc:
        LOGGER.error("WDA XCTest 握手失败（已自动重试）: %s", exc)
        store.record_error(str(exc), cooldown_minutes=10)
        notify(
            "森空岛自动签到失败：需处理设备连接",
            "看手机是否要求输入密码授权自动化；没有的话请在 Xcode Devices 中删除该 iPhone 后重新连接配对。",
        )
        return 1
    except (
        WDAUntrustedDeveloperError,
        WDADeviceLockedError,
        WDADeviceNotConnectedError,
        WDAError,
        SklandFlowError,
        NotImplementedError,
    ) as exc:
        LOGGER.error("签到流程失败: %s", exc)
        if not snapshot_saved:
            _save_best_effort_error_snapshot(wda, cfg, ts)
        store.record_error(str(exc), cooldown_minutes=10)
        notify("森空岛自动签到失败", str(exc)[:180])
        return 1
    except Exception as exc:
        LOGGER.exception("签到流程发生未预期异常")
        if not snapshot_saved:
            _save_best_effort_error_snapshot(wda, cfg, ts)
        store.record_error(str(exc), cooldown_minutes=10)
        notify("森空岛自动签到失败", str(exc)[:180])
        return 1


def run_daemon(
    cfg: AppConfig,
    store: StateStore,
    poll_interval: float = 3.0,
    use_prompt: bool = True,
    force_cold_start: bool = False,
) -> int:
    """Continuously monitor USB connection and trigger daily check-in when eligible."""
    stop_requested = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        LOGGER.info("收到退出信号 (%s)，准备停止守护进程...", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    probe = WDAManager(cfg)
    was_connected = False
    LOGGER.info(
        "森空岛自动签到守护进程已启动: device=%s (%s), poll=%.1fs",
        cfg.device_name,
        cfg.device_udid,
        poll_interval,
    )

    while not stop_requested:
        try:
            connected = probe.is_device_connected()
        except WDAError as exc:
            LOGGER.warning("检查 USB 设备连接时出现短暂异常: %s", exc)
            connected = False

        if connected and not was_connected:
            LOGGER.info("检测到目标 iPhone 已通过 USB 接入。")
        elif not connected and was_connected:
            LOGGER.info("目标 iPhone USB 连接已断开。")
        was_connected = connected

        if connected:
            eligible, reason = store.should_trigger()
            if eligible:
                LOGGER.info("触发每日签到流程: %s", reason)
                run_checkin_cycle(
                    cfg,
                    store,
                    use_prompt=use_prompt,
                    force=False,
                    force_cold_start=force_cold_start,
                )

        sleep_until = time.monotonic() + max(0.5, poll_interval)
        while not stop_requested and time.monotonic() < sleep_until:
            time.sleep(min(0.5, max(0.0, sleep_until - time.monotonic())))

    LOGGER.info("守护进程已安全退出。")
    return 0


def _print_status(cfg: AppConfig, store: StateStore) -> int:
    state = store.load()
    eligible, reason = store.should_trigger()
    wda = WDAManager(cfg)
    backend = "legacy" if wda.uses_legacy_backend else "xcode"
    try:
        resign_needed: object = wda.needs_resign()
    except WDAError as exc:
        resign_needed = f"unknown ({exc})"
    print(f"State file: {store.path}")
    print(f"Eligible now: {eligible} ({reason})")
    print(f"WDA backend: {backend} (config: {cfg.wda_backend}, iOS: {wda.get_ios_version() or 'unknown'})")
    print(f"WDA needs resign: {resign_needed}")
    print("Saved state:")
    print(json.dumps(asdict(state), ensure_ascii=False, indent=2))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="森空岛 iPhone USB 触发式自动签到守护程序")
    parser.add_argument("--config", type=Path, default=None, help="Optional config.json path")
    parser.add_argument(
        "--state-file",
        type=Path,
        default=PROJECT_ROOT / "state.json",
        help="Path to state.json (default: ./state.json)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=3.0,
        help="USB polling interval in seconds for daemon mode (default: 3.0)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single check-in evaluation cycle and exit",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="Skip macOS countdown prompt and run immediately",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore today's completed/skipped/snooze state (with --once)",
    )
    parser.add_argument(
        "--force-cold-start",
        action="store_true",
        help="Terminate and cold-launch 森空岛 before checking in",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print current state.json, trigger eligibility, and WDA resign status",
    )
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    cfg = load_config(args.config)
    _configure_logging(cfg)
    store = StateStore(args.state_file)

    if args.status:
        return _print_status(cfg, store)

    if args.once:
        return run_checkin_cycle(
            cfg,
            store,
            use_prompt=not args.no_prompt,
            force=args.force,
            force_cold_start=args.force_cold_start,
        )

    return run_daemon(
        cfg,
        store,
        poll_interval=args.poll_interval,
        use_prompt=not args.no_prompt,
        force_cold_start=args.force_cold_start,
    )


if __name__ == "__main__":
    raise SystemExit(main())
