"""Skland (森空岛) check-in automation flow (Phase 2: Home -> Board -> Check-in & Idempotency)."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import date
from enum import Enum
from pathlib import Path

from lxml import etree

from wda_manager import WDAError, WDAManager


class SklandFlowError(RuntimeError):
    """Raised when the Skland automation flow encounters an unexpected UI state or timeout."""


class PageState(str, Enum):
    """Recognized screens during the Skland check-in navigation flow."""

    HOME = "home"
    BOARD = "board"
    CHECKIN = "checkin"
    UNKNOWN = "unknown"


class CheckinStatus(str, Enum):
    """Evaluated daily check-in status on the H5 check-in page."""

    CHECKED_IN_NOW = "checked_in_now"
    ALREADY_CHECKED_IN = "already_checked_in"
    NOT_CHECKED_IN = "not_checked_in"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class UIRect:
    """Logical screen rectangle in points."""

    x: float
    y: float
    width: float
    height: float

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2.0, self.y + self.height / 2.0)

    @property
    def area(self) -> float:
        return self.width * self.height


@dataclass(frozen=True)
class UIElement:
    """Parsed element from WDA /source XML."""

    tag: str
    name: str
    label: str
    value: str
    rect: UIRect
    visible: bool
    accessible: bool


@dataclass(frozen=True)
class CheckinDayCard:
    """A single day reward card on the Skland check-in calendar."""

    day: int
    card_rect: UIRect
    label_rect: UIRect
    claimed: bool
    highlighted: bool
    has_overlay_image: bool
    reward_text: str
    reward_text_visible: bool


@dataclass(frozen=True)
class CheckinPageInfo:
    """Structured data extracted from the Endfield H5 check-in page XML."""

    title: str
    account_name: str
    cumulative_days: int | None
    cards: tuple[CheckinDayCard, ...]
    claimed_days: tuple[int, ...]
    highlighted_days: tuple[int, ...]
    explicit_checked_in_text: str | None


@dataclass(frozen=True)
class CheckinResult:
    """Result of Phase 2 check-in navigation and state inspection."""

    status: CheckinStatus
    page_info: CheckinPageInfo
    reason: str
    snapshots: dict[str, Path]


_DAY_LABEL_RE = re.compile(r"^第(\d+)天$")
_CUMULATIVE_RE = re.compile(r"本月已累计签到\s*(\d+)\s*天")
_EXPLICIT_CHECKED_KEYWORDS = ("今日已签到", "今日已领取", "已签到")
_ALERT_DISMISS_KEYWORDS = ("稍后再说", "以后再说", "暂不", "取消", "我知道了", "关闭", "不再提示")
_MODAL_EXACT_DISMISS_TEXTS = (
    "我知道了",
    "关闭",
    "暂不更新",
    "以后再说",
    "稍后再说",
    "不再提示",
    "取消",
)
_CONTAINER_TAGS = {"XCUIElementTypeOther", "XCUIElementTypeCell"}


def _parse_float(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _node_rect(node: etree._Element) -> UIRect:
    attrib = node.attrib
    return UIRect(
        x=_parse_float(attrib.get("x")),
        y=_parse_float(attrib.get("y")),
        width=_parse_float(attrib.get("width")),
        height=_parse_float(attrib.get("height")),
    )


def _node_to_ui_element(node: etree._Element) -> UIElement:
    attrib = node.attrib
    return UIElement(
        tag=str(node.tag),
        name=attrib.get("name", ""),
        label=attrib.get("label", ""),
        value=attrib.get("value", ""),
        rect=_node_rect(node),
        visible=attrib.get("visible") == "true",
        accessible=attrib.get("accessible") == "true",
    )


def _parse_xml_root(xml_text: str) -> etree._Element:
    try:
        return etree.fromstring(xml_text.encode("utf-8"))
    except etree.XMLSyntaxError as exc:
        raise SklandFlowError(f"解析 WDA /source XML 失败: {exc}") from exc


def parse_xml_elements(xml_text: str) -> list[UIElement]:
    """Parse all XML elements into UIElement dataclasses."""
    root = _parse_xml_root(xml_text)
    return [_node_to_ui_element(node) for node in root.iter() if isinstance(node.tag, str)]


def find_visible_text_element(
    xml_text: str,
    text: str,
    exact: bool = True,
    max_y: float | None = None,
) -> UIElement | None:
    """Find the best visible UI element matching the given text."""
    elements = [
        el
        for el in parse_xml_elements(xml_text)
        if el.visible
        and el.rect.width > 0
        and el.rect.height > 0
        and (max_y is None or el.rect.y <= max_y)
    ]

    matches: list[UIElement] = []
    for el in elements:
        candidates = (el.name, el.label, el.value)
        if exact:
            if text in candidates:
                matches.append(el)
        else:
            if any(text in item for item in candidates if item):
                matches.append(el)

    if not matches:
        return None

    return min(
        matches,
        key=lambda el: (1 if el.tag in _CONTAINER_TAGS else 0, el.rect.area),
    )


def detect_page_state(xml_text: str) -> PageState:
    """Classify the current Skland UI screen from WDA /source XML."""
    root = _parse_xml_root(xml_text)
    if root.attrib.get("bundleId") != SklandFlow.SKLAND_BUNDLE_ID:
        return PageState.UNKNOWN

    if (
        find_visible_text_element(xml_text, "每日签到工具", exact=False) is not None
        or find_visible_text_element(xml_text, "本月已累计签到", exact=False) is not None
    ):
        return PageState.CHECKIN

    if find_visible_text_element(xml_text, "每日签到", exact=True, max_y=300.0) is not None:
        return PageState.BOARD

    if find_visible_text_element(xml_text, "版区", exact=True, max_y=120.0) is not None:
        return PageState.HOME

    return PageState.UNKNOWN


def find_splash_skip_element(xml_text: str) -> UIElement | None:
    """Find a visible splash-ad skip button when not yet on normal Skland pages."""
    root = _parse_xml_root(xml_text)
    if root.attrib.get("bundleId") != SklandFlow.SKLAND_BUNDLE_ID:
        return None
    if detect_page_state(xml_text) in (PageState.HOME, PageState.BOARD, PageState.CHECKIN):
        return None

    candidates: list[UIElement] = []
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        el = _node_to_ui_element(node)
        if not el.visible or el.rect.width <= 0 or el.rect.height <= 0:
            continue
        for text in (el.name, el.label, el.value):
            if text and "跳过" in text and len(text) <= 12:
                candidates.append(el)
                break

    if not candidates:
        return None

    return min(
        candidates,
        key=lambda el: (
            0 if (el.rect.y <= 180.0 and el.rect.x >= 200.0) else 1,
            1 if el.tag in _CONTAINER_TAGS else 0,
            el.rect.area,
        ),
    )


def find_popup_dismiss_element(xml_text: str) -> UIElement | None:
    """Find a dismiss button on a system/in-app alert or fullscreen modal popup."""
    root = _parse_xml_root(xml_text)
    if root.attrib.get("bundleId") != SklandFlow.SKLAND_BUNDLE_ID:
        return None

    alert_candidates: list[UIElement] = []
    for container_tag in ("XCUIElementTypeAlert", "XCUIElementTypeSheet"):
        for alert_node in root.iter(container_tag):
            if alert_node.attrib.get("visible") != "true":
                continue
            for node in alert_node.iter():
                if node.tag not in ("XCUIElementTypeButton", "XCUIElementTypeStaticText"):
                    continue
                el = _node_to_ui_element(node)
                if not el.visible or el.rect.width <= 0 or el.rect.height <= 0:
                    continue
                if any(
                    kw in text
                    for text in (el.name, el.label, el.value)
                    if text
                    for kw in _ALERT_DISMISS_KEYWORDS
                ):
                    alert_candidates.append(el)

    if alert_candidates:
        return min(
            alert_candidates,
            key=lambda el: (0 if el.tag == "XCUIElementTypeButton" else 1, el.rect.area),
        )

    if detect_page_state(xml_text) != PageState.UNKNOWN:
        return None

    modal_candidates: list[UIElement] = []
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        el = _node_to_ui_element(node)
        if not el.visible or el.rect.width <= 0 or el.rect.height <= 0:
            continue
        texts = (el.name, el.label, el.value)
        if any(t in _MODAL_EXACT_DISMISS_TEXTS for t in texts if t):
            modal_candidates.append(el)
            continue
        if el.tag == "XCUIElementTypeButton":
            lower_texts = (el.name.lower(), el.label.lower())
            if any("close" in t for t in lower_texts if t):
                modal_candidates.append(el)

    if not modal_candidates:
        return None

    return min(
        modal_candidates,
        key=lambda el: (1 if el.tag in _CONTAINER_TAGS else 0, el.rect.area),
    )


def _extract_account_name(static_texts: list[UIElement]) -> str:
    server_el = next(
        (el for el in static_texts if (el.value or el.name) in ("官服", "B服")),
        None,
    )
    if server_el is None:
        return ""

    row_candidates = [
        el
        for el in static_texts
        if el is not server_el
        and abs(el.rect.y - server_el.rect.y) <= 10.0
        and el.rect.x < server_el.rect.x
        and (el.value or el.name)
    ]
    if not row_candidates:
        return ""

    closest = max(row_candidates, key=lambda el: el.rect.x)
    return closest.value or closest.name or closest.label


def _find_split_cumulative_days(static_nodes: list[etree._Element]) -> int | None:
    """Match "本月已累计签到N天" when WebKit splits it into sibling text nodes.

    Older iOS WebKit (e.g. iOS 16) exposes it as "本月已累计签到" / "6" / "天" rather
    than one StaticText, so join each candidate with its following static siblings.
    """
    for node in static_nodes:
        text = node.attrib.get("value") or node.attrib.get("name") or node.attrib.get("label") or ""
        if "累计签到" not in text:
            continue
        parts = [text]
        for sibling in node.itersiblings():
            if sibling.tag != "XCUIElementTypeStaticText" or len(parts) >= 4:
                break
            parts.append(
                sibling.attrib.get("value") or sibling.attrib.get("name") or sibling.attrib.get("label") or ""
            )
            match = _CUMULATIVE_RE.search("".join(parts))
            if match:
                return int(match.group(1))
    return None


def parse_checkin_page(xml_text: str) -> CheckinPageInfo:
    """Extract structured check-in metadata and day cards from check-in page XML."""
    root = _parse_xml_root(xml_text)
    visible_static_nodes = [
        node
        for node in root.iter("XCUIElementTypeStaticText")
        if node.attrib.get("visible") == "true"
    ]
    visible_statics = [_node_to_ui_element(node) for node in visible_static_nodes]

    title = ""
    cumulative_days: int | None = None
    explicit_checked_in_text: str | None = None

    for el in visible_statics:
        text = el.value or el.name or el.label
        if not text:
            continue
        if not title and "每日签到工具" in text:
            title = text
        if cumulative_days is None:
            match = _CUMULATIVE_RE.search(text)
            if match:
                cumulative_days = int(match.group(1))
        if explicit_checked_in_text is None and "累计签到" not in text:
            if any(kw in text for kw in _EXPLICIT_CHECKED_KEYWORDS):
                explicit_checked_in_text = text

    if cumulative_days is None:
        cumulative_days = _find_split_cumulative_days(visible_static_nodes)

    account_name = _extract_account_name(visible_statics)

    cards: list[CheckinDayCard] = []
    for node in visible_static_nodes:
        text = node.attrib.get("value") or node.attrib.get("name") or node.attrib.get("label") or ""
        day_match = _DAY_LABEL_RE.match(text.strip())
        if not day_match:
            continue

        day_num = int(day_match.group(1))
        label_rect = _node_rect(node)
        label_cx = label_rect.center[0]

        prev = node.getprevious()
        if prev is None or prev.tag != "XCUIElementTypeOther":
            continue

        card_rect = _node_rect(prev)
        if card_rect.width <= 0 or card_rect.height <= 0:
            continue
        if not (card_rect.x - 5.0 <= label_cx <= card_rect.x + card_rect.width + 5.0):
            continue
        if not (card_rect.y < label_rect.y and card_rect.y + card_rect.height <= label_rect.y + 12.0):
            continue

        has_overlay_image = any(
            img.attrib.get("visible") == "true"
            for img in prev.iter("XCUIElementTypeImage")
        )

        reward_text = ""
        reward_text_visible = False
        reward_nodes = list(prev.iter("XCUIElementTypeStaticText"))
        if reward_nodes:
            rnode = reward_nodes[0]
            reward_text = (
                rnode.attrib.get("value")
                or rnode.attrib.get("name")
                or rnode.attrib.get("label")
                or ""
            )
            reward_text_visible = rnode.attrib.get("visible") == "true"
            # The reward StaticText's own `visible` flag is unreliable in the WebView
            # (a just-claimed card can still report visible="true" while rendered greyed
            # out). Its parent label bar is hidden for claimed cards, so prefer that.
            bar = rnode.getparent()
            if bar is not None and bar is not prev and bar.tag == "XCUIElementTypeOther":
                reward_text_visible = reward_text_visible and bar.attrib.get("visible") == "true"

        claimed = has_overlay_image and not reward_text_visible
        highlighted = has_overlay_image and reward_text_visible
        # The server-side cumulative count is authoritative: any day <= it is claimed.
        if cumulative_days is not None and day_num <= cumulative_days:
            claimed, highlighted = True, False

        cards.append(
            CheckinDayCard(
                day=day_num,
                card_rect=card_rect,
                label_rect=label_rect,
                claimed=claimed,
                highlighted=highlighted,
                has_overlay_image=has_overlay_image,
                reward_text=reward_text,
                reward_text_visible=reward_text_visible,
            )
        )

    cards.sort(key=lambda c: c.day)
    claimed_days = tuple(c.day for c in cards if c.claimed)
    highlighted_days = tuple(c.day for c in cards if c.highlighted)

    return CheckinPageInfo(
        title=title,
        account_name=account_name,
        cumulative_days=cumulative_days,
        cards=tuple(cards),
        claimed_days=claimed_days,
        highlighted_days=highlighted_days,
        explicit_checked_in_text=explicit_checked_in_text,
    )


def evaluate_checkin_status(
    page_info: CheckinPageInfo,
    today: date | None = None,
) -> tuple[CheckinStatus, str]:
    """Evaluate today's check-in status from parsed check-in page data."""
    today = today or date.today()

    if page_info.explicit_checked_in_text:
        return (
            CheckinStatus.ALREADY_CHECKED_IN,
            f"检测到已签到文本标记 {page_info.explicit_checked_in_text!r}，判定今日已签到",
        )

    if page_info.highlighted_days:
        return (
            CheckinStatus.NOT_CHECKED_IN,
            f"检测到今日高亮可签到格子：第 {page_info.highlighted_days[0]} 天（本月已累计签到 {page_info.cumulative_days} 天）",
        )

    if page_info.cumulative_days is None:
        return (CheckinStatus.UNKNOWN, "未在签到页解析到累计签到天数")

    cum = page_info.cumulative_days
    visible_days = {c.day for c in page_info.cards}
    next_day = cum + 1

    if (
        cum > 0
        and (next_day in visible_days or cum >= today.day)
        and (cum in page_info.claimed_days or len(page_info.claimed_days) >= cum)
    ):
        return (
            CheckinStatus.ALREADY_CHECKED_IN,
            f"本月已累计签到 {cum} 天，第 {cum} 天已领取且下一格未高亮，判定今日已签到",
        )

    if cum == 0 and 1 in visible_days:
        return (
            CheckinStatus.NOT_CHECKED_IN,
            "本月已累计签到 0 天，尚未完成今日签到",
        )

    return (
        CheckinStatus.UNKNOWN,
        f"本月已累计签到 {cum} 天，第 {next_day} 天尚未在当前视口内，需展开或滚动后判断",
    )


