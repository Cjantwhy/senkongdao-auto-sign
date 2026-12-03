"""Configuration loader for senkongdao-auto-sign."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class AppConfig:
    """Application configuration with resolved filesystem paths."""

    device_udid: str
    device_name: str
    team_id: str
    wda_bundle_prefix: str
    wda_port: int
    wda_project_dir: Path
    wda_derived_data_dir: Path
    sign_max_age_days: int
    countdown_seconds: int
    skland_bundle_id: str
    project_root: Path = PROJECT_ROOT

    @property
    def logs_dir(self) -> Path:
        return self.project_root / "logs"

    @property
    def snapshots_dir(self) -> Path:
        return self.project_root / "snapshots"


def _resolve_path(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    return (base_dir / path).resolve()


def load_config(path: str | Path | None = None) -> AppConfig:
    """Load configuration from JSON file, resolving relative paths against project root."""
    config_path = Path(path) if path is not None else PROJECT_ROOT / "config.json"
    if not config_path.is_absolute():
        config_path = (PROJECT_ROOT / config_path).resolve()

    with config_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    return AppConfig(
        device_udid=str(data["device_udid"]),
        device_name=str(data.get("device_name", "")),
        team_id=str(data["team_id"]),
        wda_bundle_prefix=str(data["wda_bundle_prefix"]).rstrip("."),
        wda_port=int(data.get("wda_port", 8100)),
        wda_project_dir=_resolve_path(data.get("wda_project_dir", "vendor/WebDriverAgent"), PROJECT_ROOT),
        wda_derived_data_dir=_resolve_path(
            data.get("wda_derived_data_dir", "vendor/wda-derived-data"), PROJECT_ROOT
        ),
        sign_max_age_days=int(data.get("sign_max_age_days", 6)),
        countdown_seconds=int(data.get("countdown_seconds", 30)),
        skland_bundle_id=str(data.get("skland_bundle_id", "")),
        project_root=PROJECT_ROOT,
    )
