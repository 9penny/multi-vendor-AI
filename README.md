# muti-vendor-AI (`mvai`)

面向 **Gemini（无限主力总控）× Claude Opus 5.5（稀缺前端视觉总监）× GPT / Codex（只读代码审计与架构参谋）** 的跨品牌编排 CLI、全局 Skill 与智能提交回执门禁。

## 核心设计契约

1. **预算倒置编排**：
   - **Gemini**：担任主控会话、全仓检索、后端胶水、单测闭环，并依据 `@DESIGN.md` 批量扩写常规前端页面。
   - **Claude Opus 5.5（`mvai claude-ui`）**：经 Antigravity 本地 `ConversationService` 受控派生；仅负责制定 `DESIGN.md` 视觉锚点、标杆样板页及关键组件精修。调用前自动检查 `api.ur-zon.com/cpa-quota/api/summary`，**`5h <= 10%` 或 `周限额 <= 10%` 时暂停并征询确认（退出码 `20`）**。
   - **GPT / Codex（`mvai review` / `mvai critique`）**：本地 Linux 原生 `codex exec -s read-only --ephemeral --output-schema` 与 `api.ur-zon.com` 双通道自动互备（仅双双 `<= 10%` 时退出码 `20` 通知用户）。按改动规模动态挂 `medium / high / xhigh` 推理档位（不动 `~/.codex/config.toml`），只读不改盘，内置 **2 轮拉锯熔断（`ESCALATE_TO_HUMAN`）**。
2. **智能提交门禁（`hooks.json`）**：
   - 仅拦截 `git commit`；纯文档或单文件 `< 40` 行非敏感小改动毫秒级直通；多文件或敏感路径改动须持有当前 Diff 的 `mvai review` 已审回执戳方可提交（支持 `MVAI_SKIP_REVIEW=1` 或 `--no-verify` 逃生舱）。

## 常用命令

```bash
mvai doctor                                     # 检查额度接口、Linux codex 与 Antigravity 会话桥健康度
mvai quota                                      # 查看三方实时额度与 10% 门禁判定
mvai critique --repo . --file plan.md           # 写前架构挑刺（Oracle 二审）
mvai review --repo .                            # 写后跨模型只读对抗式审查并签发提交回执
mvai claude-ui --mode anchor --workspace . \
  --files src/app/page.tsx --prompt "..."       # 10% 额度守卫下派生 Claude Opus 5.5 前端任务
```

## 本机机密文件约定（均不入库，`0600`）

- `~/.config/mvai/cpa_quota.token`：`https://api.ur-zon.com/cpa-quota/api/summary` 只读 `Bearer` 令牌（服务端 `/state/api_token.json` 仅存 SHA-256 哈希）。
- `~/.config/mvai/urzon_api.key`（可选）：`https://api.ur-zon.com/v1` New API 密钥，配置后自动作为方案二审首选与本地 Codex CLI 的热备兜底通道。