class SklandFlow:
    """Automation flow for 森空岛 daily check-in."""

    SKLAND_BUNDLE_ID = "com.hypergryph.skland"
    WEBVIEW_BACK_POINT = (29.5, 71.5)

    # Hard-coded geometry below was tuned on an iPhone 12 Pro Max (428x926 pt) and is
    # scaled to the actual window size (e.g. 414x736 on an iPhone 8 Plus).
    REFERENCE_SIZE = (428.0, 926.0)

    def __init__(self, wda: WDAManager, snapshot_dir: Path | None = None) -> None:
        self.wda = wda
        self.snapshot_dir = snapshot_dir or (wda.config.snapshots_dir / "phase2")
        self._window_size: tuple[float, float] | None = None

    def _scaled(self, x: float, y: float) -> tuple[float, float]:
        """Map a point in REFERENCE_SIZE coordinates onto the current device's window."""
        if self._window_size is None:
            try:
                w, h = self.wda.get_window_size()
                self._window_size = (float(w), float(h))
            except (WDAError, KeyError, TypeError, ValueError):
                self._window_size = self.REFERENCE_SIZE
        ref_w, ref_h = self.REFERENCE_SIZE
        w, h = self._window_size
        return x * w / ref_w, y * h / ref_h

    def _capture_error_snapshot(self, stem: str) -> None:
        try:
            self.wda.capture_snapshot(self.snapshot_dir, stem)
        except (WDAError, OSError):
            pass

    def _wait_for_page(
        self,
        target: PageState,
        timeout: float = 12.0,
        poll_interval: float = 0.8,
    ) -> str:
        deadline = time.monotonic() + timeout
        last_state = PageState.UNKNOWN
        while time.monotonic() < deadline:
            xml = self.wda.get_source()
            last_state = detect_page_state(xml)
            if last_state == target:
                if target != PageState.CHECKIN:
                    return xml
                info = parse_checkin_page(xml)
                if info.cumulative_days is not None and len(info.cards) > 0:
                    return xml
            time.sleep(poll_interval)

        self._capture_error_snapshot(f"error_timeout_{target.value}")
        raise SklandFlowError(
            f"等待页面 {target.value} 超时 ({timeout:.1f}s)，最后识别状态为 {last_state.value}"
        )

    def _tap_text(
        self,
        xml_text: str,
        text: str,
        exact: bool = True,
        max_y: float | None = None,
    ) -> None:
        el = find_visible_text_element(xml_text, text, exact=exact, max_y=max_y)
        if el is None:
            self._capture_error_snapshot("error_missing_element")
            raise SklandFlowError(f"当前页面未找到可见元素 {text!r}")
        cx, cy = el.rect.center
        self.wda.tap(cx, cy)

    def launch_and_prepare_home(
        self,
        force_cold_start: bool = False,
        timeout: float = 22.0,
        poll_interval: float = 0.6,
        save_snapshots: bool = True,
        snapshot_prefix: str = "cold_",
    ) -> tuple[str, dict[str, Path]]:
        """Launch or foreground Skland, skip splash ad if present, and dismiss popups."""
        if self.wda.is_locked():
            raise SklandFlowError("iPhone 当前处于锁屏状态，请先解锁后再启动森空岛。")

        snapshots: dict[str, Path] = {}
        app_state = self.wda.get_app_state(self.SKLAND_BUNDLE_ID)

        if force_cold_start:
            self.wda.terminate_app(self.SKLAND_BUNDLE_ID)
            time.sleep(0.8)
            self.wda.launch_app(
                self.SKLAND_BUNDLE_ID,
                should_wait_for_quiescence=False,
                as_app_under_test=False,
            )
        elif app_state == 4:
            xml = self.wda.get_source()
            if (
                detect_page_state(xml) in (PageState.HOME, PageState.BOARD, PageState.CHECKIN)
                and find_popup_dismiss_element(xml) is None
            ):
                return xml, snapshots
        else:
            self.wda.launch_app(
                self.SKLAND_BUNDLE_ID,
                should_wait_for_quiescence=False,
                as_app_under_test=False,
            )

        captured_splash = False
        captured_popup = False
        deadline = time.monotonic() + timeout
        last_state = PageState.UNKNOWN

        while time.monotonic() < deadline:
            try:
                xml = self.wda.get_source()
            except WDAError:
                time.sleep(poll_interval)
                continue

            skip_el = find_splash_skip_element(xml)
            if skip_el is not None:
                if save_snapshots and not captured_splash:
                    png_p, xml_p, _ = self.wda.capture_snapshot(
                        self.snapshot_dir, f"{snapshot_prefix}splash_ad"
                    )
                    snapshots["splash_png"] = png_p
                    snapshots["splash_xml"] = xml_p
                    captured_splash = True
                cx, cy = skip_el.rect.center
                self.wda.tap(cx, cy)
                time.sleep(1.0)
                continue

            popup_el = find_popup_dismiss_element(xml)
            if popup_el is not None:
                if save_snapshots and not captured_popup:
                    png_p, xml_p, _ = self.wda.capture_snapshot(
                        self.snapshot_dir, f"{snapshot_prefix}popup"
                    )
                    snapshots["popup_png"] = png_p
                    snapshots["popup_xml"] = xml_p
                    captured_popup = True
                cx, cy = popup_el.rect.center
                self.wda.tap(cx, cy)
                time.sleep(1.0)
                continue

            last_state = detect_page_state(xml)
            if last_state in (PageState.HOME, PageState.BOARD, PageState.CHECKIN):
                time.sleep(0.8)
                try:
                    confirm_xml = self.wda.get_source()
                except WDAError:
                    confirm_xml = xml
                delayed_popup = find_popup_dismiss_element(confirm_xml)
                if delayed_popup is not None:
                    if save_snapshots and not captured_popup:
                        png_p, xml_p, _ = self.wda.capture_snapshot(
                            self.snapshot_dir, f"{snapshot_prefix}popup"
                        )
                        snapshots["popup_png"] = png_p
                        snapshots["popup_xml"] = xml_p
                        captured_popup = True
                    cx, cy = delayed_popup.rect.center
                    self.wda.tap(cx, cy)
                    time.sleep(1.0)
                    continue

                if save_snapshots:
                    png_p, xml_p, confirm_xml = self.wda.capture_snapshot(
                        self.snapshot_dir, f"{snapshot_prefix}ready"
                    )
                    snapshots["ready_png"] = png_p
                    snapshots["ready_xml"] = xml_p
                return confirm_xml, snapshots

            time.sleep(poll_interval)

        self._capture_error_snapshot(f"{snapshot_prefix}error_launch_timeout")
        raise SklandFlowError(
            f"冷启动森空岛并等待进入主界面超时 ({timeout:.1f}s)，最后识别状态为 {last_state.value}"
        )

    def navigate_to_checkin(
        self,
        save_snapshots: bool = True,
        snapshot_prefix: str = "run_",
    ) -> tuple[str, dict[str, Path]]:
        """Navigate from Home (or Board) to the Endfield H5 check-in page."""
        if self.wda.is_locked():
            raise SklandFlowError("iPhone 当前处于锁屏状态，请先解锁后再执行签到流程。")

        snapshots: dict[str, Path] = {}
        xml = self.wda.get_source()
        state = detect_page_state(xml)

        if state == PageState.UNKNOWN:
            if save_snapshots:
                png_p, xml_p, _ = self.wda.capture_snapshot(
                    self.snapshot_dir, f"{snapshot_prefix}error_unknown"
                )
                snapshots["error_png"] = png_p
                snapshots["error_xml"] = xml_p
            raise SklandFlowError("未处于森空岛首页、版区页或签到页，无法继续导航。")

        if state == PageState.HOME:
            if save_snapshots:
                png_p, xml_p, xml = self.wda.capture_snapshot(
                    self.snapshot_dir, f"{snapshot_prefix}01_home"
                )
                snapshots["home_png"] = png_p
                snapshots["home_xml"] = xml_p
            self._tap_text(xml, "版区", exact=True, max_y=120.0)
            xml = self._wait_for_page(PageState.BOARD, timeout=12.0)
            state = PageState.BOARD

        if state == PageState.BOARD:
            if save_snapshots:
                png_p, xml_p, xml = self.wda.capture_snapshot(
                    self.snapshot_dir, f"{snapshot_prefix}02_board"
                )
                snapshots["board_png"] = png_p
                snapshots["board_xml"] = xml_p
            self._tap_text(xml, "每日签到", exact=True, max_y=300.0)
            xml = self._wait_for_page(PageState.CHECKIN, timeout=15.0)
            state = PageState.CHECKIN

        if state == PageState.CHECKIN:
            xml = self._wait_for_page(PageState.CHECKIN, timeout=15.0)
            if save_snapshots:
                png_p, xml_p, xml = self.wda.capture_snapshot(
                    self.snapshot_dir, f"{snapshot_prefix}03_checkin"
                )
                snapshots["checkin_png"] = png_p
                snapshots["checkin_xml"] = xml_p
            return xml, snapshots

        raise SklandFlowError(f"意外的页面状态: {state.value}")

    def _reveal_next_day_if_needed(
        self,
        xml: str,
        page_info: CheckinPageInfo,
    ) -> tuple[str, CheckinPageInfo]:
        """Expand reward list and scroll down if today's next card is below the viewport."""
        if page_info.highlighted_days or page_info.cumulative_days is None:
            return xml, page_info

        next_day = page_info.cumulative_days + 1
        _, visible_bottom = self._scaled(0.0, 860.0)

        def _is_target_visible(info: CheckinPageInfo) -> bool:
            for card in info.cards:
                if card.day == next_day and card.card_rect.y + card.card_rect.height <= visible_bottom:
                    return True
            return False

        if _is_target_visible(page_info):
            return xml, page_info

        expand_el = find_visible_text_element(xml, "查看全部奖励", exact=False)
        if expand_el is not None:
            cx, cy = expand_el.rect.center
            self.wda.tap(cx, cy)
            time.sleep(1.0)
            xml = self.wda.get_source()
            page_info = parse_checkin_page(xml)

        for _ in range(3):
            if page_info.highlighted_days or _is_target_visible(page_info):
                break
            sx, sy = self._scaled(214.0, 760.0)
            ex, ey = self._scaled(214.0, 420.0)
            self.wda.swipe(sx, sy, ex, ey, duration=0.35)
            time.sleep(0.8)
            xml = self.wda.get_source()
            page_info = parse_checkin_page(xml)

        return xml, page_info

    def _dismiss_reward_modal_if_present(self, xml: str) -> bool:
        """Dismiss any post-tap reward popup/confirmation modal on the check-in page."""
        if find_visible_text_element(xml, "签到成功", exact=True) is not None:
            min_x, min_y = self._scaled(150.0, 650.0)
            max_x, _ = self._scaled(280.0, 0.0)
            close_imgs = [
                el
                for el in parse_xml_elements(xml)
                if el.visible
                and el.accessible
                and el.tag == "XCUIElementTypeImage"
                and el.rect.width <= 60.0
                and el.rect.height <= 60.0
                and el.rect.y >= min_y
                and min_x <= el.rect.center[0] <= max_x
            ]
            if close_imgs:
                target = max(close_imgs, key=lambda el: el.rect.y)
                cx, cy = target.rect.center
                self.wda.tap(cx, cy)
                time.sleep(0.8)
                return True

        confirm_texts = ("确认", "确定", "我知道了", "开心收下", "关闭")
        for text in confirm_texts:
            el = find_visible_text_element(xml, text, exact=True)
            if el is not None:
                cx, cy = el.rect.center
                self.wda.tap(cx, cy)
                time.sleep(0.8)
                return True

        for el in parse_xml_elements(xml):
            if not el.visible or el.rect.width <= 0 or el.rect.height <= 0:
                continue
            if el.tag == "XCUIElementTypeButton":
                lower_names = (el.name.lower(), el.label.lower())
                if any("close" in name for name in lower_names if name):
                    cx, cy = el.rect.center
                    self.wda.tap(cx, cy)
                    time.sleep(0.8)
                    return True
        return False

    def _claim_highlighted_card(
        self,
        target_card: CheckinDayCard,
        before_cum: int | None,
        save_snapshots: bool,
        snapshot_prefix: str,
        snapshots: dict[str, Path],
        timeout: float = 12.0,
    ) -> CheckinResult:
        """Tap the highlighted day card and wait until check-in completion is confirmed."""
        cx, cy = target_card.card_rect.center
        self.wda.tap(cx, cy)
        time.sleep(1.5)

        if save_snapshots:
            png_p, xml_p, xml = self.wda.capture_snapshot(
                self.snapshot_dir, f"{snapshot_prefix}04_after_tap"
            )
            snapshots["after_tap_png"] = png_p
            snapshots["after_tap_xml"] = xml_p
        else:
            xml = self.wda.get_source()

        deadline = time.monotonic() + timeout
        while True:
            if self._dismiss_reward_modal_if_present(xml):
                xml = self.wda.get_source()

            after_info = parse_checkin_page(xml)
            cum_increased = (
                before_cum is not None
                and after_info.cumulative_days is not None
                and after_info.cumulative_days > before_cum
            )
            card_claimed = (
                target_card.day in after_info.claimed_days
                and target_card.day not in after_info.highlighted_days
            )
            if cum_increased or card_claimed:
                if save_snapshots:
                    png_p, xml_p, xml = self.wda.capture_snapshot(
                        self.snapshot_dir, f"{snapshot_prefix}05_claimed"
                    )
                    snapshots["claimed_png"] = png_p
                    snapshots["claimed_xml"] = xml_p
                    after_info = parse_checkin_page(xml)
                return CheckinResult(
                    status=CheckinStatus.CHECKED_IN_NOW,
                    page_info=after_info,
                    reason=(
                        f"已点击第 {target_card.day} 天高亮格子并确认签到成功"
                        f"（本月已累计签到 {after_info.cumulative_days} 天）"
                    ),
                    snapshots=snapshots,
                )

            if time.monotonic() >= deadline:
                break
            time.sleep(0.8)
            xml = self.wda.get_source()

        self._capture_error_snapshot(f"{snapshot_prefix}error_claim_timeout")
        raise SklandFlowError(
            f"点击第 {target_card.day} 天奖励格子后等待签到结果确认超时 ({timeout:.1f}s)"
        )

    def inspect_checkin_state(
        self,
        save_snapshots: bool = True,
        snapshot_prefix: str = "run_",
        today: date | None = None,
    ) -> CheckinResult:
        """Navigate to check-in page, parse status, and remain on the check-in page."""
        xml, snapshots = self.navigate_to_checkin(
            save_snapshots=save_snapshots,
            snapshot_prefix=snapshot_prefix,
        )
        if self._dismiss_reward_modal_if_present(xml):
            if save_snapshots:
                png_p, xml_p, xml = self.wda.capture_snapshot(
                    self.snapshot_dir, f"{snapshot_prefix}03_checkin"
                )
                snapshots["checkin_png"] = png_p
                snapshots["checkin_xml"] = xml_p
            else:
                xml = self.wda.get_source()
        page_info = parse_checkin_page(xml)
        xml, page_info = self._reveal_next_day_if_needed(xml, page_info)
        status, reason = evaluate_checkin_status(page_info, today=today)
        return CheckinResult(
            status=status,
            page_info=page_info,
            reason=reason,
            snapshots=snapshots,
        )

    def run_checkin(
        self,
        save_snapshots: bool = True,
        snapshot_prefix: str = "run_",
        today: date | None = None,
        ensure_launched: bool = False,
        force_cold_start: bool = False,
    ) -> CheckinResult:
        """Execute check-in flow: optional cold-start/ad-skip, navigation, claim & verify."""
        launch_snapshots: dict[str, Path] = {}
        if ensure_launched or force_cold_start:
            _, launch_snapshots = self.launch_and_prepare_home(
                force_cold_start=force_cold_start,
                save_snapshots=save_snapshots,
                snapshot_prefix=snapshot_prefix,
            )

        result = self.inspect_checkin_state(
            save_snapshots=save_snapshots,
            snapshot_prefix=snapshot_prefix,
            today=today,
        )
        merged_snapshots = {**launch_snapshots, **result.snapshots}
        if launch_snapshots:
            result = CheckinResult(
                status=result.status,
                page_info=result.page_info,
                reason=result.reason,
                snapshots=merged_snapshots,
            )

        if result.status == CheckinStatus.ALREADY_CHECKED_IN:
            return result

        if result.status == CheckinStatus.NOT_CHECKED_IN:
            info = result.page_info
            target_day = (
                info.highlighted_days[0]
                if info.highlighted_days
                else (info.cumulative_days + 1 if info.cumulative_days is not None else 1)
            )
            target_card = next((c for c in info.cards if c.day == target_day), None)
            if target_card is None:
                raise SklandFlowError(f"识别为未签到，但未找到第 {target_day} 天奖励格子")
            return self._claim_highlighted_card(
                target_card=target_card,
                before_cum=info.cumulative_days,
                save_snapshots=save_snapshots,
                snapshot_prefix=snapshot_prefix,
                snapshots=dict(result.snapshots),
            )

        raise SklandFlowError(f"无法确认签到状态: {result.reason}")
