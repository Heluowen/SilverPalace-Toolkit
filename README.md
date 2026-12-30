# SilverPalace-Toolkit（白银之城侦探手账）

> 《白银之城》（*Silver Palace*）纯本地离线优先桌面破幕（抽卡）分析与侦探手账工具。  
> An offline-first, security-hardened desktop gacha analyzer & detective dossier toolkit for *Silver Palace*.

[![License: MIT](https://img.shields.io/badge/License-MIT-74B6E8.svg)](LICENSE)
[![Version: v1.1.0](https://img.shields.io/badge/Version-v1.1.0%20(%E5%9B%BE%E9%89%B4%E7%99%BE%E7%A7%91%20%26%20%E4%BD%93%E5%8A%9B%E6%97%A5%E7%A8%8B)-2A5D96.svg)](pyproject.toml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%20x64-0078D6.svg)](#安装与运行--installation--usage)
[![GitHub Repo](https://img.shields.io/badge/GitHub-Heluowen%2FSilverPalace--Toolkit-181717.svg)](https://github.com/Heluowen/SilverPalace-Toolkit)

---

## 核心特性 / Key Features (`v1.1.0` · 图鉴百科 & 体力日程版)

- **《白银之城》液银雾都 Fluent 桌面端**：基于 `PySide6` + `PySide6-Fluent-Widgets` 与**全原生 `QPainter` 抗锯齿矢量图表**（环形饼图、出金分布柱状图、五维欧气雷达图）及**液银呼吸雾光 × 维多利亚双齿轮动态背景**，零 OCR、零 `matplotlib`；支持雾都深色（`#0B111C`）与白银浅色（`#F1F5FA`）一键切换，启动前通过 `QT_SCALE_FACTOR` 统一适配 75%～200% DPI 缩放。
- **八大独立核心页面**：
  1. **总览手账**：破幕 KPI（按实机规则 160 反应釜晶体/抽折算）、五大卡池保底进度条、快速账号切换与一键演示数据体验。
  2. **破幕分析**：限时剧目（审视弹）/ 限时独白（解谜弹）/ 固定剧目（演绎弹）/ 固定独白（演绎弹）/ 首演剧目五池切换、五星持有墙、彩色出金间隔序列条、原生 `QPainter` 双图表与离线反应釜晶体抽数规划器（向量化精确 DP 计算出货概率）。
  3. **欧非档案**：确定性固定种子向量化蒙特卡洛（50,000 次约 0.03s）、完整纳入尾段已垫抽数消除幸存者偏差、无限定池记录时 24% 限定效率权重自动重分配、维多利亚侦探六档评级与 **2x 超采样极夜杂志封面战报长图**（**默认隐藏 UID 且清除全部 PNG 元数据**）。
  4. **记录同步**：**公测实机一键定向代理自动同步（国服 + 国际服全大区）**（仅旁路官方国服 `pd-release-cn-gacha.happyelement.com.cn` 与国际服亚/美/欧/港澳台 `pd-release-{asia,na,eu,hmt}-gacha.silverpalacegame.com` 域名，自动获取一次性实时 Bearer Token 并全分页拉取，自动链式兼容 Clash/v2rayN 系统代理，退出自动还原网络，支持一键卸载本机 CA 证书），同时支持链接/缓存同步、词典补全手动补录与 `SPGF v1` JSON / 防公式注入 CSV 导入导出。
  5. **破幕明细**：多条件纯内存秒级筛选与搜索、每行展示对应角色/武器圆角缩略图标与星级描边、服务器时区隔离展示、复选框多选批量修改/删除、一键重算卡池期数与**事务化原子一步撤销**。
  6. **图鉴百科**：按规范化 `item_id` 与多语别名自动聚合角色与动机持有状态及重复阶数、多维检索、推荐专武一键定位与剧情/活动赠送非抽卡持有补录。
  7. **体力日程**：纯本地离线按账号服务器时区推算双体力池（活力 240/6min · 闲暇时间 300/24min）满溢倒计时、夏令时单调兼容的 `04:00` 日/周重置倒计时与自动跨期清零的每日/每周清账清单。
  8. **设置与数据**：内置 GitHub 版本检测与安全同步更新器、多账号与服务器时区管理、深浅主题与缩放配置、已校准卡池规则只读表（160 晶体/抽，审视弹 / 解谜弹 / 演绎弹，基础 0.8%/6%/93.2%）、社区 `.zip` 静态数据包六层安全白名单导入、SQLite 在线热备份与隔离预迁移安全恢复。

---

## 安全与隐私基线 / Security & Privacy Baseline

1. **核心分析 100% 本地离线，联网功能严格由用户显式触发**：破幕统计、保底规划、五维欧非评估与战报长图渲染完全在本地离线执行，绝不上传任何账号记录或遥测日志；联网行为仅在用户主动操作时触发（官方抽卡同步与 GitHub 版本更新检查）。
2. **严禁内存读取（零反作弊风险）**：**不实现、不暴露**任何进程内存扫描或 `OpenProcess` 入口；游戏窗口缓存定位仅依赖系统可见顶层窗口枚举、启动器配置读取与只读 WMI 查询。
3. **定向代理威胁模型与会话级临时 CA**：
   - 代理仅在用户显式点击「开启代理自动捕获」期间监听 `127.0.0.1` 随机端口，并通过 Windows 原生 `GetExtendedTcpTable` + `WTSEnumerateProcessesExW` 校验仅放行**当前同用户 SID 进程**发起的回环连接（阻断同机其他用户共享）；
   - 每次会话在内存中生成短期有效（**4 小时**）、含 `critical NameConstraints`（仅限 5 个官方抽卡域名）的临时 CA，**CA 与叶子私钥均永不持久落盘**；停止捕获或退出时立即还原系统代理、销毁内存密钥并默认自动触发从当前用户根库卸载临时 CA；
   - 仅对 5 个官方白名单抽卡域名（443 端口）执行 TLS 旁路抓取；**会话期间系统代理指向本机端口，其余非白名单流量仅做盲 TCP 原样透传（不解密、不认证、不留存）**，关闭代理后立即恢复原网络配置。
4. **凭据零落盘 & 最小隐私暴露**：
   - 授权 URL 仅在用户主动触发拉取时驻留内存，全程强制 HTTPS + 官方域名白名单 + 重定向逐跳重检 + 正则 AST ReDoS 校验；
   - **剪贴板自动识别默认关闭**（需用户主动勾选开启，或手动点击「读取剪贴板」单次识别），且所有提示与日志自动脱敏。
5. **展示层与本地数据防护**：
   - 全仓 `QLabel`、`SafeInfoBar` 与确认对话框强制锁定 `Qt.TextFormat.PlainText`，彻底杜绝恶意导入记录触发 Qt 富文本/HTML 注入；
   - 用户数据目录受 Windows 原生句柄级 `win32security` DACL 权限隔离保护（仅当前用户与 `SYSTEM` 可访问，子目录继承）；
   - 原生 C# 无黑窗启动器 `SilverPalace-Toolkit.exe` 启用 `-P -s` 隔离、清洗注入环境变量并拦截 UNC / `\??\` 路径；
   - CSV 导出全量中和前导空白/零宽/多行公式注入前缀并保证单引号无损往返；分享战报图默认隐藏 UID（含清洗自动掩码昵称）并剥离全部 EXIF / 文本元数据。
6. **软件更新与供应链信任链**：
   - 官方 Release 更新通道强制 HTTPS + GitHub 域名白名单 + 重定向重检 + **RFC 8032 Ed25519 独立离线签名**（`SHA256SUMS.txt.sig`）+ `SHA256SUMS.txt` 校验 + **文件名版本防降级绑定** + 便携 ZIP 炸弹硬上限与零插值环境变量 PowerShell 回滚替换，并支持 Windows 原生 `WinVerifyTrust` Authenticode 签名与发布者钉扎；
   - 源码检出开发模式下的 `git_main` 回退通道调用本机 `git pull --ff-only origin main`，不经过 Release Ed25519 资产签名校验（仅面向开发者源码检出；终端用户请使用签名 Release 安装包/便携包）；
   - GitHub Actions 全部固定 40 位 Commit SHA、禁用 `persist-credentials`、隔离构建与签名 Job、接入 `pip-audit` 依赖漏洞审计，Release 自动签发 Sigstore Build Provenance Attestation。

---

## 安装与运行 / Installation & Usage

### 1. 发行版（Windows x64）
- 前往 [GitHub Releases](https://github.com/Heluowen/SilverPalace-Toolkit/releases) 下载对应版本产物：
- **安装版**：运行 `SilverPalace-Toolkit-v<version>-win64-Setup.exe`，安装目录位于 `Program Files\SilverPalace-Toolkit`，用户数据独立存于 `%LOCALAPPDATA%\SilverPalace-Toolkit`（卸载默认保留数据库）。
- **绿色便携版**：解压 `SilverPalace-Toolkit-v<version>-win64-portable.zip` 后双击 `SilverPalace-Toolkit.exe` 无黑窗启动。
- **完整性与来源校验**：请对照 `SHA256SUMS.txt`（及可选 `SHA256SUMS.txt.sig` / GitHub Attestation）验证产物完整性。

### 2. 源码开发运行（Python 3.11 + `uv`）

```powershell
# 1. 严格按 uv.lock 同步隔离依赖（零 OCR / 零 matplotlib）
uv sync --frozen --all-groups

# 2. 启动桌面客户端（或生成根目录 SilverPalace-Toolkit.exe 后双击启动）
uv run python -m silver_palace
uv run python -m scripts.build_launcher

# 3. 命令行检查/同步 GitHub 更新
uv run python -m silver_palace.updater --check

# 4. 运行质量门禁与全量测试套件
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

## 演进路线图与设计文档 / Roadmap

> 仓库内保留 [PLAN.md](PLAN.md) 与 [fix_list.md](fix_list.md) 作为公开的架构设计与门禁审计记录（不含任何密钥或本机路径）。

- **v1.1.0（当前 · 图鉴百科 & 体力日程 & 全仓深度优化加固版）**：
  - **新增「图鉴百科」页面**：按规范化 `item_id` 与多语别名自动聚合公测全量 20 名角色与 74 把动机（武器）持有状态与重复阶数，支持类型/星级/持有/属性/限定多维筛选、180ms 防抖检索、角色推荐专武一键定位，以及剧情/签到/活动赠送非抽卡持有补录（Database Schema 自动无损升至 `v2`，向下兼容旧版 `v1` 备份恢复自动升级）；
  - **新增「体力日程」页面**：纯本地离线按账号服务器时区精确推算双体力池（活力 240/6min · 闲暇时间 300/24min）当前值与满溢倒计时、夏令时单调兼容的 `04:00` 日/周重置倒计时，以及自动跨期清零的每日/每周清账清单与自定义待办；
  - **公测实机抽卡消耗与抽卡票名称对齐**：单抽折算正式校准为 **160 反应釜晶体/抽**，五池动态对应官方票名 **审视弹（限时剧目）/ 解谜弹（限时独白）/ 演绎弹（常驻与新手池）**，同步升级破幕分析页、设置规则表与攒抽规划器；
  - **全仓深度性能与安全加固**：体力页零 SQLite 轮询与最小化停表、破幕明细页纯内存瞬时筛选、DP 概率计算 NumPy 向量化、备份隔离预迁移防污染、全量 Tooltip 防富文本注入、离线私钥句柄级纯标准库 DACL 保护与回环代理 Fail-Closed 校验。
- **v1.0.8（代理诊断增强 & 浅色主题热修版）**：
  - **浅色模式视觉修复**：补齐基础 `QLabel` 主题配色规则，彻底修复 Windows 系统深色模式下切软件浅色模式时手动补录表单标签白底白字隐形的问题；
  - **代理捕获盲区补全与精准诊断**：除 `/gacha/redirect` 外新增旁路 `/gacha/get_list` 请求头实时 Bearer 凭据（开着历史弹窗翻页/切池也能自动捕获），兼容加速器/UAC 服务拉起的同会话游戏与 CEF 子进程，并在 0 记录时直接给出 6 类精准中文定位结论（TUN 绕过、证书未信任、校验拦截、分页报错等）；
  - **一次性入口页友好引导**：优化缓存/手动链接采集对 `/gacha/redirect` 一次性 ticket 页面的识别，新鲜链接自动拉全页，已失效链接明确中文引导改用一键代理捕获（不再报晦涩 JSON 解析错误）。
- **v1.0.7（代理热修版）**：紧急修复 `v1.0.6` 同用户回环校验因 Windows WTS 隐藏沙箱令牌 SID 而误拦截 UE5 内置浏览器子进程（`EpicWebHelper.exe`）导致开启代理后抽卡历史加载报 `ERR_CONNECTION_CLOSED` 的问题；在保持零 `OpenProcess` 与跨会话/异用户严格隔离的前提下，补充 `WTS_CURRENT_SESSION` 会话过滤、父进程祖先 SID 链核验与 `GetExtendedTcpTable` 端口低 16 位掩码修复。
- **v1.0.6（五维欧气雷达 & 全仓安全深度加固版）**：
  - **五维欧气雷达与战报升级**：将原四维欧气雷达升级为**五维欧气雷达**（`出金效率 / 限定效率 / 提前爆发 / 抗非稳健 / 紫光手气`），引入 50/50 不重置大保底条件 CDF 无偏蒙特卡洛校准，修复分享战报长图限定武器按大保底真实消耗统计，移除 UI 中过时的「预览数据」横幅并补齐公测词典条目；
  - **全仓安全与稳定性深度加固（55 项审计清零）**：
    - 代理定向捕获升级为**纯内存临时 CA（私钥永不落盘、4 小时极短有效、`critical NameConstraints` 限域、停止自动卸载）**与 **Windows 回环同用户 SID 校验（零 `OpenProcess`）**，并加入 HTTP 防走私、有界解压防炸弹与任务上限；
    - 更新器升级为**零插值环境变量 PowerShell 自替换 + 失败自动回滚 `app/`**、**文件名版本号防降级重放绑定**与系统目录 `GetSystemDirectoryW` 防环境变量篡改，CI 隔离构建与离线签名作业；
    - 彻底根治 `SafeInfoBar` 空白弹窗、同秒同物品十连去重吞记录、关闭期 `QThread` 崩溃与大数据量卡顿（破幕明细页 200 行/页分页 + 欧非评估/长图渲染/代理停止全异步化），加固数据库原子事务/分块查询/备份防恶意对象与 CSV 防公式注入无损往返。
- **v1.0.5（国际服全大区适配 & 全量实机图鉴词典版）**：实机验证并全面支持**国际服全大区（亚服 `Asia` / 美服 `NA` / 欧服 `EU` / 港澳台 `HMT`）**与国服双端自动同步——新增 4 个国际服官方白名单域名、多语言卡池与物品类型解析、国服/国际服双启动器目录自动定位与**原有 HTTP 系统代理（Clash/v2rayN）自动链式透传**；同时补齐公测 1.0 全量 **20 名可玩角色头像 + 71 把动机（武器）实机图标**与简中/繁中/英文/日文多语词典（彻底点亮「石中流火之谜」「隐秘齿轮之谜」「菲斯」「法索」「考狄莱」「汀思黎」「摩戈」等全部公测新物品图标，老记录升级即自动生效）。
- **v1.0.4（限定金专项统计版）**：响应玩家社区反馈，新增**限定角色金（限时剧目）与限定武器金（限时独白）专项统计**——在总览页新增双限定金 KPI 卡，在破幕分析页新增限定金真实消耗统计栏与「仅看限定 UP 金」一键筛选，且针对《白银之城》限定池「中途歪常驻五星不重置大保底」机制，将限定 UP 五星的出金序列条、直方图、均抽、最欧/最非与战报长图全部升级为按**大保底真实消耗抽数**展示（并附带 `(距上金 X)` 辅助说明，不再因中途歪常驻而误计偏低）；完整包含 `v1.0.3` 频控退避防护与 `v1.0.2` 新手池留档预警。
- **v1.0.3（频控防护热修版）**：修复多页卡池（尤其限时剧目高抽数）触发官方 `HTTP 429` 限流导致拉取失败的问题——新增 `HTTP 429` / `5xx` / `network_busy` 指数退避重试与 `Retry-After` 解析、命中频控后自动自适应降速、多卡池全局串行队列 + `1.2s` 错峰避让游戏内预取突发，并在界面实时展示每页拉取与重试进度。
- **v1.1.x（后续扩展）**：多目标两步法 3:1 材料合成与混合副本体力估算。
- **v1.2（公测后 2～4 周 · Gate 5）**：遗物当前分与潜力分双评分、双件替换对比、整套配装仓与可选托盘提醒。

## 开源协议 / License

本项目采用 [MIT License](LICENSE) 开源；与《白银之城》官方无隶属关系，所有游戏相关名称与规则归原版权方所有。
