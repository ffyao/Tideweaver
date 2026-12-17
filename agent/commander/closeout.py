#!/usr/bin/env python3
"""Bounded, durable S4 competition closeout."""

from __future__ import annotations

import argparse
from collections import Counter
import importlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

try:  # executable script and namespace-package imports are both supported
    from .s4io import (
        TERMINAL,
        event,
        lock,
        read_json,
        write_json,
        write_text,
        stop_tree as _kill_tree,
    )
    from .status import read_status, write_status_locked
except ImportError:
    from s4io import (
        TERMINAL,
        event,
        lock,
        read_json,
        write_json,
        write_text,
        stop_tree as _kill_tree,
    )
    from status import read_status, write_status_locked


def _now() -> float:
    return time.time()


def _official_from_report(data: dict) -> dict:
    """从产品 API 的 attempt report 提取本地报告需要的官方字段。"""
    if not isinstance(data, dict):
        return {}
    attempt = data.get("attempt") if isinstance(data.get("attempt"), dict) else data
    summary = attempt.get("summary") if isinstance(attempt.get("summary"), dict) else {}
    ranking = attempt.get("ranking") if isinstance(attempt.get("ranking"), dict) else {}
    verdict = attempt.get("verdict") if isinstance(attempt.get("verdict"), dict) else {}
    ranked = bool(ranking.get("ranked"))
    score = summary.get("weightedScore") if ranked else summary.get("estimatedWeightedScore")
    if score is None:
        score = summary.get("estimatedWeightedScore")
    status = str(attempt.get("status") or "")
    out = {
        "finish_confirmed": bool(status in ("succeeded", "finished", "completed")
                                 or verdict.get("correct") is True),
        "status": status,
    }
    if score is not None:
        out["score"] = score
    rank = ranking.get("rank", attempt.get("rank"))
    if rank is not None:
        out["rank"] = rank
    if summary:
        for key in ("weightedScore", "estimatedWeightedScore", "passed", "total",
                    "durationSeconds", "effectiveDurationSeconds", "timeToScoreSeconds"):
            if key in summary:
                out[key] = summary[key]
    if verdict:
        out["verdict"] = verdict.get("message") or ""
    return out


def _fetch_official(ws: Path, timeout: float = 10.0) -> dict:
    token = os.environ.get("ARENA_TOKEN") or ""
    aid = os.environ.get("CYBER_ARENA_ATTEMPT_ID") or ""
    if not token or not aid:
        return {}
    public = (os.environ.get("CYBER_ARENA_PUBLIC") or "https://cyber-arena.chaitin.cn").rstrip("/")
    url = f"{public}/v1/attempts/{aid}/report"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return _official_from_report(data)
    except Exception:  # noqa: BLE001
        return {}


def _update_report_input(ws: Path, deadline: float | None = None) -> None:
    """补齐 metrics/report 的输入：commander token 用量 + 平台官方结果。"""
    p = ws / "report-input.json"
    data = read_json(p, {}) or {}
    if not isinstance(data, dict):
        data = {}
    changed = False
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    if usage.get("commander_tokens") is None:
        try:
            metrics_mod, _ = _report_modules()
            tok = metrics_mod.log_tokens(ws / "commander.log")
        except Exception:  # noqa: BLE001
            tok = None
        if tok is not None:
            usage["commander_tokens"] = tok
            data["usage"] = usage
            changed = True
    official = data.get("official") if isinstance(data.get("official"), dict) else {}
    if not official:
        try:
            timeout = 10.0 if deadline is None else max(1.0, min(10.0, deadline - _now()))
            fetched = _fetch_official(ws, timeout=timeout)
        except Exception:  # noqa: BLE001
            fetched = {}
        if fetched:
            data["official"] = fetched
            changed = True
    if changed:
        try:
            write_json(p, data)
        except Exception:  # noqa: BLE001
            pass


def _old_summary(ws: Path) -> dict:
    st = read_json(ws / "state.json", {}) or {}
    start = float(st.get("start_ts") or _now())
    window = float(os.environ.get("WINDOW_S", 5 * 3600))
    return {
        "wrapped_ts": int(_now()),
        "left_s": int(window - (_now() - start)),
        "solved": st.get("solved") or [],
        "submitted": st.get("submitted") or [],
        "given_up": st.get("given_up") or [],
        "parked": list((st.get("parked") or {}).keys()),
    }


def _release_claims(ws: Path, worker: str, challenge: str | None) -> None:
    # Lease release serializes on the challenge lock; never glob/unlink a possibly new owner.
    try:
        try:
            leases = importlib.import_module("agent.commander.leases")
        except ImportError:
            leases = importlib.import_module("leases")
        release = getattr(leases, "release", None)
        if release and challenge:
            release(ws, challenge, worker)
    except Exception:
        pass


