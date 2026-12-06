# SilverPalace-Toolkit — Fix List（v2.1 终稿执行清单）

> **关联基准**：`PLAN.md`（v2.0 定稿 -> v2.1 冻结）  
> **目标公测日**：**2026-12-14**（距今 8 天）  
> **创建日期**：2026-12-06  
> **定位说明**：合并安全纵深防御与 8 天冲刺的务实落地要求；完成全部 `P0` 后冻结 `PLAN.md v2.1` 并启动编码。  
> **勾选规则**：仅在代码实现与对应测试通过后勾选 `[x]`。

### 优先级定义
- **P0 — 开工阻断 / 高风险**：Phase 1 前必须敲定，涉及 MVP 范围、凭据安全、数据包边界与合规红线。
- **P1 — 核心正确性**：对应模块编码前确认设计，影响数据库、多账号隔离、定序、保底与核心算法。
- **P2 — 发布质量 / 体验**：在对应开发阶段完成，影响配置校验、备份恢复、UI 缩放、打包与社区互通。
- **P3 — 后续增强**：明确不进入 v1.0，待稳定版本后再评估落地。

---

## 一、 P0 — 范围切分、交付节奏与安全红线

### `P0-01` 将原 Phase 1～6 切分为三个产品版本
- **涉及位置**：`PLAN.md` 第十节（实施路线图）
- [x] **v1.0（2026-12-14 前 · 公测首发 MVP）**（核心引擎、6 页桌面端、破幕卷宗长图、C# `SilverPalace-Toolkit.exe`、冻结态 `--smoke-test`、便携 ZIP、`Setup.exe` 沙箱安装/卸载保库与双产物 `SHA256SUMS.txt` 已全部本地实测通过）
  - 工程底座、配置校验、SQLite、多账号隔离、Schema 迁移与在线热备份恢复。
  - 手动补录、`SPGF v1` JSON / UTF-8-BOM CSV 导入导出、一键演示数据。
  - 缓存提取与 `httpx` 分页采集器**代码骨架就绪且 Mock 测试通过**（Feature Flag 默认关闭，开服确认合规后热配置启用）。
  - 五大卡池统计、保底追踪、破幕明细（含撤销）、蒙特卡洛欧非分析。
  - 仅交付 **1 张** 破幕卷宗分享长图（默认隐藏 UID）。
  - 基础桌面 UI、CI、原生 C# 启动器 `SilverPalace-Toolkit.exe` 与 Windows 安装包/便携 ZIP。
- [ ] **v1.1（公测后 1～2 周 · 图鉴与养成）**
  - 角色/动机卡图鉴、抽卡持有联动、活动赠送手动补录。
  - 多目标培养规划、材料库存、3:1 合成折算与混合副本体力估算。
  - 每日体力倒计时、日常/周本清单、培养缺口分享长图。
- [ ] **v1.2（公测后 2～4 周 · 遗物与进阶体验）**
  - 遗物当前分与潜力分评分、双件替换对比、整套配装仓、遗物配装分享长图。
- [x] 从 v1.0 UI 导航与验收标准中移除 v1.1/v1.2 功能依赖。（`test_main_window_six_pages_smoke_and_end_to_end_flows`）
- **验收标准**：v1.0 无需图鉴、养成、遗物或体力模块即可独立安装、运行并完成端到端闭环。

