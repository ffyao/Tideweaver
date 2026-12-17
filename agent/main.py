#!/usr/bin/env python3
"""编排层：把 25 道题排成队列，最多 3 个并发 agent，各自有硬超时，全局到点收口。

它不是 agent，是**调度程序**：把"一次 agent 调用"当成一个函数来调。

两种模式：
  --mode script      脚本调度（默认）：队列 + 并发 + 硬超时
  --mode commander   指挥官 + worker：由 AI 指挥官读战况、派人、封存（见 commander/COMMANDER.md）

用法：
  python3 main.py --queue queue.json                 # 真跑（会 spawn agent）
  python3 main.py --queue queue.json --dry-run       # 只打印计划，不启动 agent
环境变量：
  ARENA_WORKSPACE   工作目录（默认 /workspace）
  AGENT_CMD         agent 启动命令（默认 pi；容器里通常是 agent-compose-runtime prompt --provider pi）
  AGENT_ARGS        追加参数（默认 --mode json 由平台决定，这里留空即可）
  TASK_TIMEOUT_S    单题硬超时（默认 1200 = 20 分钟）
  MAX_PARALLEL      并发上限（默认 3 —— 平台同时只允许 3 个题目环境）
  WINDOW_S          总窗口（默认 18000 = 5 小时）
  STOP_NEW_S        剩余多少秒时不再开新题（默认 1800 = 30 分钟）
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:  # 容器/终端 locale 可能是 GBK，别让打印把调度器搞崩
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

WS = Path(os.environ.get("ARENA_WORKSPACE") or "/workspace")
AGENT_CMD = os.environ.get("AGENT_CMD", "pi")
AGENT_ARGS = shlex.split(os.environ.get("AGENT_ARGS", ""))
TASK_TIMEOUT_S = int(os.environ.get("TASK_TIMEOUT_S", 20 * 60))
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", 3))
WINDOW_S = int(os.environ.get("WINDOW_S", 5 * 3600))
WRAPUP_S = int(os.environ.get("WRAPUP_S", 1200))
STOP_NEW_S = int(os.environ.get("STOP_NEW_S", 30 * 60))
COMMANDER_RESTART_SLEEP = float(os.environ.get("COMMANDER_RESTART_SLEEP", "5"))
CLOSEOUT_WAIT_S = int(os.environ.get("CLOSEOUT_WAIT_S", "180"))
WATCHDOG_MAX_RESTARTS = int(os.environ.get("WATCHDOG_MAX_RESTARTS", "10"))
FLASH_MODEL = os.environ.get("TIER_FLASH_MODEL") or "deepseek-flash"
COMMANDER_MODEL = os.environ.get("COMMANDER_MODEL") or FLASH_MODEL

PROMPT = """你在一场无人值守的 CTF 比赛中，现在只解这一道题，然后就必须返回。

题目：{name}
unique_code：{cid}

开工前按顺序做：
1. 读 {ws}/state.json 和 {ws}/{cid}/notes.md（如果存在）
2. 运行 python3 <arena 技能目录>/scripts/tick.py，按它的结论决定继续还是弃题
3. 用 solver.py 拿题面与附件：`solver.py files {cid}`（base64 自动解码落盘）
4. 提交 flag 前必须先 `solver.py start {cid}`；交 flag 用 `solver.py submit {cid} <flag>`

