# Tideweaver

Tideweaver 是一个面向 Cyber Arena 的自主 CTF / 安全挑战解题 Agent。它由一个只负责调度与决策的 AI Commander、多个隔离的 Worker、一个零策略 Watchdog 和文件化状态组成，适合数小时无人值守的连续挑战。

## 核心特性

- **Commander + Worker 分层**：Commander 读战况、派活、控制节奏、封存/解封题目，不直接解题；Worker 只处理自己的题目。
- **文件化记忆**：全局进度、事实黑板、题目笔记、交接单、工位租约、收件箱和待补交 flag 全部落盘，进程重启或被杀后可恢复。
- **故障恢复**：启动前 preflight 检查；Watchdog 处理worker 监控、预算超时与收口；Commander 退出后由 supervisor 自动重启；JSON 状态损坏时回退 `.bak`；closeout 失败持续重试。
- **模型档位**：默认 flash-only，所有角色与 Worker 使用 `deepseek-flash`；smart 能力保留，设置 `SMART_ENABLED=1` 后可显式使用 `--tier smart`，并受并发/总次数配额约束。
- **平台协议封装**：`solver.py` 处理 token 交换、401/429 重试、附件原始字节下载、幂等提交、多 flag 与 `pending` 待补交；`tick.py` 输出统一的阶段建议。
- **到点收口**：停止 worker、补交 pending flag、尝试 `finish`、生成 `summary.{json,md,html}` 和 `metrics.json`。
- **可复现镜像**：Dockerfile 固定 Node、pi 与 Python 依赖版本，运行期无需联网安装工具。

## 快速开始

### 运行测试

只需要 Python 3.10+ 标准库，不需要网络、token 或模型 Key：

```bash
python3 agent/tests/test_solver.py
python3 agent/tests/test_commander.py
python3 agent/tests/test_steering.py
python3 agent/tests/test_toolbox.py
python3 agent/tests/test_stability.py
python3 -m py_compile agent/main.py agent/commander/*.py agent/skills/arena/scripts/*.py
```

校验工作区文件格式：

```bash
mkdir -p work/ws
python3 ops/contracts_check.py --workspace work/ws
```

### 本地/交互式运行

真实运行需要：

- Python 3.10+
- Node.js >= 22.19 与 `@earendil-works/pi-coding-agent@1.6.1`（镜像内已安装）
- 模型 API Key（例如 `DEEPSEEK_API_KEY`）
- Cyber Arena attempt 凭据

交互式模式（使用个人 token 换 solver token）：

```bash
export DEEPSEEK_API_KEY="..."
export ARENA_TOKEN="arena_pat_..."
export CYBER_ARENA_ATTEMPT_ID="<attempt-id>"
export CYBER_ARENA_BASE="https://cyber-arena.chaitin.cn/openapi/v1"

export ARENA_WORKSPACE="/tmp/tideweaver-ws"
export WINDOW_S=1800
export WRAPUP_S=300
export MAX_WORKERS=4

python3 agent/skills/arena/scripts/solver.py token
python3 agent/skills/arena/scripts/solver.py list
python3 agent/commander/worker.py doctor
python3 agent/main.py --mode commander
```

托管模式（容器内由平台注入 `BENCHMARK_TOKEN` 与 `CYBER_ARENA_BASE`）直接使用镜像入口即可，不要同时保留 `ARENA_TOKEN` / `CYBER_ARENA_ATTEMPT_ID` 以免走错认证路径。

### 构建镜像

```bash
TAG=tideweaver:v1 bash ops/build.sh
# 产物：dist/tideweaver_v1.tar.gz 及其 .sha256

docker run --rm --entrypoint bash tideweaver:v1 /opt/agent/toolbox/verify.sh
```

更多部署说明见 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)。

## 运行模式

容器入口 `agent/entrypoint.sh` 默认执行：

```sh
python3 /opt/agent/main.py --mode commander
```

| 模式 | 说明 |
|---|---|
| `commander`（默认） | AI Commander + Watchdog + 多 Worker，适合完整无人值守任务 |
| `script` | 基于 `queue.json` 的批量调度，带并发与单题硬超时；支持 `--dry-run` |

```bash
ARENA_WORKSPACE=/tmp/ws python3 agent/main.py --queue agent/queue.json --dry-run
MODE=script python3 agent/main.py --queue agent/queue.json
```

## 架构概览

```
entrypoint.sh
      │
      ▼
main.py --mode commander
      ├── watchdog.py                 零策略看护：状态检查 / 预算杀 / 收口重试
      └── Commander (pi)              读 COMMANDER.md，调用 worker.py / solver.py
              │
              ├── worker.py spawn     写任务书、租约、启动 worker_runner
              │       └── worker_runner.py ──► pi worker（按回合执行）
              │               ├── solver.py   平台 API（列题/附件/环境/提交/pending）
              │               └── tick.py     剩余时间与阶段建议
              │
              └── 工作区文件：state.json / board/ / claims/ / runs/ / notes/
```

