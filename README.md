# 森空岛 iPhone USB 触发式自动签到工具

在 Mac Studio 上后台运行的自动化工具：当你的 iPhone 通过 USB 接入 Mac 时自动检测每日签到状态，弹出 30 秒倒计时交互弹窗（支持立即签到 / 延后 15 分钟 / 延后 1 小时 / 今天跳过，超时自动执行），并通过 **WebDriverAgent (WDA)** 控制真机完成「森空岛」（`com.hypergryph.skland`）→ **《明日方舟：终末地》每日签到工具**的自动签到。

---

## 核心特性

- **USB 触发与每日状态机（`main.py` + `state.json`）**：避免重复签到；支持今日跳过、15 分钟 / 1 小时延后与失败 10 分钟冷却。
- **macOS 交互弹窗与系统通知（`notifier.py`）**：独立子进程置顶倒计时弹窗 + `osascript` 系统通知；执行前检测锁屏，锁屏时发通知等待解锁。
- **冷启动与广告/弹窗清理（`flows/skland.py`）**：自动识别并跳过开屏广告右上角「跳过」按钮及首页「青少年模式」/公告弹窗。
- **《明日方舟：终末地》H5 签到与幂等确认**：
  - 路径：`首页 → 版区 → 每日签到 → 《明日方舟：终末地》每日签到工具`。
  - 未签到时点击当日高亮奖励格子，自动关闭「签到成功」弹窗，并校验「本月已累计签到 N 天」递增。
  - 已签到时直接判定成功，不重复点击。
- **免费 Apple ID 7 天重签守护（`wda_manager.py`）**：平时复用已运行 WDA 或使用 `test-without-building` 快速拉起；临近或超过 `sign_max_age_days` 时自动重新 `build-for-testing`。
- **失败留档**：任何超时或异常均自动保存现场截图与 UI XML 至 `snapshots/errors/`，日志写入 `logs/daemon.log`。

---

## 环境前提

1. **Mac 端**：
   - macOS + Xcode（已完成真机调试与 Apple ID 登录）
   - Homebrew 工具：`brew install libusbmuxd libimobiledevice`（需包含 `/opt/homebrew/bin/iproxy`）
   - `uv` 管理 Python 3.13 环境：`uv sync`
2. **iPhone 端**：
   - 开启「开发者模式」（隐私与安全性 → 开发者模式）
   - 开启「UI Automation」（设置 → 开发者 → Enable UI Automation）
   - 信任免费 Apple ID 的开发者证书（设置 → 通用 → VPN与设备管理）
   - 建议已登录「森空岛」并在「版区」置顶《明日方舟：终末地》；建议开启勿扰模式以避免通知遮挡顶部区域。
3. **WDA 工程**：
   - `vendor/WebDriverAgent` 已配置，首次由 `wda_manager.py` 自动改写 `com.facebook.*` Bundle ID 前缀并执行 `xcodebuild build-for-testing`。

### 旧版 iOS（15 / 16）设备：越狱 + legacy 后端

iOS 17 以下的设备（如 iPhone 8 / 8 Plus / X 最高只能到 iOS 16）无法用上面的流程：Xcode 26+ 的 `devicectl` / `xcodebuild` 已经识别不到这些设备，Xcode 自带的 XCTest Runner 也依赖 iOS 17 才有的符号。对这类设备，工具会自动切换到 **legacy 后端**（`wda_backend: "auto"` 时按设备 iOS 版本判断，也可在配置里强制 `"legacy"`）：

- 设备检测：`idevice_id` / `ideviceinfo`（usbmuxd），不依赖 `devicectl`；
- WDA：`xcodebuild build-for-testing` 不签名编译 → 用 `legacy/XCTRunnerStub.m` 替换 Runner 宿主（交给 iOS 16 DDI 中的 `_XCTestMain`）→ `ldid` 伪签名 → `pymobiledevice3` 安装；
- 启动：`pymobiledevice3` 自动下载并挂载 iOS 16 的 DeveloperDiskImage，再通过 `developer dvt xcuitest` 拉起 WDA；
- 伪签名不会过期，**没有 7 天重签和 3 个 App 名额的限制**；只有手机上找不到 WDA 时才会重新编译安装。

前提条件：

1. 设备已越狱（如 palera1n rootless），并在 Sileo 中添加源 `https://lukezgd.github.io/repo` 安装 **AppSync Unified**（否则安装时报 `0xe800801c No code signature found`）；
2. Mac 上 `brew install ldid libimobiledevice`，手机已「信任此电脑」；
3. 手机上开启「开发者模式」。

