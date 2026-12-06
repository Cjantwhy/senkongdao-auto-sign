"""WebDriverAgent lifecycle, port forwarding, lock-state check, and 7-day resign manager."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from config import AppConfig


class WDAError(RuntimeError):
    """Base error for WebDriverAgent management."""


class WDADeviceNotConnectedError(WDAError):
    """Target iOS device is not connected over USB."""


class WDAUntrustedDeveloperError(WDAError):
    """Free Apple ID developer certificate is not trusted on the iPhone."""


class WDASignatureExpiredError(WDAError):
    """WebDriverAgent provisioning profile or code signature has expired."""


class WDADeviceLockedError(WDAError):
    """Target iPhone is currently locked and must be unlocked before WDA can run."""


class WDAIDEConnectionError(WDAError):
    """Runner launched but never completed the XCTest handshake with xcodebuild.

    Seen as "Connection peer refused channel request ... XCTestManager_IDEInterface"
    and "exited with code 74 before establishing connection". Usually a broken
    Mac <-> iPhone pairing / automation authorization state; re-pairing fixes it.
    """


def _parse_devicectl_json(raw_output: str) -> dict[str, Any]:
    """Extract and parse JSON payload from devicectl stdout (which may have prefix lines)."""
    start_idx = raw_output.find("{")
    if start_idx == -1:
        raise WDAError(f"devicectl 未返回 JSON 输出:\n{raw_output.strip()}")
    return json.loads(raw_output[start_idx:])


LEGACY_IOS_MAJOR_THRESHOLD = 17
_LEGACY_SUPPORT_DIR = Path(__file__).resolve().parent / "legacy"


class WDAManager:
    """Manages WebDriverAgent build/resign, iproxy forwarding, startup, and HTTP calls.

    Two backends:
    - xcode (iOS 17+): devicectl for device state, xcodebuild build-for-testing /
      test-without-building with a free Apple ID signature (7-day resign).
    - legacy (jailbroken iOS 15/16 with AppSync Unified): Xcode 26+ can no longer
      see or run tests on these devices, so WDA is built unsigned, fake-signed with
      ldid, installed and launched through pymobiledevice3, using the XCTest from
      the iOS 16 DeveloperDiskImage. Fake signatures never expire.
    """

    _UNTRUSTED_PATTERNS = (
        "not trusted",
        "untrusted",
        "verify the developer app certificate",
        "0xe8008018",
        "0xe8008019",
    )
    _EXPIRED_PATTERNS = (
        "provisioning profile",
        "expired",
        "0xe8008015",
        "no profiles",
    )
    _LOCKED_PATTERNS = (
        "device is locked",
        "passcode",
        "unlock the device",
    )
    _IDE_CONNECTION_PATTERNS = (
        "connection peer refused channel request",
        "exiting due to ide disconnection",
        "failed to retrieve test configuration from ide",
        "exited with code 74 before establishing connection",
    )
    _IDE_CONNECTION_HINT = (
        "WDA Runner 已在手机上启动，但未能与 Mac 完成 XCTest 握手（IDE disconnection / exit 74）。"
        "请先查看手机是否弹出输入密码授权自动化的界面并完成输入；"
        "若无弹窗，请在 Xcode「Window → Devices and Simulators」中删除该 iPhone 后重新连接配对"
        "（必要时在手机上重新点「信任此电脑」），然后重试。"
    )
    _IDE_CONNECTION_RETRIES = 1

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._iproxy_proc: subprocess.Popen[str] | None = None
        self._wda_proc: subprocess.Popen[str] | None = None
        self._wda_log_handle: Any = None
        self._iproxy_log_handle: Any = None
        self._session_id: str | None = None
        self._ios_version: str | None = None

    # ------------------------------------------------------------------ backend

    def get_ios_version(self) -> str | None:
        """Return the device's iOS ProductVersion via usbmux/lockdown, or None if unreachable."""
        if self._ios_version:
            return self._ios_version
        try:
            result = subprocess.run(
                [self._resolve_tool("ideviceinfo", "libimobiledevice"), "-u", self.config.device_udid,
                 "-k", "ProductVersion"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except (WDAError, subprocess.TimeoutExpired):
            return None
        version = result.stdout.strip()
        if result.returncode != 0 or not re.match(r"^\d+(\.\d+)*$", version):
            return None
        self._ios_version = version
        return version

    @property
    def uses_legacy_backend(self) -> bool:
        """True when WDA must run through the legacy (pymobiledevice3 + fake-sign) backend."""
        backend = self.config.wda_backend
        if backend != "auto":
            return backend == "legacy"
        version = self.get_ios_version()
        if version is None:
            return False
        return int(version.split(".")[0]) < LEGACY_IOS_MAJOR_THRESHOLD

    @staticmethod
    def _resolve_tool(name: str, brew_formula: str) -> str:
        found = shutil.which(name)
        if found:
            return found
        homebrew_path = Path("/opt/homebrew/bin") / name
        if homebrew_path.exists():
            return str(homebrew_path)
        raise WDAError(f"未找到 {name}，请先执行: brew install {brew_formula}")

    def _pmd3(self, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        """Run a pymobiledevice3 CLI command against the configured device."""
        try:
            return subprocess.run(
                [sys.executable, "-m", "pymobiledevice3", *args, "--udid", self.config.device_udid],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except subprocess.TimeoutExpired as exc:
            raise WDAError(f"pymobiledevice3 {' '.join(args[:2])} 超时 ({timeout:.0f}s)") from exc

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.config.wda_port}"

    @property
    def xcodeproj_path(self) -> Path:
        return self.config.wda_project_dir / "WebDriverAgent.xcodeproj"

    @property
    def pbxproj_path(self) -> Path:
        return self.xcodeproj_path / "project.pbxproj"

    def get_build_stamp_path(self) -> Path:
        """Return path to the metadata file tracking the last WDA build/sign time."""
        return self.config.wda_derived_data_dir / ".wda_sign_meta.json"

    def _find_xctestrun_files(self) -> list[Path]:
        products_dir = self.config.wda_derived_data_dir / "Build" / "Products"
        if not products_dir.exists():
            return []
        return sorted(products_dir.glob("*.xctestrun"))

    def is_device_connected(self) -> bool:
        """Check whether the configured physical iPhone is connected over USB."""
        if self.uses_legacy_backend:
            return self._is_usbmux_connected()
        return self._is_devicectl_connected()

    def _is_usbmux_connected(self) -> bool:
        """Check via usbmuxd (idevice_id), which also sees devices devicectl cannot (iOS < 17)."""
        result = subprocess.run(
            [self._resolve_tool("idevice_id", "libimobiledevice"), "-l"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise WDAError(f"idevice_id -l 失败: {result.stderr.strip() or result.stdout.strip()}")
        return self.config.device_udid in result.stdout.split()

    def _is_devicectl_connected(self) -> bool:
        """Check via devicectl whether the configured physical iPhone is wired and connected."""
        result = subprocess.run(
            ["xcrun", "devicectl", "list", "devices", "--json-output", "-"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if result.returncode != 0:
            raise WDAError(f"xcrun devicectl list devices 失败: {result.stderr.strip() or result.stdout.strip()}")

        payload = _parse_devicectl_json(result.stdout)
        devices = payload.get("result", {}).get("devices", [])
        for device in devices:
            hw = device.get("hardwareProperties", {})
            conn = device.get("connectionProperties", {})
            udid = hw.get("udid") or device.get("identifier")
            if udid != self.config.device_udid:
                continue
            tunnel_state = str(conn.get("tunnelState", "")).lower()
            transport = str(conn.get("transportType", "")).lower()
            if tunnel_state == "connected" or transport == "wired":
                return True
        return False

    def is_locked_before_wda(self) -> bool:
        """Best-effort lock check that works before WDA is running.

        devicectl can answer this for iOS 17+. For legacy devices there is no
        equivalent lockdown query, so report unlocked here and rely on the WDA
        check that runs once WDA is up.
        """
        if self.uses_legacy_backend:
            return False
        info = self.get_devicectl_lock_state()
        return bool(info.get("passcodeRequired") or info.get("deviceLocked"))

    def get_devicectl_lock_state(self) -> dict[str, Any]:
        """Query lock state directly via Apple devicectl (works even before WDA starts)."""
        result = subprocess.run(
            [
                "xcrun",
                "devicectl",
                "device",
                "info",
                "lockState",
                "--device",
                self.config.device_udid,
                "--json-output",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if result.returncode != 0:
            raise WDAError(
                f"获取设备锁屏状态失败: {result.stderr.strip() or result.stdout.strip()}"
            )
        payload = _parse_devicectl_json(result.stdout)
        return payload.get("result", {})

    def ensure_bundle_ids_patched(self) -> bool:
        """Idempotently replace com.facebook. bundle ID prefix with config.wda_bundle_prefix."""
        if not self.pbxproj_path.exists():
            raise WDAError(f"未找到 WDA 工程文件: {self.pbxproj_path}")

        content = self.pbxproj_path.read_text(encoding="utf-8")
        pattern = re.compile(r"(PRODUCT_BUNDLE_IDENTIFIER\s*=\s*)com\.facebook\.([A-Za-z0-9_.-]+)")
        new_content, count = pattern.subn(rf"\1{self.config.wda_bundle_prefix}.\2", content)
        if count > 0:
            self.pbxproj_path.write_text(new_content, encoding="utf-8")
            return True
        return False

    def needs_resign(self) -> bool:
        """Return True if WDA build products are missing or signature age exceeds sign_max_age_days."""
        if self.uses_legacy_backend:
            return self._legacy_needs_install()
        if not self._find_xctestrun_files():
            return True

        stamp_path = self.get_build_stamp_path()
        if not stamp_path.exists():
            return True

        try:
            meta = json.loads(stamp_path.read_text(encoding="utf-8"))
            built_at = datetime.fromisoformat(meta["built_at"])
            if built_at.tzinfo is None:
                built_at = built_at.replace(tzinfo=timezone.utc)
        except (KeyError, ValueError, json.JSONDecodeError):
            return True

        if meta.get("team_id") != self.config.team_id:
            return True
        if meta.get("bundle_prefix") != self.config.wda_bundle_prefix:
            return True

        age_days = (datetime.now(timezone.utc) - built_at).total_seconds() / 86400.0
        return age_days >= self.config.sign_max_age_days

    def build_for_testing(self) -> None:
        """Compile and sign WebDriverAgentRunner via xcodebuild build-for-testing."""
        if self.uses_legacy_backend:
            self.build_and_install_legacy_wda()
            return
        self.ensure_bundle_ids_patched()
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        self.config.wda_derived_data_dir.mkdir(parents=True, exist_ok=True)
        build_log = self.config.logs_dir / "wda_build.log"

        cmd = [
            "xcodebuild",
            "build-for-testing",
            "-project",
            str(self.xcodeproj_path),
            "-scheme",
            "WebDriverAgentRunner",
            "-destination",
            f"id={self.config.device_udid}",
            "-derivedDataPath",
            str(self.config.wda_derived_data_dir),
            "-allowProvisioningUpdates",
            f"DEVELOPMENT_TEAM={self.config.team_id}",
            "CODE_SIGN_STYLE=Automatic",
        ]

        with build_log.open("w", encoding="utf-8") as log_fh:
            proc = subprocess.run(
                cmd,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=600,
                check=False,
            )

        if proc.returncode != 0:
            tail = self._read_log_tail(build_log, max_lines=60)
            raise WDAError(
                f"WDA build-for-testing 失败 (exit={proc.returncode})，日志: {build_log}\n{tail}"
            )

        meta = {
            "built_at": datetime.now(timezone.utc).isoformat(),
            "team_id": self.config.team_id,
            "bundle_prefix": self.config.wda_bundle_prefix,
            "device_udid": self.config.device_udid,
        }
        self.get_build_stamp_path().write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _resolve_iproxy_bin(self) -> str:
        return self._resolve_tool("iproxy", "libusbmuxd")

    # ------------------------------------------------------- legacy (iOS < 17)

    @property
    def runner_bundle_id(self) -> str:
        return f"{self.config.wda_bundle_prefix}.WebDriverAgentRunner.xctrunner"

    def _legacy_stamp_path(self) -> Path:
        return self.config.legacy_wda_dir / ".wda_legacy_meta.json"

    def _legacy_installed_app_path(self) -> str | None:
        """Return the on-device bundle path of the installed WDA runner, or None."""
        result = self._pmd3("apps", "query", self.runner_bundle_id, timeout=30)
        if result.returncode != 0:
            raise WDAError(f"查询手机上的 WDA 安装状态失败: {result.stderr.strip()[-500:]}")
        try:
            apps = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise WDAError(f"无法解析 pymobiledevice3 apps query 输出: {result.stdout[-500:]}") from exc
        info = apps.get(self.runner_bundle_id)
        return str(info["Path"]) if info and info.get("Path") else None

    def _legacy_needs_install(self) -> bool:
        """Fake-signed WDA never expires: reinstall only if missing or built for another setup."""
        stamp_path = self._legacy_stamp_path()
        try:
            meta = json.loads(stamp_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return True
        if meta.get("bundle_prefix") != self.config.wda_bundle_prefix:
            return True
        if self.config.device_udid not in meta.get("installed_on", []):
            return True
        return self._legacy_installed_app_path() is None

    def build_and_install_legacy_wda(self) -> None:
        """Build WDA unsigned, repackage it for iOS 15/16, fake-sign with ldid and install it.

        Requires a jailbroken device with AppSync Unified (installd otherwise rejects
        the ldid signature with 0xe800801c "No code signature found").
        """
        self.ensure_bundle_ids_patched()
        ldid = self._resolve_tool("ldid", "ldid")
        work_dir = self.config.legacy_wda_dir
        derived = work_dir / "derived-data"
        derived.mkdir(parents=True, exist_ok=True)
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        build_log = self.config.logs_dir / "wda_build.log"

        cmd = [
            "xcodebuild",
            "build-for-testing",
            "-project",
            str(self.xcodeproj_path),
            "-scheme",
            "WebDriverAgentRunner",
            "-destination",
            "generic/platform=iOS",
            "-derivedDataPath",
            str(derived),
            "CODE_SIGNING_ALLOWED=NO",
            "CODE_SIGNING_REQUIRED=NO",
            "CODE_SIGN_IDENTITY=",
        ]
        with build_log.open("w", encoding="utf-8") as log_fh:
            proc = subprocess.run(
                cmd,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                timeout=900,
                check=False,
                start_new_session=True,
            )
        if proc.returncode != 0:
            tail = self._read_log_tail(build_log, max_lines=60)
            raise WDAError(f"WDA (legacy) 编译失败 (exit={proc.returncode})，日志: {build_log}\n{tail}")

        built_app = derived / "Build" / "Products" / "Debug-iphoneos" / "WebDriverAgentRunner-Runner.app"
        if not built_app.is_dir():
            raise WDAError(f"未找到编译产物: {built_app}")

        staging = work_dir / "staging"
        if staging.exists():
            shutil.rmtree(staging)
        app = staging / "Payload" / built_app.name
        shutil.copytree(built_app, app, symlinks=True)
        self._repackage_runner_for_legacy(app, ldid)

        ipa_path = work_dir / "WebDriverAgentRunner-legacy.ipa"
        ipa_path.unlink(missing_ok=True)
        shutil.make_archive(str(ipa_path.with_suffix("")), "zip", root_dir=staging, base_dir="Payload")
        ipa_path.with_suffix(".zip").rename(ipa_path)

        result = self._pmd3("apps", "install", str(ipa_path), timeout=300)
        if result.returncode != 0:
            output = (result.stdout + result.stderr).strip()
            hint = ""
            if "0xe800801c" in output or "ApplicationVerificationFailed" in output:
                hint = "\n手机拒绝了伪签名：请确认已越狱并在 Sileo 中安装 AppSync Unified（https://lukezgd.github.io/repo）。"
            raise WDAError(f"安装 legacy WDA 失败:{hint}\n{output[-1500:]}")

        meta = {
            "built_at": datetime.now(timezone.utc).isoformat(),
            "bundle_prefix": self.config.wda_bundle_prefix,
            "installed_on": [self.config.device_udid],
            "ipa": str(ipa_path),
        }
        self._legacy_stamp_path().write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def _run_checked(cmd: list[str], what: str) -> None:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=300)
        if proc.returncode != 0:
            raise WDAError(f"{what} 失败: {(proc.stderr or proc.stdout).strip()[-1000:]}")

    def _repackage_runner_for_legacy(self, app: Path, ldid: str) -> None:
        """Make an Xcode 26+ WDA runner bundle loadable on iOS 15/16 and fake-sign it.

        - Replace the XCTRunner host (it links XCTest symbols that only exist on iOS 17+)
          with legacy/XCTRunnerStub.m, which just hands off to the DDI's _XCTestMain.
        - Drop the scene manifest that pointed at the removed host's scene delegate.
        - Ship an empty libMainThreadChecker.dylib: pymobiledevice3 injects it for
          iOS >= 11, but neither the iOS 16 DDI nor the app provides it.
        """
        exe = app / "WebDriverAgentRunner-Runner"
        info_plist = app / "Info.plist"
        sdk_clang = ["xcrun", "-sdk", "iphoneos", "clang", "-arch", "arm64", "-miphoneos-version-min=15.0"]

        self._run_checked(
            [*sdk_clang, "-fobjc-arc", "-framework", "UIKit", "-framework", "Foundation",
             "-o", str(exe), str(_LEGACY_SUPPORT_DIR / "XCTRunnerStub.m")],
            "编译 legacy XCTRunner 宿主",
        )
        self._run_checked(["plutil", "-replace", "MinimumOSVersion", "-string", "15.0", str(info_plist)],
                          "修改 MinimumOSVersion")
        subprocess.run(["plutil", "-remove", "UIApplicationSceneManifest", str(info_plist)],
                       capture_output=True, check=False, stdin=subprocess.DEVNULL)

        frameworks = app / "Frameworks"
        frameworks.mkdir(exist_ok=True)
        mtc = frameworks / "libMainThreadChecker.dylib"
        with tempfile.TemporaryDirectory() as tmp:
            empty_c = Path(tmp) / "empty.c"
            empty_c.write_text("\n", encoding="utf-8")
            self._run_checked(
                [*sdk_clang, "-dynamiclib", "-install_name", "/Developer/usr/lib/libMainThreadChecker.dylib",
                 "-o", str(mtc), str(empty_c)],
                "编译 libMainThreadChecker 占位库",
            )

        entitlements = _LEGACY_SUPPORT_DIR / "entitlements.plist"
        xctest = app / "PlugIns" / "WebDriverAgentRunner.xctest"
        # Sign inner code first, outer executables last.
        for lib in sorted(xctest.glob("Frameworks/*.framework")):
            self._run_checked([ldid, "-S", str(lib / lib.stem)], f"ldid 签名 {lib.name}")
        self._run_checked([ldid, "-S", str(mtc)], "ldid 签名 libMainThreadChecker")
        self._run_checked([ldid, f"-S{entitlements}", str(xctest / "WebDriverAgentRunner")],
                          "ldid 签名 WebDriverAgentRunner.xctest")
        self._run_checked([ldid, f"-S{entitlements}", str(exe)], "ldid 签名 Runner 宿主")

    def _ensure_developer_disk_image(self) -> None:
        """Mount the DeveloperDiskImage (downloaded and cached by pymobiledevice3); no-op if mounted."""
        result = self._pmd3("mounter", "auto-mount", timeout=300)
        if result.returncode != 0:
            raise WDAError(f"挂载 DeveloperDiskImage 失败: {(result.stderr or result.stdout).strip()[-1000:]}")

    def start_port_forward(self) -> None:
        """Start USB port forwarding via iproxy for wda_port."""
        if self._iproxy_proc is not None and self._iproxy_proc.poll() is None:
            return

        iproxy_bin = self._resolve_iproxy_bin()
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        iproxy_log = self.config.logs_dir / "iproxy.log"
        self._iproxy_log_handle = iproxy_log.open("w", encoding="utf-8")

        port = str(self.config.wda_port)
        self._iproxy_proc = subprocess.Popen(
            [iproxy_bin, f"{port}:{port}", "-u", self.config.device_udid],
            stdin=subprocess.DEVNULL,
            stdout=self._iproxy_log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        time.sleep(0.5)
        if self._iproxy_proc.poll() is not None:
            tail = self._read_log_tail(iproxy_log, max_lines=30)
            raise WDAError(f"iproxy 启动失败 (exit={self._iproxy_proc.returncode}):\n{tail}")

    def start_wda(self, auto_resign: bool = True, timeout_seconds: float = 60.0) -> None:
        """Start WDA on the iPhone via test-without-building, or reuse an already running instance."""
        if not self.is_device_connected():
            raise WDADeviceNotConnectedError(
                f"未检测到目标 iPhone ({self.config.device_udid}) 的 USB 连接。"
            )

        try:
            self.start_port_forward()
            if self._is_wda_ready():
                print("INFO: 检测到已有运行中的 WDA 实例，直接复用。")
                return

            rebuilt_in_this_call = False
            if self.needs_resign():
                if not auto_resign:
                    raise WDASignatureExpiredError("WDA 尚未编译或签名已超过有效期，需要重新签名。")
                self.build_for_testing()
                rebuilt_in_this_call = True

            try:
                self._launch_with_ide_retry(timeout_seconds=timeout_seconds)
            except WDASignatureExpiredError:
                if not auto_resign or rebuilt_in_this_call:
                    raise
                self._terminate_wda_proc()
                self.build_for_testing()
                self._launch_with_ide_retry(timeout_seconds=timeout_seconds)
        except Exception:
            self.stop()
            raise

    def _launch_with_ide_retry(self, timeout_seconds: float) -> None:
        """Launch WDA, retrying a transient XCTest IDE-handshake failure before giving up."""
        for attempt in range(self._IDE_CONNECTION_RETRIES + 1):
            try:
                self._launch_and_wait_wda(timeout_seconds=timeout_seconds)
                return
            except WDAIDEConnectionError:
                self._terminate_wda_proc()
                if attempt >= self._IDE_CONNECTION_RETRIES:
                    raise
                print(
                    f"WARN: WDA 与 Mac 的 XCTest 握手失败，3 秒后重试 "
                    f"({attempt + 1}/{self._IDE_CONNECTION_RETRIES})..."
                )
                time.sleep(3.0)

    def _legacy_launch_cmd(self) -> list[str]:
        self._ensure_developer_disk_image()
        app_path = self._legacy_installed_app_path()
        if app_path is None:
            raise WDASignatureExpiredError("手机上未找到 legacy WDA，需要重新安装。")
        # iOS < 17: XCTest and its private frameworks live on the mounted DDI.
        return [
            sys.executable,
            "-m",
            "pymobiledevice3",
            "developer",
            "dvt",
            "xcuitest",
            self.runner_bundle_id,
            "--udid",
            self.config.device_udid,
            "--env",
            f"DYLD_FRAMEWORK_PATH={app_path}/Frameworks:/Developer/Library/Frameworks:"
            "/Developer/Library/PrivateFrameworks",
            "--env",
            f"DYLD_LIBRARY_PATH={app_path}/Frameworks:/Developer/usr/lib",
            "--env",
            f"USE_PORT={self.config.wda_port}",
        ]

    def _launch_and_wait_wda(self, timeout_seconds: float) -> None:
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        wda_log = self.config.logs_dir / "wda_run.log"

        env = os.environ.copy()
        env["USE_PORT"] = str(self.config.wda_port)

        legacy = self.uses_legacy_backend
        cmd = self._legacy_launch_cmd() if legacy else [
            "xcodebuild",
            "test-without-building",
            "-project",
            str(self.xcodeproj_path),
            "-scheme",
            "WebDriverAgentRunner",
            "-destination",
            f"id={self.config.device_udid}",
            "-derivedDataPath",
            str(self.config.wda_derived_data_dir),
            "-allowProvisioningUpdates",
            f"TEST_RUNNER_USE_PORT={self.config.wda_port}",
        ]
        launcher = "pymobiledevice3 xcuitest" if legacy else "xcodebuild test-without-building"

        self._wda_log_handle = wda_log.open("w", encoding="utf-8")
        self._wda_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=self._wda_log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            start_new_session=True,
        )

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if self._is_wda_ready():
                return

            log_text = self._read_log_text(wda_log)
            self._inspect_log_for_known_errors(log_text)

            if self._wda_proc.poll() is not None:
                log_text = self._read_log_text(wda_log)
                tail = self._read_log_tail(wda_log, max_lines=60)
                if any(pat in log_text.lower() for pat in self._IDE_CONNECTION_PATTERNS):
                    raise WDAIDEConnectionError(f"{self._IDE_CONNECTION_HINT}\n日志: {wda_log}\n{tail}")
                raise WDAError(
                    f"{launcher} 提前退出 (exit={self._wda_proc.returncode})，"
                    f"日志: {wda_log}\n{tail}"
                )

            time.sleep(1.0)

        tail = self._read_log_tail(wda_log, max_lines=60)
        raise WDAError(f"等待 WDA 就绪超时 ({timeout_seconds}s)，日志: {wda_log}\n{tail}")

    def _inspect_log_for_known_errors(self, log_text: str) -> None:
        lowered = log_text.lower()
        if any(pat in lowered for pat in self._UNTRUSTED_PATTERNS):
            raise WDAUntrustedDeveloperError(
                "iPhone 尚未信任免费 Apple ID 的开发者证书。"
                "请在 iPhone 上前往「设置 → 通用 → VPN与设备管理 → 开发者 App」，"
                "点击对应 Apple ID 并选择「信任」后重试。"
            )
        if any(pat in lowered for pat in self._EXPIRED_PATTERNS):
            raise WDASignatureExpiredError("检测到 WDA 描述文件或签名已过期，需要重新编译签名。")
        if any(pat in lowered for pat in self._LOCKED_PATTERNS):
            raise WDADeviceLockedError("iPhone 当前处于锁屏状态，请先解锁手机后再启动 WDA。")

    def _is_wda_ready(self) -> bool:
        try:
            data = self.get_status(timeout=1.5)
            return bool(data.get("ready", False)) or "value" in data
        except requests.RequestException:
            return False

    def stop(self) -> None:
        """Stop managed WDA and iproxy subprocesses cleanly."""
        self._session_id = None
        self._terminate_wda_proc()
        self._terminate_iproxy_proc()

    def _terminate_wda_proc(self) -> None:
        self._terminate_proc(self._wda_proc)
        self._wda_proc = None
        if self._wda_log_handle is not None:
            self._wda_log_handle.close()
            self._wda_log_handle = None

    def _terminate_iproxy_proc(self) -> None:
        self._terminate_proc(self._iproxy_proc)
        self._iproxy_proc = None
        if self._iproxy_log_handle is not None:
            self._iproxy_log_handle.close()
            self._iproxy_log_handle = None

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[str] | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            proc.wait(timeout=5)

    def __enter__(self) -> WDAManager:
        self.start_wda()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    def get_status(self, timeout: float = 5.0) -> dict[str, Any]:
        """Call WDA GET /status."""
        resp = requests.get(f"{self.base_url}/status", timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    def is_locked(self, timeout: float = 5.0) -> bool:
        """Call WDA GET /wda/locked."""
        resp = requests.get(f"{self.base_url}/wda/locked", timeout=timeout)
        resp.raise_for_status()
        return bool(resp.json().get("value", False))

    def has_passcode(self) -> bool | None:
        """Whether the device has a passcode set (lockdown PasswordProtected); None if unknown."""
        try:
            result = subprocess.run(
                [self._resolve_tool("ideviceinfo", "libimobiledevice"), "-u", self.config.device_udid,
                 "-k", "PasswordProtected"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except (WDAError, subprocess.TimeoutExpired):
            return None
        value = result.stdout.strip().lower()
        if result.returncode != 0 or value not in {"true", "false"}:
            return None
        return value == "true"

    def try_unlock_without_passcode(self, timeout: float = 30.0) -> bool:
        """Wake and unlock a device that has no passcode via WDA (Home presses).

        Returns True if the device ends up unlocked. Never attempted when a passcode
        is set (or unknown): that needs the user, and pressing Home would only
        bring up the passcode prompt.
        """
        if self.has_passcode() is not False:
            return False
        try:
            self._wda_request("POST", "/wda/unlock", timeout=timeout)
            return not self.is_locked()
        except (WDAError, requests.RequestException):
            return False

    def capture_screenshot(self, output_path: Path, timeout: float = 10.0) -> Path:
        """Capture current iPhone screen via WDA GET /screenshot and save as PNG."""
        resp = requests.get(f"{self.base_url}/screenshot", timeout=timeout)
        resp.raise_for_status()
        b64_png = resp.json().get("value")
        if not b64_png:
            raise WDAError(f"WDA /screenshot 返回空数据: {resp.text[:200]}")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(base64.b64decode(b64_png))
        return output_path

    def get_source(self, output_path: Path | None = None, timeout: float = 10.0) -> str:
        """Fetch current UI element tree XML via WDA GET /source."""
        resp = requests.get(f"{self.base_url}/source", timeout=timeout)
        resp.raise_for_status()
        xml_text = str(resp.json().get("value", ""))
        if not xml_text:
            raise WDAError(f"WDA /source 返回空数据: {resp.text[:200]}")

        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(xml_text, encoding="utf-8")
        return xml_text

    def _wda_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Execute a WDA HTTP request and raise WDAError if WDA returns an error payload."""
        resp = requests.request(method, f"{self.base_url}{path}", json=payload, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        value = data.get("value")
        if isinstance(value, dict) and value.get("error"):
            raise WDAError(f"WDA {method} {path} 失败: {value}")
        return data

    def ensure_session(
        self,
        bundle_id: str | None = None,
        force_app_launch: bool = False,
        should_terminate_app: bool = False,
        timeout: float = 15.0,
    ) -> str:
        """Return an active WDA session ID, reusing an existing one or creating a W3C session."""
        if self._session_id is not None and bundle_id is None:
            return self._session_id

        if bundle_id is None:
            status = self.get_status(timeout=5.0)
            existing_sid = status.get("sessionId")
            if isinstance(existing_sid, str) and existing_sid:
                self._session_id = existing_sid
                return existing_sid

        always_match: dict[str, Any] = {"shouldTerminateApp": should_terminate_app}
        if bundle_id is not None:
            always_match["bundleId"] = bundle_id
            always_match["forceAppLaunch"] = force_app_launch

        payload = {"capabilities": {"alwaysMatch": always_match}}
        data = self._wda_request("POST", "/session", payload=payload, timeout=timeout)
        value = data.get("value")
        sid = data.get("sessionId") or (value.get("sessionId") if isinstance(value, dict) else None)
        if not isinstance(sid, str) or not sid:
            raise WDAError(f"WDA POST /session 未返回有效 sessionId: {data}")
        self._session_id = sid
        return sid

    def delete_session(self, timeout: float = 5.0) -> None:
        """Best-effort delete the active WDA session without terminating the app."""
        if self._session_id is None:
            return
        sid = self._session_id
        self._session_id = None
        try:
            requests.delete(f"{self.base_url}/session/{sid}", timeout=timeout)
        except requests.RequestException:
            pass

    def get_window_size(self, timeout: float = 5.0) -> tuple[int, int]:
        """Return logical screen dimensions (width, height) in points."""
        sid = self.ensure_session()
        data = self._wda_request("GET", f"/session/{sid}/window/size", timeout=timeout)
        val = data.get("value")
        if not isinstance(val, dict) or "width" not in val or "height" not in val:
            raise WDAError(f"WDA /window/size 返回异常: {data}")
        return int(val["width"]), int(val["height"])

    def tap(self, x: float, y: float, timeout: float = 10.0) -> None:
        """Tap at logical point coordinates (x, y)."""
        sid = self.ensure_session()
        self._wda_request(
            "POST",
            f"/session/{sid}/wda/tap",
            payload={"x": float(x), "y": float(y)},
            timeout=timeout,
        )

    def find_elements(self, using: str, value: str, timeout: float = 10.0) -> list[str]:
        """Find matching element UUIDs using a WDA locator strategy."""
        sid = self.ensure_session()
        data = self._wda_request(
            "POST",
            f"/session/{sid}/elements",
            payload={"using": using, "value": value},
            timeout=timeout,
        )
        items = data.get("value") or []
        element_ids: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            eid = item.get("ELEMENT") or item.get("element-6066-11e4-a52e-4f735466cecf")
            if isinstance(eid, str) and eid:
                element_ids.append(eid)
        return element_ids

    def find_element(self, using: str, value: str, timeout: float = 10.0) -> str | None:
        """Return the first matching element UUID or None."""
        elements = self.find_elements(using=using, value=value, timeout=timeout)
        return elements[0] if elements else None

    def click_element(self, element_id: str, timeout: float = 10.0) -> None:
        """Click an element by its WDA element UUID."""
        sid = self.ensure_session()
        self._wda_request("POST", f"/session/{sid}/element/{element_id}/click", payload={}, timeout=timeout)

    def swipe(
        self,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        duration: float = 0.3,
        timeout: float = 10.0,
    ) -> None:
        """Drag/swipe from (from_x, from_y) to (to_x, to_y) in logical points."""
        sid = self.ensure_session()
        self._wda_request(
            "POST",
            f"/session/{sid}/wda/dragfromtoforduration",
            payload={
                "fromX": float(from_x),
                "fromY": float(from_y),
                "toX": float(to_x),
                "toY": float(to_y),
                "duration": float(duration),
            },
            timeout=timeout,
        )

    def capture_snapshot(self, directory: Path, stem: str) -> tuple[Path, Path, str]:
        """Capture both PNG screenshot and UI XML source into directory/{stem}.{png,xml}."""
        png_path = self.capture_screenshot(directory / f"{stem}.png")
        xml_path = directory / f"{stem}.xml"
        xml_text = self.get_source(xml_path)
        return png_path, xml_path, xml_text

    def terminate_app(self, bundle_id: str, timeout: float = 10.0) -> bool:
        """Terminate an iOS application by bundle identifier via WDA."""
        sid = self.ensure_session()
        data = self._wda_request(
            "POST",
            f"/session/{sid}/wda/apps/terminate",
            payload={"bundleId": bundle_id},
            timeout=timeout,
        )
        return bool(data.get("value", False))

    def launch_app(
        self,
        bundle_id: str,
        should_wait_for_quiescence: bool = False,
        as_app_under_test: bool = False,
        timeout: float = 15.0,
    ) -> None:
        """Launch an iOS application by bundle identifier via WDA."""
        sid = self.ensure_session()
        self._wda_request(
            "POST",
            f"/session/{sid}/wda/apps/launch",
            payload={
                "bundleId": bundle_id,
                "shouldWaitForQuiescence": should_wait_for_quiescence,
                "asAppUnderTest": as_app_under_test,
            },
            timeout=timeout,
        )

    def activate_app(self, bundle_id: str, timeout: float = 10.0) -> None:
        """Bring an iOS application to the foreground via WDA."""
        sid = self.ensure_session()
        self._wda_request(
            "POST",
            f"/session/{sid}/wda/apps/activate",
            payload={"bundleId": bundle_id},
            timeout=timeout,
        )

    def get_app_state(self, bundle_id: str, timeout: float = 10.0) -> int:
        """Query XCUIApplicationState integer for the given bundle identifier via WDA."""
        sid = self.ensure_session()
        data = self._wda_request(
            "POST",
            f"/session/{sid}/wda/apps/state",
            payload={"bundleId": bundle_id},
            timeout=timeout,
        )
        return int(data.get("value", 0))

    @staticmethod
    def _read_log_text(path: Path) -> str:
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")

    @classmethod
    def _read_log_tail(cls, path: Path, max_lines: int = 40) -> str:
        text = cls._read_log_text(path)
        if not text:
            return "(无日志输出)"
        lines = text.splitlines()
        return "\n".join(lines[-max_lines:])
