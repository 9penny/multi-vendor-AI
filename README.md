# multi-vendor-AI (`mvai`)

面向 **Gemini（无限主力总控）× Claude Opus 5.5（稀缺前端视觉总监）× GPT API（`api.wenvel.com/v1` · `gpt-5.6-sol` 代码审计与架构参谋）** 的跨品牌按需编排 CLI、全局 Skill 与会话级智能提交门禁。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg">
  <img alt="mvai 跨品牌多模型按需编排架构图" src="assets/architecture.svg" width="100%">
</picture>

## 1. 日常使用方式（默认零打扰 · 显式按需点名）

默认保持 **纯 Gemini 单模型快车道**（日常普通修改、查问题、直接提交均无额外延迟与额度消耗）；仅在自然语言指令中点名时激活对应编排：

| 场景 | 自然语言触发方式 | 实际执行动作 |
| :--- | :--- | :--- |
| **日常简单任务（默认）** | 正常下指令（不带暗号） | 纯 Gemini 单模型执行，提交门禁毫秒级直通（`allow`） |
| **写完代码异构把关** | `“…改完让 GPT 审一下 / 跑下 review”` | 写完后运行 `mvai review --staged` |
| **新前端定调 / 精修 UI** | `“…让 Claude 定个前端样板 / 精修下这个组件”` | 检查双窗口 `> 10%` 后派生受控 `mvai claude-ui` |
| **写前架构二审挑刺** | `“…拟好方案先让 GPT 挑挑刺”` | 动工前运行 `mvai critique` |
| **大工程全套重装编排** | 句尾带 `“用 mvai”` 或选 `@multi-vendor` | 锁定当前会话门禁（`mvai arm`），按需走完二审 + 视觉锚点 + 提交前必过 GPT 审查 |

> 若某个高危仓库希望脱离暗号常驻强制审查，可在该仓库根目录放置空文件 `.mvai-enforce`。

## 2. 核心护栏与预算契约

- **Claude Opus 5.5 水位守卫**：优先直查本机已登录 Antigravity 会话的 `agy usage --json` 实时配额（未安装或显式指定 `MVAI_ANTIGRAVITY_ACCOUNT` 时回退 `https://api.ur-zon.com/cpa-quota/api/summary`），`5h > 10%` 且 `周限额 > 10%` 静默放行；任一触线返回退出码 `20` 停机征询用户。采用 **`DESIGN.md` 视觉锚点 + 标杆组件** 模式将 Claude 额度杠杆放大 5~10 倍。
- **GPT API 统一通道**：直接调用 `https://api.wenvel.com/v1/chat/completions`，默认模型 **`gpt-5.6-sol`**、默认推理强度 **`high`**（可通过 `MVAI_GPT_API_BASE` / `MVAI_GPT_MODEL` / `MVAI_GPT_REASONING_EFFORT` 覆盖）；已移除本地 `codex-cli` 通道。
- **目标仓索引自动感知（AOCI + CodeGraph 零侵入增强）**：若目标仓库存在 `aoci.txt` / `aoci.code.txt`（及 `aoci.database.txt`）或 `.codegraph/`，`mvai critique`、`mvai review` 与 `mvai claude-ui` 会自动提取受管 FRAS 契约、1 跳 `R` 强关联对象、`S` 隐性红线以及符号调用方/受影响单测注入提示词（补齐纯 API 通道视野并节省 Codex/Claude 盲搜额度）；未建索引的仓库保持零额外开销（也可设 `MVAI_DISABLE_REPO_CONTEXT=1` 显式关闭）。
- **2 轮拉锯熔断（`ESCALATE_TO_HUMAN`）**：仅 `P0 / P1` 真缺陷阻塞合并（忽略主观 `P2`）；连续 2 轮仍有分歧立即停手交人类裁决，拒绝死循环或自动带病放行。

## 3. CLI 速查

```bash
mvai doctor                                     # 检查额度接口、GPT API 配置与 Antigravity 会话桥健康度
mvai quota                                      # 查看三方实时额度与 10% 门禁判定
mvai status --repo .                            # 查看当前会话门禁开关状态与最近一次审查回执
mvai arm                                        # 为当前 Antigravity 会话显式开启提交审查回执锁
mvai disarm                                     # 解除当前会话提交门禁锁（可带 --reset-repo 重置熔断）
mvai critique --repo . --file plan.md           # 写前架构挑刺（Oracle 二审）
mvai review --staged --repo .                   # 对暂存区执行只读对抗式审查并签发回执
mvai claude-ui --mode anchor --workspace . \
  --files src/app/page.tsx --prompt "..."       # 10% 额度守卫下派生 Claude Opus 5.5 前端任务（支持 anchor|polish|review）
```

## 4. 本机机密文件约定（均不入库，`0600`）

- `~/.config/mvai/cpa_quota.token`：`https://api.ur-zon.com/cpa-quota/api/summary` 只读 `Bearer` 令牌（供 Claude 额度回退查询；服务端 `/state/api_token.json` 仅存 `SHA-256` 哈希）。
- `~/.config/mvai/gpt_api.key`（或 `~/.config/mvai/wenvel_api.key` / 环境变量 `MVAI_GPT_API_KEY`）：`https://api.wenvel.com/v1` GPT API 密钥，用于 `mvai critique` 与 `mvai review`（默认模型 `gpt-5.6-sol`，推理强度 `high`）。
