# CLI / ACP 适配器与本地配置

## 进程环境：保留运行所需，不复制整份终端环境

relay 直接启动本机 Worker，不主动读取 shell 启动文件。终端中已导出且已被 relay 继承的变量，才可能按以下规则传入 Worker。桌面宿主、不同终端或不同运行沙箱的变量可见性可能不同。

- **基础变量**：继承已有的 `PATH`、用户目录、临时目录、区域设置及平台所需的系统路径。不会默认传通用凭据、代理或任意前缀的变量。
- **内置 Agent 变量**：只传当前 Worker 的配置目录和已知认证／路由变量。Grok 保留如 `GROK_HOME`、`XAI_API_KEY`、模型端点；Codex 保留如 `CODEX_HOME`、`CODEX_API_KEY`、`OPENAI_API_KEY`、`OPENAI_BASE_URL`；Claude 保留如 `CLAUDE_CONFIG_DIR`、`ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_BASE_URL`；Antigravity（`agy`）保留 `GEMINI_API_KEY`、`GOOGLE_CLOUD_PROJECT`、`GOOGLE_CLOUD_LOCATION`、`GOOGLE_APPLICATION_CREDENTIALS`、`CLOUDSDK_CORE_PROJECT`。完整列表见 `scripts/relay.py` 中的 `AGENT_WORKER_ENV`。
- **用户自定义变量**：如果选定的代理、CA、云厂商认证或自定义模型提供方依赖其他环境变量，在该 Worker 的 `env_allowlist` 中写变量名。网关地址和对应认证变量应成组保留，避免切换端点或认证来源。
- **续聊**从当前进程和当前配置重建环境，不使用上一轮的环境快照。`doctor --no-probe` 可报告额外配置里缺失的变量名，不检查凭据是否有效。版本探测不传认证变量。

示例：

```bash
python3 <RELAY> config set --agent-default <agent> --env-allowlist TEAM_GATEWAY_TOKEN,HTTPS_PROXY
python3 <RELAY> config set --agent-default <agent> --env-allowlist ""
```

该命令替换当前 Worker 的额外名单；空字符串清除额外名单，不移除内置变量。relay 不会把环境变量值填入配置、简报、argv 或诊断字段。**这不是凭据隔离**：Worker 可以访问它收到的变量，也可能访问当前文件权限允许读取的本机配置；应审查 Worker 自己生成的日志，不公开可能含源代码或凭据的输出。

## 自动探测与本地状态

可通过 `MK_DELEGATE_GROK_BIN`、`MK_DELEGATE_CODEX_BIN`、`MK_DELEGATE_CLAUDE_BIN`、`MK_DELEGATE_AGY_BIN` 指定可执行文件路径。否则检查 `PATH`，再检查各平台常用的安装目录。CLI 必须已安装并能以获准的认证方式登录；不自动安装第三方适配器。Antigravity CLI（`agy`）在 CLI 模式下未显式配置或指定 `--model` 时默认使用 `gemini-4-neon-medium`（配置文件中保留 `null` 以避免阻塞 ACP）。

配置默认位于 `$XDG_CONFIG_HOME/mk-agent-delegate/config.jsonc`（未设置时使用 `~/.config`），Windows 使用 `%APPDATA%`。可通过 `MK_DELEGATE_CONFIG` 覆写。状态默认写入本机缓存根目录下的 `mk-agent-delegate`，用 `MK_AGENT_DELEGATE_HOME` 覆写。Linux 未覆写时 worktree 优先使用 `$XDG_RUNTIME_DIR` 下的专用目录，其次使用本机临时目录下按用户隔离的目录。

`ro` 默认沿用通用优先级，可用 `config set --ro-priority <agents>` 单设。未启用的 Worker 默认不启动；`--allow-disabled` 是一次性例外，只有用户明确同意后才使用。配置无效时不派活。

## 原生权限映射

| Worker | `ro` | `edit` / `auto` |
| --- | --- | --- |
| Grok Build | 原生 `plan` | 显式启用原生沙箱和 Git 拒绝规则，不使用绕过权限模式 |
| Codex CLI | `read-only` | 新任务使用原生非交互工作区模式；续聊显式指定 `workspace-write` 并禁止自动升级权限 |
| Claude Code | 原生 `plan` | 使用原生 `acceptEdits` / `auto` 和 Git 拒绝规则 |
| Antigravity CLI (`agy`) | 启用 `--sandbox` 并通过 `--settings` 拒绝 `write_file(*)` 与 `command(*)`（不传 `--mode plan`） | `accept-edits` / `auto` 配合 `--sandbox`、工作目录 `write_file(<cwd>)` 白名单与词前缀 Git 拒绝规则（`command(git push)` 等） |

这些配置不是通用 OS 隔离承诺；验证实际 CLI 版本、宿主沙箱与目标仓库信任状态。规则拒绝和补丁核对不能替代禁止越权的沙箱。非交互 CLI 可能加载项目设置或 hooks，只在可信项目运行。

