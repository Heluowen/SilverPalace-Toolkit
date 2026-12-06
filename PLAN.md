# 《白银之城》桌面小工具软件 —— 实施计划书（v2.1 冻结版）

> **项目名称**：`SilverPalace-Toolkit`（白银之城侦探手账 / 白银之城破幕分析与养成助手）  
> **标准仓库目录名**：`project_silverpalace/`  
> **Python 包名**：`silver_palace`  
> **目标游戏**：《白银之城》（*Silver Palace*，乐元素 UE5 维多利亚侦探大世界 ARPG，定档 **2026-12-14 全球公测**）  
> **配套执行清单**：`fix_list.md`（合并安全纵深防御与 8 天公测冲刺要求，每项任务仅在代码与对应测试通过后勾选）  
> **文档状态**：**Gate 0 设计冻结（v2.1）**——已将原方案切分为 **v1.0 公测首发 MVP / v1.1 图鉴与养成 / v1.2 遗物与进阶体验** 三个迭代版本，补齐安全红线、数据一致性与统计/算法严谨性修正，可直接启动 Gate 1 编码。

---

## 一、 已冻结核心决策摘要（v2.1）

| 决策维度 | 最终确定方案 | 说明与考量 |
| :--- | :--- | :--- |
| **产品节奏与范围切分** | **三版本演进**：<br>• **v1.0（2026-12-14 前 · 公测首发 MVP）**：破幕抽卡核心闭环 + 单张破幕卷宗战报图 + 6 大基础页面 + Windows 安装/便携包<br>• **v1.1（公测后 1～2 周）**：图鉴百科、多目标 3:1 养成规划、每日体力倒计时与周本清单、培养缺口长图<br>• **v1.2（公测后 2～4 周）**：遗物当前分/潜力分评分与配装仓、配装长图、可选托盘提醒 | 聚焦 8 天冲刺窗口，确保 v1.0 零依赖图鉴/养成/遗物即可独立安装、运行并通过全部安全与质量门禁 |
| **运行环境与轻量技术栈** | **Python 3.11**（独立 `.venv` + `uv.lock` 锁文件，兼容 `>=3.11,<3.14`）<br>**`PySide6` + `PySide6-Fluent-Widgets` + 原生 `QPainter` 图表** | **不使用 OCR，不使用 `matplotlib`**；以原生 `QPainter` 实现饼图、柱状图与四维雷达图，消除主题切换闪烁与中文字体乱码，极致压缩体积与冷启动耗时 |
| **视觉与命名规范** | **项目名：`SilverPalace-Toolkit`（白银之城侦探手账）**<br>**视觉风格：维多利亚雾都银金美学** | 深色模式（默认）：雾都曜石蓝灰（`#0D1017`）+ 锻银（`#CBD5E1`）+ 黄铜金（`#D4AF37`）+ 绯红蔷薇（`#E11D48`）；浅色模式：羊皮纸象牙白（`#F6F4EF`）；全局缩放采用启动前 `QT_SCALE_FACTOR` |
| **破幕采集策略（代码就绪、默认关闭、文件兜底）** | 1. **v1.0 默认启用**：手动补录、`SPGF v1` JSON（参考 UIGF v4）、UTF-8-BOM CSV、一键演示数据<br>2. **v1.0 骨架就绪（Feature Flag 默认关闭）**：本地缓存提取 + `httpx` 限流分页采集器，通过 `MockTransport` 端到端测试；12/14 实测合规后通过配置激活<br>3. **v1.0 明确不实现内存读取**：不暴露 UI 入口、不申请进程句柄（无 `OpenProcess`），避免触发 UE5 反作弊 | 授权 URL 仅用户显式点击使用，凭据仅驻留内存、严禁落盘或经第三方转发；文档同步补充本地临时只读抓包 / 剪贴板粘贴 URL 的备选采集引导 |
| **本地持久化与安全基线** | **SQLite（`WAL` + `RLock` + `PRAGMA user_version` 版本迁移 + 官方在线热备份 API）+ Win32 DACL 防护** | 统一 UTC ISO-8601 时间存储与服务器时区隔离、表级 `UNIQUE(account_id, record_hash)` 消除跨账号碰撞、四级同秒十连定序、社区 `.zip` 白名单与防炸弹原子替换、分享图默认隐藏 UID 并清除元数据 |
| **开源协议与打包分发** | **MIT License** + 原生 C# `launch.exe`（`-P -s` 与 UNC 拦截）+ PyInstaller（`upx=False`）+ Inno Setup 6（卸载默认保留用户库）+ `SHA256SUMS.txt` | 社区可通过 PR 或校验后的 `.zip` 数据包热更新静态游戏数据，零修改 Python 源码 |

---

## 二、 参考基线继承与关键跃迁

延续同类开源桌面工具（*StellaSora-Gacha-Analyzer v1.1.0*）的本地离线架构、安全隔离与 Fluent 体验，并针对《白银之城》特点与安全纵深要求完成以下关键演进：

| 功能与工程维度 | 参考基线（StellaSora v1.1.0） | 本项目（SilverPalace-Toolkit v2.1） |
| :--- | :--- | :--- |
| **依赖体积与图表引擎** | RapidOCR ONNX + `matplotlib` | **零 OCR、零 `matplotlib`**；纯 PySide6 原生 `QPainter` 图表 + `uv.lock` 锁文件，体积极致精简 |
| **采集安全边界** | 视觉 OCR + 实验性只读内存解析 | **代码就绪、默认关闭、文件兜底**：缓存/HTTP 通道带强制 HTTPS、域名白名单与重定向重检；**v1.0 绝不触碰游戏进程内存** |
| **数据模型严谨性** | 单列 `record_hash` 唯一、本地时间字符串 | **UTC ISO-8601 + 服务器时区列**、表级 `UNIQUE(account_id, record_hash)`、规范化 `item_id`、四级定序、`PRAGMA user_version` 版本迁移、操作日志原子撤销 |
| **卡池与欧非算法** | 160/120 双轨保底、基础蒙特卡洛 | 原生适配 **剧目（50/80/100）+ 独白（80/80）** 五池状态机；修正不歪池权重退化与尾段抽数偏差；**确定性固定种子**保障 100% 可复现 |
| **演进规划（v1.1 / v1.2）** | 仅抽卡分析 | 清晰规划至 v1.1（图鉴持有联动 + 两步法 3:1 合成与混合副本体力 + 体力周本清单）与 v1.2（遗物当前分/潜力分评分与配装仓） |
| **社区包与隐私防护** | 图标覆盖、隐藏 UID 开关 | 严格白名单 + 防 ZIP 炸弹/大图炸弹 + 原子替换；分享图 **默认隐藏 UID** 且剥离图片元数据；CSV 全量中和 `= + - @ \t \r` |