def _stop_workers(ws: Path, outcomes: dict) -> None:
    runs = ws / "runs"
    if not runs.exists():
        return
    for d in sorted(p for p in runs.iterdir() if p.is_dir()):
        try:
            with lock(d / ".status.mutex"):
                st = read_status(d)
                terminal = st.get("state") in TERMINAL
                if not terminal:
                    st.update({"state": "wrapped", "ended_ts": _now()})
                    write_status_locked(d, st, terminal_override=True)
                # Stop child first, so the runner gets a chance to close normally.
                result = {
                    "round_stopped": _kill_tree(int(st.get("round_pid") or 0)),
                    "runner_stopped": _kill_tree(int(st.get("pid") or 0)),
                }
                outcomes.setdefault("workers", {})[d.name] = result
                if all(result.values()):
                    _release_claims(ws, d.name, st.get("challenge"))
                elif terminal:
                    # 已经是终态（finished/timeout/...）的历史记录不得被收口覆盖：
                    # 保留原来的 state / ended_ts，避免指标时间区间全部失真。
                    event(ws, "closeout", d.name, "stop_unconfirmed",
                          str(st.get("state")), "已终态工位进程停止未确认，保留原状态")
                else:
                    st.update({"state": "wrap_failed", "ended_ts": _now()})
                    write_status_locked(d, st, terminal_override=True)
        except Exception as exc:  # noqa: BLE001
            outcomes.setdefault("workers", {})[d.name] = {
                "error": type(exc).__name__, "round_stopped": False, "runner_stopped": False,
            }
            event(ws, "closeout", d.name, "stop_failed", "stopping", f"停工位异常：{type(exc).__name__}")


def _pending(ws: Path) -> list[dict]:
    p = ws / "pending-submissions.jsonl"
    answer: list[dict] = []
    if not p.exists():
        return answer
    try:
        with lock(p.with_suffix(p.suffix + ".mutex")):
            text = p.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        event(ws, "closeout", "", "pending_read_failed", "submitting",
              f"读取待补交文件失败：{type(exc).__name__}")
        return answer
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(row, dict)
            and isinstance(row.get("unique_code"), str)
            and isinstance(row.get("flag"), str)
        ):
            answer.append(row)
    return answer


def _solver_call(
    solver: Path, args: list[str], ws: Path, deadline: float
) -> tuple[str, dict]:
    remaining = deadline - _now()
    if remaining <= 0:
        return "deadline", {}
    try:
        proc = subprocess.run(
            [sys.executable, str(solver), *args],
            cwd=str(ws),
            env={**os.environ, "ARENA_WORKSPACE": str(ws)},
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=max(0.1, remaining),
        )
    except subprocess.TimeoutExpired:
        return "uncertain_timeout", {}
    except Exception:
        return "invoke_failed", {}
    data = {}
    for line in reversed(proc.stdout.splitlines()):
        try:
            candidate = json.loads(line)
            if isinstance(candidate, dict):
                data = candidate
                break
        except json.JSONDecodeError:
            continue
    return ("ok" if proc.returncode == 0 and data.get("ok") is True else "failed"), data


def _write_fallback(ws: Path, summary: dict) -> None:
    write_json(ws / "summary.json", summary)
    lines = [
        "## 结果",
        "收口完成；报告模块未确认。",
        "",
        "## 时间线",
        "收口流程已执行。",
        "",
        "## 每题",
        "见 summary.json。",
        "",
        "## 遗留",
        "指标或报告生成失败，需复核。",
        "",
    ]
    write_text(ws / "summary.md", "\n".join(lines))


def _report_modules():
    """Import sibling package modules without assuming how closeout was launched."""
    try:
        return importlib.import_module(
            "agent.commander.metrics"
        ), importlib.import_module("agent.commander.report")
    except ImportError:
        parent = str(Path(__file__).resolve().parent.parent)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        return importlib.import_module("commander.metrics"), importlib.import_module(
            "commander.report"
        )


