# Tideweaver 交接文档（2026-12-17，压缩上下文用）

> 写给下一个会话/接手者。先读这一份，再按需读 `CONTRIBUTING.md` / `docs/ARCHITECTURE.md` / `contracts/contracts-v1.md`。
> 当前日期：2026-12-17；正式赛：2026-12-19 10:00；报名截止：2026-12-18 18:00。

## 0. 一句话现状

- 仓库 `/root/Tideweaver`（GitHub `ffyao/Tideweaver`，remote 已切 SSH）。
- **`main` = `bf86af5`**（代码基线 `d1bb2b0` + 本交接文档）：包含 P0 修复、稳定性阶段 1、Windows pi→node 修复；四套旧测试 + 新 `test_s4` 共 **116 PASS**。
- **`ws/s1-flash-only` = `392c77c`**（未合并 main）：全角色统一 `deepseek-flash`，不区分 smart/flash；也含 Windows 修复；测试 **115 PASS**。
- **镜像 v2 尚未在本地构建/上传，hosted 首跑五项未做，interactive 测试场未实跑，报名仍 pending。**
- 主沙箱（当前环境）只有约 3.8 GiB 内存 / 可用 <1 GiB，**不要在这里 build 镜像**；构建需在有 Docker 的构建机。

## 1. 关键决策（用户/S1 已拍板，别重复问）

1. **不做提示词注入防护**：用户明确说“生成环境要做的事，先不做”；本轮重点规范和稳定。
2. **不赛前重写成 sapper-v2 的 tmux/Claude TUI 架构**；只借鉴其机制，保留 Tideweaver 的 `pi -p` + `worker_runner` + 文件记忆。
3. **租约保持单持有者**：文档已对齐（同题换角度：先 `worker.py kill 旧工位` 再 `spawn`；`--force` 是替换）。`--share` 多持有者留赛后有测试再做。
4. **本轮先实施 Phase 1（稳定性）**，已完成；Phase 2 尚未做（见第 6 节）。
5. 用户是队长（S1）；AI 作为 AI 领队可以直接改代码/开 PR/合并（GitHub token 保存在本机仓库外 600 权限文件，不写进 repo）。平台网页操作（上传/建狩猎镜/报名/正式 attempt）只能用户做。

## 2. 已完成工作（按 PR/commit）

### 2.1 PR #15（main `9825d5b`）：两个 P0
- **`tick/current` 修复**：`worker_runner` 启动 pi 时注入 `ARENA_WORKER_NAME` / `ARENA_CHALLENGE_ID` / `ARENA_TASK_STARTED_TS`；`tick.py` 优先读 `runs/<name>/status.json` 推导单题耗时，回退 env，再回退 `state.current`（兼容 script 模式）；恢复 commander 模式 `abandon`；`--json` 增加 `current_source`。
- **`pending-submissions.jsonl` 生产者**：`solver.py pending <uc> <flag> [--flag-id ID]`（不访问网络/不需要认证；文件锁；按 uc+flag/flag_id 幂等去重）；任务书/SKILL/system-prompt 已接入；`closeout/watchdog/worker closeout` 超时 15s→60s；契约 v1.2 新增 ⑥b。
- 测试 33/28/22/18（当时 101 PASS）。

### 2.2 PR #16（main `35b7b76`）：稳定性阶段 1
- **`agent/main.py`**：
  - `preflight()`：workspace 可写、state 损坏用 `.bak` 恢复/隔离、关键脚本/toolbox、`COMMANDER_CMD`/`AGENT_CMD` 可执行、关键 env 布尔、写 `boot.json` + log。
  - 默认 `COMMANDER_CMD` 补 `--no-approve --no-context-files`。
  - **supervisor**：commander 退出自动重启（重启提示先读 `commander-state.md` + 条令 + board，按 next move 续跑）；监控 watchdog 并重启（最多 `WATCHDOG_MAX_RESTARTS=10`）；到 `WINDOW_S - WRAPUP_S` 等 closeout；watchdog 不可用时 main 兜底调用 `closeout.py`。
  - state 初始化/更新用 `.s4-state.mutex`；`save_state` 合并 `current/finished_ts`，不覆盖 solver/worker 字段。
- **`agent/commander/watchdog.py`**：
  - wrapup 后 closeout 失败**不退出**，继续重试直到 `.s4-closing.json`/`closeout.json` phase=complete（或超窗口）；单工位异常隔离；写 `watchdog.json` 心跳；`--once` 兼容旧测试。