---

## 三、 总体系统分层架构与依赖清单

### 1. v1.0 独立闭环架构与 v1.1/v1.2 演进边界

```mermaid
flowchart TD
    subgraph UI_V1["表现层 v1.0（6 大独立页面，零依赖 v1.1/v1.2）"]
        Nav["FluentWindow 侧边栏导航"]
        Dash["总览手账\n破幕KPI / 五池保底进度 / 账号切换"]
        GachaAna["破幕分析\n五卡池 / 头像墙 / 出金条 / QPainter图表 / 抽数规划器"]
        Luck["欧非档案\n固定种子蒙特卡洛 / QPainter四维雷达 / 卷宗长图"]
        Col["记录同步\nSPGF与CSV导入导出 / 手动补录 / 演示数据 / 预留缓存与HTTP"]
        Hist["破幕明细\n筛选 / 多选批量修正 / 重算期数 / 事务化一步撤销"]
        Conf["设置与数据\n多账号 / 规则校验 / 社区包白名单导入 / 热备份与恢复"]
    end

    subgraph UI_FUTURE["演进表现层（v1.1 / v1.2 独立扩展，不阻断 v1.0）"]
        Wiki["v1.1 图鉴百科\n规范化item_id持有联动 / 活动赠送补录"]
        Plan["v1.1 培养规划与日程\n两步法3:1合成 / 混合副本体力 / 体力倒计时与周本"]
        Relic["v1.2 遗物评分\n当前分与潜力分 / 双件对比 / 配装仓"]
    end

    subgraph Core_V1["核心业务层 v1.0（纯 Python，与 UI 严格解耦）"]
        BaseCol["BaseCollector 插件抽象层"]
        FileIO["FileIOAdapter\nSPGF v1(UIGF风格) / UTF-8-BOM CSV防注入"]
        CacheExt["CacheUrlExtractor (默认关闭)\n防锁只读拷贝 + 明文URL提取"]
        HttpCol["HttpGachaCollector (默认关闭)\nHTTPS白名单 / 重定向重检 / 限流早停"]
        Dedup["多账号去重 + 四级定序引擎"]
        Stats["五卡池状态机与抽数规划引擎"]
        LuckEng["LuckEngine\n固定种子蒙特卡洛 + 尾段修正 + 权重重分配"]
        GachaCard["GachaDossierRenderer\n2x超采样卷宗长图(默认隐藏UID/清元数据)"]
    end

    subgraph Core_FUTURE["演进业务层（v1.1 / v1.2）"]
        CultCore["v1.1 Compendium / Planner / InventoryCraftSolver / StaminaRoutine"]
        RelicCore["v1.2 RelicScorerEngine + Build/RelicCardRenderer"]
    end

    subgraph Data["本地数据与安全外置配置层"]
        DB[("SQLite 本地库\nWAL + RLock + user_version迁移 + 官方在线备份API")]
        CfgV1["v1.0 配置集（带可信元数据）\nrules.json / banners.json / items.json / api_profile.json(默认关)"]
        CfgFuture["v1.1 / v1.2 配置集\ncharacters / motives / materials / growth_curves / stamina / relic_rules"]
        Icons["图标注册表\nPillow像素上限防护 + 缺失占位降级"]
    end

    Nav --> Dash & GachaAna & Luck & Col & Hist & Conf
    Col --> BaseCol
    BaseCol --> FileIO & CacheExt & HttpCol
    CacheExt --> HttpCol
    FileIO & HttpCol --> Dedup --> DB
    CfgV1 --> CacheExt & HttpCol & Stats & LuckEng
    DB --> Stats & LuckEng & Hist
    Stats --> Dash & GachaAna
    LuckEng --> Luck & GachaCard
    Icons --> GachaAna & GachaCard
    UI_FUTURE -.-> Core_FUTURE -.-> DB
    CfgFuture -.-> Core_FUTURE
```

### 2. 核心依赖清单（`pyproject.toml` + `uv.lock`，零 OCR、零 `matplotlib`）

| 类别 | 依赖包 | 核心职责与兼容核查要求（`P2-UI-02`） |
| :--- | :--- | :--- |
| **核心运行** | `pydantic>=2.6,<3.0`, `numpy>=1.26,<3.0`, `Pillow>=11.0,<14.0`, `httpx>=0.27,<1.0`, `pywin32>=306`（Windows） | 严格配置与交叉引用校验、向量化固定种子蒙特卡洛、2x 超采样长图渲染、HTTPS 白名单采集与 Mock 测试、Win32 DACL 安全保护（开发初始化时优先核查 Python 3.11 Windows 预编译 wheel 并锁定至 `uv.lock`） |
| **桌面 UI** | `PySide6>=6.7,<6.10`, `PySide6-Fluent-Widgets>=1.6,<2.0` | 原生 Win11 Fluent 窗口、控件、深浅色主题与原生 `QPainter` 高清矢量图表（饼图 / 柱状图 / 四维雷达图） |
| **开发与打包** | `pytest>=8.0`, `pytest-cov>=5.0`, `pytest-qt>=4.4`, `ruff>=0.6`, `mypy>=1.11`, `pyinstaller>=6.10` | 单元测试、无头 UI 冒烟测试、严格类型检查（`mypy --strict`）、`upx=False` Windows 打包 |

---

## 四、 外置配置体系、可信元数据与安全白名单（`configs/`）

### 1. 统一配置可信元数据规范（`P0-05`）

所有静态游戏数据 JSON 顶部必须包含轻量化元数据头（`content_hash` 由 `scripts/import_wiki_pack.py` 自动计算写入，不要求人工手填）：

```json
{
  "schema_version": "1.0",
  "data_status": "preview",
  "source": "2026-12-05 公测前瞻特别节目",
  "verified_at": null,
  "content_hash": "sha256:auto-generated-by-pack-script"
}
```

- **UI 强制提示规则**：凡 `data_status == "preview"` 的配置，界面必须在顶部或卡片角落明确展示「预览/待验证」标识；严禁仅因社区数据包导入成功就自动提升为 `verified`。
- **交叉引用校验（`P2-SEC-01`）**：加载 `ConfigBundle` 时通过 Pydantic v2 不仅校验单文件字段、数值域与概率和，还执行跨文件引用检查（`banners.json` 中的 UP 项必须存在于 `items.json`；v1.1 起校验角色绑定材料与图标 ID），缺图标时自动优雅降级为内置矢量占位图。

### 2. v1.0 破幕规则配置（`configs/rules.json`）

统计引擎与 `rules.json` **100% 解耦（`P1-GC-01`）**，不在代码中硬编码任何池子保底数或概率；加载时校验概率区间 $[0,1]$、各星级概率和为 `1.0`、硬保底正整数、软保底起始抽数小于硬保底等数学合法性：