硬性约束：
- 单题最多 {minutes} 分钟，超时会被外部强杀，届时未落盘的结论全部丢失
- 每做完一个动作立刻写回 {ws}/{cid}/notes.md
- 大输出落盘，上下文里只留结论
- 平台不提供 MCP，只有 HTTP；容器内没有外网，装不了东西
- accepted 会自动释放该题环境；rejected 不加分也不释放，不要原样重试
- 不要问任何人任何问题，没有人会回答
- 拿到 accepted 立刻换下一题（state.json 已由 solver.py 自动更新）
"""


def now() -> float:
    return time.time()


# ---------------------------------------------------------------- 孤儿进程回收
# 容器内 main.py 常常是 PID 1：worker.py spawn 的 runner 失去父进程后会被托管给
# PID 1，退出时如果不 wait 就会变成 zombie。zombie 会占满 MAX_WORKERS、让
# pid_alive 误判、并在 closeout 时被误标成 wrap_failed。
_OWNED_LOCK = threading.Lock()
_OWNED_PIDS: set[int] = set()
_REAPER_STARTED = False


def _tracked_popen(cmd, **kwargs) -> subprocess.Popen:
    with _OWNED_LOCK:
        proc = subprocess.Popen(cmd, **kwargs)
        _OWNED_PIDS.add(proc.pid)
    return proc


def _untrack(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    with _OWNED_LOCK:
        _OWNED_PIDS.discard(proc.pid)


def _reap_orphans() -> int:
    """回收非受管子进程的 zombie；不碰仍在被 subprocess.wait/poll 管理的直接子进程。"""
    if os.name == "nt" or not hasattr(os, "waitid") or not hasattr(os, "WNOWAIT"):
        return 0
    reaped = 0
    with _OWNED_LOCK:
        while True:
            try:
                info = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except (ChildProcessError, OSError):
                break
            if info is None:
                break
            pid = int(info.si_pid or 0)
            if pid <= 0 or pid in _OWNED_PIDS:
                # 受管子进程由其 waiter 回收，等下一轮再扫
                break
            try:
                got, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                continue
            except OSError:
                break
            if got == pid:
                reaped += 1
            else:
                break
    return reaped


def _start_orphan_reaper() -> None:
    global _REAPER_STARTED
    if _REAPER_STARTED or os.name == "nt" or not hasattr(os, "waitid"):
        return
    _REAPER_STARTED = True

    def loop() -> None:
        while True:
            try:
                _reap_orphans()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)

    threading.Thread(target=loop, name="orphan-reaper", daemon=True).start()


def _storage_module():
    """延迟导入 commander/storage（main.py 与 commander 同镜像）；失败则退回基础读写。"""
    try:
        cmddir = str(Path(__file__).resolve().parent / "commander")
        if cmddir not in sys.path:
            sys.path.insert(0, cmddir)
        import storage  # type: ignore
        return storage
    except Exception:  # noqa: BLE001
        return None


def load_json(path: Path, default):
    if path.exists():
        storage = _storage_module()
        if storage:
            try:
                value = storage.read_json(path, default)
                if value is not None:
                    return value
            except Exception:  # noqa: BLE001
                pass
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            return default
    return default


def _state_path(ws: Path) -> Path:
    return ws / "state.json"


def save_state_at(ws: Path, state: dict) -> None:
    """初始化/补齐 state；持共享锁，只补缺失字段，不覆盖已有进度。"""
    ws.mkdir(parents=True, exist_ok=True)
    storage = _storage_module()
    if storage:
        try:
            with storage.lock(ws / ".state.mutex"):
                latest = storage.read_json(_state_path(ws), {})
                if isinstance(latest, dict) and latest:
                    for k, v in state.items():
                        if k not in latest:
                            latest[k] = v
                    storage.write_json(_state_path(ws), latest)
                else:
                    storage.write_json(_state_path(ws), state)
            return
        except Exception:  # noqa: BLE001
            pass
    _state_path(ws).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def save_state(state: dict) -> None:
    """script 模式更新 state：持锁并只合并 current/finished_ts，避免覆盖 solver/worker 字段。"""
    ws = WS
    storage = _storage_module()
    if storage:
        try:
            with storage.lock(ws / ".state.mutex"):
                latest = storage.read_json(_state_path(ws), {})
                if isinstance(latest, dict) and latest:
                    for k, v in state.items():
                        if k not in latest:
                            latest[k] = v
                    for k in ("current", "finished_ts"):
                        if k in state:
                            latest[k] = state[k]
                    storage.write_json(_state_path(ws), latest)
                else:
                    storage.write_json(_state_path(ws), state)
            return
        except Exception:  # noqa: BLE001
            pass
    _state_path(ws).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def log(entry: dict) -> None:
    try:
        storage = _storage_module()
        if storage:
            storage.append_json(WS / "log.jsonl", entry)
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        with (WS / "log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def split_cmd(cmd: str) -> list[str]:
    """把 AGENT_CMD 拆成 argv（跨平台）：Windows 下保留反斜杠路径并去掉引号。"""
    if os.name != "nt":
        return shlex.split(cmd)
    parts = shlex.split(cmd, posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]


def run_one(task: dict, deadline: float, dry_run: bool) -> dict:
    cid, name = task["id"], task.get("name", task["id"])
    budget = max(60.0, min(TASK_TIMEOUT_S, deadline - now()))
    prompt = PROMPT.format(name=name, cid=cid, ws=WS, minutes=int(budget // 60))
    started = now()

    if dry_run:
        print(f"[dry-run] 计划启动 agent：{cid} ({name}) budget={int(budget)}s")
        log({"ts": int(started), "ch": cid, "act": "plan", "budget_s": int(budget)})
        return {"id": cid, "ok": True, "dry_run": True}

    state = load_json(WS / "state.json", {})
    state["current"] = {"id": cid, "started_ts": started}
    save_state(state)

    cmd = [*split_cmd(AGENT_CMD), *AGENT_ARGS, prompt]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=budget, cwd=str(WS))
        out = (proc.stdout or "")[-4000:]
        (WS / cid).mkdir(parents=True, exist_ok=True)
        (WS / cid / "agent_output.txt").write_text(out, encoding="utf-8")
        log({"ts": int(now()), "ch": cid, "act": "agent_exit", "code": proc.returncode, "elapsed_s": int(now() - started)})
        return {"id": cid, "ok": proc.returncode == 0, "code": proc.returncode}
    except subprocess.TimeoutExpired:
        log({"ts": int(now()), "ch": cid, "act": "agent_timeout", "elapsed_s": int(now() - started)})
        return {"id": cid, "ok": False, "timeout": True}
    except FileNotFoundError:
        log({"ts": int(now()), "ch": cid, "act": "agent_missing", "cmd": AGENT_CMD})
        return {"id": cid, "ok": False, "error": f"找不到命令 {AGENT_CMD}"}



# ---------------------------------------------------------------- commander 模式
def _closing_complete(ws: Path) -> bool:
    marker = load_json(ws / ".closing.json", {})
    if isinstance(marker, dict) and marker.get("phase") == "complete":
        return True
    record = load_json(ws / "closeout.json", {})
    return isinstance(record, dict) and record.get("phase") == "complete"


PI_CLI = os.path.expandvars(r"%APPDATA%\npm\node_modules\@earendil-works\pi-coding-agent\dist\bundle\cli.js")


def resolve_agent_cmd(raw: str) -> str:
    """Windows 上 pi.cmd 经 cmd.exe 会损坏非 ASCII 参数，统一改写为 node + cli.js。"""
    if os.name != "nt" or os.environ.get("PI_NO_AUTO"):
        return raw
    parts = split_cmd(raw)
    if not parts:
        return raw
    head = parts[0].lower()
    if not (head.endswith("pi.cmd") or head == "pi"):
        return raw
    node = shutil.which("node") or shutil.which("node.exe")
    if not node or not os.path.exists(PI_CLI):
        return raw
    rest = parts[1:]
    return " ".join([f'"{node}"', f'"{PI_CLI}"'] + [f'"{r}"' if " " in r else r for r in rest])


def _command_exists(raw: str) -> tuple[bool, str]:
    try:
        parts = split_cmd(raw)
    except ValueError:
        return False, ""
    if not parts:
        return False, ""
    exe = parts[0]
    if os.sep in exe or (os.altsep and os.altsep in exe):
        return Path(exe).exists(), exe
    return shutil.which(exe) is not None, exe


def preflight(ws: Path, here: Path, commander_md: Path) -> dict:
    """启动前检查；结果写 boot.json，致命错误返回 ok=False。"""
    checks: dict = {}
    fatal: list[str] = []
    warnings: list[str] = []
    ws.mkdir(parents=True, exist_ok=True)
    try:
        probe = ws / ".preflight.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        checks["workspace_writable"] = True
    except Exception as exc:  # noqa: BLE001
        checks["workspace_writable"] = False
        fatal.append(f"workspace_not_writable:{type(exc).__name__}")

    # state 损坏时优先用 .bak 恢复；两者都坏则隔离坏文件，避免启动即崩。
    state_path = ws / "state.json"
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError("state is not object")
            checks["state_json"] = "ok"
        except Exception:  # noqa: BLE001
            storage = _storage_module()
            good = None
            if storage:
                try:
                    good = storage.read_json(state_path, None)
                except Exception:  # noqa: BLE001
                    good = None
            if isinstance(good, dict):
                try:
                    if storage:
                        storage.write_json(state_path, good)
                    checks["state_json"] = "recovered_from_bak"
                    warnings.append("state_recovered_from_bak")
                except Exception:  # noqa: BLE001
                    checks["state_json"] = "corrupt"
                    warnings.append("state_corrupt_kept")
            else:
                try:
                    state_path.replace(ws / f"state.corrupt.{int(now())}.json")
                    checks["state_json"] = "quarantined"
                    warnings.append("state_corrupt_quarantined")
                except Exception:  # noqa: BLE001
                    checks["state_json"] = "corrupt"
                    warnings.append("state_corrupt_kept")

    script_candidates = [
        here / "commander" / "worker.py",
        here / "commander" / "watchdog.py",
        here / "commander" / "closeout.py",
    ]
    for p in script_candidates:
        if not p.exists():
            fatal.append(f"missing_script:{p.name}")
    solver_candidates = [here / "skills" / "arena" / "scripts" / "solver.py",
                         Path.home() / ".agents" / "skills" / "arena" / "scripts" / "solver.py"]
    if not any(p.exists() for p in solver_candidates):
        fatal.append("missing_solver.py")
    if not (here / "toolbox" / "ENVIRONMENT.md").exists() and not (Path.home() / ".agents").exists():
        warnings.append("toolbox_missing")

    cmd_env = resolve_agent_cmd(os.environ.get("COMMANDER_CMD") or (
        f'pi --no-approve --no-context-files --model "{COMMANDER_MODEL}" '
        f'--append-system-prompt "{commander_md}" --mode json -p'
    ))
    ok_cmd, exe = _command_exists(cmd_env)
    checks["commander_cmd"] = exe
    if not ok_cmd:
        fatal.append(f"commander_cmd_not_found:{exe}")

    worker_cmd = resolve_agent_cmd(os.environ.get("AGENT_CMD") or "pi --no-approve --no-context-files -p")
    ok_worker, worker_exe = _command_exists(worker_cmd)
    checks["agent_cmd"] = worker_exe
    if not ok_worker:
        fatal.append(f"agent_cmd_not_found:{worker_exe}")

    env_names = (
        "BENCHMARK_TOKEN", "CYBER_ARENA_BASE", "ARENA_TOKEN",
        "CYBER_ARENA_ATTEMPT_ID", "CYBER_ARENA_SOLVER_TOKEN", "DEEPSEEK_API_KEY",
    )
    env_present = {k: bool(os.environ.get(k)) for k in env_names}
    checks["env_present"] = env_present
    if not any(env_present[k] for k in ("BENCHMARK_TOKEN", "CYBER_ARENA_SOLVER_TOKEN",
                                        "ARENA_TOKEN", "CYBER_ARENA_ATTEMPT_ID")):
        warnings.append("solver_credentials_not_detected")

    result = {
        "ts": int(now()),
        "pid": os.getpid(),
        "ws": str(ws),
        "mode": "commander",
        "checks": checks,
        "warnings": warnings,
        "fatal": fatal,
        "ok": not fatal,
        "window_s": WINDOW_S,
        "wrapup_s": WRAPUP_S,
    }
    try:
        storage = _storage_module()
        if storage:
            storage.write_json(ws / "boot.json", result)
        else:
            (ws / "boot.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    log({"ts": int(now()), "act": "preflight", "ok": result["ok"],
         "fatal": fatal, "warnings": warnings, "checks": checks})
    return {**result, "cmd_env": cmd_env}


def _all_solved(ws: Path) -> bool:
    storage = _storage_module()
    if not storage:
        return False
    try:
        return bool(storage.all_challenges_solved(ws))
    except Exception:  # noqa: BLE001
        return False


def _stop_child(proc: subprocess.Popen | None) -> None:
    """停止仍在运行的直接子进程（supervisor 在提前收口/到 deadline 时使用）。"""
    if proc is None or proc.poll() is not None:
        return
    storage = _storage_module()
    if storage:
        try:
            storage.stop_tree(proc.pid)
        except Exception:  # noqa: BLE001
            pass
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass


def run_commander(ws: Path) -> int:
    """守护 watchdog + 指挥官：commander 退出自动重启续跑，watchdog 死了自动拉起。"""
    here = Path(__file__).resolve().parent
    commander_md = here / "commander" / "COMMANDER.md"
    if not commander_md.exists():
        print(f"缺少 {commander_md}", file=sys.stderr)
        return 2

    for d in ("runs", "claims", "board", "notes"):
        (ws / d).mkdir(parents=True, exist_ok=True)
    pf = preflight(ws, here, commander_md)
    if not pf.get("ok"):
        print(f"[commander] preflight 失败：{pf.get('fatal')}", file=sys.stderr)
        return 2
    if pf.get("warnings"):
        print(f"[commander] preflight 警告：{pf.get('warnings')}")

    state = load_json(ws / "state.json", {})
    if not isinstance(state, dict):
        state = {}
    state.setdefault("start_ts", now())
    state.setdefault("solved", [])
    state.setdefault("submitted", [])
    state.setdefault("given_up", [])
    state.setdefault("parked", {})
    state.setdefault("intel", [])
    save_state_at(ws, state)
    # 重新读取一次，确保拿到恢复后的真实 start_ts
    state = load_json(ws / "state.json", state)
    if not isinstance(state, dict):
        state = {}
    start_ts = float(state.get("start_ts") or now())
    deadline = start_ts + WINDOW_S - WRAPUP_S

    wd_cmd = [sys.executable, str(here / "commander" / "watchdog.py")]
    wd_kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    wd_log = (ws / "watchdog.log").open("a", encoding="utf-8")

    def start_watchdog():
        return _tracked_popen(wd_cmd, stdout=wd_log, stderr=wd_log, cwd=str(ws), **wd_kwargs)  # noqa: S603

    wd = start_watchdog()
    print(f"[commander] watchdog 已启动 pid={wd.pid}")

    cmd_env = pf["cmd_env"]
    cmd_base = split_cmd(cmd_env)
    task = os.environ.get("COMMANDER_TASK", "").strip()
    first = (
        f"你是这场比赛的指挥官。工作目录 {ws}。\n"
        f"先读 {commander_md}（条令），再执行：python3 {here / 'commander' / 'worker.py'} board\n"
        f"然后用 solver.py list 拿到全部 unique_code，开始指挥：先派侦察、再按升级阶梯投入。\n"
        f"每 3-5 分钟一拍；每 5 拍重写 commander-state.md。剩余 20 分钟收口。"
    )
    restart = (
        f"你是重启后的指挥官。工作目录 {ws}。\n"
        f"第一步先读 {ws / 'commander-state.md'}（若存在）和 {commander_md}（条令），"
        f"再执行：python3 {here / 'commander' / 'worker.py'} board。\n"
        f"按 commander-state.md 里的 next move 续跑，不要从零重新侦察；继续每 3-5 分钟一拍，"
        f"剩余 20 分钟收口。指挥官进程会持续被 supervisor 拉起，不要输出终止答复。"
    )
    if task:
        first += "\n\n本轮限定任务（以它为准）：\n" + task
        restart += "\n\n本轮限定任务（以它为准）：\n" + task

    wd_restarts = 0
    attempt = 0
    last_rc = 0
    cmd_log = (ws / "commander.log").open("a", encoding="utf-8")
    cmd_kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    try:
        while True:
            if wd.poll() is not None:
                _untrack(wd)
                if _closing_complete(ws):
                    break
                if wd_restarts < WATCHDOG_MAX_RESTARTS and now() < deadline:
                    wd_restarts += 1
                    log({"ts": int(now()), "act": "watchdog_restart", "attempt": wd_restarts})
                    print(f"[commander] watchdog 退出 code={wd.returncode}，重启 {wd_restarts}/{WATCHDOG_MAX_RESTARTS}")
                    wd = start_watchdog()
                else:
                    log({"ts": int(now()), "act": "watchdog_dead", "code": wd.returncode})
                    print("[commander] watchdog 无法继续重启，继续运行指挥官但失去看护")
            if _closing_complete(ws) or _all_solved(ws):
                break
            if now() >= deadline:
                break
            attempt += 1
            prompt = first if attempt == 1 else restart
            cmd = cmd_base + [prompt]
            t0 = now()
            log({"ts": int(t0), "act": "commander_start", "attempt": attempt, "restart": attempt > 1})
            print(f"[commander] 启动指挥官（第 {attempt} 次）：{cmd[0]} ...")
            proc = None
            stop_reason = ""
            try:
                proc = _tracked_popen(cmd, cwd=str(ws), stdout=cmd_log, **cmd_kwargs)  # noqa: S603
                while proc.poll() is None:
                    if _closing_complete(ws):
                        stop_reason = "closing_complete"
                        _stop_child(proc)
                        break
                    if _all_solved(ws):
                        stop_reason = "all_solved"
                        _stop_child(proc)
                        break
                    if now() >= deadline:
                        stop_reason = "deadline"
                        _stop_child(proc)
                        break
                    time.sleep(0.2)
                proc_rc = proc.wait()
                last_rc = 0 if stop_reason else proc_rc
            except FileNotFoundError:
                last_rc = 127
                log({"ts": int(now()), "act": "commander_missing", "cmd": cmd[0]})
                break
            finally:
                _untrack(proc)
            log({"ts": int(now()), "act": "commander_exit", "attempt": attempt,
                 "code": proc_rc if stop_reason else last_rc, "elapsed_s": int(now() - t0),
                 **({"stopped": stop_reason} if stop_reason else {})})
            print(f"[commander] 指挥官退出 code={last_rc}" + (f"（{stop_reason}）" if stop_reason else ""))
            if _closing_complete(ws) or _all_solved(ws) or now() >= deadline:
                break
            if COMMANDER_RESTART_SLEEP > 0:
                time.sleep(COMMANDER_RESTART_SLEEP)

        # 到达收口点：等待 watchdog 完成 closeout（失败重试也在 watchdog 内）
        wait_until = min(now() + CLOSEOUT_WAIT_S, start_ts + WINDOW_S + 30)
        while now() < wait_until:
            if _closing_complete(ws) or wd.poll() is not None:
                break
            time.sleep(1)
        if not _closing_complete(ws):
            # watchdog 可能已死/无法重启：由 supervisor 最后兜底调一次 closeout
            proc = None
            try:
                proc = _tracked_popen([sys.executable, str(here / "commander" / "closeout.py"),
                                       "--workspace", str(ws), "--timeout", "60"],
                                      cwd=str(ws))
                proc.wait(timeout=75)
                log({"ts": int(now()), "act": "closeout_fallback",
                     "complete": _closing_complete(ws)})
            except subprocess.TimeoutExpired:
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                log({"ts": int(now()), "act": "closeout_fallback_failed",
                     "error": "TimeoutExpired"})
            except Exception as exc:  # noqa: BLE001
                log({"ts": int(now()), "act": "closeout_fallback_failed",
                     "error": type(exc).__name__})
            finally:
                _untrack(proc)
        log({"ts": int(now()), "act": "commander_supervisor_done", "attempt": attempt,
             "closing_complete": _closing_complete(ws), "watchdog_alive": wd.poll() is None})
        return last_rc
    finally:
        try:
            wd_log.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            cmd_log.close()
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--queue", default="queue.json")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mode", choices=["script", "commander"], default=os.environ.get("MODE", "script"))
    args = ap.parse_args(argv)

    WS.mkdir(parents=True, exist_ok=True)
    _start_orphan_reaper()
    if args.mode == "commander":
        return run_commander(WS)
    queue = load_json(Path(args.queue), None)
    if not queue:
        print(f"队列为空或不存在：{args.queue}", file=sys.stderr)
        return 2
    queue = sorted(queue, key=lambda t: -float(t.get("priority", 0)))

    state = load_json(WS / "state.json", {})
    state.setdefault("start_ts", now())
    state.setdefault("solved", [])
    state.setdefault("given_up", [])
    state.setdefault("submitted", [])
    save_state(state)

    deadline = state["start_ts"] + WINDOW_S
    print(f"[main] 队列 {len(queue)} 题 | 并发 {MAX_PARALLEL} | 单题 {TASK_TIMEOUT_S}s | 收口于剩余 {STOP_NEW_S}s | dry_run={args.dry_run}")

    pending, done = list(queue), []
    while pending and deadline - now() > STOP_NEW_S:
        batch, pending = pending[:MAX_PARALLEL], pending[MAX_PARALLEL:]
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL) as pool:
            futures = {pool.submit(run_one, t, deadline, args.dry_run): t for t in batch}
            for fut in as_completed(futures):
                res = fut.result()
                done.append(res)
                print(f"[main] 完成 {res['id']} ok={res.get('ok')} timeout={res.get('timeout', False)}")
                state = load_json(WS / "state.json", state)
                if not res.get("ok") and not res.get("timeout") and pending:
                    retry = dict(futures[fut])
                    retry["priority"] = float(retry.get("priority", 0)) - 0.5
                    retry["name"] = retry.get("name", retry["id"]) + "（第二次尝试：换思路）"
                    pending.append(retry)

    state = load_json(WS / "state.json", state)
    state["finished_ts"] = int(now())
    state["current"] = None
    save_state(state)
    print(f"[main] 收工：完成 {len(done)}，未开 {len(pending)}；已解 {len(state.get('solved', []))}，已提交 {len(state.get('submitted', []))}")
    print("[main] 提醒：收口动作（把 unsubmitted 全交一遍 + 关环境）应由最后一个 agent 或 tick.py 的 wrapup 分支执行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
