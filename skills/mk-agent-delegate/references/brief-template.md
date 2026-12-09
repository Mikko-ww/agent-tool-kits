# 任务简报模板（Brief Templates）

被委派的 Worker **没有主控大脑的历史对话记忆**。简报只写完成任务所需的上下文；不要加入访问凭据、无关历史或未授权的私有资料。

---

## 模板 1：功能实现 / Bug 修复（`--mode edit` 或 `auto`）

```markdown
# Task: <一句话清晰目标>

## Context
- 项目背景：<2-3 句话说明模块用途与现状>
- 相关文件：
  - `path/to/file_a.ts` — <作用>
  - `path/to/file_b.ts` — <作用>
- 已确认的接口/契约：<函数签名、数据结构、API 约定等>

## Requirements
1. <具体要求 1>
2. <具体要求 2>
3. <边界条件或错误处理要求>

## Scope & Guardrails
- 允许修改：`src/feature/`、`tests/feature/`
- 禁止修改：无关模块、锁文件、CI 配置
- 不要执行 `git commit` 或 `git push`

## Verification
完成后请运行以下命令并汇报结果：
- `<例如: pytest tests/test_feature.py>`
- `<例如: npm run typecheck>`

## Expected Summary
结尾请按以下结构汇报：
- Outcome（完成情况）
- Files Changed（改动文件与简述）
- Verification（实际运行命令与结果）
- Risks / Open Questions（遗留风险或待确认点）
```

---

## 模板 2：只读调研 / 架构分析（`--mode ro`）

```markdown
# Investigation: <要查清的核心问题>

## Questions to Answer
1. <问题 1>
2. <问题 2>

## Starting Points
- 入口文件或关键词：`path/to/entry`, `SymbolName`

## Constraints
- 只读调研，严禁修改或创建任何文件。
- 所有结论必须附带具体文件路径与行号证据，禁止猜测。

## Expected Output
- 结论摘要（3-5 条要点）
- 关键调用链 / 数据流（带 `file:line`）
- 建议方案对比（如适用）
```

---

## 模板 3：独立 Code Review（`--mode ro`）

```markdown
# Code Review Request

## Target
- 评审范围：<分支 diff / 指定文件列表 / 附带的补丁路径>
- 需求意图：<这段改动本来要解决什么问题>

## Review Focus
1. 正确性与边界条件（空值、并发、异常路径）
2. 安全与权限风险
3. 与现有代码规范、类型约束和架构边界的一致性
4. 测试覆盖是否充分

## Constraints
- 只读评审，严禁修改文件。
- 仅报告真实问题，按 Severity（P0/P1/P2）分级，并给出 `file:line` 与具体修复建议。
```

---

## 模板 4：返工 / 多轮追问（用于 `relay.py resume`）

```markdown
# Follow-up / Review Feedback

上一轮审查发现以下问题，请在当前会话基础上直接修正：

1. [必须修复] `<file:line>` — <具体问题描述与期望行为>
2. [必须修复] `<验证失败的报错信息摘要>`

修正后重新运行 `<验证命令>`，并仅汇报本轮新增改动与验证结果。
```
