# 运行时契约 v1.4

本文件定义 Tideweaver 各组件之间的文件格式与命令接口。契约遵循 **add-only** 演进：可以新增可选字段和命令，不修改已有字段语义；破坏性变更必须提升版本号并记录到 [`CHANGELOG.md`](CHANGELOG.md)。

## 共同约定

| 约定 | 内容 |
|---|---|
| 单一写者 | 每个字段只有一个负责写入的模块，其他模块只读 |
| 时间 | 内部统一使用 epoch 秒（float 允许小数），人类可读时间只用于日志/报告 |
| 编码 | UTF-8 无 BOM；读取 JSON 使用 `utf-8-sig`；stdout 强制 UTF-8 |
| 原子写 | 状态 JSON 通过 `storage.write_json` 写入，保留 `.bak`；日志使用 JSONL 追加 |
| 并发 | 跨进程读写通过文件锁保护；accepted 等合并写必须锁内重读后只更新所属字段 |

## 1. 状态 `state.json`

位置：`$ARENA_WORKSPACE/state.json`

| 字段 | 类型 | 写者 | 语义 |
|---|---|---|---|
| `start_ts` | float | main / 初始化 | 开工时刻；未来时间戳按 `now` 处理 |
| `window_s` | int | main | 总窗口，默认 18000 |
| `current` | `{id, started_ts}` \| null | script 调度器 / solver | 当前题目；script 模式使用 |
| `solved` | string[] | solver.py | 已解 `unique_code`；只追加 |
| `given_up` | string[] | worker / agent | 已弃题目 |
| `submitted` | string[] | solver.py | 已提交键；去重依据 |
| `finished_ts` | int | closeout / scheduler | 收工时刻 |
| `parked` | `{uc: {reason, ts}}` | worker.py park | 已封存题目与原因 |
| `intel` | string[] | worker.py intel | 可迁移技巧，最近 20 条 |
| `audit` | `{ts, left_s, note}` | worker.py audit | 半场审计记录 |
| `tiers` | object | worker.py spawn | smart 档使用账本；仅 `SMART_ENABLED=1` 且实际启用 smart 时写入 |
| `flags` | `{uc: [flag_id...]}` | solver.py | 多 flag 题已提交的 flag_id 列表 |

不变式：

- `solved ⊆ submitted`；
- `current=null` 时 `started_ts` 无意义；
- 任何写入必须是锁内“读-改-写”，避免并发覆盖。

### 1b. 题目缓存 `challenges.json`

`worker.py sync` 缓存 `solver.py list` 的平台结果：`[{unique_code, title, points, data_plane, is_completed}]`。用于同族聚类与审计参考；权威数据始终以平台接口为准。

## 2. 黑板 `board/facts.jsonl`

位置：`$ARENA_WORKSPACE/board/facts.jsonl`，一行一条 JSON，只追加、不修改。

| 字段 | 必填 | 类型 | 语义 |
|---|---|---|---|
| `ts` | ✓ | int | 写入时刻 |
| `ch` | ✓ | string | `unique_code`；空字符串表示跨题全局事实 |
| `kind` | ✓ | enum | `fact` / `intent` / `fail` / `handoff` |
| `src` | ✓ | string | 写入者，如 `commander`、工位名 |
| `text` | ✓ | string | 一句话，≤200 字符；长内容放 `notes.md` |
| `ttl_min` | | int | 仅 `intent` 使用 |
| `tags` | | string[] | 标签 |
| `confidence` | | float 0–1 | 仅 `fact` 使用 |

规则：

1. `fact` 只写可复现验证过的客观结论，不写推断；
2. 猜测写 `intent`；猜对后追加一条 `fact` 引用它，不改原记录；
3. 每条 ≤200 字符；超过的写入 `notes.md` 并在 `text` 中给路径。

## 3. 协调 `claims/` 与 `handoff.md`

### 3.0 资源准入

`spawn` 前检查（可被环境变量覆盖）：

| 指标 | 阈值 | 超限动作 |
|---|---|---|
| 内存占用 | `MAX_MEM_PCT=70` | 拒绝 spawn（退出码 3） |
| load1 | `MAX_LOAD=3.5` | 同上 |
| 最近日志 429 次数 | `MAX_429_RECENT=5` | 同上 |