- **`limited_drama`（限时剧目）**：`hard_pity = 100`、`hard_pity_carries_over = true`、`hard_pity_resets_on = "rate_up_5star"`、`rate_up_share_5star = 1.0`（开服按实机概率公告校准，支持 `null`、`0.0`、`1.0` 及任意 $(0,1)$ 中间概率）；
- **`limited_monologue`（限时独白）**：`hard_pity = 80`、`hard_pity_carries_over = true`、`hard_pity_resets_on = "rate_up_5star"`、`rate_up_share_5star = 1.0`；
- **`standard_drama`（基础剧目）**：`hard_pity = 80`、`hard_pity_carries_over = true`、`hard_pity_resets_on = "any_5star"`、`rate_up_share_5star = null`；
- **`standard_monologue`（固定独白）**：`hard_pity = 80`、`hard_pity_carries_over = true`、`hard_pity_resets_on = "any_5star"`、`rate_up_share_5star = null`；
- **`debut_drama`（首演剧目 / 新手池）**：`hard_pity = 50`、`max_pulls = 50`、`hard_pity_carries_over = false`、`hard_pity_resets_on = "any_5star"`、`rate_up_share_5star = null`；
- **货币配置**：`currency_name = "反应釜晶体"`、`per_pull = 160`（`preview` 占位，12/14 校准）；全部卡池预留 `soft_pity_start` 与 `soft_pity_step` 软保底线性递增参数。

### 3. 预留采集配置（`configs/api_profile.json`）

- 默认 `enabled: false`（`P0-02`）；包含 `allowed_hosts`（官方域名白名单，强制 HTTPS）、`cache_discovery`（日志与 WebView 缓存只读路径模板）、`url_extraction`（正则与脱敏键名）、`pagination`（`page`/`end_id` 模式、单页上限、最大分页数、最大记录数、限流间隔）与 `response_mapping`。
- **v1.0 不创建可执行 `memory_profile.json` 或任何内存读取代码**，仅在架构附录留存无执行能力的接口说明。

### 4. 社区 `.zip` 数据包安全白名单与防炸弹规范（`P0-03`）

用户通过设置页导入社区更新包时，强制执行 6 层纵深防御：
1. **严格目录/文件白名单**：仅允许覆盖 `rules.json`、`banners.json`、`items.json`（及 v1.1/v1.2 的 `characters.json`、`motives.json`、`materials.json`、`growth_curves.json`、`relic_rules.json`、`stamina_routines.json`）与 `icons/*.png|webp`；**明确拒绝** `api_profile.json`、`memory_profile.json`、任何 `.py/.exe/.dll/.ps1/.bat/.db` 文件、用户配置或本地路径文件。
2. **路径规范化与穿越拦截**：拒绝绝对路径、`..` 路径穿越、UNC 路径、符号链接、重复路径以及 Windows 大小写折叠后冲突的路径，确保每个条目规范化后的最终路径严格落在临时白名单根目录内。
3. **流式防 ZIP 炸弹校验**：限制压缩包大小 $\le 16\text{ MB}$，并在流式解压读取中实时累计校验：条目总数上限（如 $\le 2,000$）、单文件解压上限（如 $\le 4\text{ MB}$）、总解压上限（如 $\le 64\text{ MB}$）、目录深度上限（$\le 4$）与压缩比阈值（$\le 50:1$），超限即中止并清理，绝不 OOM。
4. **防大图解压炸弹**：Pillow 打开任何外部图标前强制收敛 `Image.MAX_IMAGE_PIXELS`（如 `4_000_000`）与单图宽高上限（如 `2048x2048`）。
5. **Schema 校验 + 临时目录原子替换**：全部文件先解压到隔离临时目录并完成 Pydantic Schema 与交叉引用校验，100% 通过后原子替换目标覆盖目录；任何环节失败直接清理临时目录，原配置完好无损。
6. **高敏采集配置独立更新红线**：未来若确需热更 `api_profile.json`，禁止走普通社区 `.zip` 通道，必须走独立可信流程（HTTPS + 官方域名白名单 + 展示明文 diff + 用户显式二次确认）。

---

## 五、 本地 SQLite 数据库架构、版本迁移与定序设计

### 1. Schema 版本化迁移与并发安全（`P1-DB-01` & `P1-DB-06`）

- 通过 `PRAGMA user_version` 驱动 `migrations/` 下的前向 SQL 迁移脚本（v1.0 初始化 `user_version = 1`；v1.1 升级至 `2`；v1.2 升级至 `3`）。
- **迁移前自动热备份**：检测到 `current_version < TARGET_VERSION` 时，先调用 SQLite 官方在线备份 API（`sqlite3.Connection.backup()`）生成带时间戳的备份副本，再在单事务内执行前向迁移；失败自动回滚并保留原库与脱敏错误日志。
- **未来版本拒绝保护**：若检测到 `current_version > TARGET_VERSION`（用户用旧版软件打开了新版数据库），安全拒绝写入并弹窗提示升级软件，严禁强行降级或破坏表结构。
- **并发边界**：所有写操作统一经由 `Database` 类的 `RLock` + `with self._transaction()` 入口执行，禁止 UI 或后台 `QThread` 直接操作连接；强制开启 `PRAGMA foreign_keys = ON` 与 `PRAGMA journal_mode = WAL`。

### 2. 多区服时间与四级同秒十连定序标准（`P1-DB-03`）

- **全库统一时间标准**：所有时间戳字段统一存储为 **UTC ISO-8601 字符串（带 `Z` 后缀，格式 `YYYY-MM-DDTHH:MM:SSZ`）**。
- **服务器时区与本机时区彻底隔离**：`accounts` 表显式记录 `server_timezone`（例如国服固定偏移 `Etc/GMT-8`，或按区服配置的对应 IANA 时区，明确区分是否启用夏令时）；所有 UI 时间展示、卡池起止比对以及 v1.1 的日/周重置计算均**仅基于账号的 `server_timezone`**，不受玩家操作系统本地时区影响。
- **同秒十连四级确定性定序**：
  1. **接口显式顺序字段**（`source_order` / 接口内建序列号）；
  2. **官方唯一记录 ID**（`remote_id`：若为纯数字字符串则严格按整数数值比较，彻底杜绝 `"100" < "99"` 的字典序 bug）；
  3. **同秒/同批原始序号**（`seq_in_batch`）；
  4. **批次兜底序**（导入批次 `source_batch_id` + 原始行号 `source_row_index`）。
  分页拉取拼接时严格保持接口原始顺序，确保分页大小（如每页 5 条）切分同秒十连时保底计数 100% 准确。

### 3. v1.0 核心表结构（`user_version = 1`）

