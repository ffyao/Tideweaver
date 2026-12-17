#!/usr/bin/env python3
"""worker.py —— 指挥官的操作接口（spawn/kill/msg/board 等）。

设计：
  · Worker 由 worker_runner 分回合执行，每轮接收一份任务书或增量插话。
  · 共享记忆靠文件：board/facts.jsonl + runs/<name>/status.json + notes/。
  · 子命令全部输出一行 JSON，便于指挥官和脚本解析。

子命令（全部输出一行 JSON，退出码见下）：
  spawn   --name w1 --challenge <uc> --budget 1200 [--mission TEXT|--mission-file F] [--tier flash|smart]
  kill    <name> [--close]
  list
  status  <name>
  sync                                  只更新平台基线 queue.sync.json
  triage --file approved.json           导入已确认分类 queue.json
  report                               生成 JSON/Markdown/离线 HTML
  closeout [--timeout 60]               停工位、补交、finish、出报告
  doctor [--timeout 90]                 自检：中文能否正确到达 agent（编码探针）
  peek    <name> [--lines 12] [--json]   看这个 worker 最近在干什么（读事件流）
  board   [--json]
  audit   [--note TEXT] [--json]    半场审计：摆态势 + 记一次审计
  hint    <uc> "text"
  park    <uc> --reason "text"
  unpark  <uc>
  intel   "text"

退出码：0 成功 · 1 失败 · 2 配置/凭据问题 · 3 资源或状态冲突（车位满、已在跑） · 4 终局（到点）

环境变量：
  ARENA_WORKSPACE   工作目录（默认 /workspace）
  AGENT_CMD         worker 的启动命令（默认 "pi -p"；测试时可指向假 agent）
  ARENA_TOKEN / CYBER_ARENA_ATTEMPT_ID / CYBER_ARENA_BASE   传给 solver.py
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import math
import re
import leases
import status
from storage import lock, read_json, write_json, write_text, append_json, event, redact
from pathlib import Path
from storage import pid_alive, stop_tree

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

WS = Path(os.environ.get("ARENA_WORKSPACE") or "/workspace")
RUNS = WS / "runs"
CLAIMS = WS / "claims"
BOARD = WS / "board"
STATE = WS / "state.json"
AGENT_CMD = os.environ.get("AGENT_CMD") or "pi --no-approve --no-context-files -p"
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "5"))

OK, FAIL, CONFIG, CONFLICT, TERMINAL = 0, 1, 2, 3, 4


# ---------------------------------------------------------------- 基础

def split_cmd(cmd: str) -> list[str]:
    """跨平台拆分启动命令：Windows 下保留反斜杠路径，并去掉引号。"""
    import shlex
    if os.name != "nt":
        return shlex.split(cmd)
    parts = shlex.split(cmd, posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]

def emit(payload: dict, code: int = OK) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return code


def now() -> float:
    return time.time()


def ensure_dirs() -> None:
    for d in (RUNS, CLAIMS, BOARD):
        d.mkdir(parents=True, exist_ok=True)


def load_state() -> dict:
    value = read_json(STATE, None)
    if not isinstance(value, dict):
        return {"start_ts": now(), "solved": [], "given_up": [],
                "submitted": [], "parked": {}, "intel": []}
    return value


def save_state(st: dict) -> None:
    ensure_dirs()
    with lock(WS / ".state.mutex"):
        latest = read_json(STATE, None)
        if not isinstance(latest, dict):
            latest = dict(st)
        else:
            # 不用陈旧快照覆盖 solver 写入的 solved/submitted/flags。
            for key in ("parked", "intel", "audit", "tiers"):
                if key in st:
                    latest[key] = st[key]
        write_json(STATE, latest)


def append_fact(entry: dict) -> None:
    ensure_dirs()
    append_json(BOARD / "facts.jsonl", entry)


def fact(uc: str, text: str, kind: str = "fact", src: str = "commander", **extra) -> None:
    append_fact({"ts": int(now()), "ch": uc, "kind": kind, "src": src, "text": text[:200], **extra})




# ---------------------------------------------------------------- 模型档位
# 默认 flash-only：SMART_ENABLED=0 时所有工位落到 flash；能力保留，
# 设置 SMART_ENABLED=1 后可显式使用 --tier smart（受并发/总次数闸门约束）。
def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return max(0, default)


FLASH_MODEL = os.environ.get("TIER_FLASH_MODEL") or "deepseek-flash"
SMART_MODEL = os.environ.get("TIER_SMART_MODEL") or "deepseek-v4-pro"
SMART_ENABLED = os.environ.get("SMART_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
SMART_MAX_CONCURRENT = _env_int("SMART_MAX_CONCURRENT", 2)
SMART_MAX_SPAWNS = _env_int("SMART_MAX_SPAWNS", 6)
TIERS = {"flash": FLASH_MODEL, "smart": SMART_MODEL}
REQUESTED_TIERS = ("flash", "smart")


def resolve_model(tier: str, explicit: str | None) -> str | None:
    """显式 --model 优先；smart 档仅在 SMART_ENABLED=1 时解析为 SMART_MODEL。"""
    if explicit:
        return str(explicit)
    if tier == "smart" and SMART_ENABLED:
        return SMART_MODEL
    return FLASH_MODEL


IDENTITY_CARD = Path(os.environ.get("IDENTITY_CARD")
                       or Path(__file__).resolve().parents[1] / "system-prompt.md")


def agent_cmd_for(model: str | None) -> str:
    """在 AGENT_CMD 上追加 --model 与身份卡（system-prompt.md）。

    身份卡以前只被 COPY 进镜像、没人引用（等于死文件）；现在它作为 agent 的
    system prompt 追加件，每个工位都吃同一份纪律，不用在任务书里重复。
    """
    base = AGENT_CMD
    if model and "--model" not in base:
        base = f"{base} --model {model}"
    if IDENTITY_CARD.exists() and "--append-system-prompt" not in base:
        base = f'{base} --append-system-prompt "{IDENTITY_CARD}"'
    return base


def tier_ledger(st: dict) -> dict:
    t = (st.get("tiers") or {}).get("smart") or {}
    return {"smart_spawned": int(t.get("spawned") or 0)}


def bump_tier_ledger(tier: str) -> None:
    """只统计 smart：flash 是消耗品，不需要账。"""
    if tier != "smart":
        return
    st = load_state()
    tiers = st.setdefault("tiers", {})
    smart = tiers.setdefault("smart", {"spawned": 0, "first_ts": int(now())})
    smart["spawned"] = int(smart.get("spawned") or 0) + 1
    smart["last_ts"] = int(now())
    save_state(st)


def inbox_pending(name: str) -> int:
    from worker_runner import read_inbox
    last = int(load_status(name).get("last_seq") or 0)
    return sum(int(m["seq"]) > last for m in read_inbox(run_dir(name)))


def claim_holder(uc: str) -> str | None:
    holders = leases.inspect(WS, uc)
    return holders[0]["worker"] if holders else None


def run_dir(name: str) -> Path:
    return RUNS / name


def load_status(name: str) -> dict:
    return status.read_status(run_dir(name))


def save_status(name: str, st: dict) -> None:
    status.write_status(run_dir(name), st, terminal_override=True)


def all_names() -> list[str]:
    if not RUNS.exists():
        return []
    return sorted(p.name for p in RUNS.iterdir() if p.is_dir())





PI_CLI = os.path.expandvars(r"%APPDATA%\npm\node_modules\@earendil-works\pi-coding-agent\dist\bundle\cli.js")


def resolve_agent_cmd(raw: str) -> str:
    """Windows 上 pi.cmd 会经过 cmd.exe，非 ASCII 参数会被 GBK 弄坏 —— 改成直呼 node + cli.js。

    Linux 容器里 `pi` 是真二进制，不受影响；只有 Windows 开发机需要这一层。
    设 PI_NO_AUTO=1 可关闭自动改写。
    """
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
    print(f"[worker] 自动改写启动命令：{parts[0]} → node {PI_CLI}（避免 cmd.exe 的编码损坏）",
          file=sys.stderr)
    return " ".join([f'"{node}"', f'"{PI_CLI}"'] + [f'"{r}"' if " " in r else r for r in rest])


# ---------------------------------------------------------------- 资源与同族
def mem_pct():
    """内存占用百分比；取不到返回 None（不阻塞 spawn）。"""
    try:
        import psutil  # 可选依赖
        return float(psutil.virtual_memory().percent)
    except Exception:  # noqa: BLE001
        pass
    try:
        info = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                k, _, v = line.partition(":")
                info[k.strip()] = int(v.strip().split()[0])
        total = info.get("MemTotal") or 0
        avail = info.get("MemAvailable") or info.get("MemFree") or 0
        if total and avail:
            return 100.0 * (1 - avail / total)
    except Exception:  # noqa: BLE001
        pass
    return None


def load1():
    try:
        return float(os.getloadavg()[0])
    except Exception:  # noqa: BLE001
        return None


def recent_429(tail_bytes: int = 20000) -> int:
    """最近日志里 429 的出现次数（粗略的健康度指标）。"""
    n = 0
    if not RUNS.exists():
        return 0
    for f in list(RUNS.glob("*/stderr.log")) + list(RUNS.glob("*/stdout.log")):
        try:
            with f.open("rb") as fh:
                try:
                    fh.seek(-tail_bytes, 2)
                except OSError:
                    fh.seek(0)
                n += fh.read().count(b"429")
        except Exception:  # noqa: BLE001
            continue
    return n


def admission() -> dict:
    """准入判断：资源是否允许再开一个 worker。"""
    mp = mem_pct()
    ld = load1()
    n429 = recent_429()
    max_mem = float(os.environ.get("MAX_MEM_PCT", 70))
    max_load = float(os.environ.get("MAX_LOAD", 3.5))
    max_429 = int(os.environ.get("MAX_429_RECENT", 5))
    reasons = []
    if mp is not None and mp > max_mem:
        reasons.append(f"内存 {mp:.0f}% > {max_mem:.0f}%")
    if ld is not None and ld > max_load:
        reasons.append(f"load {ld:.2f} > {max_load}")
    if n429 > max_429:
        reasons.append(f"最近日志 429 出现 {n429} 次 > {max_429}")
    return {"ok": not reasons, "reasons": reasons, "mem_pct": mp, "load1": ld, "count_429": n429}


CHALLENGES_CACHE = WS / "challenges.json"
QUEUE_FILE = WS / "queue.json"
SYNC_FILE = WS / "queue.sync.json"


def safe_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", value))


def read_queue():
    return read_json(QUEUE_FILE if QUEUE_FILE.exists() else SYNC_FILE, [])



CATEGORY_HINTS = (("渗透", "pentest"), ("漏洞挖掘", "web"), ("漏洞利用", "pwn"),
                  ("密码", "crypto"), ("逆向", "rev"), ("综合", "mixed"))


def guess_category(title: str) -> str:
    for key, cat in CATEGORY_HINTS:
        if key in title:
            return cat
    return "misc"



def family_of(title: str) -> str:
    """把「漏洞挖掘 01」归到「漏洞挖掘」；无数字后缀的按整名。"""
    t = (title or "").strip()
    while t and (t[-1].isdigit() or t[-1] in " _-–—·."):
        t = t[:-1]
    return t.strip() or "未分类"


def families() -> list[dict]:
    if not CHALLENGES_CACHE.exists():
        return []
    try:
        items = json.loads(CHALLENGES_CACHE.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return []
    st = load_state()
    solved = set(st.get("solved") or [])
    given_up = set(st.get("given_up") or [])
    groups = {}
    for it in items:
        f = family_of(it.get("title", ""))
        g = groups.setdefault(f, {"family": f, "total": 0, "solved": 0, "given_up": 0, "todo": []})
        g["total"] += 1
        if it.get("unique_code") in solved:
            g["solved"] += 1
        elif it.get("unique_code") in given_up:
            g["given_up"] += 1
        else:
            g["todo"].append(it.get("unique_code"))
    return sorted(groups.values(), key=lambda x: (-x["total"], x["family"]))


# ---------------------------------------------------------------- 任务书
SKILL_DIR = Path(os.environ.get("ARENA_SKILL_DIR") or Path(__file__).resolve().parents[1] / "skills" / "arena")
if not SKILL_DIR.exists():
    SKILL_DIR = Path.home() / ".agents" / "skills" / "arena"
PY = sys.executable or ("python" if os.name == "nt" else "python3")

TOOLBOX_DIR = Path(os.environ.get("TOOLBOX_DIR")
                   or Path(__file__).resolve().parents[1] / "toolbox")


def environment_card() -> str:
    """环境卡：镜像里有什么/没有什么。只讲事实，不讲打法（打法由模型自己发散）。"""
    card = TOOLBOX_DIR / "ENVIRONMENT.md"
    try:
        text = card.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return ""
    return text + "\n\n"


MISSION_TEMPLATE = """你就是执行者（worker），**本消息本身就是任务书**。
不要去 cwd 里找 README/task.md/challenge.md 之类文件，也不要修改任何工具配置（settings.json、shellPath 等）。
只负责下面这一道题，完成或超时后返回。

