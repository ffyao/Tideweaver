# 贡献指南

感谢你愿意改进 Tideweaver。本文说明本地开发、测试和提交改动时的约定。

## 开发环境

- Python 3.10+（运行时和测试只使用标准库）
- Node.js >= 22.19 与 `@earendil-works/pi-coding-agent@1.6.1`（只在真实运行 agent 时需要，镜像内已安装）
- Docker（只在构建镜像时需要）

不要向代码引入额外 Python 依赖；确需新增时，请同步更新 `agent/Dockerfile`、`agent/toolbox/inventory.md` 与 `agent/toolbox/versions.txt` 的生成逻辑。

## 快速验证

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

测试全部使用假 sidecar、假 agent 和临时目录，不需要网络或真实 token。涉及资源准入的测试会使用宽松阈值；如果手工调用命令遇到内存/load 闸门，可临时设置 `MAX_MEM_PCT=99 MAX_LOAD=99`。

## 仓库结构

```
agent/
├── entrypoint.sh          容器入口（默认 --mode commander）
├── main.py                入口、preflight、supervisor 与 script 模式
├── system-prompt.md       注入 worker 的身份与纪律说明
├── commander/
│   ├── COMMANDER.md       Commander 提示词/条令
│   ├── worker.py          Commander 的操作接口（spawn/kill/msg/board/...）
│   ├── worker_runner.py   回合化 worker 运行器
│   ├── watchdog.py        状态看护、预算与收口
│   ├── closeout.py        收口、pending 补交、summary
│   ├── leases.py          工位租约
│   ├── status.py          worker 状态机
│   ├── storage.py         原子写、文件锁、JSON 备份、脱敏事件
│   ├── metrics.py         指标计算
│   └── report.py          离线报告渲染
├── skills/arena/
│   ├── SKILL.md           平台使用规范
│   └── scripts/{solver,arena,tick}.py
├── toolbox/               环境事实、工具清单、限制与镜像自检
├── tests/                 离线测试
└── Dockerfile             运行镜像

contracts/                 运行时文件格式与命令契约
docs/                      架构与部署文档
ops/                       构建脚本与契约校验
```

## 设计约束

修改代码时请保持这些约束：

1. **文件是持久记忆**：跨进程、跨回合的关键状态必须写入工作区文件；不要只放在内存或模型上下文中。
2. **单一写者**：同一状态字段只由一个模块写；并发读改写通过 `storage.lock` 保护。
3. **原子写入**：JSON 状态使用 `storage.write_json`，损坏时回退 `.bak`；日志使用 JSONL 追加。
4. **stdout 协议**：`solver.py` stdout 恰好一行 JSON；`tick.py` 最后一行固定为 `>>> ADVICE: <phase>`；不要破坏退出码枚举 `0/1/2/3/4`。
5. **跨平台**：Linux 和 Windows 都要能运行；启动命令使用 `split_cmd`，进程停止使用 `stop_tree`。
6. **不泄露凭据**：日志、异常消息和报告必须对 token、flag、password 等做脱敏。
7. **契约兼容**：`contracts/contracts-v1.md` 采用 add-only 演进；新增字段可以，修改已有字段语义需提升版本号并更新 `contracts/CHANGELOG.md`。

## 修改流程

1. 从 `main` 创建主题分支（如 `feature/...`、`fix/...`）。
2. 做最小必要改动，补充或更新对应测试。
3. 运行全量测试和 `py_compile`；涉及工作区文件格式时运行 `ops/contracts_check.py`。
4. 提交信息说明“改了什么、为什么”；一个提交只做一件事。
5. 提交前确认没有把 `work/`、`dist/`、日志或凭据加入暂存区。

## 测试与调试

- `agent/tests/test_solver.py` — solver/arena 协议、401/429、多 flag、pending、附件与幂等提交
- `agent/tests/test_commander.py` — worker 生命周期、租约、看护与资源准入
- `agent/tests/test_steering.py` — 插话收件箱 seq、模型档位、租约与 tick 行为
- `agent/tests/test_toolbox.py` — toolbox 文件与环境卡注入
- `agent/tests/test_stability.py` — 状态机、损坏恢复、supervisor、closeout 重试与锁

本地没有 `pi` 或模型 Key 时，仍可完整运行上述测试；它们通过临时 `AGENT_CMD` 模拟 agent 行为。

## 安全约定

- 不要把真实 `arena_pat_...`、`sk-...`、`BENCHMARK_TOKEN`、API Key 写进代码、文档、测试或提交历史。
- 个人环境文件放在仓库外或已忽略的 `work/` 目录中。
- 不要在公开日志中打印请求头、题面附件之外的凭据或未脱敏的 flag。
- 不要通过脚本绕过平台访问控制或修改其他运行中的实例。

## 提交前检查清单

- [ ] 新行为有测试覆盖，旧测试保持通过
- [ ] `python3 -m py_compile` 通过
- [ ] `ops/contracts_check.py` 通过（如涉及状态文件）
- [ ] 没有未脱敏的密钥、flag 或本地路径
- [ ] 文档与配置表已同步（如新增环境变量或文件）
