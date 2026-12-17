# 契约变更记录

- 2026-12-11 v1 初版：state.json、board/facts.jsonl、claims + handoff、solver/arena/tick/queue 接口。

- 2026-12-13 v1.1（add-only）：新增 `tiers`、`metrics.json`、`inbox.seq/last_seq`、`queue.json`/`queue.sync.json` 双文件、`summary.md` 与收口顺序、租约续期与抢占留痕、`solver.py` 401/429 策略、`toolbox/` 取代 playbooks、多 flag `flags` 映射与全局事实 `ch=""`。

- 2026-12-16 v1.2（add-only）：新增 `pending-submissions.jsonl` 待补交文件；`tick.py` 在 commander 模式通过 `ARENA_WORKER_NAME` 与 `runs/<name>/status.json` 推导当前题与耗时。