### `P0-02` 采集通道策略：“代码就绪、默认关闭、文件兜底”
- **涉及位置**：`src/silver_palace/gacha/collectors/`、`configs/api_profile.json`、`CollectorInterface`
- [x] v1.0 默认启用通道：手动补录、`SPGF v1` JSON、CSV、演示数据。（`test_http_and_file_io.py`, `test_batch_edit_delete_recalc_and_atomic_undo`）
- [x] `cache_extractor.py` 与 `http_collector.py` 在 v1.0 完成代码骨架并通过 `httpx.MockTransport` 端到端测试，但 `api_profile.json` 默认 `enabled: false`；12/14 实测确认来源与合规性后再通过配置激活。（`test_default_disabled_feature_flag_blocks_cache_and_http_collectors`, `test_http_collector_mock_multipage_same_second_and_incremental_early_stop`）
- [x] 授权 URL 仅在用户显式点击时使用；凭据（`authkey`/`token`/`ticket`）仅驻留内存，严禁写入配置、日志、数据库、崩溃报告或导出文件，且不经过任何自有服务器或第三方代理转发。（`test_cache_extractor_reads_latest_valid_https_url_and_cleans_temp_copy`, `test_http_collector_security_hard_boundaries_redirects_oversize_loops_and_auth`）
- [x] **`memory_collector` 在 v1.0 中不实现、不暴露 UI 入口、不申请进程句柄**；仅保留无执行能力的接口说明文档，避免触发 UE5 反作弊拦截。（`test_repo_contains_no_memory_reading_or_matplotlib_dependency`）
- [x] 文档中补充备选采集引导（如本地临时只读抓包 / 剪贴板粘贴授权 URL）。（`README.md`）
- **验收标准**：默认安装无内存读取入口与自动进程扫描；日志与测试数据中无完整凭据；离线状态下核心分析功能 100% 可用。

### `P0-03` 严格限制社区 `.zip` 数据包的可写范围与防炸弹
- **涉及位置**：`src/silver_palace/config_loader.py`、`src/silver_palace/sharing/item_icons.py`
- [x] 采用**目录/文件白名单**，仅允许覆盖静态游戏数据 JSON 与图标资源。（`test_community_pack_valid_import_via_builder_and_icon_override`）
- [x] 严禁社区 `.zip` 覆盖：（`test_community_pack_blocks_forbidden_files_and_path_traversal`）
  - `api_profile.json`、`memory_profile.json`；
  - 应用代码、Python 模块、启动器、可执行文件、脚本；
  - 数据库、备份、用户配置与本地路径设置。
- [x] 解压前规范化路径并验证最终落点位于允许目录内；拒绝绝对路径、`..` 路径穿越、UNC 路径、符号链接、重复路径及大小写规范化后冲突的路径。（`test_community_pack_blocks_symlink_and_case_collision`）
- [x] 除 16 MB 压缩包上限外，在解压流中累计校验**条目数量、单文件解压大小、总解压大小、路径深度与压缩比**（防 ZIP 炸弹）。（`test_community_pack_blocks_zip_bomb_and_size_limits`）
- [x] 使用 Pillow 加载外部图标前显式收敛 `Image.MAX_IMAGE_PIXELS` 与单图宽高上限（防大图炸弹）。（`test_community_pack_blocks_decompression_bomb_and_fake_icon`）
- [x] 全量校验通过后，采用**临时目录 + 原子替换**方式应用；失败时不留下半更新状态。（`test_community_pack_blocks_verified_forgery_and_rolls_back_atomically`）
- [ ] 未来若确需热更采集配置，必须走独立可信流程（HTTPS + 官方域名白名单 + 展示明文 diff + 用户二次确认）。
- **验收标准**：含 `api_profile.json`、路径穿越、ZIP 炸弹或超大图片的恶意包均被拦截且不发生 OOM；失败时原配置完好无损。

### `P0-04` 清理本机路径与目录名拼写
- **涉及位置**：`PLAN.md` 第二节、第八节，及全仓库脚本/文档
- [x] 移除 `file:///H:/Gemini/project_cache/README.md` 等本机绝对路径，替换为公开仓库 URL 或纯文本项目名。（`test_repo_contains_no_local_drive_paths_or_typos`）
- [x] 修正根目录名拼写：`projec_silverpalace/` -> `project_silverpalace/`。（`test_repo_contains_no_local_drive_paths_or_typos`）
- [x] 统一清单文件名为 `fix_list.md`（去除空格与 `fixs` 拼写错误）。（`fix_list.md`）
- **验收标准**：全仓库检索 `file:///` 与开发机盘符路径返回 0 结果（负向测试夹具除外）。

### `P0-05` 明确配置可信等级与元数据（轻量化）
- **涉及位置**：`configs/*.json`、`src/silver_palace/config_loader.py`、`scripts/import_wiki_pack.py`
- [x] 配置文件统一包含 `schema_version`、`data_status`（`preview` / `verified`）、`source`、`verified_at`；`content_hash` 由打包脚本自动生成，不要求手工维护。（`scripts/import_wiki_pack.py`, `test_default_config_bundle_loads_and_flags_preview`, `test_tampered_content_hash_and_invalid_verified_meta_rejected`）
- [x] `preview` 数据在 UI 中明确标注“预览/待验证”；不允许仅因导入成功就自动升级为 `verified`。（`PreviewNoticeBanner`, `test_community_pack_blocks_verified_forgery_and_rolls_back_atomically`, `test_main_window_six_pages_smoke_and_end_to_end_flows`）
- **验收标准**：未核验配置无法显示为已核实规则；校验失败能定位具体字段与原因。