若探测显示无网络、沙箱受限或版本不适配，不要用扩大权限来绕过。使用满足当前授权的 CLI，或停止并说明限制。

## ACP：显式启用的本机只读传输

- **运行范围**：本机 macOS、`sandbox-exec`、ACP v1 stdio、`ro`。暂不支持 Codex ACP、远程连接、`edit`、`auto` 权限及 `--worktree`。不接受 CLI 专用的模型、推理、轮数、预算或工具参数（包括当前 Agent 已配置的默认值）；不静默忽略预算或权限限制。
- **适配器**：Grok 使用本机 `grok agent --no-leader stdio`，不复用常驻 leader。Antigravity 使用本机 `agy acp --disable-telemetry`（默认权限模式加 `sandbox-exec` 写锁，避免 `plan` 停等方案审批）。Claude 默认走 Anthropic 官方 `claude` CLI；只有显式指定 `--agent claude --transport acp` 才会尝试 PATH 上另装的第三方 `claude-agent-acp`，且会话须支持 `plan`。不自动安装或下载适配器。
- **权限**：OS 策略限制文件写入到该任务独享的 Provider 状态目录、临时目录及 `/dev/null`；不允许写项目。relay 拒绝适配器发来的权限请求，不代为执行文件、终端或认证操作，也不注册 MCP Server。**这不是读取或网络隔离**：适配器仍可能读取其进程有权读的本机文件，并使用允许的网络。只对可信适配器与可信项目使用；宿主不允许创建沙箱时停止，不要裸跑。
- **认证**：ACP 将 `HOME`、Provider 配置及临时目录指向任务专属位置，默认依赖环境白名单中的认证变量（`agy` ACP 在隔离 `HOME` 下使用 `GEMINI_API_KEY` 或 Vertex ADC 环境变量，不会复用本机 Google OAuth 登录）。Grok 可另外显式设置 `config set --agent-default grok --acp-auth local-login`：每轮仅通过临时链接读取标准路径 `~/.grok/auth.json`，不复制凭据，不允许适配器改写原文件。检测到传入的代理、端点或认证覆盖时，会在启动前拒绝，不回显变量值；需要自定义网关时使用 `--acp-auth env` 和该网关自己的凭据。这个选项不接管自定义 `GROK_HOME`；若登录失效，先通过官方 CLI 重新认证。
- **路由**：全局默认仍是 CLI。单次用 `--transport acp`；长期用 `config set --agent-default <grok|agy> --ro-transport acp`，仅影响对应 Agent 的 `ro`，不改变写入模式或 Claude 的官方 CLI。明确的 `--transport` 优先于配置；`--ro-transport default` 清除只读覆盖。普通自动路由只能在进程启动前跳过无法找到的 Agent/传输，按优先级选择下一 Agent 的配置（见 `routing_attempts`）；显式 `--transport acp --agent auto` 只选原生 ACP（`grok`、`agy`），不自动加载第三方适配器。启动后不换 Worker、不回退到 CLI。旧配置里的通用 `transport: acp` 不会作为授权。
- **续聊**：按任务记录，用相同适配器路径、工作目录、传输和专属状态发送 `session/load`；只有适配器声明支持且恢复成功才提交追问。会话通过权限检查并进入首轮提示阶段后，即使该轮未完成，也会保留有效会话 ID 以便尝试恢复。撤销 `local-login` 后，依赖它的原任务暂停续聊。旧 ACP 任务、工作目录已迁移、或指定替代会话 ID 均不续聊，不另建会话。
- **诊断**：`doctor --no-probe` 只检查沙箱命令与适配器是否可找到，不验证实际权限、协议或认证。用 `inspect --task <id> --events` 查看本轮协议事件摘要（不写权限参数和历史回放）；截断时仍保留权限拒绝计数和已收到的结束状态。错误 stderr 留在本地。任务状态可能含会话数据，仅存于本机；按需审阅并清理。
- **Grok 协议兼容**：仅在原生 ACP 的 `session/prompt` 等待阶段，允许跳过一次实测出现的无关成功响应，记作 `grok_unrelated_prompt_result_ignored`。仍以原请求 ID 的回复为准，不重发提示、不延长超时，也不把 Grok 扩展通知当作完成；第二条无关响应仍报协议错误。

**回退到 0.1.0**：未启用新增选项的 CLI 配置可直接读取。若启用过 ACP，先用新版 relay 执行 `config set --agent-default grok --ro-transport default --acp-auth env`；其他 Agent 如果设过 `ro_transport`，也用新版逐个执行 `config set --agent-default <agent> --ro-transport default`。确认清除后再回退技能。不要用旧版续聊 ACP 任务。

## 补丁与清理

`diff.patch` 会略过部分新文件（例如超限大文件、二进制、软链接）；Git 忽略项也不会出现在常规补丁中。若 worktree 有残留内容或 HEAD 相对创建基线移动，默认不删。清理失败时不递归删除、不运行全仓库 `git worktree prune`，并保留任务记录用于恢复。
