# agent-tool-kits

`atkits` 是一个面向个人私有 GitHub 仓库的 **Agent Skill / Plugin 版本管理器**。
它通过 GitHub Releases 分发版本化资产，在本地维护安装状态，并把技能安装到用户显式选择的平台目录。

```text
GitHub Releases
  ├── CLI wheel
  ├── Skill/Plugin 独立版本包
  └── catalog.json
        ↓ HTTPS + 只读 token
~/.atkits
  ├── config.toml
  ├── state.json
  ├── registry/catalog.json
  └── packages/...
        ↓ symlink / copy
Codex / Cursor / OpenCode / Claude / ...
```

## 安装

### 1. 创建 GitHub 只读 token

1. GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens。
2. Repository access 选择 `agent-tool-kits`。
3. Permissions → Contents 设为 Read-only。
4. 生成并复制 token。

### 2. 安装 CLI

```bash
export ATKITS_GITHUB_TOKEN="github_pat_xxx"
gh api repos/Mikko-ww/agent-tool-kits/contents/scripts/install-atkits.sh \
  -H "Accept: application/vnd.github.raw" | bash
```

也可以在仓库内直接执行：

```bash
scripts/install-atkits.sh
```

安装脚本会：

- 检查 `uv`。
- 要求 GitHub token。
- 查询最新 CLI Release。
- 下载 wheel 并校验 SHA-256。
- 执行 `uv tool install --force <wheel>`。

### 3. 初始化

```bash
atkits init --registry Mikko-ww/agent-tool-kits
```

## 日常命令

```bash
atkits list --remote          # 分组查看远端自有技能、插件、CLI、外部技能收藏和安装预设
atkits list                   # 按资产汇总本机安装与最新可用版本（默认读缓存 catalog）
atkits list --refresh         # 先刷新远端 catalog，再对比本机安装版本
atkits list --outdated        # 仅列出有可用更新的本机安装
atkits list --scope project   # 按作用域筛选本机安装（global / project）
atkits list --external        # 扫描本机已安装的外部收藏技能
atkits list --details         # 查看每个安装路径的明细与最新版本
atkits check                  # 强制刷新 catalog 并汇总本机可更新项
atkits status                 # 检查本机安装健康状态

atkits install <name>         # 自动识别类型，并在终端中打开平台多选菜单（标注已检测平台）
atkits install <name>@1.0.0   # 安装指定版本
atkits install <name> --platform codex,cursor
atkits install <name> --scope global --method symlink
atkits install <name> --preset daily-coding
atkits install <path> --editable

atkits update <name>          # 刷新 catalog 并更新到最新稳定版（自动识别 skill/plugin）
atkits update <name> --scope project --project-root "$PWD"  # 更新项目级安装
atkits update --all           # 刷新 catalog 并批量更新所有可更新的全局及可核实项目级资产
atkits uninstall <name>       # 在终端交互选择要卸载的已安装平台（或指定 --platform / --all）
atkits uninstall <name> --platform codex
atkits doctor                 # 检查配置、token、catalog 与本地安装健康状态
atkits doctor --fix           # 修复受管损坏目标与缺失缓存包
atkits cache prune            # 清理未引用版本包

atkits self-update            # 更新 CLI wheel
atkits platforms              # 查看平台路径定义
atkits --version
```

`atkits list` 默认读取本地缓存 `catalog.json` 显示「最新」列（有新版本时标注 `(可更新)`，并一并提示 CLI 自身新版本；加 `--refresh` 可先联网刷新 catalog，加 `--outdated` 仅筛选可更新项，加 `--scope` 按 `global`/`project` 筛选，加 `--external` 扫描已安装的外部收藏技能）。同一资产、同版本且健康状态相同的平台会合并显示；版本或状态不同时，分行标明对应平台。用 `--details` 查看各安装路径。

平台菜单显示平台名称和 ID，对本机已检测到的平台会附加 `[已检测]` 提示，默认不勾选（仅在 `config.toml` 中显式配置 `preferred_platforms` 时预选对应项）。可键入名称或 ID 搜索，再用 ↑/↓ 移动、空格勾选、回车确认；按 Ctrl+C 取消。安装范围默认是 `global`。

Windows 交互安装发布版时，如果没有通过 `--method` 或预设选定安装方式，会显示 `copy` / `symlink` 菜单，推荐并默认选中 `copy`；确认后才执行安装。Windows 下显式提供的 `--method` 可覆盖预设的安装方式。macOS、Linux 和非交互安装的默认方式仍为 `symlink`；`--editable` 仍只使用符号链接，外部技能仍由 `npx skills` 安装。

非交互场景（如管道、CI 或显式指定 `--no-input`）不会打开菜单，必须提供 `--platform`、`--preset` 或 `--all`。例如：

```bash
atkits install mk-character-design --platform codex,claude --no-input
atkits install mk-character-design --scope project --project-root "$PWD"
```

## 平台选择

Claude Code 的平台 ID 是 `claude`；旧命令或预设中的 `claude-code` 仍可使用。此变化不改动安装目录，已有安装无需重装。

`atkits` 不默认安装到所有平台。安装前会解析逻辑平台到真实物理路径，并显示 primary/shared/compatibility 目标。