---

## 二、 P1 — SQLite、数据模型与记录一致性

### `P1-DB-01` 建立数据库 Schema 版本化迁移
- **涉及位置**：`src/silver_palace/models/database.py`、`migrations/`
- [x] 基于 `PRAGMA user_version` 管理前向迁移脚本。（`test_empty_db_init_and_idempotent_reopen`, `test_schema_migration_v1_to_v2_and_failure_rollback`）
- [x] 迁移前自动执行 SQLite 在线热备份；迁移在事务内执行，失败自动回滚并保留原库与错误日志。（`test_schema_migration_v1_to_v2_and_failure_rollback`）
- [x] 启动时检测数据库版本：遇到不支持的未来版本时安全拒绝写入并提示升级软件，禁止强行降级。（`test_schema_migration_v1_to_v2_and_failure_rollback`）
- **验收标准**：空库初始化、模拟 `v1 -> v2` 升级、重复启动、失败回滚与未来版本拒绝均通过测试。

### `P1-DB-02` 修复 `record_hash` 多账号碰撞
- **涉及位置**：`PLAN.md` 第五节（`gacha_records` DDL）、`src/silver_palace/gacha/collectors/dedup.py`
- [x] 将 `record_hash TEXT NOT NULL UNIQUE` 改为表级约束 `UNIQUE(account_id, record_hash)`。（`test_multi_account_record_hash_isolation_and_idempotency`）
- [x] 保留账号级 `remote_id` 唯一索引：`UNIQUE(account_id, remote_id) WHERE remote_id IS NOT NULL`。（`test_multi_account_record_hash_isolation_and_idempotency`）
- [x] 指纹种子至少包含 `(uid, region, pool_type, pulled_at, seq_in_batch, item_name, rarity)`，明确字段分隔符与空值规范，并预留 `hash_version` 列。（`models/schema.py::compute_record_hash`, `test_multi_account_record_hash_isolation_and_idempotency`）
- **验收标准**：不同账号导入相同时间与内容的记录互不冲突；同账号重复导入幂等去重。

### `P1-DB-03` 规范多区服时间存储与同秒十连定序
- **涉及位置**：`accounts` / `gacha_records` / `stamina_state` / `routine_tasks` 表、`http_collector.py`、`stats.py`
- [x] 库内时间统一采用 **UTC ISO-8601（带 `Z`）** 或 **Unix epoch 秒**（全项目选定单一标准）。（`models/schema.py`, `test_multi_account_record_hash_isolation_and_idempotency`）
- [x] `accounts` 表增加明确的服务器时区标识（如固定偏移 `Etc/GMT-8` 或对应 IANA 时区，区分是否随夏令时跳变），UI 展示与日/周重置仅依赖服务器时区，不依赖玩家本机时区。（`test_cross_timezone_daily_and_weekly_reset_windows_ignore_host_tz`）
- [x] 四级定序优先级：（`test_numeric_remote_id_sorting_fixes_lexicographical_99_vs_100`, `test_four_level_tie_breaking_and_asc_without_remote_id`）
  1. 接口明确提供的原始顺序字段；
  2. `remote_id`（纯数字字符串按数值排序，避免 `"100" < "99"` 字典序错误）；
  3. 同批次原始索引 `seq_in_batch`；
  4. 导入批次 ID `source_batch_id` + 原始行索引作为稳定兜底。
- [x] 分页拼接保留原始顺序，禁止分页边界打乱同秒十连的保底计数。（`test_pagination_size_5_splitting_same_second_ten_pull_preserves_pity`, `test_http_collector_mock_multipage_same_second_and_incremental_early_stop`）
- **验收标准**：覆盖“分页大小 = 5 切分同秒十连”、数字 ID `"99"` vs `"100"`、倒序/正序响应、无 `remote_id` 导入及跨时区重置测试。