{envcard}题目唯一标识：{uc}
可选标题：{title}
时间预算：{budget} 秒（到点会被外部强杀，未落盘的结论会丢）

开工顺序：
1. 读 {ws}/state.json 与 {ws}/board/facts.jsonl 中 "ch":"{uc}" 的行（这是你的记忆与队友的结论）
2. 运行 {py} -X utf8 {skill}/scripts/tick.py，按其结论决定继续或弃题
3. 拿题面与附件：{py} -X utf8 {skill}/scripts/solver.py files {uc} --all（原始字节自动落盘）
4. 提交前必须先 {py} -X utf8 {skill}/scripts/solver.py start {uc}（离线题也一样）
5. 交卷：{py} -X utf8 {skill}/scripts/solver.py submit {uc} <flag> [--flag-id <ID>]
   accepted 只代表该项正确；以 is_completed=true 为整题完成依据。
   若已确认 flag 但来不及提交（或提交遇暂时错误），立刻运行：
   {py} -X utf8 {skill}/scripts/solver.py pending {uc} <flag> [--flag-id <ID>]
   收口阶段会自动补交；不要只写在 notes 里。

纪律：
- **第一步必须跑 tick.py，并把它的最后一整行原样写进 notes.md 第一行**（这是你服从任务书的证据）
- **遇到 401/409 不要重试**：先判断 attempt 是否已结束（看返回里的 detail/状态），把结论写进 notes 后返回
- 每轮只做 1 个动作；做完立刻把结论写进 {ws}/notes/{uc}/notes.md
- 大输出落盘，上下文里只留结论
- 同一假设最多试 3 次；之后换方向或写交接单
- 不要问任何人任何问题；没有人在线
- 成功即写一行 fact；失败写 notes/{uc}/handoff.md（已确认/已排除/下一步建议）
{extra}"""


def build_mission(args: dict, uc: str) -> str:
    extra = ""
    facts = read_facts(uc)
    if facts:
        extra += "\n已有黑板记录（先核实再使用）：\n" + "\n".join(f"- {f}" for f in facts[-8:])
    for filename in ("notes.md", "handoff.md"):
        path = WS / "notes" / uc / filename
        if path.exists():
            extra += f"\n上一次的 {filename}：\n" + path.read_text(encoding="utf-8", errors="replace")[:1500]
    intel = load_state().get("intel") or []
    if intel:
        extra += "\n可迁移技巧：\n" + "\n".join(f"- {t}" for t in intel[-5:])
    if args.get("mission"):
        return str(args["mission"]) + extra
    if args.get("mission_file"):
        return Path(args["mission_file"]).read_text(encoding="utf-8") + extra
    return MISSION_TEMPLATE.format(envcard=environment_card(), uc=uc, title=args.get("title", ""),
                                   budget=args.get("budget", 1200),
                                   ws=WS, skill=SKILL_DIR, py=f'"{PY}"', extra=extra)


def read_facts(uc: str) -> list[str]:
    p = BOARD / "facts.jsonl"
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        try:
            e = json.loads(line)
        except (ValueError, TypeError):
            continue
        if e.get("ch") in (uc, "") and e.get("kind") in ("fact", "fail", "handoff"):
            out.append(f"[{e.get('kind')}] {e.get('text')}")
    return out


# ---------------------------------------------------------------- 子命令
def cmd_spawn(a: dict) -> int:
    name, uc = a.get("name"), a.get("challenge")
    if not safe_id(name) or not safe_id(uc):
        return emit({"ok": False, "error": "需要有效 --name 与 --challenge（字母、数字、._-）"}, CONFIG)
    budget = int(a.get("budget", 1200))
    if budget <= 0:
        return emit({"ok": False, "error": "budget 必须为正数"}, CONFIG)
    st = load_state()
    start = min(now(), float(st.get("start_ts") or now()))
    if ((WS / ".closing.json").exists() or (WS / "closeout.json").exists()
            or now() - start >= float(os.environ.get("WINDOW_S", 18000)) - float(os.environ.get("WRAPUP_S", 1200))):
        return emit({"ok": False, "error": "已进入收口阶段，停止开新工位"}, TERMINAL)
    adm = admission()
    if not adm["ok"] and not a.get("force"):
        return emit({"ok": False, "error": "资源准入未通过", "detail": adm["reasons"]}, CONFLICT)
    live = [n for n in all_names()
            if pid_alive(int(load_status(n).get("pid") or 0))
            or pid_alive(int(load_status(n).get("round_pid") or 0))]
    if name in live:
        return emit({"ok": False, "error": "工位仍在运行，先停止再复用"}, CONFLICT)
    if len(live) >= MAX_WORKERS:
        return emit({"ok": False, "error": "worker 数已达上限", "live": live}, CONFLICT)
    requested_tier = str(a.get("tier") or "flash").lower()
    if requested_tier not in REQUESTED_TIERS:
        return emit({"ok": False, "error": "未知 tier（仅接受 flash/smart）",
                     "tiers": list(REQUESTED_TIERS)}, CONFIG)
    # 默认 flash-only；只有显式开启 SMART_ENABLED 才允许 smart 档。
    tier = requested_tier if requested_tier == "smart" and SMART_ENABLED else "flash"
    smart_live = sum(1 for n in live if load_status(n).get("tier") == "smart")
    if tier == "smart" and not a.get("force"):
        smart_spawned = tier_ledger(st)["smart_spawned"]
        if smart_live >= SMART_MAX_CONCURRENT or smart_spawned >= SMART_MAX_SPAWNS:
            return emit({"ok": False, "error": "smart 档并发或配额已满",
                         "smart_live": smart_live, "smart_cap": SMART_MAX_CONCURRENT,
                         "smart_spawned": smart_spawned,
                         "smart_max_spawns": SMART_MAX_SPAWNS}, CONFLICT)
    mission = build_mission(a, uc)
    queue = read_queue()
    task = next((item for item in queue if item.get("id") == uc), {})
    ttl = int(task.get("ttl_s") or a.get("budget", 1200))
    ensure_dirs()
    if not STATE.exists():
        save_state(st)
    try:
        previous = leases.acquire(WS, uc, name, ttl, bool(a.get("force")))
    except RuntimeError:
        return emit({"ok": False, "error": "题目已有未过期租约持有者，接管需要 --force",
                     "hint": "同题换角度请先 worker.py kill 旧工位再 spawn；--force 会停止并替换旧工位"}, CONFLICT)
    try:
        for owner in previous:
            if owner != name:
                result = cmd_kill({"_pos": owner, "_quiet": True})
                if result != OK:
                    leases.release(WS, uc, name)
                    return result
        d = run_dir(name)
        prev = load_status(name)
        if prev:
            history = {key: value for key, value in prev.items() if key not in ("cmd", "argv", "error")}
            import metrics
            history["tokens"] = metrics.log_tokens(d / "stdout.log")
            append_json(RUNS / "history.jsonl", {"name": name, **history})
        write_text(d / "mission.md", mission)
        write_text(d / "inbox.jsonl", "")
        model = resolve_model(tier, a.get("model")) or FLASH_MODEL
        runner = Path(__file__).with_name("worker_runner.py")
        # Windows: pi.cmd -> node <cli.js>，否则 spawn 会以“agent 启动失败”退出
        # （与 cmd_doctor 使用同一条 resolve_agent_cmd 路径）
        worker_agent_cmd = resolve_agent_cmd(agent_cmd_for(model))
        env = {**os.environ, "ARENA_WORKSPACE": str(WS), "AGENT_CMD": worker_agent_cmd}
        cmd = [sys.executable, str(runner), "--name", name, "--budget", str(budget)]
        initial = {"state": "running", "pid": 0, "challenge": uc, "started_ts": now(),
                   "budget_s": budget, "lease_ttl": ttl, "tier": tier, "model": model, "cmd": worker_agent_cmd,
                   "runner": str(runner), "round": 0, "last_seq": 0, "inbox_consumed": 0,
                   "rounds": [], "restarts": 0}
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.TimeoutExpired):
        leases.release(WS, uc, name)
        raise
    try:
        with lock(d / ".status.mutex"):
            status.write_status_locked(d, initial, terminal_override=True)
            with (d / "stdout.log").open("w", encoding="utf-8") as out, (d / "stderr.log").open("w", encoding="utf-8") as err:
                proc = subprocess.Popen(cmd, stdout=out, stderr=err, cwd=str(WS), env=env, **kwargs)
            initial["pid"] = proc.pid
            status.write_status_locked(d, initial, terminal_override=True)
    except OSError:
        initial.update(state="failed", ended_ts=now())
        save_status(name, initial)
        leases.release(WS, uc, name)
        event(WS, "worker", name, "spawn", "failed", "工位启动失败")
        return emit({"ok": False, "error": "工位启动失败，见脱敏日志"}, CONFIG)
    bump_tier_ledger(tier)
    fact(uc, f"{name} 开工（{tier}，预算 {budget}s）", kind="intent", src="commander")
    return emit({"ok": True, "name": name, "pid": proc.pid, "challenge": uc, "budget_s": budget,
                 "tier": tier, "requested_tier": requested_tier, "smart_enabled": SMART_ENABLED,
                 "model": model, "ttl_s": ttl,
                 "admission": {k: adm[k] for k in ("mem_pct", "load1", "count_429")}})


def cmd_kill(a: dict) -> int:
    name = a.get("_pos")
    if not safe_id(name):
        return emit({"ok": False, "error": "需要有效工位名"}, CONFIG)
    d = run_dir(name)
    with lock(d / ".status.mutex"):
        st = load_status(name)
        if not st:
            return OK if a.get("_quiet") else emit({"ok": False, "error": "工位不存在"}, FAIL)
        generation = st.get("started_ts")
        pids = {int(st.get(k) or 0) for k in ("pid", "round_pid")}
        st.update(state="killed", ended_ts=now())
        status.write_status_locked(d, st, terminal_override=True)
    killed = any(pid_alive(pid) for pid in pids)
    stopped = [stop_tree(pid) for pid in pids]
    if not all(stopped):
        event(WS, "worker", name, "stop_failed", "killed", "工位进程停止未确认")
        return emit({"ok": False, "error": "进程停止未确认，租约保留"}, FAIL)
    with lock(d / ".status.mutex"):
        latest = load_status(name)
        if latest.get("started_ts") == generation:
            latest.update(state="killed", ended_ts=latest.get("ended_ts") or now())
            status.write_status_locked(d, latest, terminal_override=True)
    uc = st.get("challenge")
    if uc:
        leases.release(WS, uc, name)
    closed = False
    if a.get("close") and uc:
        result = subprocess.run([sys.executable, str(SKILL_DIR / "scripts" / "solver.py"), "close", uc],
                                capture_output=True, timeout=15)
        closed = result.returncode == 0
    return OK if a.get("_quiet") else emit({"ok": True, "name": name, "killed": killed,
                                           "closed": closed, "challenge": uc})


def cmd_status(a: dict) -> int:
    name = a.get("_pos")
    if not safe_id(name):
        return emit({"ok": False, "error": "需要有效工位名"}, CONFIG)
    st = load_status(name)
    if not st:
        return emit({"ok": False, "error": "工位不存在"}, FAIL)
    alive = pid_alive(int(st.get("pid") or 0))
    conflict = (st.get("state") == "running") != alive
    return emit({"ok": True, **st, "alive": alive, "state_conflict": conflict,
                 "verification": "不通过" if conflict else "记录一致"})


def cmd_list(_: dict) -> int:
    rows = []
    for name in all_names():
        st = load_status(name)
        alive = pid_alive(int(st.get("pid") or 0))
        end = float(st.get("ended_ts") or now())
        rows.append({"name": name, "state": st.get("state"), "challenge": st.get("challenge"),
                     "tier": st.get("tier") or "flash", "round": st.get("round") or 0,
                     "inbox": inbox_pending(name), "alive": alive,
                     "state_conflict": (st.get("state") == "running") != alive,
                     "pid": st.get("pid"), "elapsed_s": max(0, int(end-float(st.get("started_ts") or end))),
                     "budget_s": st.get("budget_s"), "restarts": st.get("restarts", 0)})
    return emit({"ok": True, "count": len(rows), "workers": rows})


def cmd_msg(a: dict) -> int:
    from worker_runner import read_inbox
    name, text = a.get("_pos"), a.get("_pos2") or a.get("text")
    if not safe_id(name) or not text:
        return emit({"ok": False, "error": '用法：msg <worker> "内容" [--no-interrupt]'}, CONFIG)
    st = load_status(name)
    if not st:
        return emit({"ok": False, "error": "工位不存在"}, FAIL)
    d = run_dir(name)
    existing = read_inbox(d)
    last = max([int(st.get("last_seq") or 0)] + [int(m["seq"]) for m in existing])
    entry = {"seq": last + 1, "ts": now(), "src": "commander", "text": str(text)[:2000]}
    append_json(d / "inbox.jsonl", entry)
    interrupted = False
    with lock(d / ".status.mutex"):
        current = load_status(name)
        pid = int(current.get("round_pid") or 0)
        if current.get("state") == "running" and not a.get("no_interrupt") and pid_alive(pid):
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=5)
            else:
                os.kill(pid, signal.SIGINT)
            interrupted = True
    fact(st.get("challenge") or "", f"指挥官消息已送达 {name}（seq={entry['seq']}）", kind="intent")
    return emit({"ok": True, "name": name, "challenge": st.get("challenge"), "seq": entry["seq"],
                 "interrupted": interrupted, "round": st.get("round")})


def cmd_board(a: dict) -> int:
    st = load_state()
    rows = []
    for name in all_names():
        s = load_status(name)
        last = (render_events(run_dir(name) / "stdout.log", 1) or [""])[0]
        rows.append({"name": name, "state": s.get("state"), "challenge": s.get("challenge"),
                     "tier": s.get("tier") or "flash", "round": s.get("round") or 0,
                     "model": s.get("model"), "inbox": inbox_pending(name),
                     "elapsed_s": int(float(s.get("ended_ts") or now()) - float(s.get("started_ts") or now())), "last": last})
    claims = [p.name for p in CLAIMS.glob("*.lock")] if CLAIMS.exists() else []
    start = float(st.get("start_ts") or now())
    window = float(os.environ.get("WINDOW_S", 5 * 3600))
    left = window - (now() - start)
    audit = st.get("audit") or {}
    solved = st.get("solved") or []
    submitted = st.get("submitted") or []
    board = {"now": int(now()), "started_ts": int(start), "left_s": int(left), "left_h": round(max(left, 0) / 3600, 2),
             "solved": len(solved), "submitted": len(submitted),
             "unsubmitted": [c for c in solved if c not in submitted],
             "given_up": len(st.get("given_up") or []), "parked": list((st.get("parked") or {}).keys()),
             "audit_done": bool(audit), "audit_ts": audit.get("ts"),
             "halftime_due": (left <= window / 2) and not audit,
             "intel": st.get("intel") or [], "workers": rows, "claims": claims,
             "tiers": {"mode": "smart-enabled" if SMART_ENABLED else "flash-only",
                       "flash_model": FLASH_MODEL,
                       "smart_model": SMART_MODEL,
                       "smart_enabled": SMART_ENABLED,
                       "smart_live": sum(1 for w in rows if w.get("tier") == "smart" and w.get("state") == "running"),
                       "smart_cap": SMART_MAX_CONCURRENT if SMART_ENABLED else 0,
                       "smart_spawned": tier_ledger(st)["smart_spawned"],
                       "smart_max_spawns": SMART_MAX_SPAWNS if SMART_ENABLED else 0},
             "families": families()}
    try:
        import metrics
        snap = metrics.refresh(WS)
    except Exception as exc:  # noqa: BLE001
        event(WS, "worker", "", "metrics_failed", "running",
              f"board 指标刷新失败：{type(exc).__name__}")
        snap = {
            "flags": {"confirmed": None, "full_challenges": 0, "partial_challenges": 0},
            "exceptions": {"count": 0, "workers": 0},
            "flags_per_min": None, "abandon_rate": None,
            "tokens_per_flag": None, "duplicate_rate": None,
            "metric_reasons": {"metrics": "refresh_failed"},
        }
    board["metrics"] = snap
    confirmed = snap["flags"]["confirmed"]
    board["global_facts"] = read_facts("")
    if a.get("json"):
        return emit({"ok": True, **board})
    def _metric_line(x: dict) -> str:
        try:
            import metrics as _m
            return _m.format_line(x)
        except Exception:  # noqa: BLE001
            return "指标 refresh_failed"
    lines = [f"== board @ {time.strftime('%H:%M:%S', time.localtime(board['now']))} ==",
             f"旧账已解 {board['solved']} / 已交 {board['submitted']}（不代表整题完成） / 封存 {len(board['parked'])}",
             f"完整题 {snap['flags']['full_challenges']} / 部分题 {snap['flags']['partial_challenges']} / 确认 Flag {confirmed if confirmed is not None else '-'}", _metric_line(snap),
             f"异常事件 {snap['exceptions']['count']} 次；涉及 {snap['exceptions']['workers']} 个工位"]
    for w in rows:
        mark = "g" if w.get("tier") == "smart" else "w"
        tail = f"r{w.get('round', 0)}" + (f" +{w['inbox']}条未读" if w.get("inbox") else "")
        lines.append(f"  {w['name']:<8} {w['state']:<8} {mark} {str(w['challenge'])[:8]:<10} {w['elapsed_s']:>5}s {tail:<12} {w.get('last','')[:50]}")
    if board["global_facts"]:
        lines.append("全局：" + " | ".join(redact(x) for x in board["global_facts"][-3:]))
    if board["parked"]:
        lines.append("封存：" + ", ".join(p[:8] for p in board["parked"]))
    tinfo = board["tiers"]
    if tinfo["mode"] == "smart-enabled":
        lines.append(f"档位：smart {tinfo['smart_live']}/{tinfo['smart_cap']} 在跑 · "
                     f"已用 {tinfo['smart_spawned']}/{tinfo['smart_max_spawns']}（其余 flash）")
    else:
        lines.append(f"模型：flash-only（model={FLASH_MODEL}；SMART_ENABLED=1 可启用 smart）")
    if board["intel"]:
        lines.append("情报：" + " | ".join(board["intel"][-3:]))
    fams = [f for f in board.get("families") or [] if f["total"] > 1]
    if fams:
        lines.append("同族（旧账口径，不代表完整题）：" + " | ".join(
            f"{f['family']}(已解 {f['solved']}/{f['total']})" for f in fams))
    if board.get("halftime_due"):
        lines.append(">>> 半场到了：执行 worker.py audit 做一次全局审计（解封判断 + 便宜分排查 + 情报补广播）")
    elif board.get("audit_done"):
        lines.append(f">>> 半场审计已完成（{time.strftime('%H:%M', time.localtime(board['audit_ts']))}）")
    print("\n".join(lines))
    return OK




def cmd_doctor(a: dict) -> int:
    """自检：用一个含中文的最小任务验证 AGENT_CMD 是否被编码破坏。"""
    cmd_line = resolve_agent_cmd(os.environ.get("AGENT_CMD") or "pi -p")
    probe = "只回四个字符：编码正常"
    cmd = split_cmd(cmd_line)
    # 若命令里没有 -p，补一个
    if "-p" not in cmd and "--print" not in cmd:
        cmd.append("-p")
    cmd.append(probe)
    t0 = now()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=int(a.get("timeout", 90)), cwd=str(WS))
    except Exception as exc:  # noqa: BLE001
        return emit({"ok": False, "error": f"执行失败：{exc}", "cmd": cmd_line}, FAIL)
    out = (r.stdout or "").strip()
    ok = "编码正常" in out
    return emit({"ok": ok, "elapsed_s": int(now() - t0), "cmd": cmd_line,
                 "reply": out[-120:],
                 "hint": "" if ok else "中文没有正确到达模型：Windows 上请用 node + cli.js，别用 pi.cmd"},
                OK if ok else FAIL)



def _short(v, n: int = 80) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    s = " ".join(str(s).split())
    return s[:n] + ("…" if len(s) > n else "")


def render_events(path: Path, limit: int = 12) -> list[str]:
    """把 pi 的 --mode json 事件流渲染成紧凑时间线；非 JSON 行原样保留。"""
    if not path.exists():
        return []
    out = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if not line.startswith("{"):
            out.append("· " + _short(redact(line), 120))
            continue
        try:
            e = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        typ = e.get("type")
        if typ == "tool_execution_start":
            name = e.get("toolName") or e.get("name") or e.get("tool") or "tool"
            args = e.get("args") or e.get("input") or {}
            out.append(f"→ {redact(name)}({_short(redact(json.dumps(args, ensure_ascii=False)), 90)})")
        elif typ == "tool_execution_end":
            ok = e.get("isError") is not True
            ms = e.get("durationMs")
            out.append(f"← {'ok' if ok else 'ERR'}{'' if ms is None else f' {ms}ms'}")
        elif typ == "message_end":
            msg = e.get("message") or {}
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                content = msg.get("content")
                text = ""
                if isinstance(content, list):
                    text = " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
                elif isinstance(content, str):
                    text = content
                if text.strip():
                    out.append("说: " + _short(redact(text), 110))
        elif typ == "turn_start":
            out.append("— 新回合 —")
    return out[-limit:]


def cmd_peek(a: dict) -> int:
    """看这个 worker 最近在干什么（不需要等它退出）。"""
    name = a.get("_pos")
    if not safe_id(name):
        return emit({"ok": False, "error": "用法：peek <name> [--lines 12]"}, CONFIG)
    limit = int(a.get("lines", 12))
    items = render_events(run_dir(name) / "stdout.log", limit)
    st = load_status(name)
    if a.get("json"):
        return emit({"ok": True, "name": name, "state": st.get("state"), "events": items})
    if not items:
        print(f"（{name} 还没有可读事件，可能刚启动或被杀）")
        return OK
    print(f"== {name} · {st.get('state')} · 最近 {len(items)} 条 ==")
    print("\n".join(items))
    return OK


def cmd_sync(_: dict) -> int:
    """同步只写平台基线，不覆盖已确认的分类队列。"""
    solver = SKILL_DIR / "scripts" / "solver.py"
    try:
        r = subprocess.run([sys.executable, str(solver), "list"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
        lines = (r.stdout or "").strip().splitlines()
        data = json.loads(lines[-1]) if lines else {}
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        event(WS, "worker", "", "sync_failed", "running", f"solver list 失败：{type(exc).__name__}")
        return emit({"ok": False, "error": "solver list 调用或解析失败，原缓存保持不变",
                     "detail": type(exc).__name__}, FAIL)
    if r.returncode or not isinstance(data, dict) or not data.get("ok"):
        return emit({"ok": False, "error": "solver list 未成功，原缓存保持不变"}, FAIL)
    items = data.get("challenges") or []
    queue = []
    for it in items:
        if not safe_id(it.get("unique_code")):
            return emit({"ok": False, "error": "平台基线含无效编号"}, CONFIG)
        queue.append({"id": it["unique_code"], "name": it.get("title") or it["unique_code"],
                      "points": it.get("points"), "data_plane": it.get("data_plane"),
                      "is_completed": it.get("is_completed")})
    write_json(CHALLENGES_CACHE, items)
    write_json(SYNC_FILE, queue)
    return emit({"ok": True, "count": len(items), "queued": len(queue),
                 "cached": str(CHALLENGES_CACHE), "queue": str(SYNC_FILE)})


def cmd_triage(a: dict) -> int:
    """导入已确认的分类清单；不自行发明分类和优先级。"""
    path = a.get("file")
    if not path:
        return emit({"ok": False, "error": "triage --file <已确认的分类.json>"}, CONFIG)
    items = read_json(Path(path))
    baseline = {it["id"]: it for it in read_json(SYNC_FILE, [])}
    if not isinstance(items, list):
        raise ValueError("分类清单必须为数组")
    seen = set()
    for item in items:
        if not isinstance(item, dict) or not set(item) <= {"id", "name", "category", "needs_env", "priority", "estimate_min", "ttl_s"}:
            raise ValueError("分类字段不符合契约")
        uc = item.get("id")
        if uc not in baseline or uc in seen or not item.get("name"):
            raise ValueError("分类编号缺失、重复或尚无同步基线")
        if item.get("category") not in {"web", "pwn", "crypto", "rev", "misc", "mixed"}:
            raise ValueError("分类不在 v1.1 枚举中")
        if type(item.get("needs_env")) is not bool:
            raise ValueError("needs_env 必须为布尔值")
        source_env = baseline[uc].get("data_plane")
        if isinstance(source_env, bool) and source_env != item["needs_env"]:
            raise ValueError("环境类型与平台基线冲突")
        for key in ("priority", "estimate_min", "ttl_s"):
            value = item.get(key)
            if key == "priority" or value is not None:
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (key != "priority" and value <= 0):
                    raise ValueError("分类数值必须有限且有效")
        if "ttl_s" in item and type(item["ttl_s"]) is not int:
            raise ValueError("ttl_s 必须为正整数秒")
        seen.add(uc)
    write_json(QUEUE_FILE, items)
    return emit({"ok": True, "queued": len(items), "queue": str(QUEUE_FILE)})


def cmd_hint(a: dict) -> int:
    uc, text = a.get("_pos"), a.get("_pos2")
    if not uc or not text:
        return emit({"ok": False, "error": '用法：hint <uc> "text"'}, CONFIG)
    fact(uc, f"[commander] {text}", kind="fact", src="commander")
    return emit({"ok": True, "challenge": uc, "text": text[:200]})


def cmd_park(a: dict) -> int:
    uc = a.get("_pos")
    if not uc:
        return emit({"ok": False, "error": "需要 challenge"}, CONFIG)
    st = load_state()
    st.setdefault("parked", {})[uc] = {"reason": a.get("reason", ""), "ts": int(now())}
    save_state(st)
    fact(uc, f"封存：{a.get('reason', '')}", kind="fail", src="commander")
    return emit({"ok": True, "challenge": uc, "parked": True})


def cmd_unpark(a: dict) -> int:
    uc = a.get("_pos")
    st = load_state()
    st.setdefault("parked", {}).pop(uc, None)
    save_state(st)
    return emit({"ok": True, "challenge": uc, "parked": False})


def cmd_intel(a: dict) -> int:
    text = a.get("_pos")
    if not text:
        return emit({"ok": False, "error": '用法：intel "可迁移技巧"'}, CONFIG)
    st = load_state()
    st.setdefault("intel", []).append(text[:200])
    st["intel"] = st["intel"][-20:]
    save_state(st)
    return emit({"ok": True, "intel": text[:200], "total": len(st["intel"])})



def cmd_audit(a: dict) -> int:
    """半场审计：把全局态势摆到指挥官面前，并要求留下结论。不替指挥官做判断。"""
    st = load_state()
    window = float(os.environ.get("WINDOW_S", 5 * 3600))
    left = window - (now() - float(st.get("start_ts") or now()))
    solved = st.get("solved") or []
    submitted = st.get("submitted") or []
    unsubmitted = [c for c in solved if c not in submitted]
    parked = st.get("parked") or {}
    rows = []
    for name in all_names():
        s = load_status(name)
        rows.append({"name": name, "state": s.get("state"), "challenge": s.get("challenge"),
                     "elapsed_s": int(now() - float(s.get("started_ts") or now())),
                     "budget_s": s.get("budget_s")})
    claims = [p.name for p in CLAIMS.glob("*.lock")] if CLAIMS.exists() else []

    checklist = [
        f"# 半场审计（剩余 {round(max(left,0)/3600,2)}h）",
        "",
        "## 1. 已解但未提交（最高优先，白丢分）",
        *([f"- {c}" for c in unsubmitted] or ["- 无"]),
        "",
        "## 2. 封存清单：逐条问「现在有没有新情报能让它翻案」",
        *([f"- {uc}：{v.get('reason','')}" for uc, v in parked.items()] or ["- 无"]),
        "",
        "## 3. 人手是否都在有效产出",
        *([f"- {r['name']}：{r['state']} 在 {str(r['challenge'])[:8]} 已 {r['elapsed_s']}s / 预算 {r['budget_s']}s"
           for r in rows] or ["- 没有 worker"]),
        "",
        "## 4. 同族覆盖（同族未解的可以直接复用已解那道的打法）",
        *([f"- {f['family']}：已解 {f['solved']}/{f['total']}，未动 "
           + ",".join(x[:8] for x in f["todo"][:4]) for f in families() if f["total"] > 1] or ["- 未缓存题目列表（先跑 worker.py sync）"]),
        "",
        "## 5. 情报是否已广播到所有同族题",
        *([f"- {t}" for t in (st.get("intel") or [])] or ["- 还没有情报"]),
        "",
        "## 6. 现在要决定的四件事",
        "- 解封哪几道（只在有新情报时）",
        "- 关掉哪个 worker（如果它在空转或卡死）",
        "- 有没有便宜分还没人碰（对照 queue.json / solver.py list）",
        "- 后半程把强模型花在哪 1–2 道题上",
    ]
    text = "\n".join(checklist)
    st["audit"] = {"ts": int(now()), "left_s": int(left), "note": str(a.get("note") or "")[:200]}
    save_state(st)
    fact("", f"半场审计完成（剩余 {int(left)}s）", kind="fact", src="commander")
    if a.get("json"):
        return emit({"ok": True, "audit": st["audit"], "checklist": checklist,
                     "unsubmitted": unsubmitted, "parked": list(parked), "workers": rows})
    print(text)
    return OK


# ---------------------------------------------------------------- 解析
def parse(argv: list[str]) -> tuple[str, dict]:
    if not argv:
        return "", {}
    cmd, rest, opts, pos = argv[0], argv[1:], {}, []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("--"):
            key = tok[2:].replace("-", "_")
            if "=" in key:
                k, v = key.split("=", 1)
                opts[k] = v
            elif i + 1 < len(rest) and not rest[i + 1].startswith("--"):
                opts[key] = rest[i + 1]
                i += 1
            else:
                opts[key] = True
        else:
            pos.append(tok)
        i += 1
    if pos:
        opts["_pos"] = pos[0]
    if len(pos) > 1:
        opts["_pos2"] = pos[1]
    return cmd, opts


def cmd_report(_: dict) -> int:
    import metrics
    import report
    st = load_state()
    stamp = now()
    existing = read_json(WS / "summary.json", {}) or {}
    summary = {**existing, "wrapped_ts": existing.get("wrapped_ts", int(stamp)),
               "left_s": int(float(os.environ.get("WINDOW_S", 18000)) - (stamp - float(st.get("start_ts") or stamp))),
               "solved": st.get("solved") or [], "submitted": st.get("submitted") or [],
               "given_up": st.get("given_up") or [], "parked": list((st.get("parked") or {}).keys())}
    paths = report.write_reports(WS, summary, metrics.refresh(WS))
    return emit({"ok": True, "reports": paths})


def cmd_closeout(a: dict) -> int:
    from closeout import run
    summary = run(WS, timeout=float(a.get("timeout", 60)))
    return emit({"ok": True, "summary": summary})


COMMANDS = {"spawn": cmd_spawn, "kill": cmd_kill, "list": cmd_list, "status": cmd_status,
            "board": cmd_board, "audit": cmd_audit, "sync": cmd_sync, "triage": cmd_triage, "doctor": cmd_doctor, "peek": cmd_peek, "hint": cmd_hint, "msg": cmd_msg, "park": cmd_park, "unpark": cmd_unpark,
            "intel": cmd_intel, "report": cmd_report, "closeout": cmd_closeout}


def main(argv: list[str]) -> int:
    cmd, opts = parse(argv)
    if cmd not in COMMANDS:
        return emit({"ok": False, "error": "未知子命令", "commands": sorted(COMMANDS)}, CONFIG)
    try:
        if cmd in {"spawn", "kill", "msg", "sync", "triage", "park", "unpark", "intel", "audit", "hint", "report"}:
            with lock(WS / ".control.mutex"):
                return COMMANDS[cmd](opts)
        return COMMANDS[cmd](opts)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.TimeoutExpired) as exc:
        event(WS, "worker", opts.get("name") or opts.get("_pos") or "", type(exc).__name__,
              "failed", f"{cmd} 操作失败；配置、数据或子进程异常")
        return emit({"ok": False, "error": f"{cmd} 操作失败（{type(exc).__name__}），原始详情不输出"}, CONFIG)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