- **`agent/commander/status.py`（新增）**：worker 状态枚举、终态/代次保护、`update_status`/`write_status`/`write_status_locked`；worker/runner/watchdog/closeout 接入。
- **`agent/commander/s4io.py`**：`read_json` 损坏回退 `.bak`，仍失败返回 default；`write_json` 备份上一份合法 JSON 到 `.bak`。
- **`solver.py` + `worker.py` state 锁**：共用 `.s4-state.mutex`；solver accepted 后锁内重读并只合并 `solved/submitted/flags/current`，不再覆盖 worker 的 `parked/intel/audit/tiers`；state 写 `.bak`。
- **`closeout.py`**：读 pending 加锁；完成时持锁写 `state.finished_ts`；状态走 `status`；pending 读取失败事件化。
- **`worker.py`**：默认 `AGENT_CMD` 补 `--no-approve --no-context-files`；`cmd_sync` 捕获异常；`cmd_board` metrics 异常降级；load/save 容错；spawn 租约冲突 hint。
- **`tick.py`**：`ARENA_*` fallback `WINDOW_S/WRAPUP_S/STOP_NEW_S`；state 损坏读 `.bak`；时间戳容错。
- **`COMMANDER.md`**：租约单持有者对齐；新增持续运行/被重启先读 state 规则。
- **`agent/tests/test_s4.py`（新增，14 项）**：JSON 回退、状态机、park 保留 solver 字段、solver 合并、tick env、watchdog 损坏 status/正常收口/closeout 失败重试、main supervisor 重启+收口。
- 测试 115 PASS（33/28/22/18/14）。

### 2.3 PR #17（main `d1bb2b0`）：Windows pi→node 修复
- 根因：`resolve_agent_cmd()` 只在 `worker.py cmd_doctor` 调用；PR #13 重写 spawn 后 `cmd_spawn`/`agent_cmd_for` 没再调用；Windows 上 `pi` 实际为 `pi.cmd`，`worker_runner` Popen 失败 → `agent 启动失败`。
- 修复：
  - `worker.py cmd_spawn`：`worker_agent_cmd = resolve_agent_cmd(agent_cmd_for(model))`，用于 `AGENT_CMD` env 和 `status.json.cmd`（watchdog 重启沿用）。
  - `main.py`：新增 `resolve_agent_cmd`（`%APPDATA%\npm\...\pi-coding-agent\dist\bundle\cli.js`）；preflight 改写 `COMMANDER_CMD`/`AGENT_CMD`；`run_commander` 用 `split_cmd()` 代替 `shlex.split()`。
  - `test_s4.py` 增加 Windows mock 回归（+1，共 15；main 总 116 PASS）。
- 注意：`PI_CLI` 路径仍是硬编码；npm 全局路径特殊时可能不命中，需设 `PI_NO_AUTO=1` 或手动 node。

### 2.4 分支 `ws/s1-flash-only`（`392c77c`，未合并 main）
- 基于 `d1bb2b0` 之前的 main，再含 Windows 修复（cherry-pick 同内容）。
- 改动：
  - `worker.py`：`FLASH_MODEL = env TIER_FLASH_MODEL or "deepseek-flash"`；`TIERS = {"flash": FLASH_MODEL}`；`resolve_model` 永远返回 flash；`--tier smart` 兼容映射到 flash；不再 smart 配额/账本；board tiers 返回 `{mode:"flash-only", flash_model, smart_live:0,...}`。
  - `main.py`：`FLASH_MODEL`/`COMMANDER_MODEL` 默认 `deepseek-flash`；默认 `COMMANDER_CMD` 带 `--model "<COMMANDER_MODEL>"`。
  - `COMMANDER.md`：去掉 smart 档位/升档/配额描述，统一 flash-only。
  - `test_steering.py`：flash-only 断言（21 PASS；排除旧 smart 断言）。
- 提醒：若外部 `AGENT_CMD`/`COMMANDER_CMD` 显式带其他 `--model`，仍可能覆盖；使用前检查 env。

## 3. 当前代码关键入口/参数