### `P1-DB-04` 增加规范化 `item_id` 与来源追踪
- **涉及位置**：`gacha_records` 表、`configs/items.json`、`compendium.py`
- [ ] `gacha_records` 新增 `item_id TEXT`（内部规范 ID），`item_name` 仅保留来源原始名称快照；图鉴持有与跨语言关联统一走 `item_id`。
- [x] 补充 `source_batch_id`、`raw_item_id`、`mapping_version` 列；映射失败时保留原始数据并标记 `unknown`，不擅自猜测。（`test_batch_edit_delete_recalc_and_atomic_undo`, `test_minimal_csv_import_with_local_time_and_alias_mapping`）
- **验收标准**：修改角色译名或导入国际服英文记录后，图鉴持有数与潜能仍能准确关联。

### `P1-DB-05` 历史记录操作日志、事务化撤销与卡池重算
- **涉及位置**：`models/database.py`、`HistoryInterface`
- [x] 批量修改/删除在事务内执行，并写入操作日志或撤销快照表，支撑**原子一步撤销**。（`test_batch_edit_delete_recalc_and_atomic_undo`）
- [x] 提供幂等的“重算 `banner_id` 与 `is_rate_up`”命令，并增加手工覆盖标记列（自动重算不得洗掉用户手工修正）。（`test_batch_edit_delete_recalc_and_atomic_undo`）
- **验收标准**：批量修改/删除/撤销状态完全一致；更新 `banners.json` 后可一键回填期数且保留手工编辑项。

### `P1-DB-06` 统一 SQLite 并发与完整性约束
- **涉及位置**：`models/database.py`
- [x] 明确连接生命周期与 `RLock` 保护边界，所有写操作经由统一事务入口，禁止 UI 与后台线程绕过直接写库。（`models/database.py`, `test_multithreaded_concurrent_read_write_and_snapshots`）
- [x] 验证 `PRAGMA foreign_keys = ON` 与 `WAL` 模式生效，补齐必要 `CHECK` 约束；异常不静默吞错，日志脱敏。（`test_empty_db_init_and_idempotent_reopen`, `test_multi_account_record_hash_isolation_and_idempotency`）
- **验收标准**：多线程读写测试无锁死、损坏或跨账号串数据。

---

## 三、 P1 — 抽卡统计与欧非模型

### `P1-GC-01` 规则参数与统计逻辑彻底解耦
- **涉及位置**：`configs/rules.json`、`src/silver_palace/gacha/stats.py`
- [x] 统计引擎不硬编码五卡池具体数值；`rate_up_share_5star` 明确支持 `null`、`0.0`、`1.0` 及中间概率的语义。（`test_rules_decoupling_5050_off_banner_and_history_gap_warning`, `test_offline_pull_planner_worst_case_dp_probability_and_soft_pity`）
- [x] 加载时执行数学合法性校验（概率范围、概率和、保底边界、软保底参数组合）。（`test_rules_schema_rejects_invalid_probabilities_and_pity`, `test_rules_supports_rate_up_share_semantics_and_rejects_impossible_reset`）
- **验收标准**：非法规则配置加载失败并给出具体字段错误。

### `P1-GC-02` 校验五卡池保底状态机
- **涉及位置**：`src/silver_palace/gacha/stats.py`
- [x] 区分 `any_5star` 与 `rate_up_5star` 两种重置条件，单独覆盖新手池 `max_pulls = 50` 且不继承规则。（`test_five_pool_state_machine_boundaries_and_carryover`, `test_rules_decoupling_5050_off_banner_and_history_gap_warning`）
- [x] 历史记录不完整时明确提示“基于已知记录计数”，不将缺失历史当作零抽。（`test_rules_decoupling_5050_off_banner_and_history_gap_warning`）
- **验收标准**：覆盖 50/80/100 抽边界、提前出金、歪常驻、UP 出金、跨期继承的人工构造序列测试。

