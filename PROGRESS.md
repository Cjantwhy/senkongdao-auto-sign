# 项目进度记录 — 森空岛 iPhone 触发式自动签到工具

> 最后更新：2026-12-02  
> 当前状态：**阶段 1–4 已全部完成并实机验收通过**

---

## 一、项目目标与核心交互约束

在 Mac Studio 上运行后台常驻 Python 工具，通过 **USB 连接检测 + WebDriverAgent (WDA)** 自动完成 iPhone 上 **「森空岛」**（`com.hypergryph.skland`）的每日签到：

1. **USB 触发与状态机（`main.py` + `state.json`）**：
   - 监听 iPhone 通过 USB 接入 Mac Studio 的事件。
   - 若今天尚未签到且不在延后冷却期内，弹出 macOS 倒计时交互弹窗（默认 `30` 秒）。
   - 弹窗提供按钮：`[立即签到]`、`[延后 15 分钟]`、`[延后 1 小时]`、`[今天跳过]`；倒计时结束无操作则自动执行签到。
2. **Mac 通知与弹窗（`notifier.py`）**：
   - 执行前检查锁屏状态，若锁屏则提示用户解锁，解锁后再继续点击。
   - 任何步骤超时或失败时自动截屏留档（`snapshots/` / `logs/`）并发送 macOS 通知提醒。
3. **免费 Apple ID 7 天重签守护（`wda_manager.py`）**：
   - 平时优先使用 `test-without-building`（或复用已运行的 WDA）快速拉起。
   - 检测到签名接近或超过 7 天有效期时（配置 `sign_max_age_days`），自动调用 `xcodebuild build-for-testing` 重新签名构建。
4. **「森空岛」专属流程与容错（`flows/skland.py`）**：
   - 结合 **WDA 实时截图（视觉确认） + `GET /source` UI 元素树** 编写流程；优先控件文字/属性定位，H5 或纯图片按钮再辅以图像模板匹配或 OCR 兜底。
   - 关键页面保存 XML / PNG 快照，支持离线分析与分天联调。
   - 幂等判断：识别到「已签到 / 今日已领取」同样视为签到成功。
   - 冷启动 App 与点击右上角约 5 秒开屏广告「跳过」（兼容广告自动倒计时结束以及首页活动/公告弹窗）须作为独立环节单独测试。
5. **收尾交付**：配置说明与 macOS 开机自启（`LaunchAgent`）安装脚本。

---

## 二、四阶段推进进度

| 阶段 | 目标 | 状态 | 说明 |
| --- | --- | --- | --- |
| **阶段 1（今天）** | 检查本机环境、搭建项目骨架、拉取配置 WDA、跑通“获取截图 + UI 元素树”最小闭环 | ✅ **已完成** | `scripts/smoke_test_wda.py` 退出码 `0`，已核验首份首页截图与 XML |
| **阶段 2（今天）** | 手动停在「森空岛」首页，边看截图和元素树边实现“首页进入签到页 + 识别已签到状态”并保存快照 | ✅ **已完成** | 已验证 `首页 → 版区 → 每日签到 → 《明日方舟：终末地》每日签到工具` 全路径与已签到幂等识别；`scripts/verify_phase2.py` 离线与实机验收均退出码 `0` |
| **阶段 3（今天）** | **单独测试**冷启动「森空岛」→ 跳过 5 秒开屏广告 → 清理弹窗；并实现 USB 监听、倒计时弹窗、状态机与 7 天重签外壳 | ✅ **已完成** | 已完成冷启动实机抓帧、开屏跳过/弹窗清理、`notifier.py`、`main.py` 与 `scripts/verify_phase3.py`（`--offline`、`--test-notifier`、`--live-cold-start`）及 `main.py --once` 验收，均退出码 `0` |
| **阶段 4（明天）** | 每日重置后抓取“未签到”按钮完成点击签到端到端验证，并补充文档与 `LaunchAgent` 自启脚本 | ✅ **已完成** | 已实机捕获 `2026-12-02` 未签到快照与第 2 天高亮格子点击签到（`本月已累计签到 2 天`）、关闭「签到成功」弹窗、验证当日幂等及 `state.json` 更新；已交付 `README.md` 与 `scripts/install_launchagent.py` |

---

## 三、已验证环境与关键配置

> 本机个人设备标识（UDID、CoreDevice ID、Apple Development Team ID、设备名）已保存在被 `.gitignore` 忽略的本地 `config.json` 中，不在此文档硬编码。

