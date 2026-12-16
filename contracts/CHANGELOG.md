# 契约变更记录

- 2026-12-11 v1 草案（待签字）：四份契约初版

- 2026-12-13 v1.1（add-only，2026-12-12 拍板）：新增 `tiers`、`metrics.json`、`inbox.seq/last_seq`、`queue.json`/`queue.sync.json` 双文件、`summary.md` 四段与收口顺序、租约三态与抢占留痕、`solver.py` 401/429 策略、`toolbox/` 取代 `playbooks/`；拍板 A（`submitted`+`flags`）、B（`ch=""` 全局事实）、C（TTL 1200s + `ttl_s` 覆盖）

- 2026-12-16 v1.2（add-only）：新增 ⑥b `pending-submissions.jsonl` 待补交文件（写者 `solver.py pending`，读者 `closeout.py`）；`tick.py` 在 commander 模式通过 `ARENA_WORKER_NAME` + `runs/<name>/status.json` 推导当前题与耗时（`state.current` 仅保证 script 模式）