### `P1-GC-03` 修正欧非评分的退化、共线性与尾段偏差
- **涉及位置**：`src/silver_palace/gacha/luck_engine.py`
- [x] 当 `rate_up_share_5star` 为 `null` **或等于 `1.0`** 时，均触发定向不歪 $U_{\text{up}}$（30%）的权重重分配，避免常数偏移或除零。（`test_luck_engine_weight_redistribution_for_guaranteed_and_standard_pools`）
- [x] 评估并调优“出金频率 $U_{\text{gold}}$（45%）”与“避保底力 $U_{\text{pity}}$（15%）”的权重配比，减少高度正相关带来的重复计分。（已调优为 `50%/30%/10%/10%`，`luck_engine.py::BASE_WEIGHTS`）
- [x] **已垫未出的尾段抽数**必须纳入总抽数 $N$ 模拟，消除幸存者偏差。（`test_luck_engine_tail_pity_99_pulls_no_gold_and_small_sample_notice`）
- [x] 小样本账号展示“样本不足”提示，并明确其为娱乐统计评分而非运气预测。（`test_luck_engine_tail_pity_99_pulls_no_gold_and_small_sample_notice`）
- [x] 固定随机种子：由 `(account_id, total_pulls, rules_hash, algorithm_version)` 派生。（`test_luck_engine_deterministic_seed_and_snapshot_metadata`）
- **验收标准**：CI 中使用 1,000～2,000 组固定种子模拟验证均值（约 `50.0`）与单调性（重型 10,000+ 组验证放手动脚本）；99 抽未出金样本得分合理偏低；同数据重复刷新得分完全一致。

### `P1-GC-04` 蒙特卡洛模拟可复现与可解释
- **涉及位置**：`src/silver_palace/gacha/luck_engine.py`
- [x] 结果对象记录模拟次数、随机种子、规则哈希与算法版本。（`test_luck_engine_deterministic_seed_and_snapshot_metadata`）
- [x] 支持平直概率与软保底线性递增曲线切换；`< 0.2s / 50,000 次` 作为性能优化目标，不牺牲正确性与可复现性。（实测 50,000 次耗时 `0.028s`，`test_luck_engine_soft_pity_curve_impact_ci_calibration_and_speed`）
- **验收标准**：固定种子输出完全一致；软保底开关变化符合理论预期。

---

## 四、 P1 — 养成合成与遗物算法（v1.1 / v1.2）

### `P1-CV-01` 修正 3:1 多阶材料抵扣与混合副本体力估算（v1.1）
- **涉及位置**：`src/silver_palace/cultivation/inventory_solver.py`
- [ ] **严格分两步计算（禁止将高阶库存向下折算抵扣低阶需求）**：
  1. **自底向上逐阶抵扣**：按 $t = 1, 2, \dots, k$ 先用本阶库存 $I_t$ 抵扣直接需求 $D_t$；本阶结余 $S_t = \max(0, I_t - D_t)$ 按合成比 $r$ 向上合成 $C_{t+1} = \lfloor S_t / r \rfloor$ 补齐高一阶缺口，得到各阶真实净缺口 $G_t$（高阶结余绝不回填低阶）。
  2. **混合掉落副本体力估算**：仅对第 1 步算出的剩余净缺口 $G_t$，统一折算为最低阶 T1 当量，再除以副本单次综合等效产出：
     $$E_{\text{eq}} = \sum_{t=1}^{k} r^{t-1} \cdot E[\text{drop}_t]$$
     若仅低阶存在瓶颈且高阶无法向下拆解，需取低阶直接刷取次数与综合当量次数的较大值（`max`）。
- [ ] 分别展示“总需求 / 背包库存 / 可合成补齐 / 最终净缺口”，多目标培养支持按 `priority` 的**瀑布式分配**视图。
- **验收标准**：覆盖“0 T1 + 5 T2 库存面对 10 T1 需求时仍显示缺 10 T1”的反例测试，以及 T1～T4 混合掉落副本期望验证。

### `P1-CV-02` 遗物评分区分当前分与胚子潜力分（v1.2）
- **涉及位置**：`src/silver_palace/cultivation/relic_scorer.py`、`configs/relic_rules.json`
- [ ] 同时输出**当前分**与**预期满级分/区间**（结合剩余强化次数），不将未满级胚子按成品阈值误判。
- [ ] 区分固定值词条与百分比词条；对暴击率等存在上限的属性提供溢出提示。
- [ ] 错误主词条明确标红警示，禁止副词条高分掩盖主词条错误；支持查看与微调角色默认权重。
- **验收标准**：+0 双暴胚子能给出合理潜力评级，当前分与满级预期分不混淆。

