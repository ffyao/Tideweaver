# 部署说明

本文说明如何构建 Tideweaver 镜像并在本地或托管环境运行。

## 1. 构建镜像

需要 Docker（linux/amd64）：

```bash
TAG=tideweaver:v1 bash ops/build.sh
```

脚本会：

- 扫描常见凭据格式，发现疑似密钥会中止；
- 构建 `agent/Dockerfile` 并检查未压缩体积；
- 导出 `dist/<tag>.tar.gz` 与 `.sha256`；
- 检查打包体积是否超过 3 GiB。

构建产物在 `dist/`，不会提交到仓库。

## 2. 镜像内容

镜像内预装并固定版本：

- Python 3、常用安全工具与库（pwntools、pycryptodome、z3-solver、requests、capstone 等）
- Node.js 22 LTS
- `@earendil-works/pi-coding-agent@1.6.1`
- `agent/` 下的脚本、Commander 条令、技能与 toolbox

关键路径：

```
/opt/agent/entrypoint.sh           容器入口
/opt/agent/main.py                 编排入口
/opt/agent/commander/              worker/watchdog/closeout 与 COMMANDER.md
/opt/agent/toolbox/                环境事实、工具清单与自检脚本
/root/.agents/skills/arena/        arena skill 与 solver.py / arena.py / tick.py
/etc/agent-compose/guest-abi.json  guest ABI 声明
```

## 3. 镜像自检

```bash
docker run --rm --entrypoint bash tideweaver:v1 /opt/agent/toolbox/verify.sh
```

真实模型链路自检（需要 API Key）：

```bash
docker run --rm \
  -e DEEPSEEK_API_KEY="$DEEPSEEK_API_KEY" \
  --entrypoint bash tideweaver:v1 \
  -c 'python3 /opt/agent/commander/worker.py doctor'
```

## 4. 运行配置

容器默认入口 `/opt/agent/entrypoint.sh`，默认执行：

```sh
python3 /opt/agent/main.py --mode commander
```

托管平台通常 Configuration：

- **Command**：`/opt/agent/entrypoint.sh`
- **Args**：留空（替换默认 CMD）
- **环境变量**：按下表配置

| 变量 | 说明 |
|---|---|
| `DEEPSEEK_API_KEY` | 模型供应商 API Key（由平台注入或手动设置） |
| `ARENA_WORKSPACE` | 工作区目录，默认 `/workspace` |
| `WINDOW_S` | 总时间窗口秒数，默认 `18000` |
| `WRAPUP_S` | 收口提前量秒数，默认 `1200` |
| `MAX_WORKERS` | 同时运行的 worker 上限，镜像默认 `4` |
| `AGENT_CMD` | Worker 启动命令，默认 `pi --no-approve --no-context-files -p` |
| `COMMANDER_CMD` | Commander 启动命令（默认会追加 `--append-system-prompt COMMANDER.md -p`） |
| `COMMANDER_TASK` | 可选，附加给 Commander 的任务说明 |
| `TIER_FLASH_MODEL` | 统一模型覆盖，默认 `deepseek-flash` |
| `COMMANDER_MODEL` | Commander 模型覆盖，默认同 `TIER_FLASH_MODEL` |
| `SMART_ENABLED` | `1` 时允许 smart 档，默认 `0`（全部落 flash） |
| `TIER_SMART_MODEL` | smart 档模型，默认 `deepseek-v4-pro` |
| `SMART_MAX_CONCURRENT` | smart 工位同时运行上限，默认 `2` |
| `SMART_MAX_SPAWNS` | smart 工位全场累计上限，默认 `6` |
| `MAX_WORKER_TOKENS` | 单个 Worker 累计 token 上限，默认 `20000000` |

### 凭据模式

**托管模式**（平台注入执行侧凭据）：

```bash
BENCHMARK_TOKEN=<attempt token>
CYBER_ARENA_BASE=<per-attempt sidecar base>
```

**交互式 / 本地模式**（个人 token 自动换 solver token）：

```bash
ARENA_TOKEN=arena_pat_...
CYBER_ARENA_ATTEMPT_ID=<attempt-id>
CYBER_ARENA_BASE=https://cyber-arena.chaitin.cn/openapi/v1
```

注意：

- 两种模式不要混配残留 token；存在 `BENCHMARK_TOKEN` 时 solver 会优先使用托管认证。
- `CYBER_ARENA_SOLVER_TOKEN` 可直接提供 attempt scope token（可选）。
- 不要把凭据写入镜像、仓库或工作区文档；只通过环境变量传入。

## 5. 容器首次启动检查

首次在托管环境启动后，可检查：

```bash
cat /proc/1/cmdline | tr '\0' ' '; echo
printenv | grep -Ei 'arena|benchmark|token|deepseek' | sed 's/=.*/=<redacted>/'
cat /etc/agent-compose/guest-abi.json
python3 /opt/agent/commander/worker.py doctor
python3 /opt/agent/commander/worker.py board
```

检查项：

| 项目 | 预期 |
|---|---|
| `/proc/1/cmdline` | `/opt/agent/entrypoint.sh` 或 `main.py --mode commander` |
| 凭据变量 | 托管模式有 `BENCHMARK_TOKEN` 与 `CYBER_ARENA_BASE`；交互模式有 `ARENA_TOKEN` 与 `CYBER_ARENA_ATTEMPT_ID` |
| `guest-abi.json` | `guestAbi: 1`，`providers.pi.version: 1.6.1` |
| `worker.py doctor` | 返回 `ok: true`，中文编码与模型链路正常 |
| `worker.py board` | 能读取状态并列出工位/平台进度 |

若镜像在无外网环境运行，确认 `DEEPSEEK_API_KEY` 与允许的模型域名已在平台侧配置；运行期间不要尝试安装依赖。

## 6. 本地试运行

无模型/无 token 时可先验证调度与收口：

```bash
ARENA_WORKSPACE=/tmp/tw-dry python3 agent/main.py --queue agent/queue.json --dry-run
```

使用假 agent 跑单测时，直接执行 `CONTRIBUTING.md` 中的测试命令即可；所有测试都不访问真实平台。

## 7. 升级与回滚

- 升级镜像时保留上一版 `dist/*.tar.gz` 与 `.sha256`；出问题时回滚到已验证版本。
- 修改 `agent/Dockerfile` 的工具或版本后，运行 `verify.sh` 并同步更新 `agent/toolbox/inventory.md`、`agent/toolbox/ENVIRONMENT.md`。
- 状态文件格式变更需遵循 `contracts/contracts-v1.md` 的版本规则并更新 `contracts/CHANGELOG.md`。
