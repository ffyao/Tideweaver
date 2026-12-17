"""Read-only evidence calculation; only ``refresh`` writes metrics.json."""

from __future__ import annotations
from hashlib import sha256
import json
import math
from pathlib import Path
import time
from typing import Any

try:
    from storage import read_json, redact, write_json
except ImportError:
    from .storage import read_json, redact, write_json
METRIC_KEYS = (
    "flags_per_min",
    "abandon_rate",
    "tokens_per_flag",
    "duplicate_rate",
    "updated_ts",
)


def _num(x: Any) -> float | None:
    if isinstance(x, bool):
        return None
    try:
        value = float(x)
        return value if math.isfinite(value) and value >= 0 else None
    except (TypeError, ValueError):
        return None


def _lines(p: Path) -> list[dict]:
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    out = []
    for line in text.splitlines():
        try:
            x = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(x, dict):
            out.append(x)
    return out


def _input(ws: Path) -> dict:
    x = read_json(ws / "report-input.json", {})
    return x if isinstance(x, dict) else {}


def _statuses(ws: Path) -> list[tuple[str, dict, bool]]:
    rows = {}
    for row in _lines(ws / "runs" / "history.jsonl"):
        st = row.get("status") if isinstance(row.get("status"), dict) else row
        if isinstance(st, dict):
            name = str(row.get("name") or st.get("name") or "archived")
            rows[name, str(_num(st.get("started_ts")))] = (name, dict(st), True)
    if (ws / "runs").exists():
        for p in (ws / "runs").glob("*/status.json"):
            st = read_json(p, {})
            if isinstance(st, dict):
                rows[p.parent.name, str(_num(st.get("started_ts")))] = (
                    p.parent.name,
                    st,
                    False,
                )
    return list(rows.values())


def _intervals(rows):
    good = []
    missing = {}
    for name, st, _ in rows:
        a, b, uc = (
            _num(st.get("started_ts")),
            _num(st.get("ended_ts")),
            str(st.get("challenge") or ""),
        )
        if a is None or b is None or b < a:
            if uc:
                missing[uc] = missing.get(uc, 0) + 1
        else:
            good.append({"worker": name, "challenge": uc, "start_ts": a, "end_ts": b})
    return good, missing


def _union(rows):
    if not rows:
        return None
    total = 0.0
    left = right = None
    for a, b in sorted((x["start_ts"], x["end_ts"]) for x in rows):
        if left is None:
            left, right = a, b
        elif a <= right:
            right = max(right, b)
        else:
            total += right - left
            left, right = a, b
    return total + right - left


def _usage(x):
    if not isinstance(x, dict):
        return None
    total = _num(x.get("totalTokens", x.get("total_tokens")))
    if total is not None:
        return total
    for keys in (
        ("input", "output", "cacheRead", "cacheWrite"),
        ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens"),
        ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"),
    ):
        values = [_num(x.get(k)) for k in keys]
        if values[0] is not None and values[1] is not None:
            return sum(v for v in values if v is not None)
    return None


def log_tokens(path):
    values = []
    for row in _lines(path):
        msg = row.get("message") or {}
        if (
            row.get("type") == "message_end"
            and isinstance(msg, dict)
            and msg.get("role") == "assistant"
        ):
            value = _usage(msg.get("usage") or row.get("usage"))
            if value is None:
                return None
            values.append(value)
    return sum(values) if values else None


def _flags(state, detail):
    counts, conflicts = {}, set()
    available = isinstance(state.get("flags"), dict)
    for uc, raw in (state.get("flags") or {}).items() if available else []:
        if isinstance(raw, list):
            counts[str(uc)] = len({str(v) for v in raw if v is not None and str(v)})
    for uc, row in detail.items():
        if not isinstance(row, dict):
            continue
        ids = row.get("confirmed_flag_ids")
        number = _num(row.get("confirmed_flags"))
        if isinstance(ids, list):
            value = len({str(v) for v in ids if v is not None and str(v)})
        elif number is not None and number.is_integer():
            value = int(number)
        else:
            continue
        if str(uc) in counts and counts[str(uc)] != value:
            conflicts.add(str(uc))
        counts[str(uc)] = value
        available = True
    solved = {str(x) for x in state.get("solved", []) if x is not None}
    return counts, available and not bool(solved - counts.keys()), conflicts


def _exceptions(events):
    groups = {}
    for x in events:
        if x.get("act") != "storage_error":
            continue
        worker = str(x.get("worker") or "")
        worker = sha256(worker.encode()).hexdigest()[:10] if worker else ""
        k = (
            redact(x.get("module") or ""),
            worker,
            redact(x.get("kind") or ""),
            redact(x.get("state") or ""),
            redact(x.get("summary") or ""),
        )
        ts = _num(x.get("ts"))
        row = groups.setdefault(
            k,
            {
                "module": k[0],
                "worker": k[1],
                "kind": k[2],
                "state": k[3],
                "summary": k[4],
                "count": 0,
                "first_ts": ts,
                "last_ts": ts,
            },
        )
        row["count"] += 1
        if ts is not None:
            row["first_ts"] = (
                ts if row["first_ts"] is None else min(row["first_ts"], ts)
            )
            row["last_ts"] = ts if row["last_ts"] is None else max(row["last_ts"], ts)
    rows = list(groups.values())
    return {
        "rows": rows,
        "count": sum(x["count"] for x in rows),
        "workers": len({x["worker"] for x in rows if x["worker"]}),
    }