---

## 五、 P2 — 配置、备份恢复与网络安全

### `P2-SEC-01` 配置文件 Schema 与交叉引用校验
- **涉及位置**：`src/silver_palace/config_loader.py`、`src/silver_palace/models/schema.py`
- [x] 每份 JSON 配置定义 Pydantic v2 Schema；对跨文件引用（角色 ID、材料 ID、图标 ID、卡池 ID）执行交叉校验。（`test_cross_reference_validation_and_duplicate_detection`）
- [x] 图标缺失时优雅降级为占位图，不影响整体加载。（`test_default_config_bundle_loads_and_flags_preview`）
- **验收标准**：缺字段、未知字段、重复 ID、非法引用均有可读中文报错。

### `P2-SEC-02` SQLite 在线备份与安全恢复
- **涉及位置**：`src/silver_palace/models/database.py`、`SettingsInterface`
- [x] 使用 SQLite 官方在线备份 API，禁止直接复制正在写入的 WAL 主文件；支持配置保留最近 `N` 份备份。（`test_online_backup_retention_and_safe_restore`）
- [x] 恢复前执行 `PRAGMA integrity_check` 与 Schema 版本校验，并自动备份当前库；失败可回滚。（`test_online_backup_retention_and_safe_restore`）
- **验收标准**：正常恢复、损坏备份拒绝、版本不兼容拒绝、中断回滚均通过测试。

### `P2-SEC-03` HTTP 网络请求硬边界
- **涉及位置**：`src/silver_palace/gacha/collectors/http_collector.py`
- [x] 强制 HTTPS 与目标域名白名单；**每次重定向重新校验 `scheme`、`host`、`port`**，禁止跳转到非允许目标。（`test_http_collector_security_hard_boundaries_redirects_oversize_loops_and_auth`）
- [x] 设置连接/读取/总超时、最大响应体字节数、最大分页数、最大记录数与请求频率限制；仅对可安全重试错误做有限次指数退避。（`test_http_collector_security_hard_boundaries_redirects_oversize_loops_and_auth`）
- [x] 响应先完成结构校验再写入数据库事务，失败不留半截记录；日志统一脱敏。（`test_http_collector_mock_multipage_same_second_and_incremental_early_stop`, `test_http_collector_security_hard_boundaries_redirects_oversize_loops_and_auth`）
- **验收标准**：覆盖非 HTTPS、恶意重定向、超大响应、分页死循环、超时与过期凭据测试。

### `P2-SEC-04` CSV 公式注入防护与分享图隐私
- **涉及位置**：`src/silver_palace/gacha/collectors/file_io.py`、`src/silver_palace/sharing/`
- [x] CSV 导出对以 `=`、`+`、`-`、`@`、`\t`（制表符）、`\r`（回车符）开头的单元格进行中和。（`test_csv_formula_injection_neutralization_and_bom_roundtrip`）
- [x] 分享长图**默认隐藏 UID**（显示需用户主动勾选），清除导出图片元数据，不写入本地路径或隐私字段。（`test_gacha_dossier_hides_uid_by_default_and_strips_png_metadata`）
- [x] 校验中文字体回退、长名称换行与图片渲染内存峰值。（`test_dossier_long_names_empty_account_and_font_fallback`）
- **验收标准**：导出 CSV 在 Excel/WPS 中不触发公式执行；默认隐藏 UID 模式下像素、文件名与元数据均无 UID 泄露。

---

## 六、 P2 — UI、依赖、打包与社区互通

### `P2-UI-01` 直接采用 PySide6 `QPainter` 替代 `matplotlib`
- **涉及位置**：`pyproject.toml`、`src/silver_palace/ui/widgets/`
- [x] 为节省 8 天冲刺期时间并显著缩减打包体积，**不再双写原型对比**，直接用原生 `QPainter` 实现饼图、柱状图与四维雷达图，消除主题切换闪烁与中文字体乱码。（`ui/widgets/charts.py`, `test_main_window_six_pages_smoke_and_end_to_end_flows`, `test_repo_contains_no_memory_reading_or_matplotlib_dependency`）
- **验收标准**：深/浅色主题及高 DPI 下三类图表清晰无锯齿，成功移除 `matplotlib` 依赖。

