# SilverPalace-Toolkit（白银之城侦探手账）

> 《白银之城》（*Silver Palace*）纯本地离线优先桌面破幕（抽卡）分析与侦探手账工具。  
> An offline-first, security-hardened desktop gacha analyzer & detective dossier toolkit for *Silver Palace*.

[![License: MIT](https://img.shields.io/badge/License-MIT-D4AF37.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%20x64-0078D6.svg)](#安装与运行--installation--usage)
[![GitHub Repo](https://img.shields.io/badge/GitHub-Heluowen%2FSilverPalace--Toolkit-181717.svg)](https://github.com/Heluowen/SilverPalace-Toolkit)

---

## 核心特性 / Key Features (v1.0 MVP)

- **维多利亚雾都银金 Fluent 桌面端**：基于 `PySide6` + `PySide6-Fluent-Widgets` 与**全原生 `QPainter` 抗锯齿矢量图表**（环形饼图、出金分布柱状图、四维欧气雷达图），零 OCR、零 `matplotlib`，支持深色（雾都曜石 `#0D1017` + 黄铜金 `#D4AF37`）与浅色（羊皮纸 `#F6F4EF` + 古铜金 `#9A7418`）即时切换，启动前通过 `QT_SCALE_FACTOR` 统一适配 75%～200% DPI 缩放。
- **六大独立核心页面**：
  1. **总览手账**：破幕 KPI、五大卡池保底进度条、快速账号切换与一键演示数据体验。
  2. **破幕分析**：限时剧目 / 限时独白 / 基础剧目 / 固定独白 / 首演剧目五池切换、五星持有墙、彩色出金间隔序列条、原生 `QPainter` 双图表与离线反应釜晶体抽数规划器（精确 DP 计算出货概率）。
  3. **欧非档案**：确定性固定种子向量化蒙特卡洛（50,000 次仅需 ~0.03s）、完整纳入尾段已垫抽数消除幸存者偏差、不歪/常驻池 30% 权重自动重分配、维多利亚侦探六档评级与 2x 超采样破幕侦探卷宗长图（**默认隐藏 UID 且清除全部 PNG 元数据**）。
  4. **记录同步**：默认启用 `SPGF v1` 开放互通 JSON（参考 UIGF v4）、防公式注入 UTF-8-BOM CSV、词典补全手动补录与一键演示数据；预留受限 HTTPS 缓存/URL 采集骨架（默认关闭）。
  5. **破幕明细**：多条件筛选、服务器时区隔离展示、多选批量修正（自动保护手工覆盖）、一键重算卡池期数与**事务化原子一步撤销**。
  6. **设置与数据**：多账号与服务器时区管理、深浅主题与缩放配置、社区 `.zip` 静态数据包六层安全白名单导入、SQLite 官方在线热备份与带完整性校验的安全恢复。

---

## 安全与隐私基线 / Security & Privacy Baseline

1. **默认 100% 离线，零默认外联**：核心分析、规划、欧非评估与长图渲染完全在本地执行，绝不上传任何账号数据或遥测日志。
2. **严禁内存读取（零反作弊风险）**：v1.0 **不实现、不暴露**任何进程内存扫描或 `OpenProcess` 入口，规避 UE5 反作弊误判。
3. **凭据零落盘**：若未来公测实机核验合规并由用户主动启用授权 URL 拉取，凭据（`authkey` / `token` / `ticket`）仅驻留内存，绝不写入配置、数据库、日志或导出文件，且全程强制 HTTPS + 官方域名白名单 + 重定向逐跳重检。
4. **本地数据与导出防护**：
   - 用户数据目录受 Windows 原生 `win32security` DACL 权限隔离保护（仅当前用户与 `SYSTEM` 可访问）；
   - 原生 C# 无黑窗启动器 `SilverPalace-Toolkit.exe` 启用 `-P -s` 隔离并拦截 UNC 路径；
   - CSV 导出全量中和 `=`、`+`、`-`、`@`、`\t`、`\r` 公式注入前缀；
   - 分享战报图默认隐藏 UID（画面、文件名与 PNG 字节均零泄露）并剥离全部 EXIF / 文本元数据；
   - 安装目录与用户数据目录严格分离，**卸载默认保留用户数据库与热备份**。

---

## 备选采集指引 / Alternative Collection Guide

在 `configs/api_profile.json` 默认保持 `enabled: false`（等待 2026-12-14 公测实机合规核验）期间，或当客户端不输出明文缓存日志时，推荐按以下顺序使用合规离线方案：

1. **`SPGF v1` JSON / CSV 互通（推荐）**：直接导入其他社区工具导出的 `SPGF v1` JSON 或 CSV 抽卡记录表，支持多账号、跨时区与未知扩展字段无损往返。
2. **手动补录**：在「记录同步」页使用词典自动补全表单逐条补录，所有补录项自动记入操作日志并支持在「破幕明细」页原子一步撤销。
3. **本地临时只读抓包 / 剪贴板粘贴授权 URL（待公测确认后可用）**：
   - 在本机使用可信只读抓包工具（仅监听本地回环，结束后及时关闭系统代理）或在游戏内打开破幕历史页复制官方 HTTPS 抽卡记录链接至剪贴板；
   - 经官方核验激活 `api_profile.json` 后，在「记录同步」页粘贴该 HTTPS 链接即可于纯内存中执行受限分页拉取（绝不经过任何第三方中转服务器）。

> **重要声明 / Disclaimer**：所有带 `data_status: "preview"` 标记的配置均源自 2026-12-05 公测前瞻信息，界面顶部会显式展示「预览 / 待验证」警示条，待 2026-12-14 公测实机公告后统一校准。欧非评分为基于概率规则的娱乐统计分位评估，不构成对未来抽卡运气的预测。

---

## 安装与运行 / Installation & Usage

### 1. 发行版（Windows x64）
- 前往 [GitHub Releases](https://github.com/Heluowen/SilverPalace-Toolkit/releases) 下载对应版本产物：
- **安装版**：运行 `SilverPalace-Toolkit-v<version>-win64-Setup.exe`，安装目录位于 `Program Files\SilverPalace-Toolkit`，用户数据独立存于 `%LOCALAPPDATA%\SilverPalace-Toolkit`。
- **绿色便携版**：解压 `SilverPalace-Toolkit-v<version>-win64-portable.zip` 后双击 `SilverPalace-Toolkit.exe` 即可无黑窗启动。
- **完整性校验**：下载后请对照 `SHA256SUMS.txt` 复算安装包/压缩包 SHA256 哈希。

### 2. 源码开发运行（Python 3.11 + `uv`）

```powershell
# 1. 严格按 uv.lock 同步隔离依赖（零 OCR / 零 matplotlib）
uv sync --frozen --all-groups

# 2. 启动桌面客户端（或先生成根目录 SilverPalace-Toolkit.exe 后直接双击启动）
uv run python -m silver_palace
uv run python -m scripts.build_launcher  # 在项目最外层生成 SilverPalace-Toolkit.exe

# 3. 运行质量门禁与全量测试套件
uv run ruff check .
uv run ruff format --check .
uv run mypy --strict src tests scripts
$env:QT_QPA_PLATFORM = "offscreen"
uv run pytest -v --cov=silver_palace
```

### 3. 本地打包构建（Windows）

```powershell
# 编译原生 C# SilverPalace-Toolkit.exe + PyInstaller (upx=False) + 便携 ZIP + Setup.exe + SHA256SUMS.txt
uv run python -m scripts.build_exe
```

---

## 演进路线图 / Roadmap

- **v1.0（公测首发 MVP）**：破幕抽卡核心闭环、五池状态机与晶体规划、固定种子欧非档案、2x 破幕卷宗长图、Windows 打包分发。
- **v1.1（公测后 1～2 周）**：图鉴百科（规范化 `item_id` 持有联动与活动赠送补录）、多目标两步法 3:1 材料合成与混合副本体力估算、服务器时区体力倒计时与周本清单。
- **v1.2（公测后 2～4 周）**：遗物当前分与潜力分双评分、双件替换对比、整套配装仓与可选托盘提醒。

## 开源协议 / License

本项目采用 [MIT License](LICENSE) 开源；与《白银之城》官方无隶属关系，所有游戏相关名称与规则归原版权方所有。
