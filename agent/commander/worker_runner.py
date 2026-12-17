#!/usr/bin/env python3
"""worker_runner.py —— 工位运行器：把"一次性 pi 进程"改造成**可分回合对话**的工位。

背景：平台不给我们 tmux，`pi -p` 又只能一次性喂一段 prompt。于是 sapper 的
`msg`（往 pane 输入框打字）在本地没有等价物。这个运行器补上这一环：

    worker.py spawn → worker_runner.py（本文件，常驻）
                         └─ round 1: pi -p "<任务书>"          ← 正常开工
                         └─ round 2: pi -p "<插话 + 任务书摘要>"  ← 指挥官 msg 之后
                         └─ ...

规则：
  · 每轮开始前读 runs/<name>/inbox.jsonl，把**还没消费**的插话拼进 prompt（最新最后）
  · 轮次之间不重建上下文以外的状态：所有记忆仍在文件里（notes/board/state）
  · 收件箱空了就结束（正常收工）；还有就再开一轮，最多 MAX_ROUNDS 轮
  · `worker.py msg --interrupt` 会给正在跑的 pi 发 SIGINT，让它提前结束本轮，
    从而在秒级把新指令送进去（这就是"中途插话"）

环境变量：
  AGENT_CMD       worker 的 agent 启动命令（默认 pi -p）
  ANTHROPIC_.../DEEPSEEK_API_KEY  由 agent 自己读，本文件不碰
  RUNNER_MAX_ROUNDS  最多几轮（默认 6）
  RUNNER_ROUND_S     单轮最长秒数（默认取剩余预算）

用法（由 worker.py spawn 调起，不要手工跑）：
  python3 worker_runner.py --name w1
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from s4io import TERMINAL, append_json, lock, read_json, write_json, stop_tree
from leases import owned, release, renew
from status import read_status as _read_status, update_status as _update_status, write_status_locked as _write_status_locked

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

WS = Path(os.environ.get("ARENA_WORKSPACE") or "/workspace")
RUNS = WS / "runs"
MAX_ROUNDS = int(os.environ.get("RUNNER_MAX_ROUNDS", "6"))
ROUND_S = int(os.environ.get("RUNNER_ROUND_S", "0"))  # 0 = 用剩余预算
AGENT_CMD = os.environ.get("AGENT_CMD") or "pi -p"
try:
    MAX_WORKER_TOKENS = int(os.environ.get("MAX_WORKER_TOKENS", "20000000"))
except ValueError:
    MAX_WORKER_TOKENS = 20_000_000
if MAX_WORKER_TOKENS < 0:
    MAX_WORKER_TOKENS = 0


def _usage_total(usage) -> int:
    if not isinstance(usage, dict):
        return 0

    def num(value) -> float:
        if isinstance(value, bool):
            return 0.0
        try:
            value = float(value)
        except (TypeError, ValueError):
            return 0.0
        return value if value >= 0 else 0.0

    for key in ("totalTokens", "total_tokens"):
        if usage.get(key) is not None:
            return int(num(usage.get(key)))
    for keys in (
        ("input", "output", "cacheRead", "cacheWrite"),
        ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens"),
        ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"),
    ):
        if usage.get(keys[0]) is not None and usage.get(keys[1]) is not None:
            return int(sum(num(usage.get(k)) for k in keys))
    return 0


class _TokenMeter:
    """增量读取 pi --mode json 事件流，统计本工位累计 token；超过上限返回 True。"""

    def __init__(self, path: Path, limit: int):
        self.path = path
        self.limit = max(0, int(limit))
        self.total = 0
        self.offset = 0
        self.partial = b""
        self.last_scan = 0.0
        if self.limit > 0 and path.exists():
            try:
                raw = path.read_bytes()
            except OSError:
                raw = b""
            if raw:
                lines = raw.split(b"\n")
                tail = lines.pop()
                for line in lines:
                    self.total += self._line_tokens(line)
                self.offset = len(raw)
                if tail:
                    self.partial = tail

    @staticmethod
    def _line_tokens(raw: bytes) -> int:
        if b'"message_end"' not in raw:
            return 0
        try:
            event = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, TypeError):
            return 0
        if not isinstance(event, dict) or event.get("type") != "message_end":
            return 0
        msg = event.get("message") or {}
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            return 0
        return _usage_total(msg.get("usage") or event.get("usage"))

    def exceeded(self, now: float) -> bool:
        if self.limit <= 0:
            return False
        if now - self.last_scan >= 0.5:
            self.last_scan = now
            try:
                size = self.path.stat().st_size
                if size < self.offset:
                    self.offset, self.partial = 0, b""
                with self.path.open("rb") as fh:
                    fh.seek(self.offset)
                    data = fh.read()
                    self.offset += len(data)
            except OSError:
                data = b""
            if data:
                buf = self.partial + data
                lines = buf.split(b"\n")
                self.partial = lines.pop()
                for line in lines:
                    self.total += self._line_tokens(line)
        return self.total >= self.limit > 0

# 收到 SIGINT 时不要跟着死：那是 worker.py msg --interrupt 打给"本轮 pi"的信号，
# 我们要活着进入下一轮。给 pi 单独开进程组，信号由 worker.py 定向发给它。
_STOP = {"flag": False}


def _on_term(signum, _frame):  # noqa: ANN001
    _STOP["flag"] = True


def split_cmd(cmd: str) -> list[str]:
    import shlex
    if os.name != "nt":
        return shlex.split(cmd)
    parts = shlex.split(cmd, posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]


def load_json(p: Path, default):
    try:
        value = read_json(p, default)
        return value if isinstance(value, dict) else default
    except Exception:  # malformed concurrent/legacy file fails closed to default
        return default


def save_status(d: Path, changes: dict, generation: float | None = None) -> dict:
    """Merge under the shared status lock; terminal/new generation always wins."""
    return _update_status(d, changes, generation)


def finish_round(d: Path, generation: float, ended: float, code: int | None) -> dict:
    """Record child exit even if watchdog has already made the run terminal."""
    with lock(d / ".status.mutex"):
        current = _read_status(d)
        if float(current.get("started_ts") or 0) != generation:
            return current
        rounds = list(current.get("rounds") or [])
        if rounds:
            rounds[-1].update({"ended_ts": ended, "exit_code": code})
        current.update({"rounds": rounds, "round_pid": 0})
        _write_status_locked(d, current, terminal_override=True)
        return current


def release_generation(d: Path, uc: str, name: str, generation: float) -> None:
    with lock(d / ".status.mutex"):
        current = _read_status(d)
        if float(current.get("started_ts") or 0) == generation:
            release(WS, uc, name)


def read_inbox(d: Path) -> list[dict]:
    """Read complete lines under the writer's lock; seq is the only acknowledgement."""
    path = d / "inbox.jsonl"
    if not path.exists():
        return []
    with lock(path.with_suffix(path.suffix + ".mutex")):
        text = path.read_text(encoding="utf-8", errors="replace")
    out = []
    for index, raw in enumerate(text.splitlines(keepends=True), 1):
        if not raw.endswith("\n") or not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            # A partial JSON message is never treated as a legacy plain-text order.
            if raw.lstrip().startswith(("{", "[")):
                continue
            item = {"ts": time.time(), "text": raw.strip()}
        if not isinstance(item, dict):
            continue
        seq = item.get("seq", index)
        if type(seq) is not int or seq <= 0:
            continue
        out.append({**item, "seq": seq})
    return out