`--force` 可绕过准入，但应在 Commander 状态文件中记录原因。

### 3.1 租约 `claims/<unique_code>.<worker>.lock`

三行文本：

```
worker: w2
ts: 1797000123
ttl: 1200
```

| 规则 | 内容 |
|---|---|
| 抢 | 创建文件成功即抢到；已存在且未过期则失败 |
| 续 | 每轮开头续期；运行期按 `ttl/2` 心跳续期 |
| 过期 | `now - ts > ttl` 后可被抢占 |
| 抢占 | 抢占者必须在黑板追加 `kind=fail` 说明接管原因 |
| 未过期抢占 | 必须指定 `--force`，同样写 `kind=fail` |
| 释放 | 解题完成、弃题、kill 或预算结束时删除自己的锁 |
| TTL 覆盖 | `queue.json` 的 `ttl_s` 优先于 spawn 默认预算 |

### 3.2 交接 `notes/<unique_code>/handoff.md`

固定三段，缺一段视为未完成：

```markdown
## 已确认
（可复现的客观事实，一行一条）

## 已排除
（试过且失败的方向 + 失败证据，一行一条）

## 下一步建议
（给接手者的 1–3 条具体动作）
```

重派该题时，交接原文会拼入新任务书。

## 4. 命令接口

### 4.1 `solver.py` / `arena.py`

- stdout 恰好一行 JSON：`{"ok": true|false, ...}`；
- 失败字段：`{"ok": false, "status": <http status 或 null>, "detail": "...", "hint": "..."}`；
- stdout 不输出日志/进度；需要日志时写 stderr；
- 读取 JSON 使用 `utf-8-sig`，输出强制 UTF-8。

### 4.2 退出码

| 码 | 含义 | 调用方动作 |
|---|---|---|
| 0 | 成功（submit 场景 = accepted） | 继续 |
| 1 | 失败 / rejected | 换思路，不原样重试 |
| 2 | 凭据或配置问题 | 停止，修复环境，不重试 |
| 3 | 409 冲突（未 start、环境满、attempt 结束等） | 先 `list` 看状态再决定 |
| 4 | attempt 已结束 | 停止提交 |

### 4.3 `tick.py`

- 最后一行固定：`>>> ADVICE: <phase>`；
- phase 枚举：`continue` / `abandon` / `stop-new` / `wrapup` / `finish`；
- 未知 phase 按 `continue` 处理并告警。

### 4.4 `queue.json` 与 `queue.sync.json`

```json
[{ "id": "<unique_code>", "name": "题目名", "category": "web",
   "needs_env": true, "priority": 2.0, "ttl_s": 1800 }]
```

| 字段 | 语义 |
|---|---|
| `needs_env` | 是否需要在线环境 |
| `priority` | 越大越先做 |
| `ttl_s` | 可选，覆盖默认租约时长 |

- `queue.json` 由 `triage` 写入，包含分类、`needs_env`、`priority`、`estimate_min`、`ttl_s`；
- `queue.sync.json` 由 `worker.py sync` 写入平台基线 `id/name/points/data_plane/is_completed`；
- 读取优先 `queue.json`，不存在时退回 `queue.sync.json`；
- `category` 枚举：`web | pwn | crypto | rev | misc | mixed`。

### 4.5 模型档位

| 环境变量 | 默认 | 语义 |
|---|---|---|
| `SMART_ENABLED` | `0` | `0`：全部工位落 flash，`--tier smart` 仅作兼容别名；`1`：允许 smart 档 |
| `TIER_FLASH_MODEL` | `deepseek-flash` | flash 档模型 |
| `TIER_SMART_MODEL` | `deepseek-v4-pro` | smart 档模型 |
| `SMART_MAX_CONCURRENT` | `2` | smart 工位同时运行上限 |
| `SMART_MAX_SPAWNS` | `6` | smart 工位全场累计上限 |

- 仅在 `SMART_ENABLED=1` 且 `--tier smart` 时，工位才以 `tier=smart` 运行并计入 `state.json.tiers.smart`；
- `SMART_MAX_CONCURRENT` / `SMART_MAX_SPAWNS` 为 `0` 时等价于禁止 smart；`--force` 可绕过闸门；
- 显式 `--model M` 优先于档位映射。

## 5. 指标 `metrics.json`