def run(ws, solver=None, timeout=60) -> dict:
    ws = Path(ws)
    ws.mkdir(parents=True, exist_ok=True)
    deadline = _now() + max(0.1, float(timeout))
    marker = ws / ".s4-closing.json"
    durable = ws / "closeout.json"
    if solver:
        solver = Path(solver)
    else:
        skill_dir = os.environ.get("ARENA_SKILL_DIR")
        dev = (
            Path(__file__).resolve().parents[1]
            / "skills"
            / "arena"
            / "scripts"
            / "solver.py"
        )
        solver = Path(skill_dir) / "scripts" / "solver.py" if skill_dir else dev
        if not solver.exists() and not skill_dir:
            solver = (
                Path.home() / ".agents" / "skills" / "arena" / "scripts" / "solver.py"
            )
    with lock(ws / ".s4-control.mutex"):
        record = read_json(durable, {}) or {}
        if record.get("phase") == "complete" and isinstance(
            record.get("summary"), dict
        ):
            return record["summary"]
        write_json(marker, {"phase": "closing", "ts": _now()})
        outcomes = record.setdefault("outcomes", {})
        record["phase"] = "stopping"
        _stop_workers(ws, outcomes)
        record["phase"] = "submitting"
        write_json(durable, record)

        pending = _pending(ws)
        counts = Counter(item["unique_code"] for item in pending)
        submissions = outcomes.setdefault("submissions", {})
        state = read_json(ws / "state.json", {}) or {}
        completed = set(state.get("solved") or [])
        known = state.get("flags") or {}
        started = set()
        for index, item in enumerate(pending, 1):
            uc = item["unique_code"]
            raw_id = item.get("flag_id")
            fid = str(raw_id).strip() if type(raw_id) in (str, int) else ""
            ambiguous = not fid and (counts[uc] > 1 or raw_id is not None)
            key = f"{uc}:?{index}" if ambiguous else f"{uc}:{fid or 'default'}"
            prior = submissions.get(key)
            # An attempted submit (including timeout) is durable and never repeated automatically.
            if prior:
                if (
                    prior.get("start") == "in_progress"
                    or prior.get("submit") == "in_progress"
                ):
                    prior["submit"] = "unknown"
                    write_json(durable, record)
                continue
            sub = submissions[key] = {}
            if uc in completed or (fid and fid in known.get(uc, [])) or (
                uc not in known and uc in (state.get("submitted") or [])
            ):
                sub.update(submit="ok", verdict="already_confirmed" if uc not in completed else "challenge_complete")
                continue
            if ambiguous:
                sub["submit"] = "missing_flag_id"
                continue
            start = "ok"
            if uc not in started:
                sub["start"] = "in_progress"
                write_json(durable, record)
                start, _ = _solver_call(solver, ["start", uc], ws, deadline)
                sub["start"] = start
                if start == "ok":
                    started.add(uc)
            if start == "ok":
                sub["submit"] = "in_progress"
                write_json(durable, record)
                args = ["submit", uc, item["flag"]]
                if fid:
                    args.extend(["--flag-id", fid])
                result, reply = _solver_call(solver, args, ws, deadline)
                sub["submit"] = result
                if result == "ok":
                    sub["verdict"] = "already_confirmed" if reply.get("skipped") else "accepted"
                    if isinstance(reply.get("is_completed"), bool):
                        sub["is_completed"] = reply["is_completed"]
                        if sub["is_completed"]:
                            completed.add(uc)
            else:
                sub["submit"] = "not_attempted_start_failed"
            write_json(durable, record)

        record["phase"] = "finishing"
        finish = outcomes.get("finish")
        if finish and finish.get("status") == "in_progress":
            finish["status"] = "unknown"
            write_json(durable, record)
        if not finish:
            outcomes["finish"] = {"status": "in_progress"}
            write_json(durable, record)
            status, reply = _solver_call(solver, ["finish"], ws, deadline)
            if reply.get("already_ended") or (status == "failed" and reply.get("status") == 409):
                entry = {"status": "ok", "already_ended": True}
                status = "ok"
            else:
                entry = {"status": status}
            outcomes["finish"] = entry
            if status != "ok":
                event(ws, "closeout", "", "finish_failed", "finishing", "fixed_failure")
        _update_report_input(ws, deadline)
        record["phase"] = "reporting"
        try:
            with lock(ws / ".s4-state.mutex"):
                state_latest = read_json(ws / "state.json", {})
                if isinstance(state_latest, dict):
                    state_latest["finished_ts"] = int(_now())
                    write_json(ws / "state.json", state_latest)
        except Exception as exc:  # noqa: BLE001
            event(ws, "closeout", "", "state_finish_failed", "reporting",
                  f"写 finished_ts 失败：{type(exc).__name__}")
        summary = _old_summary(ws)
        summary["closeout"] = {
            "phase": "complete",
            "outcomes": outcomes,
            "verification": "finish_confirmed"
            if outcomes["finish"]["status"] == "ok"
            else "finish_unconfirmed",
        }
        record["summary"] = summary
        write_json(durable, record)
        try:
            metrics, report = _report_modules()
            snap = metrics.refresh(ws, now=_now())
            report.write_reports(ws, summary, snap)
        except Exception:
            record["report"] = {"status": "failed"}
            summary["closeout"]["report"] = "failed"
            event(ws, "closeout", "", "report_failed", "reporting", "fixed_failure")
            _write_fallback(ws, summary)
        record["phase"] = "complete"
        # Preserve the exact summary returned on repeated calls.
        record["summary"] = summary
        write_json(durable, record)
        write_json(marker, {"phase": "complete", "ts": _now()})
        return summary


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--workspace", default=os.environ.get("ARENA_WORKSPACE") or "/workspace"
    )
    ap.add_argument("--solver")
    ap.add_argument("--timeout", type=float, default=60)
    args = ap.parse_args(argv)
    print(
        json.dumps(run(args.workspace, args.solver, args.timeout), ensure_ascii=False)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
