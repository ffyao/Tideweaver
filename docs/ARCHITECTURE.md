# 架构说明

Tideweaver 是一个无人值守的自主解题系统。它把“指挥官决策”和“执行者动手”分开，并用文件而不是进程内存作为可靠记忆，使系统在 worker 崩溃、超时或进程重启后仍能继续运行。

## 1. 进程与角色

```
entrypoint.sh
      │
      ▼
main.py --mode commander
      │
      ├── watchdog.py ── 后台运行（不参与策略）
      │       · 检查 worker 状态与心跳
      │       · 到预算/时间点停止 worker
      │       · wrapup 后调用 closeout 并持续重试直到完成
      │
      └── Commander agent（pi 进程，读 COMMANDER.md）
              │  只做：看 board、spawn/kill、msg、hint、park/unpark、intel、audit
              │
              ├── worker.py（Commander 的工具）
              │       ├── 写任务书、租约、status.json
              │       └── 启动 worker_runner.py
              │
              └── worker_runner.py
                      ├── 每轮读取 inbox.jsonl 增量插话
                      ├── 执行 worker agent（pi）
                      ├── 注入 ARENA_WORKER_NAME / ARENA_CHALLENGE_ID / ARENA_TASK_STARTED_TS
                      ├── 续租、更新状态与回合记录
                      └── 被 msg --interrupt 或超时打断时结束当前轮

Worker 使用的平台脚本：
  skills/arena/scripts/solver.py   列题、附件、start/close、submit、pending、finish
  skills/arena/scripts/arena.py    产品 API 客户端（交互/本机演练）
  skills/arena/scripts/tick.py     计算剩余时间并输出 ADVICE
```

### main.py 的职责

- **preflight**：检查工作区可写、`state.json` 完整性（损坏时用 `.bak` 恢复）、关键脚本存在、`COMMANDER_CMD` / `AGENT_CMD` 可执行、凭据环境变量是否存在；结果写入 `boot.json` 与 `log.jsonl`。
- **supervisor（commander 模式）**：
  - 启动 watchdog；
  - 启动 Commander，进程退出后在未到收口点且未 complete 时自动重启，并在提示词中要求先读 `commander-state.md` 续跑；
  - 监控 watchdog，必要时重启；
  - 到达 `WINDOW_S - WRAPUP_S` 后等待 closeout 完成；watchdog 不可用时兜底调用 `closeout.py`。
- **script 模式**：按 `queue.json` 排队，限制并发并强制单题超时，适合简单批量任务与调试。

### watchdog.py 的职责

Watchdog 不做调度决策，只执行确定性看护：

- 读取每个 `runs/<name>/status.json`，识别进程已退出、预算超时、处于活动状态等；
- 对异常退出的 worker 按配置重启一次；
- 维护 `watchdog.json` 心跳；
- 到 wrapup 时间调用 `closeout.py`；closeout 失败时持续重试，直到 `closeout.json` / closing marker 标记 complete 或窗口结束；
- 单个工位状态损坏或异常不会阻断其他工位处理。

### worker.py 的职责

`worker.py` 是 Commander 的命令行工具，所有子命令输出一行 JSON：

| 子命令 | 作用 |
|---|---|
| `spawn` | 校验资源准入与租约，写 `mission.md`、`status.json`，启动 `worker_runner.py` |
| `kill` | 停止 worker、释放租约，可选关闭对应环境 |
| `msg` | 向 worker 的 `inbox.jsonl` 追加插话；默认给当前轮 agent 发信号使其尽快结束 |
| `peek` / `status` / `list` | 查看事件流、状态与全部工位 |
| `board` | 汇总全局战况：工位、平台进度、模型、同族统计、收口提示等 |
| `hint` / `intel` / `park` / `unpark` / `audit` | 写入黑板、情报、封存与半场审计 |
| `sync` / `triage` | 同步平台题目基线、导入分类队列 |
| `doctor` | 用中文探针验证启动命令与编码链路 |
| `report` / `closeout` | 生成离线报告或执行收口 |

### worker_runner.py 的回合模型

- 调度层不让 worker 常驻单一超长上下文，而是将工作分成多个回合（默认最多 `RUNNER_MAX_ROUNDS=6`）。
- 每轮启动一个 agent 进程；轮次之间通过文件继承状态：
  - 第一轮使用完整任务书（`mission.md` + 已有黑板/notes/intel）；
  - 后续轮次将尚未消费的 `inbox.jsonl` 消息放在 prompt 顶部，并重申任务；
  - 每轮开始前续租；运行期间按 `ttl/2` 心跳续租；
- `worker.py msg` 写入单调递增的 `seq`；runner 在 `status.last_seq` 中记录已消费位置，避免重复执行；
- `--interrupt` 默认给当前 agent 子进程发送 SIGINT（Windows 使用 `taskkill`），runner 本身使用独立进程组并继续下一轮；
- 预算耗尽、租约丢失、被 kill 或状态进入终态时，runner 停止子进程并释放租约。

## 2. 状态与文件

所有运行时状态都在 `$ARENA_WORKSPACE`：

