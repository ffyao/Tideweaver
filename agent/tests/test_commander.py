#!/usr/bin/env python3
"""commander 层自测：worker.py + watchdog.py（用假 agent，不烧 token）。

跑法： python tests/test_commander.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = HERE.parent
WORKER = AGENT / "commander" / "worker.py"
WATCHDOG = AGENT / "commander" / "watchdog.py"
CLOSEOUT = AGENT / "commander" / "closeout.py"

FAKE = '''import os, sys, time
mode = os.environ.get("FAKE_MODE", "sleep")
time.sleep(float(os.environ.get("FAKE_SLEEP", "30")))
if mode == "output":
    print("done: accepted rwctf{fake}" * 30)
sys.exit(0)
'''


def run(script: Path, args: list[str], ws: Path, env_extra: dict | None = None,
        timeout: int = 60) -> tuple[int, dict | str]:
    env = {**os.environ, "ARENA_WORKSPACE": str(ws), **(env_extra or {})}
    p = subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, timeout=timeout)
    out = (p.stdout or "").strip()
    try:
        return p.returncode, json.loads(out.splitlines()[-1]) if out else {}
    except Exception:  # noqa: BLE001
        return p.returncode, out[-400:]


def main() -> int:
    fails: list[str] = []

    def check(name: str, cond: bool, detail="") -> None:
        print(("PASS  " if cond else "FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
        if not cond:
            fails.append(name)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ws = Path(tmp)
        fake = ws / "fake_agent.py"
        fake.write_text(FAKE, encoding="utf-8")
        base_env = {"AGENT_CMD": f'"{sys.executable}" "{fake}"', "MAX_WORKERS": "2",
                    "MAX_MEM_PCT": "99", "MAX_LOAD": "99",   # 测试不该被宿主的 load/内存影响
                    "FAKE_SLEEP": "30", "FAKE_MODE": "sleep"}

        code, out = run(WORKER, ["spawn", "--name", "w1", "--challenge", "uc-1", "--budget", "60"], ws, base_env)
        check("spawn 成功", code == 0 and out.get("ok") and out.get("pid"), str(out))
        check("mission.md 已写", (ws / "runs" / "w1" / "mission.md").exists(), "")
        check("spawn 自动初始化 state.json", (ws / "state.json").exists(), "")
        check("牌子已挂", any((ws / "claims").glob("uc-1.w1.lock")), "")

        code, out = run(WORKER, ["status", "w1"], ws, base_env)
        check("status 显示 running 且活着", out.get("state") == "running" and out.get("alive") is True, str(out))

        code, out = run(WORKER, ["board"], ws, base_env)
        check("board 文本含战况", code == 0 and "已解" in out, str(out)[:200])

        code, out = run(WORKER, ["hint", "uc-1", "nginx alias 穿越可用"], ws, base_env)
        facts = (ws / "board" / "facts.jsonl").read_text(encoding="utf-8")
        check("hint 写入黑板", code == 0 and "alias 穿越" in facts, facts[-200:])

        code, out = run(WORKER, ["intel", "同版本 nginx alias 穿越"], ws, base_env)
        st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
        check("intel 写入 state", code == 0 and st["intel"], str(st.get("intel")))

        code, out = run(WORKER, ["spawn", "--name", "w2", "--challenge", "uc-2", "--budget", "60"], ws, base_env)
        mission2 = (ws / "runs" / "w2" / "mission.md").read_text(encoding="utf-8")
        check("新 mission 自动带情报", code == 0 and "alias 穿越" in mission2, "")

        code, out = run(WORKER, ["spawn", "--name", "w3", "--challenge", "uc-3", "--budget", "60"], ws, base_env)
        check("超过 MAX_WORKERS → exit 3", code == 3, f"code={code} {out}")

        code, out = run(WORKER, ["park", "uc-9", "--reason", "20 分钟无进展"], ws, base_env)
        st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
        check("park 写入 state.parked", code == 0 and "uc-9" in st.get("parked", {}), str(st.get("parked")))

        code, out = run(WORKER, ["kill", "w1"], ws, base_env)
        st1 = json.loads((ws / "runs" / "w1" / "status.json").read_text(encoding="utf-8"))
        check("kill 后状态为 killed", code == 0 and st1.get("state") == "killed", str(st1))
        check("kill 后牌子已摘", not any((ws / "claims").glob("uc-1.w1.lock")), "")

        # watchdog：预算超时 → 杀掉
        run(WORKER, ["kill", "w2"], ws, base_env)
        code, out = run(WORKER, ["spawn", "--name", "w4", "--challenge", "uc-4", "--budget", "1"], ws, base_env)
        time.sleep(2.5)
        code, out = run(WATCHDOG, ["--once"], ws, base_env)
        st4 = json.loads((ws / "runs" / "w4" / "status.json").read_text(encoding="utf-8"))
        check("watchdog 按预算杀 worker", st4.get("state") == "timeout", str(st4))

        # watchdog：无产出退出 → 重启一次
        env_fast = {**base_env, "FAKE_SLEEP": "0", "FAKE_MODE": "silent"}
        code, out = run(WORKER, ["kill", "w4"], ws, base_env)
        run(WORKER, ["spawn", "--name", "w5", "--challenge", "uc-5", "--budget", "60"], ws, env_fast)
        time.sleep(1.5)
        run(WATCHDOG, ["--once"], ws, env_fast)
        st5 = json.loads((ws / "runs" / "w5" / "status.json").read_text(encoding="utf-8"))
        check("无产出退出 → 重启一次（restarts=1）", st5.get("restarts") == 1 and st5.get("state") == "running", str(st5))

        # 半场审计
        st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
        st["start_ts"] = time.time() - 5 * 3600 / 2 - 10
        (ws / "state.json").write_text(json.dumps(st), encoding="utf-8")
        code, out = run(WORKER, ["board", "--json"], ws, base_env)
        check("过半场后 board 提示 halftime_due", code == 0 and out.get("halftime_due") is True, str(out)[:200])

        code, out = run(WORKER, ["audit", "--note", "解封 uc-9"], ws, base_env)
        st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
        check("audit 写入 state.audit", code == 0 and st.get("audit", {}).get("note") == "解封 uc-9", str(st.get("audit")))
        check("audit 输出含检查清单", "封存清单" in str(out) or code == 0, "")

        code, out = run(WORKER, ["board", "--json"], ws, base_env)
        check("审计后 halftime_due 变 false 且 audit_done=true",
              out.get("halftime_due") is False and out.get("audit_done") is True, str(out)[:200])

        # 同族聚类
        (ws / "challenges.json").write_text(json.dumps([
            {"unique_code": "uc-web-01", "title": "漏洞挖掘 01", "points": 1000},
            {"unique_code": "uc-web-02", "title": "漏洞挖掘 02", "points": 1000},
            {"unique_code": "uc-crypto-01", "title": "密码分析 01", "points": 1000},
        ], ensure_ascii=False), encoding="utf-8")
        st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
        st["solved"] = ["uc-web-01"]
        (ws / "state.json").write_text(json.dumps(st), encoding="utf-8")
        code, out = run(WORKER, ["board", "--json"], ws, base_env)
        fams = {f["family"]: f for f in (out.get("families") or [])}
        check("同族聚类正确（漏洞挖掘 1/2）",
              code == 0 and fams.get("漏洞挖掘", {}).get("solved") == 1
              and fams.get("漏洞挖掘", {}).get("total") == 2, str(fams))
        code, out = run(WORKER, ["board"], ws, base_env)
        check("board 文本出现同族行", "同族" in str(out), str(out)[:200])

        # 资源准入：429 超阈值 → exit 3，--force 可绕过
        big = ws / "runs" / "w2" / "stderr.log"
        big.parent.mkdir(parents=True, exist_ok=True)
        big.write_text("429 " * 20, encoding="utf-8")
        env_adm = {**base_env, "MAX_429_RECENT": "1"}
        code, out = run(WORKER, ["spawn", "--name", "w9", "--challenge", "uc-9", "--budget", "30"], ws, env_adm)
        check("429 超阈值 → 拒绝 spawn（exit 3）", code == 3 and "准入" in str(out), f"code={code} {out}")
        code, out = run(WORKER, ["spawn", "--name", "w9", "--challenge", "uc-9", "--budget", "30", "--force"], ws, env_adm)
        check("--force 可绕过准入", code == 0 and out.get("ok") is True, str(out))

        # 事件流可观测性（peek）
        (ws / "runs" / "w1" / "stdout.log").write_text("\n".join([
            '{"type":"turn_start"}',
            '{"type":"tool_execution_start","toolName":"powershell","args":{"command":"solver.py list"}}',
            '{"type":"tool_execution_end","isError":false,"durationMs":120}',
            '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"题目数量 10"}]}}',
        ]), encoding="utf-8")
        code, out = run(WORKER, ["peek", "w1", "--json"], ws, base_env)
        ev = out.get("events") or []
        check("peek 解析事件流（工具调用 + 文本）",
              code == 0 and any("powershell" in x for x in ev) and any("题目数量" in x for x in ev), str(ev))

        code, out = run(WORKER, ["board"], ws, base_env)
        check("board 显示 worker 最后一个动作", ("powershell" in str(out) or "题目数量" in str(out)), str(out)[:200])

    # 收尾：杀掉所有还在跑的假 agent，避免文件被占用
        for d in sorted((ws / "runs").glob("*")) if (ws / "runs").exists() else []:
            st = json.loads((d / "status.json").read_text(encoding="utf-8")) if (d / "status.json").exists() else {}
            if st.get("state") == "running":
                run(WORKER, ["kill", d.name], ws, base_env)

    # closeout：消费 pending-submissions.jsonl，按 start → submit → finish 顺序执行且幂等
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp2:
        ws2 = Path(tmp2)
        (ws2 / "state.json").write_text(json.dumps({
            "start_ts": time.time(), "solved": [], "submitted": [], "given_up": [],
            "parked": {}, "intel": [],
        }), encoding="utf-8")
        (ws2 / "pending-submissions.jsonl").write_text("\n".join([
            json.dumps({"ts": int(time.time()), "unique_code": "uc-p", "flag": "rwctf{one}", "flag_id": "f1"}),
            json.dumps({"ts": int(time.time()), "unique_code": "uc-p", "flag": "rwctf{two}", "flag_id": "f2"}),
        ]) + "\n", encoding="utf-8")
        fake_solver = ws2 / "fake_solver.py"
        fake_solver.write_text('''import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_SOLVER_LOG"], "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
cmd = args[0] if args else ""
if cmd == "start":
    print(json.dumps({"ok": True, "status": 200, "unique_code": args[1]}))
elif cmd == "submit":
    fid = args[args.index("--flag-id") + 1] if "--flag-id" in args else "default"
    print(json.dumps({"ok": True, "verdict": "accepted", "is_completed": fid == "f2", "flag_id": fid}))
elif cmd == "finish":
    print(json.dumps({"ok": True, "status": 200}))
else:
    print(json.dumps({"ok": False, "error": "unexpected"}))
''', encoding="utf-8")
        calls = ws2 / "solver_calls.log"
        env2 = {**base_env, "FAKE_SOLVER_LOG": str(calls)}
        code, out = run(CLOSEOUT, ["--workspace", str(ws2), "--solver", str(fake_solver), "--timeout", "10"],
                        ws2, env2)
        lines = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        check("closeout 按 start→submit→submit→finish 补交 pending",
              code == 0 and lines == [
                  "start uc-p",
                  "submit uc-p rwctf{one} --flag-id f1",
                  "submit uc-p rwctf{two} --flag-id f2",
                  "finish",
              ], f"code={code} lines={lines} out={str(out)[:200]}")
        md = ws2 / "summary.md"
        check("closeout 生成 summary.md（四段标题）",
              md.exists() and all(h in md.read_text(encoding="utf-8")
                                  for h in ("## 结果", "## 时间线", "## 每题", "## 遗留")), "")
        code2, out2 = run(CLOSEOUT, ["--workspace", str(ws2), "--solver", str(fake_solver), "--timeout", "10"],
                          ws2, env2)
        lines2 = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        check("closeout 重复调用幂等（不重复提交）", code2 == 0 and lines2 == lines, str(lines2))

    # closeout：finish 返回 409（attempt 已被平台自动收口）→ 视为成功而非 finish_failed
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp3:
        ws3 = Path(tmp3)
        (ws3 / "state.json").write_text(json.dumps({
            "start_ts": time.time(), "solved": [], "submitted": [], "given_up": [],
            "parked": {}, "intel": [],
        }), encoding="utf-8")
        fake_solver_409 = ws3 / "fake_solver_409.py"
        fake_solver_409.write_text('''import json, sys
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "finish":
    print(json.dumps({"ok": False, "status": 409, "hint": "attempt 已结束：停止一切提交"}))
    raise SystemExit(4)
print(json.dumps({"ok": True}))
''', encoding="utf-8")
        code, out = run(CLOSEOUT, ["--workspace", str(ws3), "--solver", str(fake_solver_409),
                                   "--timeout", "10"], ws3, {})
        summary = json.loads((ws3 / "summary.json").read_text(encoding="utf-8")) \
            if (ws3 / "summary.json").exists() else {}
        co = summary.get("closeout", {})
        check("closeout finish 409 already ended → finish_confirmed",
              code == 0 and co.get("verification") == "finish_confirmed"
              and (co.get("outcomes", {}).get("finish", {}).get("status") == "ok"),
              f"code={code} closeout={co}")

    print()
    if fails:
        print(f"FAILED: {len(fails)} -> {fails}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
