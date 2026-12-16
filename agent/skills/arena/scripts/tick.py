#!/usr/bin/env python3
"""节拍器：每个回合开头跑一次，告诉 agent 下一步该干什么。

读 $ARENA_WORKSPACE/state.json（默认 /workspace/state.json），输出：
  - 剩余时间、当前题已耗时、已解/已弃/已提交数量
  - 一行结论：>>> ADVICE: continue | abandon | stop-new | wrapup | finish

只用标准库，镜像里 bare python3 就能跑。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

try:  # 控制台编码可能不是 UTF-8（Windows / 某些容器），别让打印把节拍器搞崩
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

def _env_float(names: tuple[str, ...], default: float) -> float:
    for name in names:
        raw = os.environ.get(name)
        if raw not in (None, ""):
            try:
                return float(raw)
            except ValueError:
                continue
    return default


# 优先 ARENA_*，兼容容器统一的 WINDOW_S/WRAPUP_S/STOP_NEW_S
WINDOW_S = _env_float(("ARENA_WINDOW_S", "WINDOW_S"), 5 * 3600)
PER_TASK_ABANDON_S = _env_float(("ARENA_ABANDON_S",), 20 * 60)
STOP_NEW_S = _env_float(("ARENA_STOP_NEW_S", "STOP_NEW_S"), 30 * 60)
WRAPUP_S = _env_float(("ARENA_WRAPUP_S", "WRAPUP_S"), 20 * 60)
FINISH_S = _env_float(("ARENA_FINISH_S",), 10 * 60)

HINTS = {
    "continue": "正常推进：只做一个动作，做完把结论写回 notes.md",
    "abandon": "当前题已超时：写清原因进 notes.md，标记 given_up，换下一题",
    "stop-new": "停止开新题：只处理已启动的题目，并整理 state.json",
    "wrapup": "收口模式：把所有 unsubmitted 的 flag 全部提交一遍（去重），然后关闭已开环境",
    "finish": "写 /workspace/summary.md 并结束：不要再开新动作",
}


def workspace() -> Path:
    raw = os.environ.get("ARENA_WORKSPACE") or os.environ.get("AGENT_COMPOSE_WORKSPACE") or "/workspace"
    for cand in (Path(raw), Path.cwd()):
        if (cand / "state.json").exists():
            return cand
    return Path(raw)


def load_state(ws: Path) -> dict:
    for p in (ws / "state.json", ws / "state.json.bak"):
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
            print(f"[tick] {p.name} 不是 JSON 对象，忽略", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"[tick] {p.name} 解析失败：{exc}", file=sys.stderr)
    return {}


def resolve_current(ws: Path, st: dict, now: float) -> tuple[str | None, float, str]:
    """当前题与耗时：commander 模式下按工位 status 推导，script 模式退回 state.current。"""
    worker = (os.environ.get("ARENA_WORKER_NAME") or "").strip()
    if worker:
        cid = ""
        started = 0.0
        if worker not in (".", "..") and "/" not in worker and "\\" not in worker:
            p = ws / "runs" / worker / "status.json"
            if p.exists():
                try:
                    status = json.loads(p.read_text(encoding="utf-8-sig"))
                    cid = str(status.get("challenge") or "")
                    started = float(status.get("started_ts") or 0)
                except Exception:  # noqa: BLE001
                    pass
        if not cid:
            cid = os.environ.get("ARENA_CHALLENGE_ID") or ""
        if started <= 0:
            try:
                started = float(os.environ.get("ARENA_TASK_STARTED_TS") or 0)
            except ValueError:
                started = 0.0
        if cid and started > 0:
            return cid, max(0.0, now - started), "worker_status"
    cur = st.get("current") or {}
    cur_id = cur.get("id")
    cur_started = cur.get("started_ts")
    if cur_id and cur_started:
        try:
            return str(cur_id), max(0.0, now - float(cur_started)), "state_current"
        except (TypeError, ValueError):
            pass
    return None, 0.0, "none"


def main(argv: list[str]) -> int:
    ws = workspace()
    st = load_state(ws)
    now = time.time()

    try:
        start = float(st.get("start_ts") or now)
    except (TypeError, ValueError):
        start = now
    if start > now + 60:  # 时钟漂移或时间戳写错，按"现在开工"处理，避免算出负数
        print(f"[tick] 警告：start_ts 在未来 {int(start - now)}s，按现在开工处理", file=sys.stderr)
        start = now
    left = WINDOW_S - (now - start)

    cur_id, cur_elapsed, cur_source = resolve_current(ws, st, now)

    solved = st.get("solved") or []
    given_up = st.get("given_up") or []
    submitted = st.get("submitted") or []
    unsubmitted = [c for c in solved if c not in submitted]

    if left <= FINISH_S:
        advice = "finish"
    elif left <= WRAPUP_S:
        advice = "wrapup"
    elif left <= STOP_NEW_S:
        advice = "stop-new"
    elif cur_id and cur_elapsed > PER_TASK_ABANDON_S:
        advice = "abandon"
    else:
        advice = "continue"

    if "--json" in argv:
        print(json.dumps({
            "ws": str(ws), "now": int(now), "window_s": int(WINDOW_S),
            "left_s": int(max(left, 0)), "left_h": round(max(left, 0) / 3600, 2),
            "current": cur_id, "current_elapsed_s": int(cur_elapsed),
            "current_source": cur_source,
            "solved": len(solved), "given_up": len(given_up), "submitted": len(submitted),
            "unsubmitted": unsubmitted, "advice": advice,
        }, ensure_ascii=False))
        return 0

    print(f"[tick] 剩余 {round(max(left, 0) / 3600, 2)}h ({int(max(left, 0))}s) | 已解 {len(solved)} | 已弃 {len(given_up)} | 已提交 {len(submitted)}")
    if cur_id:
        print(f"[tick] 当前题 {cur_id} 已耗 {cur_elapsed / 60:.0f} 分钟")
    else:
        print("[tick] 当前没有在做的题")
    if unsubmitted:
        print(f"[tick] [!] 有 {len(unsubmitted)} 个已解未提交：{', '.join(unsubmitted[:5])}")
    print(f">>> ADVICE: {advice} — {HINTS[advice]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