详细组件、状态文件与生命周期见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

## 配置

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `ARENA_WORKSPACE` | `/workspace` | 工作区与所有状态文件目录 |
| `WINDOW_S` | `18000` | 全局时间窗口（秒） |
| `WRAPUP_S` | `1200` | 结束前进入收口阶段的秒数 |
| `MAX_WORKERS` | 镜像 `4` / 代码 `5` | 同时运行的 worker 上限 |
| `COMMANDER_CMD` | `pi --no-approve --no-context-files --append-system-prompt "<COMMANDER.md>" -p` | Commander 启动命令 |
| `AGENT_CMD` | `pi --no-approve --no-context-files -p` | Worker 启动命令 |
| `COMMANDER_TASK` | 空 | 追加到 Commander 提示词的额外任务说明 |
| `TIER_FLASH_MODEL` | `deepseek-flash` | Worker 与 Commander 默认模型 |
| `COMMANDER_MODEL` | 同 `TIER_FLASH_MODEL` | Commander 模型覆盖 |
| `SMART_ENABLED` | `0` | `1` 时允许 `--tier smart`；默认全部落 flash |
| `TIER_SMART_MODEL` | `deepseek-v4-pro` | smart 档模型（启用后生效） |
| `SMART_MAX_CONCURRENT` | `2` | smart 工位同时运行上限 |
| `SMART_MAX_SPAWNS` | `6` | smart 工位全场累计上限 |
| `MAX_WORKER_TOKENS` | `20000000` | 单个 Worker 累计 token 上限；`0` 表示关闭 |
| `MAX_MEM_PCT` | `70` | 资源准入：内存占用百分比上限 |
| `MAX_LOAD` | `3.5` | 资源准入：load1 上限 |
| `MAX_429_RECENT` | `5` | 资源准入：最近日志 429 次数上限 |
| `RUNNER_MAX_ROUNDS` | `6` | 单个 worker 最多回合数 |
| `RUNNER_ROUND_S` | `0` | 单回合最长秒数；`0` 表示使用剩余预算 |
| `DEEPSEEK_API_KEY` | — | pi 调模型使用的 API Key |
| `BENCHMARK_TOKEN` + `CYBER_ARENA_BASE` | — | 托管运行时的 solver 凭据 |
| `ARENA_TOKEN` + `CYBER_ARENA_ATTEMPT_ID` | — | 交互式运行时自动换取 solver token |
| `CYBER_ARENA_SOLVER_TOKEN` | — | 直接提供 attempt scope token（可选） |

## 工作区产物

```
<workspace>/
├── state.json                 全局进度（solved / submitted / parked / intel / audit 等）
├── challenges.json            平台题目缓存
├── queue.json / queue.sync.json
├── board/facts.jsonl          只追加的事实/意图/失败/交接记录
├── claims/<uc>.<worker>.lock  worker 租约
├── runs/<worker>/
│   ├── mission.md             任务书
│   ├── inbox.jsonl            插话收件箱
│   ├── status.json            工位状态、预算、回合、租约
│   ├── stdout.log / stderr.log
├── notes/<uc>/notes.md        单题笔记
├── notes/<uc>/handoff.md      弃题交接单
├── <uc>/challenge.md          题面
├── <uc>/artifacts/            附件原始字节
├── pending-submissions.jsonl  待补交 flag
├── metrics.json
├── summary.{json,md,html}
├── closeout.json
├── boot.json / watchdog.json
└── log.jsonl
```

## 目录结构

```
agent/          运行时代码、技能、工具箱、镜像与测试
  main.py       入口与 supervisor / script 调度
  commander/    COMMANDER.md、worker.py、worker_runner.py、watchdog.py、closeout.py 等
  skills/arena/ SKILL.md 与 solver.py / arena.py / tick.py
  toolbox/      环境事实、工具清单、限制与镜像自检
  tests/        离线测试（假 sidecar / 假 agent）
contracts/      运行时文件格式与 CLI 契约
docs/           架构与部署文档
ops/            镜像构建脚本与契约校验
```

## 文档

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — 组件、状态文件、生命周期与故障恢复
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) — 镜像构建、容器运行、凭据与托管部署
- [`contracts/contracts-v1.md`](contracts/contracts-v1.md) — 运行时契约（v1.4）
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — 开发与贡献指南

## 安全注意

- 不要把任何 token、API Key 或 `.env` 文件提交到仓库；构建脚本会扫描常见凭据格式。
- `solver.py` / 日志会对 token 和 flag 做脱敏，但请仍然避免把敏感值输出到公共日志。
- 容器运行期不依赖外网安装工具；新增工具请写入 `agent/Dockerfile` 并更新 `agent/toolbox/inventory.md`。
- 关闭单题环境必须带题目 ID；不带题目 ID 的 close 会结束整个 attempt，且不可恢复。