- **电脑环境**：Mac Studio，macOS `27.2.1 (26B131)`，Xcode `27.2 (Build 27B52)`。
- **手机环境**：`iPhone 12 Pro Max`（`iPhone13,4`），iOS `27.2.1 (24B156)`；已开启开发者模式（`DevToolsSecurity -enable`）与 UI Automation；调试期自动锁定设为「永不」，已开启勿扰模式。
- **Python 环境**：`uv` 管理 Python `3.13.17`（见 `.python-version` / `pyproject.toml`），已安装依赖：
  - `requests >= 2.32.0`（实际锁版 `2.34.2`）
  - `pillow >= 11.0.0`（实际锁版 `13.0.0`）
  - `lxml >= 5.3.0`（实际锁版 `6.2.1`）
- **Homebrew CLI 工具**：
  - `/opt/homebrew/bin/iproxy`（来自 `libusbmuxd`）
  - `/opt/homebrew/bin/idevicesyslog`（来自 `libimobiledevice`）
- **目标 App**：「森空岛」v2.5.0，`skland_bundle_id` 为 `com.hypergryph.skland`（已写入 `config.json`）。
- **WebDriverAgent**：
  - 仓库：`vendor/WebDriverAgent`（`appium-webdriveragent` `16.15.3`）。
  - 已将 `project.pbxproj` 中的 `PRODUCT_BUNDLE_IDENTIFIER` 从 `com.facebook.*` 修改为以 `com.cjantwhy.senkongdao.*` 为前缀。
  - 已完成 `xcodebuild build-for-testing`（产物位于 `vendor/wda-derived-data/`，含 `.xctestrun` 与签名元数据 `.wda_sign_meta.json`）。
  - 已卸载临时测试 App（`IntegrationApp` 等），避免占用免费 Apple ID 的 3 个自签应用名额。

---

## 四、当前代码与产物清单

- **配置**：`config.py`、`config.example.json`、`config.json`（已含 `skland_bundle_id: "com.hypergryph.skland"`、`wda_port: 8100`、`sign_max_age_days: 6`、`countdown_seconds: 30`）。
- **WDA 管理**：`wda_manager.py`（阶段 1–3 完整实现：设备检查、锁屏检测、7 天签名校验与自动 `build-for-testing`、`iproxy` 端口转发、WDA 复用与进程组清理、W3C 会话管理 `shouldTerminateApp=False`、`tap`、`swipe`、`find_element`、`click_element`、应用生命周期 `terminate_app` / `launch_app` / `activate_app` / `get_app_state` 与成对快照 `capture_snapshot`）。
- **森空岛签到流程**：`flows/skland.py`（阶段 2–4 完整实现：冷启动/开屏跳过/弹窗关闭 `launch_and_prepare_home`、`find_splash_skip_element`、`find_popup_dismiss_element`、页面状态识别 `HOME / BOARD / CHECKIN / UNKNOWN`、顶部栏限定点击 `版区` 与 `每日签到`、H5 签到页三态区分（已领取 `has_overlay_image and not reward_text_visible` / 当日高亮可签 `has_overlay_image and reward_text_visible` / 未开启）、展开与滚动定位 `_reveal_next_day_if_needed`、点击当日高亮格子并关闭「签到成功」弹窗 `_claim_highlighted_card` / `_dismiss_reward_modal_if_present`、已签到幂等判断）。
- **macOS 交互与通知**：`notifier.py`（子进程隔离的 `tkinter` 30 秒置顶倒计时弹窗：4 个按钮 `立即签到 / 延后 15 分钟 / 延后 1 小时 / 今天跳过`，倒计时结束自动执行；`osascript` 安全传参系统通知）。
- **守护主程序与状态机**：`main.py`（USB 轮询监听、`state.json` 原子持久化与每日完成/跳过/延后/失败冷却状态机、锁屏等待通知、7 天重签提醒、`WDAIDEConnectionError` 重试与提醒、失败现场截图留档、CLI 支持 `--once` / `--no-prompt` / `--force` / `--force-cold-start` / `--status`）。
- **使用文档与自启脚本**：
  - `README.md`（配置说明、日常 CLI、LaunchAgent 安装/卸载与常见问题排查）。
  - `scripts/install_launchagent.py`（生成并管理 `~/Library/LaunchAgents/com.cjantwhy.senkongdao-auto-sign.plist`，支持 `install --dry-run` / `install` / `uninstall` / `status`）。
- **测试与探索脚本**：
  - `scripts/smoke_test_wda.py`（阶段 1 冒烟测试，`exit 0`）。
  - `scripts/explore_phase2.py`（阶段 2 按文本/坐标点击并输出元素摘要与快照）。
  - `scripts/verify_phase2.py`（支持 `--offline` 与 `--reset-to-home` 实机全链路验收，均 `exit 0`）。
  - `scripts/explore_cold_start.py`（阶段 3 冷启动多帧抓拍与启动界面观察）。
  - `scripts/verify_phase3.py`（支持 `--offline`、`--test-notifier`、`--live-cold-start`，均 `exit 0`）。
  - `scripts/capture_phase4_unclaimed.py`（阶段 4 未签到状态只读抓取）。
  - `scripts/verify_phase4.py`（阶段 4 离线单元测试：已领取/高亮未签/漏签场景/第 13 天视口外，均 `exit 0`）。
