"""macOS interactive countdown dialog and notification helpers (Phase 3)."""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from enum import StrEnum
from pathlib import Path

LOGGER = logging.getLogger(__name__)

_OSASCRIPT_NOTIFY = (
    "on run argv\n"
    "  if (count of argv) >= 3 then\n"
    '    if (item 3 of argv) is not "" then\n'
    "      display notification (item 2 of argv) with title (item 1 of argv) subtitle (item 3 of argv)\n"
    "    else\n"
    "      display notification (item 2 of argv) with title (item 1 of argv)\n"
    "    end if\n"
    "  else\n"
    "    display notification (item 2 of argv) with title (item 1 of argv)\n"
    "  end if\n"
    "end run"
)


class PromptAction(StrEnum):
    """User choice from the Mac countdown prompt."""

    RUN_NOW = "run_now"
    SNOOZE_15M = "snooze_15m"
    SNOOZE_1H = "snooze_1h"
    SKIP_TODAY = "skip_today"


def notify(title: str, message: str, subtitle: str | None = None) -> None:
    """Send a macOS notification safely via osascript argv."""
    args = ["/usr/bin/osascript", "-e", _OSASCRIPT_NOTIFY, title, message]
    if subtitle:
        args.append(subtitle)
    try:
        proc = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            LOGGER.warning(
                "osascript 通知失败 (exit=%s): %s",
                proc.returncode,
                proc.stderr.strip() or proc.stdout.strip(),
            )
    except (OSError, subprocess.SubprocessError) as exc:
        LOGGER.warning("发送 macOS 通知异常: %s", exc)


def _run_tk_countdown_dialog(
    countdown_seconds: int,
    title: str,
    message: str,
) -> PromptAction:
    """Render a topmost macOS tkinter countdown dialog with 4 action buttons."""
    import tkinter as tk
    from tkinter import ttk

    remaining = max(1, int(countdown_seconds))
    selected: list[PromptAction] = [PromptAction.SNOOZE_15M]

    root = tk.Tk()
    root.title(title)
    root.resizable(False, False)
    root.attributes("-topmost", True)

    container = ttk.Frame(root, padding=(22, 18))
    container.grid(row=0, column=0, sticky="nsew")

    header_label = ttk.Label(
        container,
        text=message,
        font=("PingFang SC", 13, "bold"),
        wraplength=440,
        justify="left",
    )
    header_label.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 8))

    countdown_var = tk.StringVar()
    countdown_label = ttk.Label(
        container,
        textvariable=countdown_var,
        font=("PingFang SC", 12),
        justify="left",
    )
    countdown_label.grid(row=1, column=0, columnspan=4, sticky="w", pady=(0, 16))

    def finish(action: PromptAction) -> None:
        selected[0] = action
        root.quit()
        root.destroy()

    btn_specs = [
        ("立即签到", PromptAction.RUN_NOW),
        ("延后 15 分钟", PromptAction.SNOOZE_15M),
        ("延后 1 小时", PromptAction.SNOOZE_1H),
        ("今天跳过", PromptAction.SKIP_TODAY),
    ]
    for col, (label, action) in enumerate(btn_specs):
        btn = ttk.Button(container, text=label, command=lambda a=action: finish(a))
        btn.grid(row=2, column=col, padx=(0 if col == 0 else 8, 0), sticky="ew")
        if action == PromptAction.RUN_NOW:
            btn.focus_set()

    root.bind("<Return>", lambda _evt: finish(PromptAction.RUN_NOW))
    root.bind("<Escape>", lambda _evt: finish(PromptAction.SKIP_TODAY))
    root.protocol("WM_DELETE_WINDOW", lambda: finish(PromptAction.SNOOZE_15M))

    # Center on primary screen
    root.update_idletasks()
    win_w = root.winfo_reqwidth()
    win_h = root.winfo_reqheight()
    pos_x = max(0, (root.winfo_screenwidth() - win_w) // 2)
    pos_y = max(0, (root.winfo_screenheight() - win_h) // 3)
    root.geometry(f"+{pos_x}+{pos_y}")
    root.lift()
    root.focus_force()

    seconds_left = remaining

    def tick() -> None:
        nonlocal seconds_left
        if seconds_left <= 0:
            finish(PromptAction.RUN_NOW)
            return
        countdown_var.set(f"将于 {seconds_left} 秒后自动开始今日签到（无操作将自动执行）。")
        seconds_left -= 1
        root.after(1000, tick)

    tick()
    root.mainloop()
    return selected[0]


def prompt_checkin_countdown(
    countdown_seconds: int = 30,
    title: str = "森空岛自动签到",
    message: str = "检测到 iPhone 已通过 USB 连接，即将自动执行今日签到。",
) -> PromptAction:
    """Show countdown dialog on macOS in an isolated subprocess and return chosen action."""
    seconds = max(1, int(countdown_seconds))
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--prompt-dialog",
        "--countdown",
        str(seconds),
        "--title",
        title,
        "--message",
        message,
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=seconds + 15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        LOGGER.warning("倒计时弹窗子进程超时，按默认策略立即执行签到。")
        return PromptAction.RUN_NOW
    except OSError as exc:
        LOGGER.warning("启动倒计时弹窗子进程失败，安全延后 15 分钟: %s", exc)
        return PromptAction.SNOOZE_15M

    if proc.returncode != 0:
        LOGGER.warning(
            "倒计时弹窗异常退出 (exit=%s): %s",
            proc.returncode,
            proc.stderr.strip() or proc.stdout.strip(),
        )
        return PromptAction.SNOOZE_15M

    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        LOGGER.warning("倒计时弹窗未返回有效选择，安全延后 15 分钟。")
        return PromptAction.SNOOZE_15M

    try:
        return PromptAction(lines[-1])
    except ValueError:
        LOGGER.warning("倒计时弹窗返回未知动作 %r，安全延后 15 分钟。", lines[-1])
        return PromptAction.SNOOZE_15M


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="macOS countdown dialog & notification helper")
    parser.add_argument("--prompt-dialog", action="store_true", help="Display countdown dialog")
    parser.add_argument("--countdown", type=int, default=30, help="Countdown seconds")
    parser.add_argument("--title", default="森空岛自动签到", help="Dialog or notification title")
    parser.add_argument(
        "--message",
        default="检测到 iPhone 已通过 USB 连接，即将自动执行今日签到。",
        help="Dialog or notification body",
    )
    parser.add_argument("--notify", action="store_true", help="Send macOS notification")
    parser.add_argument("--subtitle", default="", help="Optional notification subtitle")
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    if args.notify:
        notify(args.title, args.message, subtitle=args.subtitle or None)
        return 0
    if args.prompt_dialog:
        action = _run_tk_countdown_dialog(args.countdown, args.title, args.message)
        print(action.value, flush=True)
        return 0
    _build_parser().print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