def snapshot(ws: str | Path, now: float | None = None) -> dict:
    ws = Path(ws)
    now = time.time() if now is None else float(now)
    state = read_json(ws / "state.json", {}) or {}
    ann = _input(ws)
    cache = read_json(ws / "challenges.json", []) or []
    cache = {
        str(x.get("unique_code")): x
        for x in cache
        if isinstance(x, dict) and x.get("unique_code")
    }
    detail = ann.get("challenges") if isinstance(ann.get("challenges"), dict) else {}
    statuses = _statuses(ws)
    intervals, missing = _intervals(statuses)
    by = {}
    status_ch = set()
    for _, s, _ in statuses:
        if s.get("challenge"):
            status_ch.add(str(s["challenge"]))
    for x in intervals:
        if x["challenge"]:
            by.setdefault(x["challenge"], []).append(x)
    counts, exact, flag_conflicts = _flags(state, detail)
    solved = {str(x) for x in state.get("solved", []) if x is not None}
    given = {str(x) for x in state.get("given_up", []) if x is not None}
    events = _lines(ws / "log.jsonl")
    # Completion is recorded separately from individual accepted flags.
    receipts = {}
    for row in events:
        if (row.get("act") == "submit" and row.get("verdict") == "accepted"
                and isinstance(row.get("completed"), bool) and row.get("uc")):
            receipts[str(row["uc"])] = row["completed"]
    durable = read_json(ws / "closeout.json", {}) or {}
    for key, sub in (durable.get("outcomes", {}).get("submissions") or {}).items():
        if isinstance(sub.get("is_completed"), bool):
            receipts[key.partition(":")[0]] = sub["is_completed"]
    worked = status_ch | solved | given | set(counts) | set(receipts)
    exact = exact and receipts.keys() <= counts.keys()
    per = []
    full = partial = unknown = 0
    conflicts = []
    for uc in sorted(worked):
        d = detail.get(uc, {}) if isinstance(detail.get(uc, {}), dict) else {}
        m = cache.get(uc, {})
        total = _num(d.get("total_flags"))
        total = total if total is not None else _num(m.get("total_flag_count"))
        total = (
            int(total)
            if total is not None and total.is_integer() and total > 0
            else None
        )
        confirmed = counts.get(uc)
        bad = uc in flag_conflicts or (
            total is not None and confirmed is not None and confirmed > total
        )
        # Never treat a list snapshot taken before submission as a veto.
        official = receipts.get(uc)
        if isinstance(d.get("is_completed"), bool):
            bad |= official is not None and official != d["is_completed"]
            official = d["is_completed"]
        if official is None:
            if m.get("is_completed") is True:
                official = True
            elif total is None and uc in solved and confirmed:
                official = True
            elif not confirmed:
                official = m.get("is_completed")
        if official is True and confirmed is None:
            exact = False
        stated_count = _num(d.get("confirmed_flags"))
        if (
            stated_count is not None
            and confirmed is not None
            and stated_count != confirmed
        ):
            bad = True
        if total is not None and confirmed is not None:
            bad |= official is True and confirmed != total
            bad |= official is False and confirmed == total
        if bad:
            conflicts.append(uc)
        done = not bad and (
            official is True or (total is not None and confirmed == total)
        )
        if bad:
            unknown += 1
            label = "conflict"
        elif done:
            full += 1
            label = "full"
        elif confirmed is not None and confirmed > 0:
            partial += 1
            label = "partial"
        elif confirmed == 0 or official is False:
            label = "incomplete"
        else:
            unknown += 1
            label = "unknown"
        own = by.get(uc, [])
        has_missing = uc in missing
        natural = (
            None
            if has_missing or not own
            else max(x["end_ts"] for x in own) - min(x["start_ts"] for x in own)
        )
        per.append(
            {
                "challenge": uc,
                "confirmed_flags": None if bad else confirmed,
                "total_flags": total,
                "completed": done,
                "completion": label,
                "natural_s": natural,
                "worker_effort_s": None
                if has_missing or not own
                else sum(x["end_ts"] - x["start_ts"] for x in own),
                "union_s": None if has_missing else _union(own),
                "intervals_complete": bool(own) and not has_missing,
                "intervals": own,
            }
        )
    # Once closeout has recorded a terminal summary, its wrap time freezes elapsed time.
    prior = read_json(ws / "summary.json", {}) or {}
    close_summary = durable.get("summary") if isinstance(durable, dict) else None
    close_summary = close_summary if isinstance(close_summary, dict) else prior
    closeout = (
        close_summary.get("closeout", {}) if isinstance(close_summary, dict) else {}
    )
    frozen = (
        _num(close_summary.get("wrapped_ts"))
        if isinstance(closeout, dict) and closeout.get("phase") == "complete"
        else None
    )
    start, finish = _num(state.get("start_ts")), _num(state.get("finished_ts"))
    finish = frozen if frozen is not None else finish
    finish = min(finish, now) if finish is not None else now
    attempt = finish - start if start is not None and finish >= start else None
    flags = None if not exact or conflicts else sum(counts.values())
    token_by = {}
    worker_values = []
    missing_tokens = False
    for name, s, archived in statuses:
        v = (
            _num(s.get("tokens"))
            if archived
            else log_tokens(ws / "runs" / name / "stdout.log")
        )
        v = _num(s.get("tokens")) if v is None else v
        if v is None:
            missing_tokens = True
        else:
            worker_values.append(v)
        if s.get("challenge"):
            token_by.setdefault(str(s["challenge"]), []).append(v)
    usage = ann.get("usage") if isinstance(ann.get("usage"), dict) else {}
    commander = _num(usage.get("commander_tokens"))
    whole = (
        None if missing_tokens or commander is None else sum(worker_values) + commander
    )
    done_ch = {x["challenge"] for x in per if x["completed"]}
    done_tokens = 0.0
    if done_tokens is not None:
        for uc in done_ch:
            vals = token_by.get(uc, [])
            if not vals or any(v is None for v in vals):
                done_tokens = None
                break
            done_tokens += sum(vals)
    dup = ann.get("duplicates") if isinstance(ann.get("duplicates"), dict) else {}
    dcount = assessed = 0
    ds = ats = 0.0
    for uc, x in dup.items():
        if str(uc) not in worked or not isinstance(x, dict):
            continue
        d, a = _num(x.get("duplicate_s")), _num(x.get("assessed_s"))
        if d is None or a is None or a <= 0 or d > a:
            continue
        assessed += 1
        ats += a
        ds += d
        dcount += d > 0
    done_given = given - done_ch
    reasons = {}
    if not exact:
        reasons["confirmed_flags"] = "缺少逐项确认记录，无法核实全场 Flag 总数"
    if conflicts:
        reasons["flag_conflict"] = "flag evidence conflicts: " + ", ".join(conflicts)
    if attempt is None:
        reasons["elapsed"] = "attempt start/end unavailable"
    if missing:
        reasons["intervals"] = (
            f"{sum(missing.values())} intervals excluded: missing/invalid end"
        )
    if whole is None:
        reasons["tokens"] = "one or more worker or commander usages unavailable"
    if not assessed:
        reasons["duplicates"] = "no reviewed duplicate evidence; overlap is not proof"
    if not worked:
        reasons["abandon"] = "no worked challenges"
    if not flags:
        reasons["tokens_per_flag"] = "no confirmed flag denominator"
    known_union = _union(intervals)
    union = None if missing else known_union
    out = {
        "flags_per_min": flags / (attempt / 60)
        if flags is not None and attempt
        else None,
        "abandon_rate": len(done_given) / len(worked) if worked else None,
        "tokens_per_flag": whole / flags if whole is not None and flags else None,
        "duplicate_rate": dcount / assessed if assessed else None,
        "updated_ts": now,
    }
    return {
        **out,
        "metric_reasons": reasons,
        "flags": {
            "confirmed": flags,
            "exact": exact and not conflicts,
            "full_challenges": full,
            "partial_challenges": partial,
            "unknown_challenges": unknown,
        },
        "time": {
            "attempt_s": attempt,
            "union_s": union,
            "worker_effort_s": sum(x["end_ts"] - x["start_ts"] for x in intervals)
            if intervals and not missing
            else None,
            "known_union_s": known_union,
            "incomplete_intervals": sum(missing.values()),
            "union_flags_per_min": flags / (union / 60)
            if flags is not None and union
            else None,
        },
        "tokens": {
            "total": whole,
            "completed_challenges": done_tokens,
            "incomplete": whole is None,
            "per_completed_task": whole / full if whole is not None and full else None,
            "completed_per_flag": done_tokens / flags
            if done_tokens is not None and flags
            else None,
        },
        "abandon": {
            "final": len(done_given),
            "historical": len(given),
            "worked": len(worked),
            "historical_rate": len(given) / len(worked) if worked else None,
        },
        "duplicates": {
            "with_evidence": dcount,
            "assessed": assessed,
            "duplicate_s": ds if assessed else None,
            "assessed_s": ats if assessed else None,
            "duplicate_effort_rate": ds / ats if ats else None,
        },
        "per_challenge": per,
        "exceptions": _exceptions(events),
        "official": ann.get("official", {}),
    }


def refresh(ws: str | Path, now: float | None = None) -> dict:
    x = snapshot(ws, now)
    write_json(Path(ws) / "metrics.json", x)
    return x


def format_line(x: dict) -> str:
    def f(k):
        v = x.get(k)
        return "-" if v is None else f"{v:.3f}" if isinstance(v, float) else str(v)

    return "指标 flags/min=%s abandon=%s tokens/flag=%s duplicate=%s" % tuple(
        f(k) for k in METRIC_KEYS[:4]
    )
