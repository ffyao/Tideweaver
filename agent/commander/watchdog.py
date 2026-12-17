#!/usr/bin/env python3
"""Bounded S4 worker watchdog; it never makes scheduling decisions."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

try:
    from .s4io import (TERMINAL, all_challenges_solved, event, lock, read_json, write_json,
                       pid_alive, stop_tree as kill_tree)
    from .status import read_status, write_status_locked
except ImportError:
    from s4io import (TERMINAL, all_challenges_solved, event, lock, read_json, write_json,
                      pid_alive, stop_tree as kill_tree)
    from status import read_status, write_status_locked

WS = Path(os.environ.get("ARENA_WORKSPACE") or "/workspace")
RUNS = WS / "runs"
STATE = WS / "state.json"
WINDOW_S = int(os.environ.get("WINDOW_S", 5 * 3600))
WRAPUP_S = int(os.environ.get("WRAPUP_S", 1200))
TICK_S = int(os.environ.get("TICK_S", 15))
MAX_RESTARTS = int(os.environ.get("MAX_RESTARTS", 1))


def now() -> float:
    return time.time()


def log(msg: str) -> None:
    print(f"[watch {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def split_cmd(cmd: str) -> list[str]:
    import shlex
    parts = shlex.split(cmd, posix=os.name != "nt")
    return [p[1:-1] if len(p) > 1 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]






def produced_output(d: Path) -> bool:
    p = d / "stdout.log"
    return p.exists() and p.stat().st_size > 200


def _release_claims(worker: str, challenge: str | None) -> None:
    try:
        try: leases = __import__("agent.commander.leases", fromlist=["release"])
        except ImportError: leases = __import__("leases")
        if challenge: leases.release(WS, challenge, worker)
    except Exception:
        pass


def _status(d: Path) -> dict:
    return read_status(d)


def _save_status(d: Path, st: dict) -> None:
    # 调用方持有 d/.status.mutex；统一做状态枚举与终态保护。
    write_status_locked(d, st, terminal_override=True)


def _wrap(st: dict, d: Path) -> int:
    # terminal marker first, so runner cannot revive it after process exit.
    if st.get("state") not in TERMINAL:
        st.update({"state": "wrapped", "ended_ts": now()})
        _save_status(d, st)
    round_ok = kill_tree(int(st.get("round_pid") or 0))
    runner_ok = kill_tree(int(st.get("pid") or 0))
    hit = int(round_ok) + int(runner_ok)
    if round_ok and runner_ok:
        _release_claims(d.name, st.get("challenge"))
    else:
        st.update({"state": "wrap_failed", "ended_ts": now()})
        _save_status(d, st)
    return hit


def _restart(d: Path, st: dict, remaining: int) -> bool:
    runner = st.get("runner")
    if not runner or not Path(runner).exists() or remaining <= 0:
        return False
    # A dead runner can leave its child round alive; clear it before a replacement.
    old_round = int(st.get("round_pid") or 0)
    if old_round > 0 and pid_alive(old_round) and not kill_tree(old_round):
        return False
    env = {**os.environ, "ARENA_WORKSPACE": str(WS), "AGENT_CMD": str(st.get("cmd") or os.environ.get("AGENT_CMD") or "pi -p")}
    cmd = [sys.executable, str(runner), "--name", d.name, "--budget", str(remaining)]
    try:
        out = (d / "stdout.log").open("a", encoding="utf-8")
        err = (d / "stderr.log").open("a", encoding="utf-8")
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        proc = subprocess.Popen(cmd, stdout=out, stderr=err, cwd=str(WS), env=env, **kwargs)  # noqa: S603
        out.close(); err.close()
    except Exception:
        st.update({"state": "failed", "ended_ts": now()})
        _save_status(d, st)
        event(WS, "watchdog", d.name, "restart_failed", "failed", "fixed_failure")
        return False
    st.update({"state": "running", "pid": proc.pid, "round_pid": 0,
               "restarts": int(st.get("restarts") or 0) + 1})
    st.pop("ended_ts", None)
    _save_status(d, st)
    return True


def sweep() -> dict:
    st = read_json(STATE, {}) or {}
    left = WINDOW_S - (now() - float(st.get("start_ts") or now()))
    early_done = all_challenges_solved(WS, st)
    stats = {"killed_budget": 0, "restarted": 0, "marked": 0, "left_s": int(left)}
    if early_done:
        stats["early_done"] = True
    need_closeout = False
    with lock(WS / ".s4-control.mutex"):
        dirs = sorted(p for p in RUNS.iterdir() if p.is_dir()) if RUNS.exists() else []
        # Wrap before any restart, including an empty runs directory.
        marker = read_json(WS / ".s4-closing.json", {}) if (WS / ".s4-closing.json").exists() else {}
        if left <= WRAPUP_S or marker or early_done:
            if early_done and marker.get("phase") != "complete":
                event(WS, "watchdog", "", "all_solved", "closing", "全部题目已解，提前收口")
            for d in dirs:
                try:
                    with lock(d / ".status.mutex"):
                        stats["killed_budget"] += _wrap(_status(d), d)
                except Exception as exc:  # noqa: BLE001
                    event(WS, "watchdog", d.name, "wrap_failed", "unknown",
                          f"wrap 单工位异常：{type(exc).__name__}")
                    stats["failed"] = True
            stats["wrapped"] = 1
            need_closeout = marker.get("phase") != "complete"
        if stats.get("wrapped") and not need_closeout:
            return stats

        for d in ([] if stats.get("wrapped") else dirs):
            try:
                with lock(d / ".status.mutex"):
                    s = _status(d)
                    if s.get("state") not in ("running", "budget_over", "exited", "round_timeout"):
                        continue
                    elapsed = now() - float(s.get("started_ts") or now())
                    budget = float(s.get("budget_s") or 1200)
                    pid = int(s.get("pid") or 0)
                    if pid_alive(pid):
                        if elapsed > budget:
                            _wrap(s, d)
                            s.update({"state": "timeout", "ended_ts": now()})
                            _save_status(d, s); _release_claims(d.name, s.get("challenge")); stats["killed_budget"] += 1
                        continue
                    if s.get("state") == "budget_over" or elapsed > budget:
                        s.update({"state": "timeout", "ended_ts": now()})
                        # A dead runner can leave its round alive; remove it before release.
                        kill_tree(int(s.get("round_pid") or 0))
                        _save_status(d, s); _release_claims(d.name, s.get("challenge")); stats["killed_budget"] += 1
                        continue
                    s["state"] = "exited"
                    s.setdefault("ended_ts", now())
                    if produced_output(d) or int(s.get("restarts") or 0) >= MAX_RESTARTS or not (d / "mission.md").exists():
                        kill_tree(int(s.get("round_pid") or 0))
                        _save_status(d, s); stats["marked"] += 1
                        _release_claims(d.name, s.get("challenge"))
                        continue
                    remaining = int(max(0, budget - elapsed))
                    if _restart(d, s, remaining):
                        stats["restarted"] += 1
                    else:
                        stats["marked"] += 1
            except Exception as exc:  # noqa: BLE001
                event(WS, "watchdog", d.name, "dir_sweep_failed", "unknown",
                      f"单工位巡检异常：{type(exc).__name__}")
                stats["failed"] = True
    if need_closeout:
        try:
            try: from .closeout import run as closeout_run
            except ImportError: from closeout import run as closeout_run
            closeout_run(WS, timeout=60)
        except Exception:
            event(WS, "watchdog", "", "closeout_failed", "wrapped", "收口失败，需重试检查")
            stats["failed"] = True
            stats["closeout_failed"] = True
    return stats


def _closing_complete() -> bool:
    marker = read_json(WS / ".s4-closing.json", {})
    if isinstance(marker, dict) and marker.get("phase") == "complete":
        return True
    record = read_json(WS / "closeout.json", {})
    return isinstance(record, dict) and record.get("phase") == "complete"


def main(argv: list[str]) -> int:
    once = "--once" in argv
    while True:
        try:
            stats = sweep()
        except Exception:
            event(WS, "watchdog", "", "sweep_failed", "unknown", "fixed_failure")
            stats = {"failed": True}
        marker = read_json(WS / ".s4-closing.json", {}) or {}
        try:
            write_json(WS / "watchdog.json", {
                "ts": int(now()), "pid": os.getpid(), "left_s": stats.get("left_s"),
                "wrapped": int(stats.get("wrapped") or 0),
                "closeout_phase": marker.get("phase") if isinstance(marker, dict) else None,
                "failed": bool(stats.get("failed")),
            })
        except Exception:  # noqa: BLE001
            pass
        if once:
            return 1 if stats.get("failed") else 0
        if stats.get("wrapped"):
            if _closing_complete():
                return 0
            # 收口失败：继续循环重试，直到 complete；超过窗口后仍失败才退出
            state = read_json(STATE, {}) or {}
            start = float(state.get("start_ts") or now())
            if now() > start + WINDOW_S + 60:
                return 1
        time.sleep(TICK_S)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