```sql
-- 1. 多账号表（强隔离，携带明确的服务器时区）
CREATE TABLE accounts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    uid             TEXT NOT NULL,
    nickname        TEXT NOT NULL DEFAULT '白银侦探',
    region          TEXT NOT NULL DEFAULT 'cn' CHECK(region IN ('cn', 'global')),
    server_timezone TEXT NOT NULL DEFAULT 'Etc/GMT-8',
    created_at      TEXT NOT NULL,                       -- UTC ISO-8601 (Z)
    UNIQUE(uid, region)
);

-- 2. 破幕（抽卡）明细表（修复跨账号 record_hash 碰撞 + 规范化 item_id + 来源追踪 + 手工覆盖保护）
CREATE TABLE gacha_records (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id         INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    remote_id          TEXT,                             -- 官方唯一记录ID
    pool_type          TEXT NOT NULL CHECK(pool_type IN (
                           'limited_drama', 'limited_monologue',
                           'standard_drama', 'standard_monologue', 'debut_drama'
                       )),
    banner_id          TEXT,
    item_id            TEXT,                             -- 内部规范化物品ID（跨语言与图鉴联动主键，未匹配时为 NULL）
    raw_item_id        TEXT,                             -- 来源原始物品ID（如有）
    item_name          TEXT NOT NULL,                    -- 来源原始名称快照
    item_type          TEXT NOT NULL CHECK(item_type IN ('character', 'motive', 'unknown')),
    rarity             INTEGER NOT NULL CHECK(rarity IN (3, 4, 5)),
    is_rate_up         INTEGER CHECK(is_rate_up IN (0, 1)),
    is_manual_override INTEGER NOT NULL DEFAULT 0 CHECK(is_manual_override IN (0, 1)), -- 保护手工修正不被自动重算覆盖
    pulled_at          TEXT NOT NULL,                    -- UTC ISO-8601 (YYYY-MM-DDTHH:MM:SSZ)
    source_order       INTEGER,                          -- 定序级别1：接口显式顺序
    seq_in_batch       INTEGER NOT NULL DEFAULT 0 CHECK(seq_in_batch >= 0), -- 定序级别3：同秒内序号
    source_batch_id    TEXT NOT NULL DEFAULT '',         -- 定序级别4 & 溯源：采集/导入批次ID
    source_row_index   INTEGER NOT NULL DEFAULT 0 CHECK(source_row_index >= 0),
    mapping_version    TEXT NOT NULL DEFAULT '1.0',      -- 词典映射版本号
    hash_version       INTEGER NOT NULL DEFAULT 1,       -- 去重指纹算法版本号
    record_hash        TEXT NOT NULL,                    -- 确定性 SHA256 指纹
    source             TEXT NOT NULL DEFAULT 'import' CHECK(source IN (
                           'http_cache', 'http_manual_url', 'import', 'manual', 'demo'
                       )),
    raw_payload        TEXT,                             -- 脱敏单条精简JSON（绝不含鉴权参数）
    created_at         TEXT NOT NULL,                    -- UTC ISO-8601 (Z)
    UNIQUE(account_id, record_hash)                      -- P1-DB-02：表级账号内唯一，消除跨账号碰撞
);
CREATE UNIQUE INDEX idx_records_acct_remote
    ON gacha_records(account_id, remote_id) WHERE remote_id IS NOT NULL;
CREATE INDEX idx_records_acct_pool_time
    ON gacha_records(account_id, pool_type, pulled_at, seq_in_batch);
CREATE INDEX idx_records_acct_item_id
    ON gacha_records(account_id, item_id) WHERE item_id IS NOT NULL;

-- 3. 历史编辑操作日志 / 撤销快照表（P1-DB-05：支撑批量修改与删除的事务化原子一步撤销）
CREATE TABLE record_edit_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id     INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    operation_type TEXT NOT NULL CHECK(operation_type IN ('update', 'delete', 'insert', 'recalc')),
    affected_count INTEGER NOT NULL CHECK(affected_count >= 0),
    before_json    TEXT NOT NULL,                        -- 变更前完整行快照数组
    after_json     TEXT NOT NULL,                        -- 变更后行ID/快照数组
    undone         INTEGER NOT NULL DEFAULT 0 CHECK(undone IN (0, 1)),
    created_at     TEXT NOT NULL                         -- UTC ISO-8601 (Z)
);
CREATE INDEX idx_edit_hist_acct_time ON record_edit_history(account_id, created_at DESC);

-- 4. 欧非评估历史快照表（记录随机种子、规则哈希与算法版本以便复现）
CREATE TABLE luck_snapshots (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id        INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    total_pulls       INTEGER NOT NULL CHECK(total_pulls >= 0),
    composite_score   REAL NOT NULL,
    grade             TEXT NOT NULL,
    title             TEXT NOT NULL,
    seed_used         INTEGER NOT NULL,
    rules_hash        TEXT NOT NULL,
    algorithm_version TEXT NOT NULL,
    snapshot_json     TEXT NOT NULL,
    created_at        TEXT NOT NULL                      -- UTC ISO-8601 (Z)
);
CREATE INDEX idx_snapshots_acct_time ON luck_snapshots(account_id, created_at);

-- 5. 应用全局设置表
CREATE TABLE app_settings (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL                            -- UTC ISO-8601 (Z)
);
```

- **指纹算法规范（`P1-DB-02`）**：`hash_version = 1` 采用字段长度前缀或不可见 `\x1f` 单元分隔符拼接 `(uid, region, pool_type, pulled_at_utc, seq_in_batch, item_name_raw, rarity)`（空值统一编码为 `\x00`）后计算 SHA256，既保证账号隔离又彻底杜绝字段拼接歧义。
- **v1.1 / v1.2 数据库平滑迁移规划**：
  - `user_version = 2`（v1.1）：通过迁移脚本新增 `account_roster_overrides`、`cultivation_plans`、`material_inventory`、`stamina_state`、`routine_tasks`；
  - `user_version = 3`（v1.2）：通过迁移脚本新增 `relic_items`；所有时间戳沿用 UTC ISO-8601 与账号 `server_timezone`。

### 4. `SPGF v1` 开放互通格式与 CSV 导出安全（`P2-UI-05` & `P2-SEC-04`）

- **`SPGF v1` JSON（参考 UIGF v4 结构）**：
  - 顶层 `info` 包含：`spgf_version`（`"1.0"`）、`export_app`（`"SilverPalace-Toolkit"`）、`export_app_version`、`export_timestamp`（UTC Unix 秒或 ISO-8601）；
  - 顶层 `accounts` 数组支持单文件导出/导入多账号，每个账号块携带 `uid`、`region`、`region_time_zone`、`nickname` 与 `list`（保留 `remote_id`、`item_id`、`raw_item_id`、`item_name`、`pulled_at`、`seq_in_batch`、`pool_type`、`rarity`、`is_rate_up`、`is_manual_override` 及未知扩展字段透传容错）。
