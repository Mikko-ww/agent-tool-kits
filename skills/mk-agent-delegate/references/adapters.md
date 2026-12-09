# CLI 适配器与本地配置

## 进程环境：保留运行所需，不复制整份终端环境

relay 直接启动本机 Worker，不主动读取 shell 启动文件。终端中已导出且已被 relay 继承的变量，才可能按以下规则传入 Worker。桌面宿主、不同终端或不同运行沙箱的变量可见性可能不同。

- **基础变量**：继承已有的 `PATH`、用户目录、临时目录、区域设置及平台所需的系统路径。不会默认传通用凭据、代理或任意前缀的变量。
- **内置 Agent 变量**：只传当前 Worker 的配置目录和已知认证／路由变量。Grok 保留如 `GROK_HOME`、`XAI_API_KEY`、模型端点；Codex 保留如 `CODEX_HOME`、`CODEX_API_KEY`、`OPENAI_API_KEY`、`OPENAI_BASE_URL`；Claude 保留如 `CLAUDE_CONFIG_DIR`、`ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_BASE_URL`。完整列表见 `scripts/relay.py` 中的 `AGENT_WORKER_ENV`。
- **用户自定义变量**：如果选定的代理、CA、云厂商认证或自定义模型提供方依赖其他环境变量，在该 Worker 的 `env_allowlist` 中写变量名。网关地址和对应认证变量应成组保留，避免切换端点或认证来源。
- **续聊**从当前进程和当前配置重建环境，不使用上一轮的环境快照。`doctor --no-probe` 可报告额外配置里缺失的变量名，不检查凭据是否有效。版本探测不传认证变量。

示例：

```bash
python3 <RELAY> config set --agent-default <agent> --env-allowlist TEAM_GATEWAY_TOKEN,HTTPS_PROXY
python3 <RELAY> config set --agent-default <agent> --env-allowlist ""
```

该命令替换当前 Worker 的额外名单；空字符串清除额外名单，不移除内置变量。relay 不会把环境变量值填入配置、简报、argv 或诊断字段。**这不是凭据隔离**：Worker 可以访问它收到的变量，也可能访问当前文件权限允许读取的本机配置；应审查 Worker 自己生成的日志，不公开可能含源代码或凭据的输出。

## 自动探测与本地状态

可通过 `MK_DELEGATE_GROK_BIN`、`MK_DELEGATE_CODEX_BIN`、`MK_DELEGATE_CLAUDE_BIN` 指定可执行文件路径。否则检查 `PATH`，再检查各平台常用的安装目录。CLI 必须已安装并能以获准的认证方式登录；不自动安装第三方适配器。

配置默认位于 `$XDG_CONFIG_HOME/mk-agent-delegate/config.jsonc`（未设置时使用 `~/.config`），Windows 使用 `%APPDATA%`。可通过 `MK_DELEGATE_CONFIG` 覆写。状态默认写入本机缓存根目录下的 `mk-agent-delegate`，用 `MK_AGENT_DELEGATE_HOME` 覆写。Linux 未覆写时 worktree 优先使用 `$XDG_RUNTIME_DIR` 下的专用目录，其次使用本机临时目录下按用户隔离的目录。

`ro` 默认沿用通用优先级，可用 `config set --ro-priority <agents>` 单设。未启用的 Worker 默认不启动；`--allow-disabled` 是一次性例外，只有用户明确同意后才使用。配置无效时不派活。

## 原生权限映射

| Worker | `ro` | `edit` / `auto` |
| --- | --- | --- |
| Grok Build | 原生 `plan` | 显式启用原生沙箱和 Git 拒绝规则，不使用绕过权限模式 |
| Codex CLI | `read-only` | 新任务使用原生非交互工作区模式；续聊显式指定 `workspace-write` 并禁止自动升级权限 |
| Claude Code | 原生 `plan` | 使用原生 `acceptEdits` / `auto` 和 Git 拒绝规则 |

这些配置不是通用 OS 隔离承诺；验证实际 CLI 版本、宿主沙箱与目标仓库信任状态。规则拒绝和补丁核对不能替代禁止越权的沙箱。非交互 CLI 可能加载项目设置或 hooks，只在可信项目运行。

若探测显示无网络、沙箱受限或版本不适配，不要用扩大权限来绕过。使用满足当前授权的 CLI，或停止并说明限制。

## 为什么暂不启用 ACP

协议审批只能处理适配器发来的权限请求，不能限制适配器进程本身。金库版禁止 relay 启动或续聊 ACP 任务；保留 `scripts/acp_client.py` 中的协议辅助代码和读取历史日志的能力，包内不提供 ACP 进程启动器。既有 ACP 会话不可迁移到 CLI 续聊。

- 新任务如需临时覆盖旧的 ACP 设置，必须**明确**指定 `run --transport cli`。
- 持久调整可使用 `config set --default-transport cli`，或用 `config set --agent-default <agent> --transport default` 清除单个 Worker 的旧覆盖。
- `inspect --events` 仍可查看历史 ACP 日志；新任务不再产生 ACP 日志。

## 补丁与清理

`diff.patch` 会略过部分新文件（例如超限大文件、二进制、软链接）；Git 忽略项也不会出现在常规补丁中。若 worktree 有残留内容或 HEAD 相对创建基线移动，默认不删。清理失败时不递归删除、不运行全仓库 `git worktree prune`，并保留任务记录用于恢复。
