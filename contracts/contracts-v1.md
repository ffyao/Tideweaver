# 四份契约 v1（待签字）

> 状态：**草案，等队长签字后冻结**
> 规则：冻结后只能"加字段"，不能"改语义"；改语义 = 版本号 +1 + 全员通知 + 迁移说明

---

## 共同约定（先定这三条，否则后面全乱）

| 约定 | 内容 |
|---|---|
| **单一写者** | 每个字段只有一个所有者（见各表"写"列），其他人只读。读的人不许"顺手修一下" |
| **时间** | 内部一律 epoch 秒（float 允许小数），人类可读只出现在日志 |
| **编码** | 全部 UTF-8 无 BOM；读 JSON 用 `utf-8-sig`（已踩过 BOM 坑）；stdout 强制 UTF-8 |

---

## 契约 ①：状态 `state.json`（唯一可信记忆）

位置：`$ARENA_WORKSPACE/state.json`

| 字段 | 类型 | 写 | 读 | 语义 |
|---|---|---|---|---|
| `start_ts` | float | 调度器（仅初始化一次） | tick / 调度器 | 开工时刻；**未来时间戳视为异常，按 now 处理** |
| `window_s` | int | 调度器 | tick | 总窗口，默认 18000 |
| `current` | `{id, started_ts}` \| null | 调度器 | tick / agent | 当前在做的题；空表示空闲 |
| `solved` | string[] | solver.py（accepted 时） | 全员 | 已解 `unique_code`；**只追加** |
| `given_up` | string[] | agent（弃题时） | 调度器 | 已弃 `unique_code`；用于重派判断 |
| `submitted` | string[] | solver.py | solver.py | 已提交键；**去重唯一依据** |
| `finished_ts` | int | 调度器（收口时） | 报表 | 收工时刻 |
| `parked` | `{uc: {reason, ts}}` | 指挥官（`worker.py park`） | 指挥官 | 已封存的题及原因；终局才允许解封 |
| `intel` | string[] | 指挥官（`worker.py intel`） | 派活时注入 mission | 可迁移技巧，最近 20 条 |
| `audit` | `{ts, left_s, note}` | 指挥官（`worker.py audit`） | `board` 判断是否已审计 | 半场审计的一次性记录；存在即视为已审计 |

**不变式**
- `solved ⊆ submitted`（解出来一定交过）
- `current=null` 时 `started_ts` 无意义
- 任何写入必须"读-改-写"整份文件（避免并发覆盖），或在租约保护下写

**未决点 A（需要拍板）**：`submitted` 的键格式
- 方案 1（推荐）：`"<unique_code>"` —— 当前实现，简单，够用（每题 1 flag）
- 方案 2：`"<unique_code>#<flag_id>"` —— 兼容多 flag 题（平台返回 `flag_id`/`total_flag_count`）
- **推荐方案 2 的兼容写法**：仍然写 `unique_code`，但额外加可选字段 `flags: {"<uc>": ["default"]}`。这样方案 1 的读法不破。

---

## 契约 ①b：题目缓存 `challenges.json`（派生，不是权威）

`worker.py sync` 把 `solver.py list` 的结果缓存成 `[{unique_code, title, points, data_plane, is_completed}]`。
用途：同族聚类（标题去掉尾部数字）、审计清单。**权威数据永远以平台接口为准**，缓存只读不写。

## 契约 ②：黑板 `board/facts.jsonl`（只追加）

位置：`$ARENA_WORKSPACE/board/facts.jsonl`，**一行一条，永不修改**

| 字段 | 必填 | 类型 | 语义 |
|---|---|---|---|
| `ts` | ✓ | int | 写入时刻 |
| `ch` | ✓ | string | `unique_code`（**全量，不用短 id**，避免映射表） |
| `kind` | ✓ | enum | `fact` / `intent` / `fail` / `handoff` |
| `src` | ✓ | string | 写入者，如 `slot-2` / `offline-1` / `triage` |
| `text` | ✓ | string | 一句话，**不超过 200 字符**；长内容放 notes.md |
| `ttl_min` | | int | 仅 `intent` 用，过期即视为无效意图 |
| `tags` | | string[] | 如 `["blind","need-time-based"]` |
| `confidence` | | float 0–1 | 仅 `fact` 用；**没有把握就不许写 fact** |

