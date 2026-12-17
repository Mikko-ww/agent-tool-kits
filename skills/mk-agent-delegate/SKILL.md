---
name: mk-agent-delegate
description: 用户希望当前 Agent 通过本机 Grok Build、Codex CLI、Claude Code 或 Antigravity CLI（agy）委派代码调研、功能实现、重构、测试或交叉评审时使用。支持无头 CLI、按 Agent 启用只读 ACP、自包含简报、任务续聊及 Git worktree 协作；未获授权时不启动外部 Worker。
metadata:
  version: 0.3.0
---

# Coding Agent 委派

当前 Agent 负责拆解、授权核对、验收和交付。Worker 只执行自包含的子任务，不负责决定需求、提交、推送或发布。以下命令的 `<RELAY>` 指本技能目录下的 `scripts/relay.py`，运行需 Python 3.11+；worktree 功能另需 Git。

## 派发前：确认边界

- **先确认授权。** 只有用户明确委托外部 Worker，且宿主允许该 Worker、仓库路径、文件操作与网络访问时才派活。主控不能借 Worker 或二次调用扩大授权。首次让某个服务处理私有仓库时，确认允许该服务处理项目内容；只将完成任务所需的信息放入简报，不附凭据或无关历史。
- **禁止嵌套。** 当前进程有 `MK_AGENT_DELEGATE_ACTIVE=1`、父任务标记或位于托管 worktree 时，Worker 自己完成任务，不再调用 relay。用户可用 `MK_AGENT_DELEGATE_MAX_DEPTH=0` 完全关闭委派。
- **选最小权限。** `ro`（默认）用于调研、分析和评审；`edit` 用于获准的修改；`auto` 仅在授权范围内用于需反复构建和测试的任务。两个及以上写入型任务并行时，每个任务都用独立 `--worktree`。worktree 隔离改动，不隔离进程、凭据或 Git 元数据。
- **只在可信环境运行。** CLI 依赖 Worker 原生权限和宿主限制。ACP 限 macOS 本机只读任务，须显式启用（逐次参数，或为原生 ACP Agent 单独配置）；限制进程写入，但不隔离所有读取和网络。ACP 任务开始后不换 Agent 或 transport。

## 1. 核对本机 CLI 与配置

```bash
python3 <RELAY> doctor --no-probe
python3 <RELAY> config show
```

`doctor --no-probe` 只检查配置与可执行文件，不运行 Worker；如需核对二进制版本且有授权，可去掉 `--no-probe`。`available` 不代表认证或沙箱已验证。

默认路由为 `grok > claude > codex > agy`；用户显式指定优先，其次是本地配置。首次无配置时，确认启用名单及顺序后再写入；无需变更时不要自动写用户配置。按 Agent 可配置额外透传的**变量名**，不写变量值：

```bash
python3 <RELAY> config set --enabled grok,claude --priority grok,claude
python3 <RELAY> config set --agent-default <agent> --env-allowlist TEAM_GATEWAY_TOKEN,HTTPS_PROXY
```

只想让 Grok 或 Antigravity（`agy`）的只读任务使用原生 ACP 时，可用 `config set --agent-default <grok|agy> --ro-transport acp`；其余 Agent 和写入任务继续使用 CLI。启用 ACP 不会自动复用 Grok 或 Antigravity 的登录文件。具体认证方式、路由和安装边界见[适配器说明](references/adapters.md)。

## 2. 准备简报并派活

Worker 看不到历史对话。按[简报模板](references/brief-template.md)写明目标、允许修改的路径、禁止操作、验收命令及回执格式。简报和工具输出可能落盘，不放 API Key、Token 或无关个人信息。

```bash
# 按优先级和各 Agent 的只读传输设置自动选择
python3 <RELAY> run --agent auto --cwd <repo> --brief <brief-file>

# 单任务实现，变更留在独立 worktree
python3 <RELAY> run --agent <agent> --mode edit --worktree --cwd <repo> --brief <brief-file>

# 单次明确使用 Grok 的原生只读 ACP
python3 <RELAY> run --transport acp --agent grok --cwd <repo> --brief <brief-file>
```

不要让 Worker 执行 `git commit`、`git push` 或破坏性 Git 操作。必要时由主控批准并执行自己的后续操作。使用 worktree 时，Worker 从已提交的基线开始，不会继承主工作区未提交的改动。

## 3. 检查结果和按需续聊

先看 `status`、`policy_warnings`、`summary`、`changed_files`、`skipped_untracked_files`、`pre_existing_dirty_files` 和 `has_patch`。不能将 `status: ok` 当作权限检查与验收通过。

```bash
python3 <RELAY> inspect --task <task-id> --diff
python3 <RELAY> inspect --task <task-id> --full-message
python3 <RELAY> resume --task <task-id> --brief <followup-file>
```

续聊需有记录的会话 ID，沿用对应 Agent 与 transport，用当前配置重新计算环境变量。CLI 默认沿用原权限；未获明确授权不提高权限。ACP 只恢复该任务自己的会话，适配器不支持或恢复失败时停止；旧版无沙箱任务不可续聊，既有日志仍可检查。

## 4. 合入与清理

审查补丁，先运行 `git apply --check`，再按授权合入和验证。补丁可能不包含二进制、大文件、软链接和忽略项；须确认这些文件是否需要单独保留。清理前检查 worktree 与基线：

```bash
python3 <RELAY> cleanup --task <task-id>
```

默认保留包含改动、未跟踪或忽略文件、或 HEAD 已移动的 worktree，即使补丁已合入别处。只有确认所需内容已保留，且用户明确授权丢弃该 worktree 内剩余改动时，才加 `--discard-worktree-changes`。删除任务日志需另传 `--purge`；清理失败会保留日志与元数据。
