#!/usr/bin/env python3
"""新能力自测：中途插话（msg）+ 模型档位（默认 flash-only，smart 可启用）+ 租约冲突。

跑法： python3 agent/tests/test_steering.py
（不需要网络、不需要 token、不需要 pi；用假 agent 记录它收到的 prompt）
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
TICK = AGENT / "skills" / "arena" / "scripts" / "tick.py"

FAKE = '''import os, sys, time
prompt = sys.argv[-1] if len(sys.argv) > 1 else ""
with open(os.environ["PROMPT_LOG"], "a", encoding="utf-8") as fh:
    fh.write("===ROUND===\\n" + prompt + "\\n")
time.sleep(float(os.environ.get("FAKE_SLEEP", "4")))
'''


def run(args: list[str], ws: Path, extra: dict | None = None, timeout: int = 60):
    env = {**os.environ, "ARENA_WORKSPACE": str(ws), "MAX_MEM_PCT": "99", "MAX_LOAD": "99", **(extra or {})}
    p = subprocess.run([sys.executable, str(WORKER), *args], capture_output=True, text=True,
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
        log = ws / "prompts.log"
        base = {"AGENT_CMD": f'"{sys.executable}" "{fake}"', "MAX_WORKERS": "4",
                "PROMPT_LOG": str(log), "FAKE_SLEEP": "6"}

        # ---------- 1. 中途插话 ----------
        code, out = run(["spawn", "--name", "w1", "--challenge", "uc-1", "--budget", "60"], ws, base)
        check("spawn 成功", code == 0 and out.get("ok") is True, str(out))
        time.sleep(1.0)  # 让第一轮真的跑起来

        code, out = run(["msg", "w1", "换成源码审计角度，别再打黑盒"], ws, base)
        check("msg 写入收件箱", code == 0 and out.get("ok"), str(out))
        check("msg 打断了当前轮", out.get("interrupted") is True, str(out))
        time.sleep(1.5)  # 等 runner 开下一轮

        text = log.read_text(encoding="utf-8") if log.exists() else ""
        rounds = text.count("===ROUND===")
        check("插话触发了第二轮", rounds >= 2, f"rounds={rounds}")
        second = text.split("===ROUND===")[-1]
        check("第二轮 prompt 里带着插话原文", "源码审计角度" in second, second[:200])
        check("第二轮 prompt 保留了任务书", "uc-1" in second, second[:200])

        code, out = run(["board"], ws, base)
        check("board 显示未读插话被消费", "w1" in str(out), str(out)[:200])

        # seq 对账：两条插话必须拿到 1、2；消费后 status.last_seq 跟上，pending 归零
        code, out = run(["msg", "w1", "第二条插话"], ws, base)
        check("msg 返回单调 seq", out.get("seq") == 2, str(out))
        inbox = [json.loads(l) for l in (ws / "runs" / "w1" / "inbox.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        check("inbox 每行都有 seq", [m.get("seq") for m in inbox] == [1, 2], str(inbox))
        time.sleep(1.5)
        st1 = json.loads((ws / "runs" / "w1" / "status.json").read_text(encoding="utf-8"))
        check("runner 把 last_seq 落盘", st1.get("last_seq") == 2, str({k: st1.get(k) for k in ("round", "last_seq")}))
        text2 = log.read_text(encoding="utf-8")
        check("第三轮带上了第二条插话", "第二条插话" in text2.split("===ROUND===")[-1], text2[-200:])
        run(["kill", "w1"], ws, base)

        # ---------- 2a. 默认 flash-only（smart 能力关闭） ----------
        code, out = run(["spawn", "--name", "s1", "--challenge", "uc-2", "--budget", "30", "--tier", "smart"], ws, base)
        check("默认: --tier smart 兼容并落到 flash",
              code == 0 and out.get("tier") == "flash" and out.get("model") == "deepseek-flash"
              and out.get("requested_tier") == "smart", str(out))
        code, out = run(["spawn", "--name", "s2", "--challenge", "uc-3", "--budget", "30", "--tier", "flash"], ws, base)
        check("默认: 无 smart 并发限制，第二个工位可开",
              code == 0 and out.get("tier") == "flash" and out.get("model") == "deepseek-flash", str(out))
        code, out = run(["spawn", "--name", "f1", "--challenge", "uc-4", "--budget", "30"], ws, base)
        check("默认: 不传 tier 也是 flash", code == 0 and out.get("tier") == "flash", str(out))

        code, out = run(["board", "--json"], ws, base)
        tiers = (out or {}).get("tiers") or {}
        check("默认 board 报 flash-only",
              tiers.get("mode") == "flash-only" and tiers.get("smart_enabled") is False
              and tiers.get("smart_live") == 0 and tiers.get("smart_spawned") == 0, str(tiers))

        # ---------- 2b. smart 能力保留：显式开启后可用 ----------
        smart_ws = ws / "smart_ws"
        smart_ws.mkdir()
        smart_env = {**base, "SMART_ENABLED": "1", "TIER_SMART_MODEL": "test-smart",
                     "SMART_MAX_CONCURRENT": "1", "SMART_MAX_SPAWNS": "3"}
        code, out = run(["spawn", "--name", "m1", "--challenge", "uc-5", "--budget", "30", "--tier", "smart"],
                        smart_ws, smart_env)
        check("smart 启用: 第一个能开并解析模型",
              code == 0 and out.get("tier") == "smart" and out.get("model") == "test-smart", str(out))
        code, out = run(["spawn", "--name", "m2", "--challenge", "uc-6", "--budget", "30", "--tier", "smart"],
                        smart_ws, smart_env)
        check("smart 启用: 并发满 → exit 3", code == 3 and "smart" in str(out), f"code={code} {out}")
        code, out = run(["spawn", "--name", "f2", "--challenge", "uc-7", "--budget", "30"],
                        smart_ws, smart_env)
        check("smart 启用: flash 不占 smart 配额",
              code == 0 and out.get("tier") == "flash" and out.get("model") == "deepseek-flash", str(out))
        code, out = run(["board", "--json"], smart_ws, smart_env)
        tiers = (out or {}).get("tiers") or {}
        check("smart 启用: board 报用量与配额",
              tiers.get("mode") == "smart-enabled" and tiers.get("smart_live") == 1
              and tiers.get("smart_spawned") == 1 and tiers.get("smart_cap") == 1, str(tiers))
        for name in ("m1", "f2"):
            run(["kill", name], smart_ws, smart_env)

        # ---------- 3. 租约冲突 ----------
        code, out = run(["spawn", "--name", "w2", "--challenge", "uc-2", "--budget", "30"], ws, base)
        check("同题被占 → 拒绝（exit 3）", code == 3 and "持有" in str(out), f"code={code} {out}")
        code, out = run(["spawn", "--name", "w2", "--challenge", "uc-2", "--budget", "30", "--force"], ws, base)
        check("--force 可抢", code == 0, str(out))

        for name in ("s1", "s2", "f1", "w2"):
            run(["kill", name], ws, base)
        code, out = run(["list"], ws, base)
        check("list 带 tier 字段", all("tier" in w for w in out.get("workers", [])), str(out)[:200])

        # ---------- 4. tick/current：commander 模式按工位 status 推导 ----------
        tick_ws = ws / "tick_ws"
        tick_ws.mkdir()
        now = time.time()
        (tick_ws / "state.json").write_text(json.dumps({
            "start_ts": now - 100, "solved": [], "submitted": [], "given_up": [], "current": None,
        }), encoding="utf-8")
        (tick_ws / "runs" / "w1").mkdir(parents=True)
        (tick_ws / "runs" / "w1" / "status.json").write_text(json.dumps({
            "state": "running", "challenge": "uc-tick", "started_ts": now - 1500, "budget_s": 1800,
        }), encoding="utf-8")

        def run_tick(args: list[str], extra: dict):
            env = {**os.environ, "ARENA_WORKSPACE": str(tick_ws), **extra}
            p = subprocess.run([sys.executable, str(TICK), *args], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", env=env, timeout=30)
            out = p.stdout or ""
            data = {}
            if "--json" in args and out.strip():
                try:
                    data = json.loads(out.strip().splitlines()[-1])
                except Exception:  # noqa: BLE001
                    data = {}
            return p.returncode, out, data

        code, out, data = run_tick(["--json"], {"ARENA_WORKER_NAME": "w1"})
        check("tick 读取 worker status → abandon",
              code == 0 and data.get("advice") == "abandon" and data.get("current") == "uc-tick"
              and data.get("current_source") == "worker_status"
              and int(data.get("current_elapsed_s") or 0) >= 1200, str(data))

        code, out, data = run_tick(["--json"], {
            "ARENA_WORKER_NAME": "missing", "ARENA_CHALLENGE_ID": "uc-env",
            "ARENA_TASK_STARTED_TS": str(now - 1500),
        })
        check("tick 回退 env challenge/started_ts → abandon",
              code == 0 and data.get("advice") == "abandon" and data.get("current") == "uc-env", str(data))

        st_tick = json.loads((tick_ws / "state.json").read_text(encoding="utf-8"))
        st_tick["current"] = {"id": "uc-legacy", "started_ts": now - 1500}
        (tick_ws / "state.json").write_text(json.dumps(st_tick), encoding="utf-8")
        code, out, data = run_tick([], {})
        check("tick 兼容 state.current → abandon",
              code == 0 and ">>> ADVICE: abandon" in out and "uc-legacy" in out, out[-200:])

        # ---------- 5. 单工位 token 上限 ----------
        tok_fake = ws / "fake_token_agent.py"
        tok_fake.write_text('''import time
print('{"type":"message_end","message":{"role":"assistant","usage":{"totalTokens":1000}}}', flush=True)
time.sleep(30)
''', encoding="utf-8")
        env_tok = {**base, "AGENT_CMD": f'"{sys.executable}" "{tok_fake}"',
                   "MAX_WORKER_TOKENS": "100"}
        code, out = run(["spawn", "--name", "tok1", "--challenge", "uc-tok", "--budget", "60"],
                        ws, env_tok)
        check("token-cap: spawn 成功", code == 0 and out.get("ok") is True, str(out))
        st_tok = {}
        for _ in range(30):
            p = ws / "runs" / "tok1" / "status.json"
            if p.exists():
                st_tok = json.loads(p.read_text(encoding="utf-8"))
                if st_tok.get("state") in ("exited", "finished", "failed", "timeout", "killed"):
                    break
            time.sleep(0.2)
        log_text = (ws / "log.jsonl").read_text(encoding="utf-8") if (ws / "log.jsonl").exists() else ""
        check("token-cap: 超过 MAX_WORKER_TOKENS 立即停止工位",
              st_tok.get("error") == "token_limit" and st_tok.get("state") == "exited"
              and "worker_token_limit" in log_text, str(st_tok))
        run(["kill", "tok1"], ws, env_tok)

    print()
    if fails:
        print(f"FAILED: {len(fails)} -> {fails}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
