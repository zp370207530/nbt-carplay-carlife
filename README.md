# 旅途 NBT CarPlay / CarLife 安装器

给宝马 NBT 主机（iDrive 4，QNX 6.5 x86，2013–2016 年 F 系）加装
**有线 + 无线 CarPlay** 与 **有线 + 无线 CarLife** 的第三方方案，带 Windows 一键安装器。

- CarPlay / Android Auto 内核基于 [valinet/nbt-aacp](https://github.com/valinet/nbt-aacp) 的 `test/next` 分支
  （2026-12-21 快照，构建 126，正式版 `2026.12.14.48` 之上）。
- CarLife 协议移植基于 [lanbo52/nbt-carplay-carlife](https://github.com/lanbo52/nbt-carplay-carlife) 的 4.0.0 线。
- 中文界面、无线调度、旋钮映射、内置热点、安装器为本项目改动。

> **非官方项目**，与 BMW AG 无关。许可证为 PolyForm Noncommercial 1.0.0 + GPL-3.0，
> **仅限非商业用途**，禁止售卖安装包或收费代刷。刷机风险自负。

## 下载

直接到 [Releases](https://github.com/zp370207530/nbt-carplay-carlife/releases) 取 v3.0：

| 文件 | 说明 |
| --- | --- |
| `lutu-nbt-carplay-carlife-installer-v3.0.exe` | 单文件安装器，免安装，双击即用（原文件名「旅途NBT Carplay Carlife安装器 v3.0.exe」） |
| `lutu-nbt-carplay-carlife-installer-v3.0.zip` | 安装器压缩包（原文件名「旅途NBT-Carplay-Carlife安装器-v3.0.zip」） |
| `lutu-installer-notes-v3.0.txt` | 本版更新说明（原文件名「旅途安装器-更新说明 v3.0.txt」） |
| `SHA256SUMS.txt` | 校验值 |

> GitHub 会去掉资产名里的非 ASCII 字符，所以发布件用英文名；文件内容与本地中文名版本一致。

## 功能

- 有线 / 无线 CarPlay，有线 / 无线 CarLife，四连通
- 60+ 常见 USB 无线网卡免配置识别（RTL8821AU / RTL8812BU 两族）
- 车机自带 Wi-Fi 模块可做热点（免插网卡，需主机有 Wi-Fi 天线）
- 无线连接延迟优化：蓝牙 1 秒首轮扫描、2 秒间隔不休眠
- iDrive 旋钮全项选择（上下左右 + 全路径）
- 通话时自动抢回 CarLife 画面；车机麦克风经 CarLife VR 通道送手机
- A/B 双槽安装，可回滚；一键卸载恢复原车

## 兼容性

| 主机 | 支持情况 |
| --- | --- |
| 原厂 NBT（iDrive 4）2013–2016 | ✅ 可用 |
| 2012 批次 NBT | ⚠️ 部分可用：画面 / 通话 / Siri / 导航语音正常，**无音乐**，旋钮需手改 |
| CIC / NBT EVO / EntryNav | ❌ 不支持 |

确认方法：导航 → OPTION → 导航系统版本，看到 `NBT_xxxxx` 即为 NBT，字母后两位是年份。

## 支持的 USB 网卡

只认两个芯片家族，**是否免驱与车机无关**，关键是 VID:PID 在白名单里：

- **RTL8821AU / RTL8811AU**：TP-Link T2U Nano `2357:011e`、T2U `011f`、T2U Plus `0120`，
  Realtek 通用 `0bda:0811` / `a811`，复合卡 `0bda:0820` / `0821` / `0823` / `8822`
- **RTL8812BU / RTL8822BU**：TP-Link T3U `2357:012d`、T3U Nano `012e`、T3U Plus `0138`、T4U v3 `0115`，
  Realtek `0bda:b812` / `b82c` / `b81a`，ASUS / D-Link / Linksys 多条

完整名单见 `40-工具` 之外的本仓库 `scripts/` 生成源与
`src/wifi/nbt_wifi.c` 的 `WUSB_IDS`。复合卡（Wi-Fi + 蓝牙一体）必须打 io-usb 补丁。
不支持：RTL8821CU 全家（`0bda:c820` / `c811` / `1a2b`）、各类无线 CarPlay 盒子。

## 安装

1. Windows 7–11，网线接车机（或经路由器）
2. 运行安装器，选择 SSH 直连或 U 盘安装
3. U 盘安装：写 `UPD12345.BIN` → 车里 `MENU → 设置 → 软件更新`（报错是预期的）→
   拔 U 盘 → 手动重启主机 → 首次启动保持点火 2 分钟
4. 安装完成后在 iDrive「互联驾驶」里进入 CarPlay / CarLife

## 编译

- QNX SDP 6.5.0，`qcc -V gcc_ntox86_cpp`
- Python 3.8+，`python scripts/build_all.py`
- 详细命令见 `docs/`

## 许可与署名

- 上游：`valinet/nbt-aacp`、`lanbo52/nbt-carplay-carlife`
- 许可证：PolyForm Noncommercial 1.0.0 + GPL-3.0，见 `LICENSE` / `LICENSE-GPL-3.0.txt` / `NOTICE.md`
- 作者：旅途，完全免费，不得商用
