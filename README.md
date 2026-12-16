# RWCTF × Agent Challenge —— 参赛 Agent（Tideweaver）

给 **Real World CTF × Agent Challenge**（Cyber Arena 托管，25 题 / 5 小时 / 无人值守）做的解题 agent。

**一句话架构**：一个只读战况的 AI 指挥官 + 一次性 worker 进程（可分回合插话）+ 零策略 watchdog + 四层文件记忆。
指挥结构参考 [sapper-v2](https://github.com/N1nEmAn/sapper-v2)，执行载体按平台能力改造成"任务书 + 短命进程"。

---

## 新成员从这里开始

👉 **[`CONTRIBUTING.md`](CONTRIBUTING.md)** —— 30 秒上手、五个座位、契约规则、测试门、FAQ、禁止清单。

## 文档索引

| 文档 | 读它干嘛 |
|---|---|
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | 协作总入口（**先读这个**） |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 当前架构、与 sapper-v2 / 原规划的差异、代价 |
| [`contracts/contracts-v1.md`](contracts/contracts-v1.md) | 契约 v1.1（已冻结，只加字段） |
| [`docs/TEAM-ASSIGNMENT.md`](docs/TEAM-ASSIGNMENT.md) | 五座位分工、合并顺序、日历 |
| [`docs/MERGE-GUIDE.md`](docs/MERGE-GUIDE.md) | **并行矩阵 + 合并顺序 + 合并检查清单** |
| [`docs/WORK-BREAKDOWN.md`](docs/WORK-BREAKDOWN.md) | 剩余工作与并行方案 |
| [`docs/STATUS-2026-12-12.md`](docs/STATUS-2026-12-12.md) | 当前状态快照（验证过什么、还差什么） |
| [`docs/AI-HANDOVER.md`](docs/AI-HANDOVER.md) | 给下一个 AI/新会话的冷启动包 |
| [`docs/runbook.md`](docs/runbook.md) | 比赛当天 5 小时怎么运转 |

> `docs/ONBOARDING.md`、`docs/team-plan.md`、`docs/DESIGN-AND-ROLES.md` 是早期规划，**当历史资料看**，与现状冲突以本文档索引里的为准。

## 快速验证环境

```bash
python3 agent/tests/test_solver.py
python3 agent/tests/test_commander.py
python3 agent/tests/test_steering.py
python3 agent/tests/test_toolbox.py
python3 agent/tests/test_s4.py
python3 ops/contracts_check.py --workspace work/ws
```

## 构建镜像

```bash
bash ops/build.sh          # 含密钥扫描；产物在 dist/（不入库）
```

## 目录

```
agent/       入口、指挥官、worker、runner、watchdog、技能、工具箱、测试
contracts/   四份契约（唯一权威）
ops/         构建与契约校验
docs/        架构、分工、状态、runbook
harness/     本地假平台/回放/bench（建设中）
```
