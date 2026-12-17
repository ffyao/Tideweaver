#!/usr/bin/env python3
"""稳定性自测：状态机/损坏恢复/supervisor/收口/状态合并。

跑法： python3 agent/tests/test_stability.py
"""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
AGENT = HERE.parent
COMMANDER = AGENT / "commander"
WORKER = COMMANDER / "worker.py"
WATCHDOG = COMMANDER / "watchdog.py"
SOLVER = AGENT / "skills" / "arena" / "scripts" / "solver.py"
TICK = AGENT / "skills" / "arena" / "scripts" / "tick.py"
MAIN = AGENT / "main.py"


def run(cmd: list[str], ws: Path, env_extra: dict | None = None, timeout: int = 30):
    env = {**os.environ, "ARENA_WORKSPACE": str(ws), **(env_extra or {})}
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=env, timeout=timeout)
    out = (p.stdout or "").strip()
    try:
        data = json.loads(out.splitlines()[-1]) if out else {}
    except Exception:  # noqa: BLE001
        data = {"_raw": out[-300:]}
    return p.returncode, data, p.stdout or "", p.stderr or ""


def main() -> int:
    fails: list[str] = []

    def check(name: str, cond: bool, detail="") -> None:
        print(("PASS  " if cond else "FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
        if not cond:
            fails.append(name)

    # 直接导入 commander 模块做单元测试
    if str(COMMANDER) not in sys.path:
        sys.path.insert(0, str(COMMANDER))
    storage = importlib.import_module("storage")
    status = importlib.import_module("status")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        # ---------- 1. storage 损坏 JSON 回退 .bak ----------
        p = Path(tmp) / "state.json"
        storage.write_json(p, {"v": 1})
        storage.write_json(p, {"v": 2})
        p.write_text("{broken", encoding="utf-8")
        check("storage.read_json 损坏时回退 .bak", storage.read_json(p, None) == {"v": 1}, repr(storage.read_json(p, None)))
        p.write_text("{broken", encoding="utf-8")
        p.with_name(p.name + ".bak").unlink(missing_ok=True)
        check("storage.read_json 无 bak 损坏时返回 default", storage.read_json(p, "fallback") == "fallback", "")

        # ---------- 2. status 状态机 ----------
        d = Path(tmp) / "run1"
        d.mkdir()
        storage.write_json(d / "status.json", {"state": "running", "started_ts": 100.0, "last_seq": 0})
        out = status.update_status(d, {"heartbeat_ts": 123}, generation=100.0)
        check("status.update_status 合并心跳", out.get("heartbeat_ts") == 123, str(out))
        out = status.update_status(d, {"state": "killed", "ended_ts": 200}, generation=100.0)
        check("status.update_status 可进入终态", out.get("state") == "killed", str(out))
        out = status.update_status(d, {"state": "running"}, generation=100.0)
        check("status.update_status 终态不可被覆盖", out.get("state") == "killed", str(out))
        d2 = Path(tmp) / "run2"
        d2.mkdir()
        storage.write_json(d2 / "status.json", {"state": "weird_state", "started_ts": 1})
        normalized = status.read_status(d2)
        check("status 未知状态可读取（不抛异常）", normalized.get("state") == "weird_state", str(normalized))
        normalized = status.normalize(normalized)
        check("status.normalize 把未知状态降级 failed", normalized.get("state") == "failed", str(normalized))

        # ---------- 2b. Windows：spawn/doctor 共用的 pi -> node 改写 ----------
        worker_mod = importlib.import_module("worker")
        fake_cli = Path(tmp) / "cli.js"
        fake_cli.write_text("", encoding="utf-8")
        with mock.patch.object(worker_mod.os, "name", "nt"), \
             mock.patch.object(worker_mod, "PI_CLI", str(fake_cli)), \
             mock.patch.object(worker_mod.shutil, "which", return_value="/fake/node"):
            resolved = worker_mod.resolve_agent_cmd("pi --no-approve -p")
        check("Windows spawn 命令 pi 改写为 node cli.js",
              "cli.js" in resolved and "fake/node" in resolved and "--no-approve" in resolved,
              resolved)

        # ---------- 3. worker.py park 保留 solver flags ----------
        ws = Path(tmp) / "ws"
        ws.mkdir()
        state_path = ws / "state.json"
        state_path.write_text(json.dumps({
            "start_ts": time.time(), "solved": ["uc-a"], "submitted": ["uc-a"],
            "flags": {"uc-a": ["f1"]}, "parked": {}, "intel": [],
        }), encoding="utf-8")
        code, out, _, _ = run([sys.executable, str(WORKER), "park", "uc-b", "--reason", "test"], ws,
                              env_extra={"MAX_MEM_PCT": "99", "MAX_LOAD": "99"})
        st = json.loads(state_path.read_text(encoding="utf-8"))
        check("worker save_state 保留 solver 字段",
              code == 0 and st.get("flags", {}).get("uc-a") == ["f1"]
              and st.get("solved") == ["uc-a"] and "uc-b" in st.get("parked", {}), str(st)[:200])

        # ---------- 4. solver 合并 accepted 状态保留 worker 字段 ----------
        state_path.write_text(json.dumps({
            "start_ts": time.time(), "solved": [], "submitted": [], "flags": {},
            "parked": {"uc-b": {"reason": "r", "ts": 1}}, "intel": ["tip"],
        }), encoding="utf-8")
        script = (
            "import os, sys; os.environ['ARENA_WORKSPACE']=sys.argv[1]; "
            "sys.path.insert(0, sys.argv[2]); import solver; "
            "solver._merge_accepted_state('uc-a', 'f1', True)"
        )
        subprocess.run([sys.executable, "-c", script, str(ws), str(SOLVER.parent)],
                       check=True, capture_output=True)
        st = json.loads(state_path.read_text(encoding="utf-8"))
        check("solver _merge_accepted_state 保留 parked/intel",
              st.get("parked", {}).get("uc-b") is not None and st.get("intel") == ["tip"]
              and "uc-a" in st.get("solved", []) and st.get("flags", {}).get("uc-a") == ["f1"],
              str(st)[:300])

        # ---------- 5. tick 兼容 WINDOW_S/WRAPUP_S ----------
        tick_ws = Path(tmp) / "tick_ws"
        (tick_ws / "runs" / "w1").mkdir(parents=True)
        now = time.time()
        (tick_ws / "state.json").write_text(json.dumps({
            "start_ts": now - 16850, "solved": [], "submitted": [], "given_up": [], "current": None,
        }), encoding="utf-8")
        env = {**os.environ, "ARENA_WORKSPACE": str(tick_ws), "WINDOW_S": "18000", "WRAPUP_S": "1200",
               "ARENA_WINDOW_S": "", "ARENA_WRAPUP_S": ""}
        r = subprocess.run([sys.executable, str(TICK), "--json"], capture_output=True, text=True,
                           env=env, timeout=20)
        data = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
        check("tick 读取 WINDOW_S/WRAPUP_S fallback → wrapup", data.get("advice") == "wrapup", str(data))

        # ---------- 6. watchdog 对损坏 status 不崩 + 正常收口 ----------
        wd_ws = Path(tmp) / "wd_ws"
        (wd_ws / "runs" / "bad").mkdir(parents=True)
        (wd_ws / "runs" / "bad" / "status.json").write_text("{broken", encoding="utf-8")
        (wd_ws / "state.json").write_text(json.dumps({"start_ts": time.time()}), encoding="utf-8")
        code, out, _, err = run([sys.executable, str(WATCHDOG), "--once"], wd_ws,
                                env_extra={"MAX_MEM_PCT": "99", "MAX_LOAD": "99"}, timeout=30)
        check("watchdog 遇到损坏 status 不崩", code == 0 and "Traceback" not in err, f"code={code} {err[-200:]}")

        # 正常到点 wrap + closeout（假 solver 不需要网络）
        wrap_ws = Path(tmp) / "wrap_ws"
        wrap_ws.mkdir()
        (wrap_ws / "state.json").write_text(json.dumps({"start_ts": time.time() - 8}), encoding="utf-8")
        env_w = {**os.environ, "ARENA_WORKSPACE": str(wrap_ws), "WINDOW_S": "10",
                 "WRAPUP_S": "5", "TICK_S": "1", "MAX_MEM_PCT": "99", "MAX_LOAD": "99"}
        env_w.pop("ARENA_TOKEN", None); env_w.pop("BENCHMARK_TOKEN", None)
        env_w.pop("CYBER_ARENA_ATTEMPT_ID", None); env_w.pop("CYBER_ARENA_SOLVER_TOKEN", None)
        env_w.pop("CYBER_ARENA_BASE", None)
        proc = subprocess.run([sys.executable, str(WATCHDOG)], capture_output=True, text=True,
                              env=env_w, timeout=25)
        marker = json.loads((wrap_ws / ".closing.json").read_text(encoding="utf-8")) \
            if (wrap_ws / ".closing.json").exists() else {}
        check("watchdog 到点自动 wrap + closeout complete",
              proc.returncode == 0 and marker.get("phase") == "complete"
              and (wrap_ws / "summary.md").exists() and (wrap_ws / "closeout.json").exists(),
              f"rc={proc.returncode} marker={marker} err={proc.stderr[-200:]}")

        # 收口失败重试：summary.json 被目录占用导致 report 抛异常，移开后 watchdog 重试成功
        retry_ws = Path(tmp) / "retry_ws"
        retry_ws.mkdir()
        (retry_ws / "state.json").write_text(json.dumps({"start_ts": time.time() - 8}), encoding="utf-8")
        (retry_ws / "summary.json").mkdir()
        env_r = {**env_w, "ARENA_WORKSPACE": str(retry_ws)}
        p_retry = subprocess.Popen([sys.executable, str(WATCHDOG)], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=env_r)
        time.sleep(1.3)
        still_alive = p_retry.poll() is None
        (retry_ws / "summary.json").rmdir()
        try:
            p_retry.communicate(timeout=15)
            retry_rc = p_retry.returncode
        except subprocess.TimeoutExpired:
            p_retry.kill(); p_retry.communicate()
            retry_rc = -1
        retry_marker = json.loads((retry_ws / ".closing.json").read_text(encoding="utf-8")) \
            if (retry_ws / ".closing.json").exists() else {}
        check("watchdog closeout 失败后继续重试并完成",
              still_alive and retry_rc == 0 and retry_marker.get("phase") == "complete"
              and (retry_ws / "summary.md").exists(),
              f"alive={still_alive} rc={retry_rc} marker={retry_marker}")

        # ---------- 7. main supervisor：commander 退出后自动重启，到点等 closeout ----------
        sup_ws = Path(tmp) / "sup_ws"
        sup_ws.mkdir()
        fake = sup_ws / "fake_commander.py"
        fake.write_text('''import sys, time
with open(sys.argv[1], "a", encoding="utf-8") as fh:
    fh.write("run\\n")
''', encoding="utf-8")
        invocations = sup_ws / "calls.txt"
        env_s = {**os.environ, "ARENA_WORKSPACE": str(sup_ws), "WINDOW_S": "4",
                 "WRAPUP_S": "2", "TICK_S": "1", "COMMANDER_RESTART_SLEEP": "0.2",
                 "CLOSEOUT_WAIT_S": "8",
                 "COMMANDER_CMD": f'"{sys.executable}" "{fake}" "{invocations}"',
                 "AGENT_CMD": f'"{sys.executable}" "-c" "pass"'}
        env_s.pop("ARENA_TOKEN", None); env_s.pop("BENCHMARK_TOKEN", None)
        env_s.pop("CYBER_ARENA_ATTEMPT_ID", None); env_s.pop("CYBER_ARENA_SOLVER_TOKEN", None)
        env_s.pop("CYBER_ARENA_BASE", None)
        proc = subprocess.run([sys.executable, str(MAIN), "--mode", "commander"],
                              capture_output=True, text=True, env=env_s, timeout=25)
        calls = len(invocations.read_text(encoding="utf-8").splitlines()) if invocations.exists() else 0
        boot = json.loads((sup_ws / "boot.json").read_text(encoding="utf-8")) if (sup_ws / "boot.json").exists() else {}
        marker = json.loads((sup_ws / ".closing.json").read_text(encoding="utf-8")) \
            if (sup_ws / ".closing.json").exists() else {}
        check("main supervisor 重启 commander 并完成收口",
              calls >= 2 and boot.get("ok") is True and marker.get("phase") == "complete"
              and proc.returncode == 0,
              f"calls={calls} rc={proc.returncode} boot={boot.get('ok')} marker={marker} err={proc.stderr[-200:]}")

    print()
    if fails:
        print(f"FAILED: {len(fails)} -> {fails}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