例如 Cursor 同时支持：

```text
项目级：
.agents/skills   → shared
.cursor/skills   → primary

全局：
~/.agents/skills → shared
~/.cursor/skills → primary
```

OpenCode 支持：

```text
全局 primary:      ~/.config/opencode/skills
全局 compatibility: ~/.agents/skills
```

Codex 的全局用户目录是：

```text
~/.agents/skills
```

当多个平台共享同一路径时，`atkits` 只安装一份，并在 `state.json` 中记录 consumers。
同一个物理路径同一时间只能激活一个版本；不同物理路径可以不同版本。

## 版本

- 金库的独立技能和插件内置技能均使用 `mk-` 前缀，例如 `mk-character-design` 和 `mk-matt-to-spec`。插件自身的资产名、外部收藏和 CLI 名称不变。
- Skill / Plugin 使用 SemVer 2.0.0。
- 默认安装最高稳定版本。
- 预发布版本只有显式指定才安装。
- 可安装历史版本实现回退。
- CLI 使用 PEP 440 静态版本，Release tag 必须与 `pyproject.toml` 一致。

### 已安装旧名技能怎么切换

新旧名称是两个资产，普通 `update` 不会自动改名。新名发布后：

```bash
atkits check
atkits migrate skill-names --dry-run  # 只读预览，不下载或写入安装状态
atkits migrate skill-names           # 先预览，再在终端确认
```

迁移只识别 `atkits` 已记录的旧名独立技能，按同版本、原项目或全局范围、原物理路径的并列目录、原平台和安装方式处理。共享目录只迁一次。找不到同版本的新包、本地副本被修改、安装是 `editable`，或新路径已被占用时会跳过，不覆盖。项目根目录无法核实时可用 `--project-root` 补充路径（可重复，不是项目筛选器）。命令不会扫描或删除未受管的副本。

同组新安装全部验证通过后才卸载旧名；验证包括包的 SHA-256、安装内容和状态记录，不会代你在宿主中调用技能。想先测试实际调用，可用 `--keep-old` 保留旧名，确认可用后再运行普通迁移。中断后重新预览，符合计划的已安装新名会被复用；遇到未登记的占用路径则保留现场并提示。迁移不会更新项目里的调用名或清缓存。

也可手动按原平台及作用域安装新名，确认可用后用 `atkits uninstall <旧名>` 卸载；不要手动改 `state.json`。旧 Release 保留，但不再出现在新版远端清单中。

插件内置技能不单独安装：升级到含新调用名的插件版本后，更新引用即可。插件本身仍按原资产名安装和更新；历史插件版本保留原来的调用名。

## 外部技能收藏

外部技能保存在 `favorites.yaml`，例如：

```yaml
external_skills:
  pdf:
    source: openai/skills
    description: 读取、生成和检查 PDF 文档
```

新增收藏时，优先从上游对应技能的 `SKILL.md` 的 `description` 提炼一句简体中文简介；必要时核对正文，没有 `SKILL.md` 时查阅该技能的 README 或官方说明，不用整个仓库的介绍代替。简介只写已核实的核心用途。

审查时列出拟登记的简介和出处（原文链接及对应字段或章节）；无法核实时，先询问用户，不凭名称猜测。确认后将简介写入 `external_skills.<name>.description`。旧 catalog 缺少简介时，`atkits list --remote` 显示「—」，不会在列出时临时抓取上游。

安装时 `atkits` 委托 `npx skills add`，但安装后必须验证目标目录存在 `SKILL.md`。
外部技能不进入本仓库，不参与版本管理。

`favorites.yaml` 的改动推送或合并到 `main` 后，GitHub Actions 的 **Refresh Catalog** 工作流会自动重建远端 `catalog.json`。等工作流通过后，用 `atkits list --remote` 查看新收藏；不需要打标签或升级 CLI。版本发布成功后也调用同一个刷新任务。

## Editable 开发安装

```bash
atkits install ./skills/mk-character-design --editable --platform codex
```

Editable 安装会把平台目录链接到当前工作目录，适合本地开发。
它不参与远端版本更新，也不会被 `cache prune` 清理。

## 本地目录

```text
~/.atkits/
├── config.toml
├── state.json
├── registry/catalog.json
├── packages/
├── downloads/
├── backup/
├── locks/
├── logs/
└── tmp/
```

`ATKITS_HOME` 可覆盖根目录。

## 安全规则

- 私有 Release 下载需要只读 token。
- 跨主机 302 重定向会剥离 Authorization。
- 所有包校验 SHA-256。
- tar 解包拒绝路径穿越、symlink、hardlink 和设备文件。
- 真实用户目录替换前进入 `~/.atkits/backup/`。
- `cache prune` 不清理 backup 和 editable source。
- Windows 创建符号链接如果遇到 `WinError 1314`，会提示使用 `--method copy` 重试，不会自动切换方式。

## 开发

```bash
uv sync --group dev
uv run pytest
uvx ruff format src tests scripts
uvx ruff check src tests scripts
uv build
```

详细架构见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，
设计决策与历史见 [docs/DESIGN.md](docs/DESIGN.md)。