位置：`$ARENA_WORKSPACE/metrics.json`，由 `commander/metrics.py` 的 `refresh` 写入。

```json
{ "flags_per_min": 0.042, "abandon_rate": 0.31, "tokens_per_flag": 0,
  "duplicate_rate": 0.05, "updated_ts": 1797003600 }
```

读不到该文件时 `board` 显示 `-`，不报错。

## 6. 插话 `inbox.jsonl`

```json
{"seq": 7, "ts": 1797000123.5, "src": "commander", "text": "换源码审计角度"}
```

| 规则 | 内容 |
|---|---|
| 写者 | `worker.py msg`；`seq = max(已有 seq) + 1` |
| 读法 | runner 只取 `seq > status.last_seq` |
| 送达确认 | 轮次开始时把已消费的最大 seq 写入 `status.last_seq` |
| 兼容 | 缺少 `seq` 的旧行按行号兜底 |

`status.json.inbox_consumed` 已废弃，改读 `last_seq`。

## 7. 待补交 `pending-submissions.jsonl`

位置：`$ARENA_WORKSPACE/pending-submissions.jsonl`，一行一条 JSON：

```json
{"ts": 1797000123, "unique_code": "01a...", "flag": "rwctf{...}", "flag_id": "f2"}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `ts` | ✓ | 写入时刻 epoch 秒 |
| `unique_code` | ✓ | 题目标识 |
| `flag` | ✓ | 已确认但尚未成功提交的 flag |
| `flag_id` | | 多 flag 题去重；缺省时同题多条会标 `missing_flag_id` 并跳过 |

- 写者：`solver.py pending <uc> <flag> [--flag-id ID]`（不访问网络、不需要凭据）；
- 读者：`closeout.py`，收口时按 `flag_id` 去重，先 `start` 再 `submit`，已解决或已确认的跳过。

## 8. 收口产物

- `closeout.py` 写入 `summary.json` / `summary.md` / `summary.html`；
- `summary.md` 固定四段：`## 结果` / `## 时间线` / `## 每题` / `## 遗留`；
- 收口顺序固定：**停止 worker → 补交未提交 → `solver.py finish` → 写 summary**；
- `finish` 失败不阻塞：记录到 `log.jsonl`，summary 标记“finish 未确认”。

## 9. `solver.py` 重试与幂等

| 项 | 规则 |
|---|---|
| 退出码 | 0/1/2/3/4 不变 |
| 401 | 配置了 `ARENA_TOKEN + CYBER_ARENA_ATTEMPT_ID` 时最多重换一次 solver token；仍失败退出 2 |
| 429 | 指数退避 1/2/4 秒，最多 3 次；仍失败退出 1 |
| 提交去重 | 已提交 flag 记录在 `state.json` 的 `submitted` / `flags` 中，重复提交自动跳过 |
| 附件 | `files --all` 按原始字节落盘，不做 base64 解码 |

## 10. `toolbox/`

| 项 | 内容 |
|---|---|
| 目录 | `agent/toolbox/`（镜像内 `/opt/agent/toolbox/`） |
| 文件 | `ENVIRONMENT.md`（环境卡）· `inventory.md`（工具清单）· `limits.md`（硬限制）· `verify.sh`（只读自查） |
| 规则 | 只写工具事实，不写打法或顺序建议 |
| 注入 | 每份任务书顶部注入 `ENVIRONMENT.md` 全文；细节由 worker 按需读取 |

## 11. 测试约束

| 套件 | 覆盖 |
|---|---|
| `test_solver.py` | solver 通道、401/429、多 flag、pending、附件与幂等 |
| `test_commander.py` | worker 生命周期、看护、资源准入 |
| `test_steering.py` | 插话 seq、模型档位（默认 flash-only / smart 可选）、租约与 tick |
| `test_toolbox.py` | 环境卡注入与 toolbox 文件约束 |
| `test_stability.py` | 状态机、损坏恢复、supervisor、closeout 重试与锁 |

所有测试自带宽松资源阈值，使用假 sidecar / 假 agent，不访问网络或真实凭据。

## 12. 版本

- 当前版本 **v1.4**（add-only）；
- 未登记字段会被 `ops/contracts_check.py` 判为失败；
- 变更记录追加到 `contracts/CHANGELOG.md`。