- 入口：`/opt/agent/entrypoint.sh` → `main.py --mode commander`（repo 内 `agent/entrypoint.sh`）。
- `main.py` 环境：`ARENA_WORKSPACE=/workspace`、`WINDOW_S=18000`、`WRAPUP_S=1200`、`MAX_WORKERS=4`（镜像 ENV）；`MAX_WORKERS` 代码默认 5。
- 模型：main 上 worker `flash=deepseek-flash`/`smart=deepseek-v4-pro`，smart 并发 2/全场 6，commander 默认**未指定模型**（需 `COMMANDER_CMD` 指定或使用 flash-only 分支）；flash-only 分支统一 `deepseek-flash`。
- 关键新文件/函数：
  - `agent/commander/status.py`：状态机统一入口
  - `agent/main.py`：`preflight()`、`resolve_agent_cmd()`、`run_commander()` supervisor
  - `agent/commander/watchdog.py`：closeout 重试 + `watchdog.json`
  - `agent/commander/worker_runner.py`：传 `ARENA_WORKER_NAME/CHALLENGE_ID/TASK_STARTED_TS`；状态走 status.py
  - `solver.py`：`pending` 子命令；`_merge_accepted_state()`；`.s4-state.mutex`
  - `tick.py`：`resolve_current()`；env fallback
- 启动产物：`boot.json`、`watchdog.json`、`.s4-closing.json`、`closeout.json`、`summary.{json,md,html}`、`metrics.json`、`state.json.bak`、`status.json.bak`。
- 契约：`contracts/contracts-v1.md` v1.2 add-only（含 ⑥b pending 文件）；CHANGELOG 已记录。

## 4. 测试与验证命令

```bash
cd /root/Tideweaver
python3 agent/tests/test_solver.py
python3 agent/tests/test_commander.py
python3 agent/tests/test_steering.py
python3 agent/tests/test_toolbox.py
python3 agent/tests/test_s4.py
python3 ops/contracts_check.py --workspace work/ws
python3 -m py_compile agent/main.py agent/commander/*.py agent/skills/arena/scripts/*.py
```
- main (d1bb2b0)：`33/28/22/18/15 = 116 PASS`
- flash-only (392c77c)：`33/28/21/18/15 = 115 PASS`
- `test_s4` 包含约 4s 的 main supervisor 实跑 + 1.3s closeout 重试测试，跑全量约十几秒。

## 5. 平台/interactive 运行备忘

### 5.1 interactive 测试（不用改架构，solver.py 已支持）
```bash
export ARENA_TOKEN='arena_pat_...'
export CYBER_ARENA_ATTEMPT_ID='<attempt id>'
export CYBER_ARENA_BASE='https://cyber-arena.chaitin.cn/openapi/v1'  # 可省略
export DEEPSEEK_API_KEY='...'
export ARENA_WORKSPACE=/workspace   # 本地测试可用临时目录
export WINDOW_S=1800               # 测试短窗口，正式赛 18000
export WRAPUP_S=300
# 清掉 BENCHMARK_TOKEN / CYBER_ARENA_SOLVER_TOKEN，避免 solver 优先走 hosted 模式
# flash-only 分支默认已带 deepseek-flash；main 上需显式 COMMANDER_CMD/AGENT_CMD 指定
export COMMANDER_TASK='当前是 interactive 测试场：题目以 solver.py list 为准，窗口以 board left_s 为准，按实际剩余时间收口，不要套用 25 题/5 小时假设。'
python3 agent/skills/arena/scripts/solver.py token
python3 agent/skills/arena/scripts/solver.py list
python3 agent/commander/worker.py sync
python3 agent/commander/worker.py doctor
python3 agent/main.py --mode commander
```
- interactive 的 `solver.py finish` 会结束 attempt；测试时别随意提前触发收口。
- 本地需有 `pi` 和 `DEEPSEEK_API_KEY`；没有的话用镜像/构建机跑。
- `preflight` 会检查 `COMMANDER_CMD`/`AGENT_CMD` 可执行；默认 `pi` 不在 PATH 会 fail loud。

### 5.2 hosted / 镜像
- 构建机执行（本沙箱内存不够，不要在这里 build）：
  ```bash
  git pull
  TAG=tideweaver:v2 bash ops/build.sh
  docker run --rm --entrypoint bash tideweaver:v2 /opt/agent/toolbox/verify.sh
  docker run --rm -e DEEPSEEK_API_KEY="$DEEPSEEK_API_KEY" tideweaver:v2 \
    python3 /opt/agent/commander/worker.py doctor
  ```