**铁律（这条比字段重要）**
1. `fact` 只写**可复现验证过**的客观结论（"返回 302"），不写推断（"可能有 SSRF"）
2. 猜测写 `intent`；猜对了**不要改原记录**，追加一条 `fact` 引用它
3. 每条 ≤200 字符；超过的写 `notes.md` 并在 text 里给路径

**未决点 B**：`ch` 是否允许为空（跨题通用事实，如"平台 API 限流 3 次/分钟"）？
- 推荐：允许空字符串，语义为"全局事实"

---

## 契约 ③：协调 `claims/` + `handoff.md`

### 3.0 准入（spawn 前必须过）

| 指标 | 阈值（可覆盖） | 超了怎么办 |
|---|---|---|
| 内存占用 | `MAX_MEM_PCT=70` | 拒绝 spawn（exit 3），先 kill 一个 |
| load1 | `MAX_LOAD=3.5` | 同上 |
| 最近日志里 429 出现次数 | `MAX_429_RECENT=5` | 同上（说明在撞限流） |

`--force` 可绕过，但必须在 `commander-state.md` 里写清为什么。

### 3.1 租约 `claims/<unique_code>.<worker>.lock`

内容（三行文本，便于 `cat` 和 `grep`）：

```
worker: slot-2
ts: 1705908400
ttl: 1200
```

| 规则 | 内容 |
|---|---|
| 抢 | 创建该文件成功 = 抢到；已存在且未过期 = 抢不到 |
| 续 | 每 `ttl/2` 续一次（重写 ts） |
| 过期 | `now - ts > ttl` → 可被抢占；**抢占前必须先读该题的 notes.md 与黑板** |
| 释放 | 解题成功或弃题时删除自己的锁 |
| 抢占记录 | 抢占者必须在黑板追加一条 `kind=fail` 说明"接管原因"，便于复盘 |

**未决点 C**：TTL 是否按题型差异化？
- 现状：统一 1200s（20 分钟）
- 实测：平台单题 `timeout_seconds = 1800`
- **推荐**：默认 1200s，但 `queue.json` 可给单题覆盖（综合渗透类给 1800s）

### 3.2 交接 `notes/<unique_code>/handoff.md`

固定三段，**缺一段不算写完**：

```markdown
## 已确认
（可复现的客观事实，一行一条）

## 已排除
（试过且失败的方向 + 失败证据，一行一条）

## 下一步建议
（给接手者的 1–3 条具体动作，不要写"再试试"）
```

**消费方式**：调度器在重派该题时，把三段原文**拼进新 agent 的 prompt 前缀**。这是"失败可继承"的唯一实现。

---

## 契约 ④：接口（命令输入输出）

### 4.1 `solver.py` / `arena.py`

- **stdout 恰好一行 JSON**：`{"ok": true|false, ...}`
- 失败时字段：`{"ok": false, "status": <http status 或 null>, "detail": "...", "hint": "..."}`
- **禁止**在 stdout 打日志/进度（要打就 stderr）

### 4.2 退出码（唯一枚举，双方都按它分支）

| 码 | 含义 | 调用方动作 |
|---|---|---|
| 0 | 成功（submit 场景 = accepted） | 继续 |
| 1 | 失败 / rejected | 换思路，**不许原样重试** |
| 2 | 凭据或配置问题（无 token / 无 base） | 停止，修环境，不要重试 |
| 3 | 409 冲突（未 start、环境满、attempt 结束） | 先 `list` 看状态再决定 |
| 4 | attempt 已结束 | 停止一切提交 |

### 4.3 `tick.py`

- 最后一行固定：`>>> ADVICE: <phase>`
- phase 枚举：`continue` / `abandon` / `stop-new` / `wrapup` / `finish`
- **新增 phase 必须双方同意 + 版本号 +1**（调度器按枚举分支，未知值按 `continue` 处理并告警）

### 4.4 `queue.json`

```json
[{ "id": "<unique_code>", "name": "漏洞挖掘 01", "category": "web",
   "needs_env": true, "priority": 2.0, "ttl_s": 1800 }]
```

| 字段 | 语义 |
|---|---|
| `needs_env` | **新增**：决定进环境车道（≤3）还是离线车道（不占车位） |
| `priority` | 越大越先做；建议 = 预估分值 / 预估分钟 |
| `ttl_s` | 可选，覆盖默认租约时长 |

---