- **快照与本地状态**：
  - `snapshots/phase1/`（首页冒烟快照）、`snapshots/phase2/`（导航探索与验收快照）。
  - `snapshots/phase3/`（冷启动观察帧 `cold_*.{png,xml}` 与冷启动验收快照 `verify_cold_*.{png,xml}`）。
  - `snapshots/phase4/`（`2026-12-02` 真实开屏广告 `unclaimed_splash_ad`、青少年模式弹窗 `unclaimed_popup` 与未签到高亮格子 `unclaimed_03_checkin`）。
  - `snapshots/runs/2026-12-01/`、`snapshots/runs/2026-12-02/` 与 `state.json`（实机签到运行产出）。

---

## 五、关键踩坑与注意事项

1. **沙盒限制**：`xcrun devicectl`、针对真机的 `xcodebuild` 以及 `uv run python scripts/smoke_test_wda.py` 在默认终端沙盒内会因 `CoreDeviceService` XPC 或本地端口受限而超时失败，需在允许提权后于沙盒外运行（`BypassSandbox: true`）。
2. **复用已运行的 WDA**：`wda_manager.py` 的 `start_wda()` 会先启动 `iproxy`，再检查 `http://127.0.0.1:8100/status`；如果手机上已经跑着 WDA（例如通过 Xcode GUI 启动），会直接复用，避免重启冲突。
3. **防止子进程挂死或泄漏**：`xcodebuild` 失败时可能触发 `devicectl diagnose` 并尝试调用 `sudo` 等待 TTY 输入；`wda_manager.py` 中已保留 `stdin=subprocess.DEVNULL`、`start_new_session=True` 与 `os.killpg` 进程组清理，后续修改时请勿移除。
4. **免费 Apple ID 限制**：最多同时签名安装 3 个 App，且证书每 7 天过期一次；尽量保持 WDA 复用与 `test-without-building` 策略，不要额外安装无关测试包。
5. **WDA 启动报 `Connection peer refused channel request for "dtxproxy:XCTestDriverInterface:XCTestManager_IDEInterface"` / `exited with code 74 before establishing connection`**（2026-12-02 排查）：
   - 现象：Runner 已安装并在手机上启动，但始终 `running-active-NotVisible`，约 18 秒后报 `Exiting due to IDE disconnection`。手机端 testmanagerd 已正常把 IDE 连接交给 Runner，是 Mac 端没有接上握手。
   - **已排除**：签名/信任、手机熄屏/锁屏、Xcode GUI 占用、v2rayN（sing-box TUN）代理。
   - **修复方法**：在 Xcode「Window → Devices and Simulators」中**删除该 iPhone 后重新连接配对**（必要时在手机上重新信任此电脑）。若手机弹出输入密码授权自动化的界面（`AutomationModeUI`），输入即可。根因是 Mac↔iPhone 的配对/自动化授权状态损坏。
   - 代码处理：`wda_manager.py` 识别上述日志后抛出 `WDAIDEConnectionError`，会先自动重试 1 次；仍失败时 `main.py` 发送「需处理设备连接」通知，提示上述操作。
6. **本地敏感/临时文件**：`config.json`、`state.json`、`snapshots/`、`logs/`、`vendor/`、`.venv/` 均已加入 `.gitignore`。

---

## 六、后续使用与运维说明

1. **启用开机自启（LaunchAgent）**：
   - 如确认启用后台常驻监听，执行：`uv run python scripts/install_launchagent.py install`（已通过 `--dry-run` 验证 plist 格式，尚未在未确认前自动加载）。
   - 查看状态：`uv run python scripts/install_launchagent.py status`；卸载：`uv run python scripts/install_launchagent.py uninstall`。
2. **日常查看与手动触发**：
   - 查看状态：`uv run python main.py --status`
   - 手动跑一次（含弹窗）：`uv run python main.py --once`
3. **注意事项**：
   - `osascript` 的 `display notification` 与 `xcrun devicectl` 在受限沙盒内会失败，需在普通本机终端或 LaunchAgent 下运行。
   - 若后续实机冷启动或月中跨页（第 13 天之后）遇到新的弹窗或页面结构变化，可通过 `snapshots/runs/` 留存快照核查并微调 `flows/skland.py`。