| 文件 | 写者 | 用途 |
|---|---|---|
| `state.json` | main / worker / solver / watchdog / closeout | 全局进度：`start_ts`、`current`、`solved`、`submitted`、`given_up`、`parked`、`intel`、`audit`、`flags`、`finished_ts` |
| `board/facts.jsonl` | worker / Commander | 只追加事实、意图、失败、交接记录（单条 ≤200 字符） |
| `claims/<uc>.<worker>.lock` | worker / runner / leases | 工位租约：`worker` / `ts` / `ttl` |
| `runs/<name>/mission.md` | worker.py | 该工位的任务书 |
| `runs/<name>/inbox.jsonl` | worker.py msg | 指挥官插话，单调 `seq` |
| `runs/<name>/status.json` | worker_runner / watchdog / closeout | 状态、pid、预算、回合、心跳、租约、last_seq |
| `runs/<name>/stdout.log` / `stderr.log` | worker_runner | agent 输出与事件流（供 peek/诊断） |
| `notes/<uc>/notes.md` | worker | 单题笔记 |
| `notes/<uc>/handoff.md` | worker | 弃题交接（已确认/已排除/下一步） |
| `<uc>/challenge.md`、`<uc>/artifacts/` | solver.py | 题面与附件原始字节 |
| `pending-submissions.jsonl` | solver.py pending | 已确认但暂时未成功提交的 flag |
| `metrics.json` | metrics.py | 运行指标 |
| `summary.json` / `summary.md` / `summary.html` | closeout / report | 收口报告 |
| `closeout.json` | closeout.py | 收口状态与结果 |
| `boot.json` / `watchdog.json` | main / watchdog | 启动检查与心跳 |
| `log.jsonl` | 所有模块 | 结构化事件日志（脱敏） |

### 并发与损坏保护

- `storage.py` 提供跨进程文件锁、原子写、临时文件替换与 `.bak` 备份；
- **单一写者 + 锁内合并**：`solver.py` 在 accepted 后只合并 `solved/submitted/flags/current` 相关字段，不覆盖 worker 的 `parked/intel/audit`；
- `state.json` 与 `status.json` 损坏时读取 `.bak`；`write_json` 只在当前文件是合法 JSON 时更新 `.bak`；
- `status.py` 统一状态枚举，并防止旧 generation/终态被新事件覆盖。

## 3. 生命周期

### 启动

1. `entrypoint.sh` 创建 `ARENA_WORKSPACE`，写 `boot.log`，执行 `main.py --mode commander`。
2. `preflight()` 检查并恢复状态，写 `boot.json`。
3. 启动 watchdog 与 Commander；Commander 读取 `COMMANDER.md`。

### 单题执行

1. Commander 通过 `worker.py spawn` 分配题目与预算；worker 获得任务书和已有 facts/notes/handoff/intel。
2. `worker_runner` 拉起 agent，注入工位环境变量；agent 使用 `solver.py files` 获取题面附件，使用 `solver.py start` 启动环境。
3. Agent 将阶段结论写入 `notes.md` / `facts.jsonl`，将大输出写入 artifacts。
4. 提交时 `solver.py submit` 更新 `state.json`；多 flag 题以 `is_completed=true` 作为整题完成依据。
5. 确认 flag 但无法立即提交时，`solver.py pending` 写入待补交记录。

### 异常与恢复

- Worker 退出：watchdog 根据状态判断是否需要重启；重启保留原 generation 的截止时间。
- Worker 预算耗尽或超时：runner/watchdog 终止子进程，状态进入终态并释放租约。
- Commander 退出：supervisor 延迟后重新启动，提示先读 `commander-state.md`。
- Closeout：`WINDOW_S - WRAPUP_S` 后终止 worker，读取 pending 补交，尝试 `solver.py finish`，生成 summary 与 metrics；失败会记录并在后续 watchdog 周期重试。

### 收口顺序

1. 停止所有 worker；
2. 读取并补交 `pending-submissions.jsonl`（按 `flag_id` 去重）；
3. 调用 `solver.py finish`（失败不阻塞）；
4. 写 `state.finished_ts`、`summary.*`、`metrics.json` 与 `closeout.json`。

## 4. 模型与资源准入

- 默认 `SMART_ENABLED=0`：所有工位落到 `deepseek-flash`（`TIER_FLASH_MODEL` 可覆盖），`--tier smart` 仅作兼容别名。
- 设置 `SMART_ENABLED=1` 后恢复 smart 档：`--tier smart` 使用 `TIER_SMART_MODEL`，并受 `SMART_MAX_CONCURRENT`（同时运行）与 `SMART_MAX_SPAWNS`（全场累计）限制；用量记入 `state.json.tiers.smart`。
- 显式 `--model` 可覆盖单次工位的模型。
- 单个 Worker 受 `MAX_WORKER_TOKENS` 累计 token 上限约束（默认 2000 万，`0` 表示关闭）。
- 资源准入检查内存百分比、load1 与最近日志中的 429 次数；超限时 `spawn` 返回冲突（退出码 3），可用 `--force` 绕过。

## 5. 平台通道

- `solver.py` 负责执行侧（attempt 内）通道：`list` / `files` / `start` / `close` / `submit` / `pending` / `finish` / `token`。
- `arena.py` 负责产品侧（`/v1`）HTTP 客户端，用于本地或交互式演练。
- 两边的题目 ID 语义不同：执行侧使用 `unique_code`，产品侧使用 `challengeId`，不要混用。
- 退出码：`0` 成功，`1` 业务失败/rejected，`2` 凭据或配置错误，`3` 资源/状态冲突，`4` attempt 已结束。

## 6. 边界与安全

- Worker 只处理自己的题目；Commander 不读取题面全文、不直接执行攻击命令。
- 运行镜像内无外网，所有工具必须构建期安装。
- 日志与事件对 token、flag 等敏感形式做脱敏；凭据只从环境变量读取，不写入工作区状态。
- 关闭单题环境需要带题目 ID；省略题目 ID 的 close 会结束整个 attempt，需严格避免。