## 签字栏（四人确认，队长存档）

| 契约 | S1 队长 | S2 知识 | S3 工具 | S4 编排 | S5 评测 |
|---|---|---|---|---|---|
| ① 状态 | | | | | |
| ② 黑板 | | | | | |
| ③ 租约+交接 | | | | | |
| ④ 接口 | | | | | |

> 签字方式：口头确认即可，由队长在本文件末尾追加一行：`2026-12-11 全员确认 v1（含 A/B/C 三个未决点的选择：…）`

---

## 三个未决点的推荐答案（等队长拍板）

| 编号 | 问题 | 推荐 |
|---|---|---|
| A | `submitted` 键是否带 flag_id | **保持 `unique_code`，另加可选 `flags` 映射**（向后兼容） |
| B | 黑板是否允许跨题事实 | **允许**：`ch=""` 表示全局 |
| C | 租约 TTL 是否分题型 | **默认 1200s，`queue.json` 可按题覆盖**（综合渗透 1800s） |

---

# v1.1 增补（2026-12-12 接口冻结，add-only）

> 规则不变：**只加字段，不改语义**。以下 12 条是并行开发的接缝，改动它们的成本由 S1 承担。
> 未决点 A/B/C 已按 §"三个未决点的推荐答案"拍板，见文末。

## ① `state.json` 新增两段

```json
{
  "tiers":   { "smart": { "spawned": 3, "first_ts": 1797000000, "last_ts": 1797003600 } },
  "audit":   { "ts": 1797000000, "left_s": 9000, "note": "解封 uc-9" }
}
```

| 字段 | 类型 | 写者 | 读者 | 语义 |
|---|---|---|---|---|
| `tiers.smart.spawned` | int | `worker.py spawn` | board / 审计 | 全场已经开过几次 smart 工位 |
| `tiers.smart.first_ts/last_ts` | int | 同上 | 复盘 | 首次/最近一次升档时刻 |

`metrics` **不进** `state.json`，见契约 ①c。

## ①c `metrics.json`（新文件，独立写者）

位置：`$ARENA_WORKSPACE/metrics.json`。**唯一写者**：`commander/metrics.py`。

```json
{ "flags_per_min": 0.042, "abandon_rate": 0.31, "tokens_per_flag": 0,
  "duplicate_rate": 0.05, "updated_ts": 1797003600 }
```

读不到该文件时，`board` 显示 `-`，不报错。

## ② `board/facts.jsonl` 允许全局事实

`ch` 允许为空字符串 `""`，语义为"跨题通用事实"（平台限流、镜像缺工具、通用凭据）。
读取方把 `ch==""` 的行**并入每一道题**的事实列表；`board` 单独列一段"全局"。

## ③ `claims/` 租约：三态 + 抢占留痕

```text
# claims/<uc>.<worker>.lock
worker: w2
ts: 1797000123
ttl: 1200
```

| 动作 | 规则（v1.1 生效） |
|---|---|
| 续期 | runner **每轮开头**重写 `ts`；运行期由 runner 内部 **60s 心跳**兜底 |
| 过期 | `now - ts > ttl` → 可被抢 |
| 抢占（已过期） | 直接允许，抢占者**必须**写一条 `kind=fail`，`src=<抢占者>`，text 说明接管原因 |
| 抢占（未过期） | **必须 `--force`**，同样写 `kind=fail` |
| TTL 覆盖 | `queue.json` 的 `ttl_s` 优先于 `spawn --budget` 默认值 |

## ④ `queue.json` 双文件

| 文件 | 写者 | 内容 |
|---|---|---|
| `queue.json` | **只有 `triage`** | 分诊精修：`category` / `needs_env` / `priority` / `estimate_min` / `ttl_s` |
| `queue.sync.json` | 只有 `worker.py sync` | 平台基线：`id/name/points/data_plane/is_completed` |

commander 读 `queue.json`；不存在时退回 `queue.sync.json`。

`category` 枚举固定：`web | pwn | crypto | rev | misc | mixed`。

## ⑤ 插话 `inbox.jsonl`：seq 对账（破坏性最小化）

```json
{"seq": 7, "ts": 1797000123.5, "src": "commander", "text": "换源码审计角度"}
```