def compose_prompt(mission: str, msgs: list[dict], round_no: int) -> str:
    """第一轮原样用任务书；后续轮次把插话顶到前面，并重申任务书。"""
    if round_no == 1 and not msgs:
        return mission
    head = ""
    if msgs:
        lines = []
        for m in msgs:
            who = m.get("src") or "commander"
            when = time.strftime("%H:%M:%S", time.localtime(float(m.get("ts") or time.time())))
            lines.append(f"- [{when} {who}] {m.get('text', '')}")
        head = ("## 指挥官插话（按时间顺序，最新最后；优先级高于任务书里的旧计划）\n"
                + "\n".join(lines)
                + "\n\n先确认这些插话，再继续。已经做完的插话不要重复执行。\n\n---\n\n")
    else:
        head = ("## 继续（上一轮没有产出就退出了）\n"
                "先读 notes 与黑板，再从上次停下的地方继续；不要从头重来。\n\n---\n\n")
    return head + mission


def main(argv: list[str]) -> int:
    name, budget_arg = "", None
    for i, tok in enumerate(argv):
        if tok == "--name" and i + 1 < len(argv):
            name = argv[i + 1]
        if tok == "--budget" and i + 1 < len(argv):
            try:
                budget_arg = float(argv[i + 1])
            except ValueError:
                budget_arg = None
    if not name:
        print("need --name", file=sys.stderr)
        return 2

    d = RUNS / name
    d.mkdir(parents=True, exist_ok=True)
    mission_path = d / "mission.md"
    mission = mission_path.read_text(encoding="utf-8") if mission_path.exists() else ""
    if not mission:
        print("mission.md missing", file=sys.stderr)
        return 2

    st = _read_status(d)
    # A watchdog restart must retain the first generation's absolute deadline.
    started = float(st.get("started_ts") or time.time())
    budget = float(st.get("budget_s") or budget_arg or 1200)
    generation = started
    last_seq = int(st.get("last_seq") or 0)
    round_no = int(st.get("round") or 0)

    signal.signal(signal.SIGINT, _on_term)
    signal.signal(signal.SIGTERM, _on_term)

    cmd = split_cmd(AGENT_CMD)
    if not cmd:
        save_status(d, {"state": "failed", "error": "AGENT_CMD 为空", "ended_ts": time.time()}, generation)
        return 2
    if cmd and any("pi-coding-agent" in x or x.lower().endswith(("pi", "pi.cmd")) for x in cmd):
        if "--mode" not in cmd and os.environ.get("PI_MODE_JSON", "1") == "1":
            cmd += ["--mode", "json"]

    size_before = (d / "stdout.log").stat().st_size if (d / "stdout.log").exists() else 0
    stopped, timed_out, token_limited = False, False, False
    token_meter = _TokenMeter(d / "stdout.log", MAX_WORKER_TOKENS)
    while round_no < MAX_ROUNDS and not _STOP["flag"]:
        current = _read_status(d)
        uc = str(current.get("challenge") or "")
        if (float(current.get("started_ts") or 0) != generation or current.get("state") in TERMINAL
                or not owned(WS, uc, name)):
            stopped = True
            break
        remaining = budget - (time.time() - started)
        if remaining <= 5:
            save_status(d, {"state": "budget_over", "ended_ts": time.time()}, generation)
            release_generation(d, uc, name, generation)
            return 0
        round_no += 1
        msgs_all = read_inbox(d)
        fresh = [m for m in msgs_all if int(m["seq"]) > last_seq]
        if fresh:
            last_seq = max(int(m["seq"]) for m in fresh)
        prompt, t0 = compose_prompt(mission, fresh, round_no), time.time()
        out, err = (d / "stdout.log").open("a", encoding="utf-8"), (d / "stderr.log").open("a", encoding="utf-8")
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        try:
            # No child may start after a terminal/generation/lease transition.
            with lock(d / ".status.mutex"):
                current = _read_status(d)
                if (float(current.get("started_ts") or 0) != generation or current.get("state") in TERMINAL
                        or not renew(WS, str(current.get("challenge") or ""), name)):
                    stopped = True
                    break
                child_env = {
                    **os.environ,
                    "ARENA_WORKER_NAME": name,
                    "ARENA_CHALLENGE_ID": str(current.get("challenge") or ""),
                    "ARENA_TASK_STARTED_TS": str(current.get("started_ts") or generation),
                }
                proc = subprocess.Popen(cmd + [prompt], stdout=out, stderr=err, cwd=str(WS), env=child_env, **kwargs)  # noqa: S603
                rounds = list(current.get("rounds") or []) + [{"round": round_no, "started_ts": t0, "msgs": len(fresh)}]
                current.update({"state": "running", "pid": os.getpid(), "round_pid": proc.pid, "round": round_no,
                                "last_seq": last_seq, "round_started_ts": t0, "rounds": rounds})
                _write_status_locked(d, current, terminal_override=False)
        except OSError:
            out.close(); err.close()
            save_status(d, {"state": "failed", "error": "agent 启动失败", "ended_ts": time.time()}, generation)
            release_generation(d, uc, name, generation)
            return 2
        finally:
            if stopped:
                out.close(); err.close()
        if stopped:
            break
        deadline = time.monotonic() + (min(remaining, ROUND_S) if ROUND_S > 0 else remaining)
        ttl = float(current.get("lease_ttl") or budget)
        heartbeat = time.monotonic() + min(60., max(.1, ttl / 2))
        try:
            while proc.poll() is None and not _STOP["flag"]:
                current = _read_status(d)
                if (float(current.get("started_ts") or 0) != generation or current.get("state") in TERMINAL
                        or not owned(WS, str(current.get("challenge") or ""), name)):
                    stopped = True; _kill_tree(proc); break
                if time.monotonic() >= deadline:
                    timed_out = True; _kill_tree(proc); break
                if token_meter.exceeded(time.monotonic()):
                    token_limited = True
                    timed_out = True
                    _kill_tree(proc)
                    try:
                        append_json(WS / "log.jsonl", {
                            "ts": int(time.time()), "act": "worker_token_limit",
                            "worker": name, "uc": uc, "tokens": int(token_meter.total),
                            "limit": MAX_WORKER_TOKENS,
                        })
                    except Exception:  # noqa: BLE001
                        pass
                    break
                if time.monotonic() >= heartbeat:
                    if not renew(WS, str(current.get("challenge") or ""), name):
                        stopped = True; _kill_tree(proc); break
                    save_status(d, {"heartbeat_ts": time.time()}, generation)
                    heartbeat = time.monotonic() + min(60., max(.1, ttl / 2))
                time.sleep(.1)
        finally:
            if _STOP["flag"] and proc.poll() is None:
                stopped = True
                _kill_tree(proc)
            out.close(); err.close()
        code, ended = proc.poll(), time.time()
        if code is None:
            _kill_tree(proc)
            code = proc.poll()
        latest = finish_round(d, generation, ended, code)
        if latest.get("state") not in TERMINAL:
            save_status(d, {"last_seq": last_seq, "round": round_no,
                            **({"state": "round_timeout"} if timed_out else {})}, generation)
        if stopped or _STOP["flag"] or timed_out:
            break
        msgs_now = read_inbox(d)
        if any(int(m["seq"]) > last_seq for m in msgs_now):
            continue
        if code == 0:
            break

    latest = _read_status(d) or st
    if float(latest.get("started_ts") or 0) != generation or latest.get("state") in TERMINAL:
        if float(latest.get("started_ts") or 0) == generation:
            release_generation(d, str(latest.get("challenge") or ""), name, generation)
        return 0
    size_after = (d / "stdout.log").stat().st_size if (d / "stdout.log").exists() else 0
    final = "exited" if timed_out or size_after - size_before < 200 else "finished"
    extra = {"error": "token_limit", "tokens": int(token_meter.total),
             "token_limit": MAX_WORKER_TOKENS} if token_limited else {}
    save_status(d, {"state": final, "ended_ts": time.time(), "round": round_no,
                    "output_bytes": size_after, **extra}, generation)
    if final == "finished":
        release_generation(d, str(latest.get("challenge") or ""), name, generation)
    return 0


def _kill_tree(proc: subprocess.Popen) -> None:
    stop_tree(proc.pid)
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=1)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
