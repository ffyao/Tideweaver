# 契约变更记录

- 2026-12-11 v1 初版：state.json、board/facts.jsonl、claims + handoff、solver/arena/tick/queue 接口。

- 2026-12-13 v1.1（add-only）：新增 `tiers`、`metrics.json`、`inbox.seq/last_seq`、`queue.json`/`queue.sync.json` 双文件、`summary.md` 与收口顺序、租约续期与抢占留痕、`solver.py` 401/429 策略、`toolbox/` 取代 playbooks、多 flag `flags` 映射与全局事实 `ch=""`。

- 2026-12-16 v1.2（add-only）：新增 `pending-submissions.jsonl` 待补交文件；`tick.py` 在 commander 模式通过 `ARENA_WORKER_NAME` 与 `runs/<name>/status.json` 推导当前题与耗时。

- 2026-12-17 v1.3（add-only）：模型统一为 flash-only，`tiers` 仅兼容保留；`--tier smart` 映射到 flash；新增工位累计 token 上限 `MAX_WORKER_TOKENS`；收口回填官方结果（`finish_confirmed` / `score` / `rank`）。

- 2026-12-17 v1.4（add-only）：smart 档能力保留为可选：新增 `SMART_ENABLED`（默认 0，全部落 flash）；启用后 `--tier smart` 使用 `TIER_SMART_MODEL` 并受 `SMART_MAX_CONCURRENT` / `SMART_MAX_SPAWNS` 约束，`tiers.smart` 账本恢复写入。