### `P2-UI-02` 依赖兼容核查与锁文件
- **涉及位置**：`pyproject.toml`、`uv.lock`
- [x] 核查 `Pillow>=13.0,<14.0`、`PySide6`、`PySide6-Fluent-Widgets`、`NumPy` 在 Python 3.11 Windows 下的预编译 wheel 可用性。（已实测锁定 `pillow==13.0.0`, `pyside6==6.9.3`, `pyside6-fluent-widgets==1.11.3`, `numpy==2.4.6`）
- [x] 提交 `uv.lock`（或等效锁文件），CI 严格按锁文件安装。（`uv.lock`, `.github/workflows/ci.yml`）
- **验收标准**：干净 Windows 环境可 100% 复现安装、测试与打包。

### `P2-UI-03` DPI 与全局缩放策略
- **涉及位置**：`src/silver_palace/app.py`、`src/silver_palace/ui/scaling.py`
- [x] 启动前统一通过 `QT_SCALE_FACTOR` 生效（切换档位后提示重启），避免与系统 DPI 及 Fluent Widgets 固定像素叠加错位。（`test_startup_scaling_bootstrap_roundtrip_and_env`, `test_multi_dpi_scale_factors_offscreen_geometry_integrity`）
- **验收标准**：100% / 125% / 150% / 200% 缩放下各页面无控件重叠、文字截断或点击错位。

### `P2-UI-04` Windows 打包、安全隔离与卸载规范
- **涉及位置**：`scripts/build_exe.py`、`scripts/installer.iss`、`scripts/launcher/Launcher.cs`、`README.md`
- [x] PyInstaller 显式关闭 UPX（`upx=False`），降低杀软误报；产物附带 `SHA256SUMS.txt`。（`scripts/build_exe.py`, `test_packaging_scripts_enforce_noupx_and_uninstall_preserve`）
- [x] 验证原生 C# `SilverPalace-Toolkit.exe`（`-P -s` 隔离启动与 UNC 拦截）及 Win32 DACL 用户数据目录权限。（`test_native_csharp_launcher_compiles_and_blocks_unc`, `test_win32_dacl_protection_on_user_data_dir`）
- [x] Inno Setup 安装目录与用户数据目录分离；**卸载默认保留用户数据库**（除非用户主动勾选清除）。（`scripts/installer.iss`, `test_packaging_scripts_enforce_noupx_and_uninstall_preserve`；已实测 Inno Setup 6.7.3 编译 `Setup.exe`、沙箱静默安装、冻结启动与静默卸载保库全绿）
- **验收标准**：安装版与便携版均可正常启动、升级、保留数据并卸载；哈希可复算一致。

### `P2-UI-05` `SPGF v1` 字段与互通规范
- **涉及位置**：`src/silver_palace/gacha/collectors/file_io.py`
- [x] 参考 UIGF v4 结构补充 `spgf_version`、`export_app`、`export_timestamp`、`region_time_zone` 与多账号列表字段；明确未知扩展字段处理策略。（`test_spgf_v1_multi_account_cross_tz_same_second_and_unknown_roundtrip`）
- **验收标准**：多账号、跨时区、同秒十连与未知物品导出再导入往返一致。

---

## 七、 P3 — 后续增强（不进入 v1.0）

- [ ] **`P3-01` 系统托盘驻留与 Windows Toast 体力临满提醒**（v1.1/v1.2 可选）：默认关闭，用户主动开启，不引入额外网络外联。
- [x] **`P3-02` 独立重型统计回归脚本**：在本地手动执行 10,000+ 组蒙特卡洛分布校准，不拖慢日常 CI。（`scripts/bench_luck_calibration.py`）

---

## 八、 阶段门禁（Gate 0 ～ Gate 5）