| 规则 | 内容 |
|---|---|
| 写者 | 只有 `worker.py msg`；`seq = max(已有 seq) + 1` |
| 读法 | runner 只取 `seq > status.last_seq` |
| 送达即 ack | 一轮开始时把已喂入的最大 seq 写进 `status.last_seq`（同一轮重启不会重复喂） |
| 兼容 | 老行没有 `seq` 时按行号兜底，不重复执行历史插话 |

`status.json` 的 `inbox_consumed` 字段**废弃**，改读 `last_seq`（保留写入以兼容旧读者）。

## ⑥ 收口产物：`summary.md` + `closeout.py`

新模块 `commander/closeout.py`，写者唯一。`summary.md` 固定四段标题（便于 grep）：
`## 结果` / `## 时间线` / `## 每题` / `## 遗留`。

收口顺序（固定）：**杀 worker → 补交未提交 → `solver.py finish` → 写 summary**。
`finish` 失败**不阻塞**：记 `log.jsonl` 一条，`summary.md` 标 `finish 未确认`。

### ⑥b 待补交 `pending-submissions.jsonl`（v1.2 add-only）

位置：`$ARENA_WORKSPACE/pending-submissions.jsonl`，一行一条 JSON：

```json
{"ts": 1797000123, "unique_code": "01a...", "flag": "rwctf{...}", "flag_id": "f2"}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `ts` | ✓ | 写入时刻 epoch 秒 |
| `unique_code` | ✓ | 题目标识 |
| `flag` | ✓ | 已确认但尚未成功提交的 flag |
| `flag_id` |  | 多 flag 题用于去重；缺省时同题多条会被 closeout 标 `missing_flag_id` 跳过 |

**写者**：`solver.py pending <uc> <flag> [--flag-id ID]`（worker 显式调用；不访问网络、不需要凭据）。
**读者**：`closeout.py`。收口时按 `flag_id` 去重，先 `start` 再 `submit`；已 `solved` 或已确认的跳过。

## ⑦ `solver.py` 只加不破

| 项 | 规则 |
|---|---|
| 退出码 | 枚举 0/1/2/3/4 **不变** |
| 401 处理 | 若配置了 `ARENA_TOKEN + CYBER_ARENA_ATTEMPT_ID`，重换 solver token **最多 1 次**；仍失败退出 2 |
| 429 处理 | 指数退避 1/2/4s，**最多 3 次**；最终仍 429 退出 1 |
| 新增字段 | 失败 JSON 可加 `retry_after_s`，属于"加字段" |

## ⑧ `toolbox/` 取代 `playbooks/`

| 项 | 内容 |
|---|---|
| 目录 | `/opt/agent/toolbox/`（镜像内），仓库内 `agent/toolbox/` |
| 文件 | `ENVIRONMENT.md`（环境卡，注入任务书）· `inventory.md`（工具+版本+最小命令）· `limits.md`（硬限制） |
| **禁止** | 不写打法/顺序/策略建议 —— 打法由模型自行发散 |
| 注入 | 每份任务书顶部注入 `ENVIRONMENT.md` 全文（≤12 行）；细节由 worker 按需 `cat` |

## ⑨ 测试契约

| 套件 | 覆盖 | 硬要求 |
|---|---|---|
| `test_solver.py` | solver 通道 | 自带 `MAX_MEM_PCT/MAX_LOAD` 宽松值 |
| `test_commander.py` | worker/watchdog | 同上；连跑 3 次必须稳定 |
| `test_steering.py` | msg/seq/档位/租约 | 同上 |
| `test_playbooks.py` | **废弃**，改为 `test_toolbox.py`：环境卡注入 + 三份文件存在 + 不含打法关键词 | 新增 |

## ⑩ 版本与违约

- 本增补为 **v1.1（add-only）**，不改任何 v1 字段语义
- 未登记字段由 `ops/contracts_check.py` 判**失败**（不是告警）
- 变更记录追加到 `contracts/CHANGELOG.md`

## 未决点拍板（v1.1）

| 点 | 决定 |
|---|---|
| A `submitted` 键 | 主键仍为 `unique_code`；新增可选 `flags: {"<uc>": ["default", ...]}` 兼容多 flag；去重先看 `flags`，无则退回老逻辑 |
| B 跨题事实 | **允许**，`ch=""` 表示全局事实 |
| C 租约 TTL | 默认 **1200s**，`queue.json` 的 `ttl_s` 按题覆盖（综合渗透 1800s） |
