# multi-vendor-AI (`mvai`)

日常开发从 Codex 开始。主会话负责需求、取舍、集成与验收。独立调研、设计、编码和测试可直接并行派给多个 Gemini。Claude Opus 用于前端定调、标杆组件和局部精修。小任务直接在当前会话完成，只有需要分工时才派发。

## 日常用法

```bash
mvai doctor                                      # 检查本机登录、额度接口和 API 配置
mvai quota                                       # 三方额度、消耗趋势与本次建议
mvai code --repo . < task.md                     # 根据订阅额度选 GPT 或 Gemini
mvai code --vendor gemini --repo . < task.md     # 明确交给 Gemini
mvai critique --vendor gemini --file plan.md     # 让 Gemini 挑战 GPT 的方案
mvai review --staged --vendor auto --author gpt  # Gemini 交叉审查
mvai review --staged --vendor auto --author gemini  # GPT 交叉审查并记录回执
mvai review --staged                             # 默认 GPT 订阅审查，适用于提交门禁
mvai claude-ui --mode anchor --workspace . \
  --files package.json src/app/page.tsx --prompt "建立 DESIGN.md 并实现首屏样板"
```

`code`、`review` 和 `critique` 均支持 `--vendor auto|gpt|gemini|api`。**旧版 Wenvel API 调用需显式指定 `--vendor api`**。订阅失败时不会自动切换到付费 API，也不会将失败的编码任务自动交给另一家重做。

- `code` 默认 `auto`。先查额度，按下表选择一次执行者。自动模式可能将任务和目标工作区交给任一订阅。需限定供应商时显式指定 `--vendor`。
- `review` 和 `critique` 默认 `gpt`。选 `auto` 时按 `--author` 指定的作者选择另一家，默认作者为 GPT。对方额度不足时停止。评审在临时目录运行，差异和方案通过标准输入传入。
- `claude-ui` 在 Antigravity 内使用 ConversationService，其他环境通过本机 agy 同步执行。`--no-wait` 仅支持 ConversationService。Claude 只接收指定的设计任务，后续页面复用 `DESIGN.md` 和样板。

## 额度与分流

`mvai quota` 中 `codex` 来自 CPA，`gpt_api_gate` 单独表示 API 密钥配置情况。默认查询 `https://api.wenvel.com/cpa-quota/api/summary`。Gemini 和 Claude 优先使用 CPA 的实时摘要。摘要不可用时可回退到本机 `agy usage --json`。指定账号或设定 `MVAI_DISABLE_LOCAL_AGY_USAGE=1` 时不回退。订阅百分比按各自窗口判断，不跨套餐相加。

| 条件 | 自动编码决策 |
|---|---|
| 两家均正常 | 优先 GPT |
| 任一已知窗口 ≤10%，账号被阻止，仅有缓存或全部窗口未知 | 不自动选择该订阅，两家均不可选时停止 |
| 剩余 ≤15%，按历史速度预计撑不到重置，或一次平均编码后可能进入 10% 保留区 | 优先交给正常的另一家。10 分钟内即将重置的窗口免于这一档分流 |
| 重置时间未知，剩余 ≤30% 且预计 3 小时内用完 | 同样优先分流 |
| Claude 任一窗口 ≤10%、缺失、不可用或只拿到缓存 | 返回退出码 20，获得用户确认后才可加 `--confirm-low-quota` |

`routing.code` 和 `routing.review` 是按额度推荐的执行者和另一家评审者，`routing.ui` 仅用于明确要求的设计任务。实际登录和工具可用性见 `doctor`。已经运行的会话不会自动转移。

### 本机统计

`quota` 和订阅任务会采样。数据保留 30 天，默认位于 `~/.cache/mvai/usage.sqlite3`，可通过 `MVAI_CACHE_DIR` 修改。库中包含账号标识摘要、窗口、时间、剩余百分比、重置倒计时和任务类型及差值，不写令牌、账号名、提示词或代码。

- `usage.<vendor>.week` 和 `5h` 分开统计。`observed_24h_pp` 汇总最近 24 小时相邻可比样本的降幅，单位为百分点。重置、额度回升或间隔超过 6 小时会切断趋势。
- 最近 24 小时内同一连续区间至少 3 个样本且跨度满 1 小时后，按线性速度计算 `pp_per_day` 和 `exhaust_in_min`。有重置时间时才判断 `lasts_until_reset`。缺失值为 `null`。
- `usage.<vendor>.tasks` 按同一账号和窗口的起止时间估算，重叠的已记录区间全部排除。多任务批次仅记一次 `batch`，不摊给子任务。缺少起始时间的旧成本记录不参与估算。单项编码满 3 次后均值参与分流。外部会话、采样延迟和上游取整仍会影响差值，不能当作精确计费。各任务的 `usage` 另由 AGY 返回。
- 老版 CPA 未提供 Codex 重置时间。仓库 `cpa_quota_patch` 中的服务端补丁可将上游窗口的重置时间带入摘要。`long_window=monthly` 时兼容字段 `week_pct` 对应月窗口。

Linux 用户可以启用随用户会话运行的半小时采样，要求 `~/.local/bin/mvai` 可用。

```bash
install -D -m644 systemd/mvai-quota.{service,timer} -t "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now mvai-quota.timer
systemctl --user start mvai-quota.service
systemctl --user list-timers mvai-quota.timer
```

停止定时采样可运行 `systemctl --user disable --now mvai-quota.timer`。

## 认证和配置

- **GPT 订阅** 使用 `codex login` 登录 ChatGPT。模型采用 Codex 默认值，可传 `--model`。显式二进制路径使用 `MVAI_CODEX_BIN`。
- **Gemini 和 Claude** 使用本机已登录的 `agy`。可设置 `MVAI_AGY_BIN`、`MVAI_GEMINI_MODEL` 和 `MVAI_CLAUDE_MODEL`。Gemini 默认 `gemini-4-neon-high`。
- **CPA** 使用 `~/.config/mvai/cpa_quota.token` 或 `MVAI_QUOTA_TOKEN`。默认只读地址为 `https://api.wenvel.com/cpa-quota/api/summary`，可用 `MVAI_QUOTA_URL` 覆盖。多账号时使用 `MVAI_CODEX_ACCOUNT` 和 `MVAI_ANTIGRAVITY_ACCOUNT` 指定对应账号标题。它们只选择统计对象，请确保和本地登录一致。
- **Wenvel API** 使用 `~/.config/mvai/gpt_api.key`、`wenvel_api.key` 或 `MVAI_GPT_API_KEY`。默认 `https://api.wenvel.com/v1`、`gpt-6.3-astra`、`high`。可设置 `MVAI_GPT_API_BASE`，API 评审还支持 `MVAI_GPT_MODEL` 和 `MVAI_GPT_REASONING_EFFORT`。密钥文件权限建议 `0600`，不入库。

## 提交门禁

Antigravity 会话通过 `mvai arm`、`mvai disarm` 控制，仓库也可放置 `.mvai-enforce`。默认放行。`mvai status --repo .` 查看状态。门禁启用后，敏感改动、至少两个代码文件或至少 40 行代码改动需要与暂存区匹配的 GPT 回执。Gemini 独立意见不签发、替换或重置 GPT 回执。

`mvai review --staged` 首审自动生成任务 ID。修复 P0/P1、验证并重新暂存后，以 `mvai review --staged --task <task_id>` 复审。同一任务连续两轮阻塞返回 `ESCALATE_TO_HUMAN`，交由用户裁决。人工确认后可通过 `--reset-rounds` 重审。截断的差异不能获批。索引默认关闭，仅在用户为本会话明确选择后才可使用。