- **CSV 导出防公式注入**：UTF-8 with BOM 编码，所有单元格若以 `=`、`+`、`-`、`@`、`\t`（制表符）、`\r`（回车符）开头，强制前缀单引号 `'` 中和，确保 Excel / WPS 打开零公式执行风险。

---

## 六、 核心业务模块设计（明确区分 v1.0 与演进版本）

### 模块 1：破幕采集、去重与网络硬边界（v1.0）

1. **v1.0 默认启用通道**：
   - **`FileIOAdapter`**：`SPGF v1` JSON 与 UTF-8-BOM CSV 往返无损导入导出；
   - **手动补录 & 一键演示数据**：开服前与纯离线环境 100% 闭环。
2. **v1.0 骨架就绪但默认关闭通道（`api_profile.json` `enabled: false`）**：
   - **`CacheUrlExtractor`**：防文件锁只读临时拷贝至隔离目录 → 二进制切片反向提取最新明文链接 → 读取结束立即删除临时副本；
   - **`HttpGachaCollector`（`P2-SEC-03` 硬边界）**：
     - 强制 `https://` 与 `allowed_hosts` 域名白名单；**关闭自动盲跟跳转，每次重定向（301/302/307/308）重新校验目标的 `scheme`、`host` 与 `port`**，拒绝任何跳出白名单的请求；
     - 硬性上限：连接超时 `5s` / 读取超时 `10s` / 单次任务总超时 `120s` / 单响应体最大 `4 MB` / 最大分页数 `500` / 单次最大拉取记录数 `50,000`；仅对 429/5xx/超时执行有限次（最多 3 次）指数退避重试；
     - 响应须先经 Pydantic 结构校验通过后再统一写入数据库事务，失败零半截入库；所有日志与异常自动脱敏 `authkey`/`token`/`ticket` 与 UID。
   - 完整通过 `httpx.MockTransport` 端到端测试（含多页拉取、同秒十连跨页切分、增量早停、非 HTTPS 拦截、恶意重定向拦截、超大响应拦截、分页上限与过期凭据提示）。
3. **v1.0 明确不实现的通道**：不编写 `memory_collector.py` 可执行实现、不引入 `OpenProcess`、不在 UI 暴露内存读取入口；文档附「本地临时只读抓包 / 剪贴板粘贴 URL」备选采集操作指引。

### 模块 2：五卡池保底状态机与固定种子欧非引擎（v1.0）

1. **五卡池统计与状态机（`gacha/stats.py`，`P1-GC-01` & `P1-GC-02`）**：
   - 严格依据 `rules.json` 驱动五池保底计数，清晰区分 `any_5star` 与 `rate_up_5star` 重置条件，以及新手池 `max_pulls = 50` 且不继承规则；
   - 当账号记录存在断层或非零起点标记时，明确提示「基于已知记录计数」，不把缺失历史静默当作 0 抽；
   - **历史明细与期数重算（`P1-DB-05`）**：支持按更新后的 `banners.json` 一键幂等重算 `banner_id` 与 `is_rate_up`，并严格跳过 `is_manual_override = 1` 的用户手工修正项；批量编辑/删除写入 `record_edit_history` 支撑事务化原子一步撤销；
   - **离线反应釜晶体规划器**：基于现有晶体/票券 + 真实已垫保底计算距目标限定角色/动机卡的抽数缺口与出货概率。
2. **确定性蒙特卡洛欧非引擎（`gacha/luck_engine.py`，`P1-GC-03` & `P1-GC-04`）**：
   - **固定随机种子**：由 `SHA256(account_id | total_pulls | rules_hash | algorithm_version)` 派生 `np.random.Generator(PCG64(seed))`，确保同数据同规则下重复刷新 100% 复现；返回对象携带 `simulations`、`seed_used`、`rules_hash`、`algorithm_version`；
   - **完整纳入尾段已垫抽数**：将当前未出金的尾段已垫抽数 $r$ 完整计入总抽数 $N$ 参与模拟（而非仅统计已出金间隔），彻底消除“99 抽未出金却拿高分”的幸存者偏差；
   - **退化权重重分配与共线性调优**：
     - 当 `rate_up_share_5star` 为 `null` **或等于 `1.0`**（不歪池）时，自动将定向不歪 $U_{\text{up}}$ 权重按比例重分配至有效维度，杜绝常数偏移与除零异常；
     - 调优基础权重为：**出金效率 $U_{\text{gold}}$（50%）+ 定向命中 $U_{\text{up}}$（30%）+ 提前爆发/避硬顶 $U_{\text{pity}}$（10%，侧重早出惊喜与吃满硬保底惩罚，降低与均抽的共线性重复计分）+ 紫光手气 $U_{\text{4star}}$（10%）**（不歪/常驻池自动重归一为 `71.4% / 14.3% / 14.3%`）；
   - **小样本平滑与免责提示**：先验 $N_0 = 60$ 贝叶斯收缩至 `50.0`，当 $N < 50$ 时展示「样本不足（仅供参考）」标签，明确标注为娱乐统计评分而非抽卡运气预测；
   - **维多利亚侦探六档称号**：`EX 银都首席神探`（95~100）、`S 名门金徽大侦探`（80~94.9）、`A 敏锐破幕特派员`（60~79.9）、`B 稳健巡夜调查官`（40~59.9）、`C 雾都苦行见习生`（20~39.9）、`D 百抽保底守夜人`（0~19.9）；
   - **性能与测试分层**：实机模拟支持平直概率与软保底线性递增曲线（目标 `< 0.2s / 50,000 次`）；CI 使用 1,000～2,000 组固定种子快检均值（约 `50.0`）与单调性；10,000+ 组重型分布回归放独立手动脚本（`P3-02`）。

### 模块 3：破幕侦探卷宗分享长图（v1.0 唯一分享图，`P2-SEC-04`）

- **`sharing/gacha_card.py`**：纯 Pillow + `RENDER_SCALE = 2` 超采样抗锯齿，渲染 `1080px` 宽的维多利亚暗夜银金 Bento 战报长图（血统评级徽章、四维雷达图、五池摘要、五星头像持有墙与近期出金时间线）。
- **隐私与稳健性硬标准**：
  - **默认隐藏 UID**（界面开关默认勾选隐藏，显示 UID 须由用户主动取消勾选）；隐藏模式下像素画面、导出文件名与文件元数据均零 UID 泄露；
  - 保存 PNG 时显式剥离所有 EXIF / `PngInfo` 文本元数据，不写入本地路径与系统用户名；
  - 内置多级中文字体回退链（微软雅黑 / 思源黑体 / 宋体兜底）、长角色名自动省略/换行与画布像素上限保护；支持实时预览与一键写入 Windows 剪贴板。

