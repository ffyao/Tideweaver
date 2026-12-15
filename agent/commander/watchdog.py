#!/usr/bin/env python3
"""Bounded S4 worker watchdog; it never makes scheduling decisions."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

try:
    from .s4io import TERMINAL, event, lock, read_json, write_json, pid_alive, stop_tree as kill_tree
except ImportError:
    from s4io import TERMINAL, event, lock, read_json, write_json, pid_alive, stop_tree as kill_tree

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
    return read_json(d / "status.json", {}) or {}


def _save_status(d: Path, st: dict) -> None:
    write_json(d / "status.json", st)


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
    stats = {"killed_budget": 0, "restarted": 0, "marked": 0, "left_s": int(left)}
    need_closeout = False
    with lock(WS / ".s4-control.mutex"):
        dirs = sorted(p for p in RUNS.iterdir() if p.is_dir()) if RUNS.exists() else []
        # Wrap before any restart, including an empty runs directory.
        marker = read_json(WS / ".s4-closing.json", {}) if (WS / ".s4-closing.json").exists() else {}
        if left <= WRAPUP_S or marker:
            for d in dirs:
                with lock(d / ".status.mutex"):
                    stats["killed_budget"] += _wrap(_status(d), d)
            stats["wrapped"] = 1
            need_closeout = marker.get("phase") != "complete"
        if stats.get("wrapped") and not need_closeout:
            return stats

        for d in ([] if stats.get("wrapped") else dirs):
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
    if need_closeout:
        try:
            try: from .closeout import run as closeout_run
            except ImportError: from closeout import run as closeout_run
            closeout_run(WS, timeout=15)
        except Exception:
            event(WS, "watchdog", "", "closeout_failed", "wrapped", "收口失败，需重试检查")
            stats["failed"] = True
    return stats


def main(argv: list[str]) -> int:
    once = "--once" in argv
    while True:
        try:
            stats = sweep()
        except Exception:
            event(WS, "watchdog", "", "sweep_failed", "unknown", "fixed_failure")
            stats = {"failed": True}
        if once or stats.get("wrapped"):
            return 1 if stats.get("failed") else 0
        time.sleep(TICK_S)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