- **Gate 0 · 设计冻结（开工前）**：完成全部 `P0`，更新 `PLAN.md` 至 `v2.1`，固定 v1.0 范围与不做清单。
- **Gate 1 · 工程与数据底座（v1.0）**：Python 3.11 + 锁文件 + CI、配置校验、SQLite 迁移/备份恢复、多账号隔离、SPGF/CSV 与手动补录通过测试。
- **Gate 2 · 抽卡核心引擎（v1.0）**：五池状态机、去重与四级定序、保底与抽数规划、固定种子欧非模拟、明细撤销、`cache/http` Mock 端到端通过测试。
- **Gate 3 · 桌面端与发布（v1.0 · 目标 2026-12-14 前）**：基础页面（总览、破幕分析、欧非档案、记录同步、破幕明细、设置）、破幕卷宗长图（默认隐藏 UID）、深浅主题与 DPI 实测、安装包/便携 ZIP/`SHA256SUMS.txt` 发布。
- **Gate 4 · 图鉴与养成（v1.1）**：图鉴持有联动、多目标 3:1 两步法合成与混合副本体力估算、体力倒计时与周本清单、培养分享长图。
- **Gate 5 · 遗物与进阶体验（v1.2）**：遗物当前分/潜力分、双件对比、配装仓、配装分享长图、可选托盘提醒。

---

## 九、 v1.0 发布前总验收清单

- [x] 核心路径 100% 可离线运行，无默认网络外联。（`test_default_disabled_feature_flag_blocks_cache_and_http_collectors`, `test_main_window_six_pages_smoke_and_end_to_end_flows`）
- [x] 多账号隔离，无 `record_hash` 跨账号碰撞；导入导出往返幂等。（`test_multi_account_record_hash_isolation_and_idempotency`, `test_spgf_v1_multi_account_cross_tz_same_second_and_unknown_roundtrip`）
- [x] 五池保底边界与同秒十连跨页定序准确。（`test_five_pool_state_machine_boundaries_and_carryover`, `test_pagination_size_5_splitting_same_second_ten_pull_preserves_pity`）
- [x] 欧非模拟可复现（固定种子），不歪池权重重分配正确，尾段抽数已纳入。（`test_luck_engine.py`）
- [x] 数据库迁移、在线热备份、恢复、损坏备份拒绝与未来版本拒绝均通过。（`test_schema_migration_v1_to_v2_and_failure_rollback`, `test_online_backup_retention_and_safe_restore`）
- [x] ZIP 允许列表、路径穿越、ZIP 炸弹、大图炸弹、原子替换均通过。（`test_config_and_security.py`）
- [x] HTTP 非 HTTPS、恶意重定向、超大响应与分页上限测试通过（Mock）。（`test_http_collector_security_hard_boundaries_redirects_oversize_loops_and_auth`）
- [x] 日志、导出与分享图不泄露凭据；CSV 中和 `= + - @ \t \r`；分享图默认隐藏 UID 且清除元数据。（`test_http_and_file_io.py`, `test_gacha_dossier_hides_uid_by_default_and_strips_png_metadata`）
- [x] Win32 DACL 目录权限保护与 C# `SilverPalace-Toolkit.exe`（`-P -s`）验证通过。（`test_win32_dacl_protection_on_user_data_dir`, `test_native_csharp_launcher_compiles_and_blocks_unc`）
- [x] 完成 100% / 125% / 150% / 200% DPI 实测。（`test_multi_dpi_scale_factors_offscreen_geometry_integrity`）
- [x] `ruff`、`mypy --strict`、`pytest` 与 `pytest-qt` 无头冒烟测试全绿。
- [x] Windows 安装包、便携 ZIP 与 `SHA256SUMS.txt` 生成成功，卸载默认保留用户数据库。（`SilverPalace-Toolkit-v0.1.0-win64-Setup.exe` 与 `SilverPalace-Toolkit-v0.1.0-win64-portable.zip` 及 `SHA256SUMS.txt` 均已本地生成复算一致，并实测沙箱安装、冻结运行与静默卸载保库通过）

---

## 十、 明确暂缓 / 不纳入 v1.0 的事项

- 不实现内存读取，不暴露 `OpenProcess` 入口。
- 不在未核验前将缓存路径、接口地址或字段映射默认开启或标为 `verified`。
- 不允许普通社区 `.zip` 更新采集配置、代码、数据库或用户设置。
- 不在 v1.0 交付图鉴、培养规划、遗物评分与托盘体力提醒。
- 不使用 `matplotlib`，不花时间做双图表库原型对比。
- 轻量维护原则：每项任务完成后仅需勾选 `[x]` 并关联 Commit 或测试函数名，不做冗余填表。