### 模块 4：图鉴、两步法养成合成与体力日程（v1.1 演进规范，`P1-CV-01`）

> 明确归属 **v1.1（Gate 4）**，v1.0 不实现、不加载、不阻断发布。

1. **规范化 `item_id` 持有联动（`P1-DB-04`）**：图鉴聚合破幕记录与 `account_roster_overrides`（签到/活动白送如馨西亚二世）统一使用 `item_id`，不受改译名或国际服英文记录影响。
2. **严格两步法 3:1 多阶合成与混合副本体力估算（`P1-CV-01`）**：
   - **第 1 步（自底向上逐阶抵扣，禁止高阶回填低阶）**：按 $t = 1, \dots, k$ 先以本阶库存 $I_t$ 抵扣直接需求 $D_t$，本阶结余 $S_t = \max(0, I_t - D_t)$ 按合成比 $r$（默认 3）向上折算 $C_{t+1} = \lfloor S_t / r \rfloor$ 补齐高阶缺口，产出每阶真实的「总需求 / 背包库存 / 可合成补齐 / 最终净缺口 $G_t$」。高阶结余绝不向下抵扣低阶（如 0 T1 + 5 T2 面对 10 T1 需求仍精确报告缺 10 T1）。
   - **第 2 步（混合掉落副本体力估算）**：仅将剩余净缺口 $G_t$ 折算为 T1 当量，除以副本单次综合等效产出 $E_{\text{eq}} = \sum_{t=1}^{k} r^{t-1} \cdot E[\text{drop}_t]$，并与低阶直接瓶颈所需次数取最大值（`max`），避免因高阶不可拆解导致低估刷本次数。
   - **瀑布式优先级视图**：多目标规划按 `priority` 顺序依次分配有限库存，直观呈现当前资源足够先拉满哪位角色。
3. **每日体力倒计时与周本/日常清单**：严格按账号 `server_timezone` 与配置重置时间自动跨日/跨周重置，产出培养缺口分享长图（默认隐藏 UID）。

### 模块 5：遗物当前分/潜力分评分与配装仓（v1.2 演进规范，`P1-CV-02`）

> 明确归属 **v1.2（Gate 5）**，v1.0/v1.1 不包含。

- **双评分机制**：同时输出 **当前分** 与 **预期满级分 / 浮动区间**（依据当前强化等级与剩余副词条强化次数模拟期望），避免将 +0 极品双暴胚子按成品阈值误判为低分；
- **数值与主词条严谨性**：严格区分固定值与百分比词条；对暴击率等存在上限的属性提供溢出提示；主词条错误明确标红警示，不以副词条高分掩盖；支持查看与微调角色默认词条权重；提供双件遗物对比、整套配装仓及配装分享长图。

---

## 七、 PySide6 + Fluent Widgets 桌面端蓝图（v1.0 聚焦 6 大页面）

### 1. 视觉与 DPI 缩放规范（`P2-UI-01` & `P2-UI-03`）

- **维多利亚银金双主题**：深色（雾都曜石 `#0D1017` + 表面 `#151B26` + 黄铜金 `#D4AF37` + 锻银 `#CBD5E1` + 绯红蔷薇 `#E11D48`）与浅色（羊皮纸 `#F6F4EF` + 卡片 `#FFFFFF` + 古铜金 `#9A7418` + 钢银 `#475569` + 玫瑰红 `#BE123C`）。
- **全原生 `QPainter` 矢量图表**：自绘高 DPI 抗锯齿环形饼图、出金分布柱状图、四维欧气雷达图与彩色出金间隔条，随主题即时重绘零闪烁，完全移除 `matplotlib`。
- **统一 DPI 缩放策略**：在 `app.py` 构造 `QApplication` 之前统一通过 `QT_SCALE_FACTOR` 应用用户选定的全局缩放档位（`75% / 100% / 125% / 150% / 175% / 200%`）；设置页修改档位后保存配置并弹窗提示重启生效，彻底避免与系统 DPI 及 Fluent Widgets 固定像素叠加导致的错位或截断。

### 2. v1.0 六大基础功能页面（无 v1.1/v1.2 依赖）

1. **`总览手账（DashboardInterface）`**：4 枚破幕 KPI 卡片 + 五大卡池核心保底进度条 + 快速账号切换 + `preview` 数据状态徽标 + 「前往同步 / 一键导入演示数据」快捷入口。
2. **`破幕分析（GachaAnalyticsInterface）`**：五大卡池 `Pivot` 切换 + 五星头像持有墙 + 彩色出金间隔序列条 + 原生 `QPainter` 饼图/柱状图 + 可折叠离线反应釜晶体抽数规划器。
3. **`欧非档案（LuckReportInterface）`**：侦探血统认证大卡片（含小样本提示与算法版本/种子透明标注）+ 原生 `QPainter` 四维雷达图 + 高光/扎心诊断 + 破幕卷宗长图实时预览、**默认隐藏 UID 开关**、一键复制剪贴板与保存 PNG。
4. **`记录同步（CollectorInterface）`**：
   - 主推荐区：**`SPGF v1` JSON / CSV 导入导出**、**手动补录快捷入口** 与 **一键载入演示数据**；
   - 预留区：**缓存自动提取 & 手动粘贴 URL 拉取卡片**（在 `api_profile.json` 默认关闭态下清晰提示「待 12/14 公测实机验证后通过配置启用」，并提供本地临时抓包/剪贴板粘贴指南链接；激活后支持异步拉取进度、脱敏显示与增量早停）。
   - *(v1.0 不存在任何内存读取卡片或按钮)*。
5. **`破幕明细（HistoryInterface）`**：多条件筛选（卡池/星级/来源/未匹配 `unknown`）、复选框多选批量修正、双击单条编辑（词典自动补全并标记 `is_manual_override`）、手动新增、**一键重算卡池期数** 与 **原子一步撤销**。
6. **`设置与数据（SettingsInterface）`**：多账号（含区服与 `server_timezone` 管理）、深浅色主题与 `QT_SCALE_FACTOR` 缩放档位、卡池规则可视化只读/覆盖编辑器、**社区 `.zip` 静态数据包安全白名单导入**、SQLite 在线热备份（保留最近 `N` 份）与带完整性校验的安全恢复、安全隐私与免责声明。

> *v1.1 / v1.2 演进页面预留路由*：待 Gate 4 / Gate 5 分别挂载「图鉴百科」「培养规划与日程」「遗物评分」，v1.0 侧边栏保持 6 页极简清爽。

---

## 八、 标准开源工程目录结构（`project_silverpalace/`）