- hosted 首跑五项：`/proc/1/cmdline`、`printenv | grep -Ei 'arena|benchmark|token'`（打码）、`cat /etc/agent-compose/guest-abi.json`、`worker.py doctor`、`worker.py board`。
- 正式赛：`Command=/opt/agent/entrypoint.sh`；Args 留空；env 映射 `DEEPSEEK_API_KEY`、`ARENA_WORKSPACE=/workspace`、`WINDOW_S=18000`、`WRAPUP_S=1200`、`MAX_WORKERS=4`、`AGENT_CMD=pi --no-approve --no-context-files --model deepseek-flash -p`；若 main 上用 commander 默认模型需设 `COMMANDER_CMD` 或合入 flash-only。

## 6. 未完成/待办（按优先级）

### P0 交付链
1. **确定构建分支**：main `bf86af5`（代码基线 `d1bb2b0`，保留 smart/flash，需处理 commander 模型）还是 `ws/s1-flash-only` `392c77c`（统一 flash）；决定后从该分支 build v2、记录 sha256。
2. **上传镜像 → 建狩猎镜 → hosted 首跑五项**。
3. **interactive 测试场实跑**（按 5.1；先 `solver.py token/list` 确认）。
4. **测试场真环境题**：`solver.py start <uc>` → 等约 5 分钟 → 检查 `container_addr` 可达 → `close`。
5. **报名**：`app-vzc43pyc` 仍 pending；12-16 后复查，12-18 18:00 前催办/确认。
6. 正式赛 12-19 10:00 只有 1 次 attempt。

### P1 代码（Phase 2，未实施）
- **commander hang 检测**：当前 supervisor 只在 commander 退出时重启；若进程活着但卡死无进展没有 failsafe（sapper 有 30 分钟 pane freeze 检测）；可考虑 commander 活动心跳/超时重启。
- **`solver.py submit` 暂时失败自动 pending**：网络错误/429 耗尽/401 时自动追加 pending，避免只靠 worker 主动调用丢 flag。
- **`run_logged` 工具输出包装**：统一 timeout、stdout/stderr 落 artifact、终端只回摘要（控制 pi 上下文）。
- **pi 会话/上下文策略**：调研 pi `--session-dir` / compaction 支持；否则设计轮次/预算/接力策略。
- **episode trace / token 预算**：每轮记录 prompt hash/用量/耗时；限制单 worker token/轮次。
- **harness**：`harness/fake_sidecar.py` / `replay.py` / `bench.py` 仍空，只有 `test_s4` 等单测。

### P2 文档/小 issue
- GitHub open issues：`#3` test_toolbox nmap 断言旧语义；`#4` worker 任务书“同一假设 3 次” vs system-prompt 已删；`#5` pip 版本已由 #12 锁但 issue 未关/需镜像验证；`#6` 构建 v2/doctor/tag/digest；`#7` CONTRIBUTING/MERGE-GUIDE Dockerfile 工具段归属；`#10` 多 flag/SKILL 同步剩余项；`#14` 仅剩 triage S2 复核。
- `COMMANDER.md` 30 分钟弃题 vs `tick.py` 20 分钟；`main.py` script 模式旧提示“accepted 自动释放/立刻换下一题”；`agent/README.md`、`solver.py` 顶部注释旧口径。
- 租约 `--share` 未实现（单持有者已知限制）。
- `metrics.json` 中 `report-input.json` 无生产者；metrics 部分字段降级。
- Windows `resolve_agent_cmd` 的 `PI_CLI` 路径硬编码；npm 非默认路径需手动 `PI_NO_AUTO=1`/node 命令。
- `main.py` 默认 `COMMANDER_CMD` 在 main 分支不含 `--model`；如用 main 正式跑需设置或合入 flash-only。

## 7. 关键 GitHub 状态
- 仓库 `ffyao/Tideweaver`，public，main `bf86af5`（代码基线 `d1bb2b0`）。
- 已合并 PR：`#1` `#2` `#8` `#9` `#11` `#12` `#13` `#15` `#16` `#17`（`#13` 为 S4 大改，`#15` P0，`#16` 稳定性阶段1，`#17` Windows 修复）。
- 分支：`ws/s1-flash-only` 在 remote；其他历史分支停在旧 commit。
- PR/issue 操作用 GitHub token 在本机仓库外文件（权限 600），不写入仓库；如丢失需用户新发 token。

## 8. 接手第一步建议

1. 读本文件 + `git log --oneline -8` 确认 main。
2. 先做交付链：决定 main/flash 分支 → 构建机 build v2 → verify/doctor → 上传/首跑；同时 token/list 验证 interactive。
3. 代码只做 P1 中性价比最高的：commander hang failsafe + submit 暂时失败自动 pending + `run_logged` 包装；然后重建/回归/冻结。