注意：palera1n 在 A11 设备 + iOS 16 上要求不设锁屏密码；锁屏：手机未设密码时（palera1n 在 A11 + iOS 16 上本来就要求无密码），锁屏/熄屏状态下 WDA 照常启动，并自动按两次 Home 解锁后继续签到；设了密码的设备仍会发通知等待手动解锁。该行为依赖 `patches/wda-seed-initial-lock-state.patch`（修复 WDA 在锁屏时启动会误报「未锁屏」），`vendor/WebDriverAgent` 需打上此补丁：`git -C vendor/WebDriverAgent apply ../../patches/wda-seed-initial-lock-state.patch`。

palera1n 是半不完美越狱，设备重启后会回到未越狱状态，伪签名的 WDA 将无法安装或启动，需要先在 Mac 上重新越狱。

---

## 配置文件（`config.json`）

复制 `config.example.json` 为 `config.json` 并填写你的设备与团队信息（`config.json` 已被 `.gitignore` 忽略）：

```json
{
  "device_udid": "你的 iPhone UDID",
  "device_name": "你的 iPhone 名称",
  "team_id": "你的 Apple Team ID",
  "wda_bundle_prefix": "com.yourname.senkongdao",
  "wda_port": 8100,
  "wda_project_dir": "vendor/WebDriverAgent",
  "wda_derived_data_dir": "vendor/wda-derived-data",
  "sign_max_age_days": 6,
  "countdown_seconds": 30,
  "skland_bundle_id": "com.hypergryph.skland",
  "wda_backend": "auto"
}
```

`wda_backend`：`auto`（默认，iOS 17+ 走 Xcode，以下走 legacy）、`xcode` 或 `legacy`。

---

## 日常使用命令

```bash
# 查看当前 state.json 状态、今日是否可触发、WDA 是否需要重签
uv run python main.py --status

# 手动触发一次检查（含 30 秒倒计时弹窗）
uv run python main.py --once

# 跳过倒计时弹窗直接执行一次；测试期若今天已签过可加 --force / --force-cold-start
uv run python main.py --once --no-prompt
uv run python main.py --once --no-prompt --force --force-cold-start

# 前台启动 USB 轮询守护模式
uv run python main.py
```

---

## 开机自启（macOS LaunchAgent）

使用 `scripts/install_launchagent.py` 管理后台常驻服务（Label：`com.cjantwhy.senkongdao-auto-sign`）：

```bash
# 1. 预览生成的 plist 内容（不会修改系统目录）
uv run python scripts/install_launchagent.py install --dry-run

# 2. 安装并立即启动 LaunchAgent（开机自动运行 main.py）
uv run python scripts/install_launchagent.py install

# 3. 查看 LaunchAgent 运行状态
uv run python scripts/install_launchagent.py status

# 4. 卸载并清理 LaunchAgent
uv run python scripts/install_launchagent.py uninstall
```

相关日志路径：
- 主程序日志：`logs/daemon.log`
- LaunchAgent 标准输出/错误：`logs/launchagent.stdout.log`、`logs/launchagent.stderr.log`
- 每日执行快照：`snapshots/runs/YYYY-MM-DD/`
- 异常现场快照：`snapshots/errors/`

---

## 常见问题排查

1. **免费 Apple ID 3 个应用名额限制**：
   - 免费个人证书最多同时在手机上签名安装 3 个自签应用。请不要把测试工具（如 `IntegrationApp`）留在手机上，只保留 `WebDriverAgentRunner-Runner`。
2. **7 天签名过期**：
   - `sign_max_age_days` 默认设为 `6` 天，第 6 天起会自动触发 `xcodebuild build-for-testing` 重签。若设备提示「未受信任的开发者」，在 iPhone「设置 → 通用 → VPN与设备管理」重新信任即可。
3. **WDA 启动报 `Connection peer refused channel request ...` / `code 74`（`WDAIDEConnectionError`）**：
   - 通常是 Mac 与 iPhone 的配对 / 自动化授权状态异常。请在 Xcode「Window → Devices and Simulators」中删除该 iPhone 后重新插拔配对，并在手机弹出授权提示时输入锁屏密码确认；若已弹窗提醒，按提示处理即可。
4. **沙盒或无 GUI 环境注意**：
   - 在受限沙盒终端中调用 `xcrun devicectl` 或 `osascript display notification` 会超时或报错；请在普通本机终端或通过 LaunchAgent 运行。
5. **非 iPhone 12 Pro Max 尺寸的手机**：
   - 本工具在 iPhone 12 Pro Max（逻辑分辨率 428×926 pt）上开发，并在 iPhone 8 Plus（414×736 pt，iOS 16.7）上验证过。按钮大多通过 UI 元素树里的文字定位，与屏幕尺寸无关；签到页滑动坐标、卡片可视区域底部阈值、「签到成功」弹窗关闭按钮的筛选范围以 428×926 为基准，运行时按实际窗口尺寸等比缩放（`SklandFlow._scaled`）。