> 注：本地工作区若沿用早期文件夹名，可按需重命名为标准目录名 `project_silverpalace/`；仓库内脚本、文档与 CI 统一采用 `project_silverpalace` 且严禁出现开发机本地绝对路径（`P0-04`）。

```text
project_silverpalace/
├─ PLAN.md                             # 本实施计划书（v2.1 冻结版）
├─ fix_list.md                         # v2.1 终稿执行清单（逐项验收打勾）
├─ pyproject.toml                      # Python 3.11+ 元数据、轻量依赖（零OCR/零matplotlib）、ruff/mypy/pytest配置
├─ uv.lock                             # 锁定依赖版本，CI 与本地 100% 可复现安装
├─ LICENSE                             # MIT License
├─ README.md                           # 中英双语说明、v1.0功能预览、备选采集指引、安全与免责声明
├─ CONTRIBUTING.md                     # 社区贡献与数据包打包规范
├─ configs/                            # v1.0 静态配置与预留采集配置（含统一可信元数据）
│  ├─ rules.json                       # 破幕五卡池规则与反应釜晶体配置（data_status: preview）
│  ├─ banners.json                     # 历期剧目/独白时间表与 UP 名单
│  ├─ items.json                       # 破幕全量产出物规范化 item_id 与多语言别名词典
│  └─ api_profile.json                 # 预留缓存/HTTP配置（enabled: false，禁止社区zip覆盖）
├─ assets/
│  ├─ icons/                           # 角色与动机卡图标（支持受白名单校验的社区zip覆盖）
│  └─ sample_gacha_spgf.json           # v1.0 一键体验演示用 SPGF v1 破幕记录样例
├─ src/
│  └─ silver_palace/
│     ├─ __init__.py
│     ├─ __main__.py
│     ├─ py.typed
│     ├─ app.py                        # 启动入口：读取缩放配置设置 QT_SCALE_FACTOR 后初始化 QApplication
│     ├─ paths.py                      # 源码/冻结态统一路径、UNC/符号链接拦截与 Win32 DACL 保护
│     ├─ config_loader.py              # Pydantic Schema + 交叉引用校验 + 社区zip白名单/防炸弹原子替换
│     ├─ models/
│     │  ├─ schema.py                  # v1.0 核心 Pydantic v2 模型、UTC时间校验与指纹算法
│     │  ├─ migrations.py              # 基于 PRAGMA user_version 的前向版本迁移与迁移前自动热备份
│     │  └─ database.py                # 线程安全 SQLite 管理器（RLock/WAL/事务撤销/官方在线备份恢复）
│     ├─ gacha/
│     │  ├─ collectors/
│     │  │  ├─ base.py                 # BaseCollector 抽象接口与脱敏进度回调
│     │  │  ├─ cache_extractor.py      # 本地日志/WebView缓存防锁只读拷贝与明文URL提取（默认关闭）
│     │  │  ├─ http_collector.py       # httpx 强制HTTPS/域名白名单/重定向重检/限流分页早停（默认关闭）
│     │  │  ├─ dedup.py                # 多账号去重与同秒十连四级确定性定序引擎
│     │  │  └─ file_io.py              # SPGF v1 JSON(UIGF风格) / UTF-8-BOM CSV(防公式注入)
│     │  ├─ stats.py                   # 五卡池保底状态机、期数重算与离线反应釜晶体抽数规划
│     │  └─ luck_engine.py             # 固定种子蒙特卡洛（含软保底、尾段修正与不歪池权重重分配）
│     ├─ sharing/
│     │  ├─ item_icons.py              # 图标注册表（Pillow像素上限防炸弹 + 缺失矢量占位降级）
│     │  └─ gacha_card.py              # 2x超采样维多利亚侦探卷宗破幕长图（默认隐藏UID + 清元数据）
│     └─ ui/
│        ├─ main_window.py             # FluentWindow 主窗口、维多利亚银金双主题与 v1.0 六大页面
│        ├─ state.py                   # 全局 AppState 与跨页信号总线
│        ├─ scaling.py                 # QT_SCALE_FACTOR 启动前缩放读写与重启引导
│        ├─ workers.py                 # QThread 后台采集、蒙特卡洛与长图渲染线程
│        ├─ widgets/                   # 全原生 QPainter 图表（Pie/Bar/Radar）、KpiCard、PullBar、RosterWall
│        └─ pages/                     # v1.0 六大页面（dashboard / analytics / luck_report / collector / history / settings）
├─ tests/
│  ├─ test_config_and_security.py      # Schema交叉引用、社区zip白名单/穿越/ZIP炸弹/大图炸弹/原子回滚测试
│  ├─ test_database_and_migrations.py  # user_version迁移、未来版本拒绝、热备份恢复、多账号防碰撞、撤销与多线程测试
│  ├─ test_dedup_and_ordering.py       # 同秒十连分页切分、数字remote_id("99"<"100")、跨时区展示与重置测试
│  ├─ test_http_and_file_io.py         # 模拟缓存 + MockTransport(非HTTPS/恶意重定向/超大响应/早停) + SPGF/CSV防注入测试
│  ├─ test_stats_and_luck.py           # 五池状态机、固定种子可复现、99抽尾段偏差、不歪池权重重分配与均值单调性测试
│  ├─ test_share_card.py               # 破幕卷宗长图渲染、默认隐藏UID零泄露与元数据剥离校验
│  └─ test_ui_smoke.py                 # pytest-qt 无头主窗口启动与 6 大页面切换冒烟测试
├─ scripts/
│  ├─ build_exe.py                     # PyInstaller (upx=False) + Inno Setup 6 + SHA256SUMS.txt 构建脚本
│  ├─ build_launcher.py                # 编译原生 C# 无黑窗启动器 launch.exe
│  ├─ installer.iss                    # Inno Setup 6 中文向导（安装目录与用户数据分离，卸载默认保留数据库）
│  ├─ import_wiki_pack.py              # 社区数据包校验打包脚本（自动生成 content_hash）
│  ├─ bench_luck_calibration.py        # P3-02：本地手动执行的 10,000+ 组蒙特卡洛分布重型校准脚本
│  └─ launcher/Launcher.cs             # 原生安全隔离启动器源码（-P -s 与 UNC 拦截）
└─ .github/workflows/
   ├─ ci.yml                           # 严格按 uv.lock 安装 -> ruff + mypy --strict + pytest + pytest-qt
   └─ release.yml                      # Tag 触发构建 Setup.exe、便携 ZIP 与 SHA256SUMS.txt
```

*(v1.1 / v1.2 新增子包 `src/silver_palace/cultivation/`、`sharing/plan_card.py`、`sharing/relic_card.py` 与对应 UI 页面、配置集、测试文件将分别在 Gate 4、Gate 5 增量加入，不污染 v1.0 目录与打包产物。)*

