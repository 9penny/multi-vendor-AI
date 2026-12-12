# multi-vendor-AI (`mvai`)

面向 **Gemini（无限主力总控）× Claude Opus 5.5（稀缺前端视觉总监）× GPT（`gpt-6.3-astra` 编码、代码评审和方案评审）** 的跨品牌按需编排 CLI、全局 Skill 与会话级智能提交门禁。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg">
  <img alt="mvai 跨品牌多模型按需编排架构图" src="assets/architecture.svg" width="100%">
</picture>

## 1. 日常使用方式（默认零打扰 · 显式按需点名）

日常开发由 **Gemini 调度 GPT 实现，Gemini 验收**。Gemini 把预期行为、必须保留的约束和验收方法通过标准输入交给 `mvai code --repo <目标仓库>`。该命令启动 Codex CLI，通过 MVAI 配置的 GPT API 使用 `gpt-6.3-astra` 和 `high` 推理强度。GPT 交回改动和运行证据，例如修复前后同一用例的结果、CLI 实际输出或关键页面截图。Gemini 对照原始需求验收。

`mvai` 按需提供额外评审、Claude 专项工作和提交门禁。需要跨模型二审时，根据实际作者选择另一模型。门禁启用后，非平凡改动仍须取得匹配暂存区的 GPT 回执；GPT 实现后取得的 GPT 回执只说明该快照通过了 GPT 检查。

| 场景 | 自然语言触发方式 | 实际执行动作 |
| :--- | :--- | :--- |
| **日常编码** | 正常下指令（不带暗号） | Gemini 调度 GPT 实现并验收，默认门禁放行 |
| **按需 GPT 评审** | `“…改完让 GPT 审一下 / 跑下 review”` | 写完后运行 `mvai review --staged` |
| **新前端定调 / 精修 UI** | `“…让 Claude 定个前端样板 / 精修下这个组件”` | 检查双窗口 `> 10%` 后派生受控 `mvai claude-ui` |
| **写前架构二审挑刺** | `“…拟好方案先让 GPT 挑挑刺”` | 动工前运行 `mvai critique` |
| **大工程全套重装编排** | 句尾带 `“用 mvai”` 或选 `@multi-vendor` | 锁定当前会话门禁（`mvai arm`），按需走完二审 + 视觉锚点 + 提交前必过 GPT 审查 |

> 若某个高危仓库希望脱离暗号常驻强制审查，可在该仓库根目录放置空文件 `.mvai-enforce`。

## 2. 核心护栏与预算契约

- **Claude Opus 5.5 水位守卫**：优先直查本机已登录 Antigravity 会话的 `agy usage --json` 实时配额（未安装或显式指定 `MVAI_ANTIGRAVITY_ACCOUNT` 时回退 `https://api.ur-zon.com/cpa-quota/api/summary`），`5h > 10%` 且 `周限额 > 10%` 静默放行；任一触线返回退出码 `20` 停机征询用户。采用 **`DESIGN.md` 视觉锚点 + 标杆组件** 模式将 Claude 额度杠杆放大 5~10 倍。
- **GPT 评审 API**：直接调用 `https://api.wenvel.com/v1/chat/completions`，代码评审和方案评审默认使用 **`gpt-6.3-astra`**，默认推理强度 **`high`**（可通过 `MVAI_GPT_API_BASE` / `MVAI_GPT_MODEL` / `MVAI_GPT_REASONING_EFFORT` 覆盖）。
- **目标仓索引自动感知（AOCI + CodeGraph 零侵入增强）**：若目标仓库存在 `aoci.txt` / `aoci.code.txt`（及 `aoci.database.txt`）或 `.codegraph/`，`mvai critique`、`mvai review` 与 `mvai claude-ui` 会自动提取受管 FRAS 契约、1 跳 `R` 强关联对象、`S` 隐性红线以及符号调用方/受影响单测注入提示词（补齐纯 API 通道视野并节省 Codex/Claude 盲搜额度）；未建索引的仓库保持零额外开销（也可设 `MVAI_DISABLE_REPO_CONTEXT=1` 显式关闭）。
- **2 轮拉锯熔断（`ESCALATE_TO_HUMAN`）**：仅 `P0 / P1` 真缺陷阻塞合并（忽略主观 `P2`）；同一审查任务连续 2 轮仍有分歧立即停手交人类裁决，拒绝死循环或自动带病放行。

## 3. CLI 速查

```bash
mvai code --repo . < task.md                     # 把任务交给 gpt-6.3-astra 编码并运行验收检查
mvai doctor                                     # 检查额度接口、GPT API 配置与 Antigravity 会话桥健康度
mvai quota                                      # 查看三方实时额度与 10% 门禁判定
mvai status --repo .                            # 查看当前会话门禁开关状态与最近一次审查回执
mvai arm                                        # 为当前 Antigravity 会话显式开启提交审查回执锁
mvai disarm                                     # 解除当前会话提交门禁锁（可带 --reset-repo 重置熔断）
mvai critique --repo . --file plan.md           # 写前架构挑刺（Oracle 二审）
mvai review --staged --repo .                   # 首审，JSON 返回 task_id
mvai review --staged --repo . --task <task_id>  # 同一任务修复并重新暂存后复审，沿用首次 ID
mvai claude-ui --mode anchor --workspace . \
  --files src/app/page.tsx --prompt "..."       # 10% 额度守卫下派生 Claude Opus 5.5 前端任务（支持 anchor|polish|review）
```

独立任务首次审查可省略 `--task`，也可预先指定稳定的任务名。省略时以首次 diff 的完整哈希作为任务 ID；修复改变 diff 后，传回同一 ID 才会接续轮次。通过回执始终只批准审过的完整 diff。人工裁决后，可用 `review --task <task_id> --reset-rounds` 重置该任务并复审，`disarm --reset-repo <repo>` 则重置仓库内所有任务的轮次。

## 4. 本机机密文件约定（均不入库，`0600`）

- `~/.config/mvai/cpa_quota.token`：`https://api.ur-zon.com/cpa-quota/api/summary` 只读 `Bearer` 令牌（供 Claude 额度回退查询；服务端 `/state/api_token.json` 仅存 `SHA-256` 哈希）。
- `~/.config/mvai/gpt_api.key`（或 `~/.config/mvai/wenvel_api.key` / 环境变量 `MVAI_GPT_API_KEY`）：`https://api.wenvel.com/v1` GPT API 密钥，供 `mvai code`、`mvai critique` 和 `mvai review` 使用。编码需要已安装的 Codex CLI，支持通过 `MVAI_CODEX_BIN` 指定可执行文件的绝对路径。单次编码可用 `--model gpt-6.1-sol` 切换备选模型。
