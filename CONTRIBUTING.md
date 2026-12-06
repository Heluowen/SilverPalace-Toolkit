# 贡献与社区数据包规范 / Contributing Guide

欢迎参与 `SilverPalace-Toolkit`（白银之城侦探手账）的开源共建！社区成员无需修改任何 Python 源码，即可通过 PR 或符合白名单规范的 `.zip` 静态数据包更新卡池规则、历期卡池与物品词典。

## 一、 社区静态数据包（`.zip`）规范

### 1. 允许包含的文件白名单
- 静态数据 JSON（位于压缩包根目录或 `configs/` 下）：
  - `rules.json`
  - `banners.json`
  - `items.json`
- 图标资源（位于 `icons/` 或 `assets/icons/` 下）：
  - 仅允许单层合法文件名的 `.png` 或 `.webp`（单图上限 `2048x2048` 且总像素 `<= 4,000,000`）。

### 2. 严禁包含的高危内容（自动拦截）
- 严禁包含 `api_profile.json`、`memory_profile.json`；
- 严禁包含任何可执行文件、脚本或数据库（`.py`, `.exe`, `.dll`, `.ps1`, `.bat`, `.db` 等）；
- 严禁路径穿越（`..`）、绝对路径、UNC 路径、符号链接或大小写冲突路径；
- 社区 `.zip` 中的配置不可伪造 `data_status: "verified"`（未核验社区包仅允许 `"preview"` 状态）；
- 压缩包本体不得超过 `16 MB`，单文件解压不得超过 `4 MB`，总解压不得超过 `64 MB`，压缩比不得超过 `50:1`。

### 3. 自动计算 `content_hash` 与打包命令

请勿手工填写 `content_hash`，直接运行官方校验打包脚本自动生成：

```powershell
# 1. 刷新仓库 configs/ 全部 JSON 的 content_hash
uv run python scripts/import_wiki_pack.py --refresh-repo-hashes

# 2. 校验并打包可分发的社区静态更新包
uv run python scripts/import_wiki_pack.py `
  --configs-dir path/to/your_configs `
  --icons-dir path/to/your_icons `
  --output dist/community_pack.zip
```

## 二、 代码贡献与提交前检查

1. **分支与提交规范**：提交前请确保以下全部门禁零错误通过：
   ```powershell
   uv run ruff check .
   uv run ruff format --check .
   uv run mypy --strict src tests scripts
   $env:QT_QPA_PLATFORM = "offscreen"
   uv run pytest -v
   ```
2. **禁止引入的依赖或行为**：
   - 不引入 `matplotlib` 或 OCR 重型运行时依赖；
   - 不实现任何进程扫描或内存读取（`OpenProcess` / `ReadProcessMemory`）；
   - 严禁向仓库提交任何开发机本机绝对路径或明文测试凭据。