---

## 九、 安全与隐私纵深基线

1. **离线优先与零凭据落盘**：v1.0 核心路径 100% 离线；授权 URL 仅在用户主动触发拉取时驻留内存，严禁写入配置文件、数据库、日志、崩溃报告或导出文件，绝不经由自有服务器或第三方代理转发。
2. **网络硬边界**：`http_collector` 强制 HTTPS + 域名白名单 + 每次重定向重检 `scheme`/`host`/`port` + 响应体积/分页/记录数硬上限。
3. **无内存侵入红线**：v1.0 不实现任何进程扫描或内存读取代码，不申请 `OpenProcess` 句柄。
4. **社区数据包与图片安全**：严格白名单 + 路径规范化防穿越 + 流式防 ZIP 炸弹 + Pillow `MAX_IMAGE_PIXELS` 防大图炸弹 + 临时目录原子替换。
5. **本机数据与导出隐私**：Windows 原生 `win32security` DACL 限制数据目录仅当前用户与 `SYSTEM` 可访问；原生 C# `launch.exe` 启用 `-P -s` 隔离并拦截 UNC；CSV 全量中和 `= + - @ \t \r`；分享图默认隐藏 UID 并清除所有图片元数据；Inno Setup 安装程序目录与用户数据分离且卸载默认保留用户数据库。

---

## 十、 分阶段门禁与实施路线图（Gate 0 ～ Gate 5）

> 所有条目验收状态严格以 `fix_list.md` 为准，仅在代码实现与自动化测试全部通过后勾选 `[x]`。

### Gate 0 · 设计冻结（开工前 · 已就绪）
- 完成全部 `P0` 架构决策：冻结 `PLAN.md v2.1`、固定 `fix_list.md`、切分 v1.0/v1.1/v1.2 范围、清理本机路径与目录命名、锁定安全与合规红线。

### Gate 1 · 工程与数据底座（v1.0 · 目标 Day 1～2）
- **核心任务**：初始化 Python 3.11 + `uv.lock` + `pyproject.toml`（零 OCR / 零 `matplotlib`）+ GitHub Actions CI；实现 `paths.py`（Win32 DACL + UNC 拦截）、`config_loader.py`（Pydantic Schema + 交叉引用 + 社区 `.zip` 白名单/防炸弹/原子替换）；实现 `models/schema.py`、`models/migrations.py`（`PRAGMA user_version` + 迁移前自动热备份 + 未来版本拒绝）与 `models/database.py`（5 张 v1.0 核心表、多账号 `record_hash` 隔离、在线备份恢复、事务撤销）；实现 `file_io.py`（`SPGF v1` + CSV 防公式注入）与演示数据。
- **验收门禁**：`test_config_and_security.py`、`test_database_and_migrations.py`、SPGF/CSV 往返测试全绿，`ruff` & `mypy --strict` 零错误。

### Gate 2 · 抽卡核心引擎与预留采集底座（v1.0 · 目标 Day 3～4）
- **核心任务**：实现 `dedup.py`（多账号指纹与四级同秒十连定序）；实现 `stats.py`（五卡池规则解耦状态机、期数幂等重算与手工覆盖保护、离线抽数规划器）；实现 `luck_engine.py`（固定种子蒙特卡洛、软保底支持、尾段抽数纳入、不歪池权重重分配）；实现 `cache_extractor.py` 与 `http_collector.py`（`api_profile.json` 默认 `enabled: false`，HTTPS 白名单、重定向重检、限流早停）并通过 `MockTransport` 端到端测试；实现 `sharing/gacha_card.py`（默认隐藏 UID + 元数据清除）。
- **验收门禁**：`test_dedup_and_ordering.py`、`test_http_and_file_io.py`、`test_stats_and_luck.py`（1,000～2,000 组固定种子分布校验）、`test_share_card.py` 100% 通过。

### Gate 3 · 维多利亚银金桌面端与 v1.0 发布（v1.0 · 目标 2026-12-14 前）
- **核心任务**：开发全原生 `QPainter` 矢量图表（饼图、柱状图、四维雷达图）与 6 大 Fluent 基础页面；配置 `QT_SCALE_FACTOR` 启动前缩放并完成 100%/125%/150%/200% DPI 实测；编写 `pytest-qt` 无头冒烟测试；编译原生 C# `launch.exe`，使用 PyInstaller（`upx=False`）+ Inno Setup 6 输出安装版、绿色便携 ZIP 与 `SHA256SUMS.txt`；补齐双语 `README.md` 与备选采集引导。
- **验收门禁**：完整通过 `fix_list.md` 第九节全部 12 项 v1.0 发布前总验收标准。

### 公测当日（2026-12-14）实机校准 SOP
1. 核实官方破幕基础概率、软保底参数与反应釜晶体单抽价格，更新 `configs/rules.json` 与 `items.json` 并标记 `verified`；
2. 实机检查客户端日志与 WebView 缓存是否存在合规可读的破幕记录链接；若存在，走独立核验流程更新 `api_profile.json` 激活一键同步，否则继续由 `SPGF`/CSV/剪贴板 URL 方案平稳兜底。

### Gate 4 · 图鉴百科、两步法养成规划与体力日常（v1.1 · 公测后 1～2 周）
- 通过 `migrations.py` 将数据库无损迁移至 `user_version = 2`；落地角色/动机卡图鉴（规范化 `item_id` 持有联动 + 活动赠送补录）、多目标 3:1 两步法合成与混合副本体力估算（含瀑布式优先级视图）、基于服务器时区的每日体力倒计时与周本/日常清单，以及培养缺口分享长图（默认隐藏 UID）。

### Gate 5 · 遗物双评分、配装仓与可选增强（v1.2 · 公测后 2～4 周）
- 将数据库无损迁移至 `user_version = 3`；落地遗物当前分 + 满级潜力分/区间评分器、双件替换对比、整套配装仓与配装分享长图；按需评估落地系统托盘与 Windows Toast 体力临满提醒（`P3-01`，默认关闭）。

---

## 十一、 明确暂缓 / 不纳入 v1.0 的事项

- 不实现内存读取，不暴露任何进程扫描或 `OpenProcess` 入口。
- 不在未核验前将缓存路径、接口地址或字段映射默认开启或标为 `verified`。
- 不允许普通社区 `.zip` 更新采集配置、代码、数据库或用户设置。
- 不在 v1.0 交付图鉴、培养规划、遗物评分与托盘体力提醒。
- 不使用 `matplotlib`，不做双图表库原型对比。
- 轻量维护原则：每项任务完成后仅在 `fix_list.md` 勾选 `[x]` 并关联 Commit 或测试函数名，不做冗余填表。
