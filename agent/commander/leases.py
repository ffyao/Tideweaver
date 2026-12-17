"""Small, file backed, single-holder challenge leases."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import re
import time
import math

from storage import append_json, event, lock, write_text

_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


def _valid(value: str) -> bool:
    return (
        isinstance(value, str)
        and value not in ("", ".", "..")
        and bool(_ID.fullmatch(value))
    )


def _paths(ws, uc):
    if not _valid(uc):
        raise ValueError("invalid challenge")
    claims = Path(ws) / "claims"
    return claims, claims / ".mutex" / sha256(uc.encode()).hexdigest()


def _claim(path, uc):
    try:
        rows = path.read_text(encoding="utf-8-sig").splitlines()
        if len(rows) != 3:
            return None
        data = dict(row.split(":", 1) for row in rows if ":" in row)
        if set(data) != {"worker", "ts", "ttl"} or not _valid(data["worker"].strip()):
            return None
        ts, ttl = float(data["ts"].strip()), float(data["ttl"].strip())
        if not math.isfinite(ts) or not math.isfinite(ttl) or ts <= 0 or ttl <= 0:
            return None
        # A longer challenge may share this textual prefix; it is not our claim.
        if path.name != f"{uc}.{data['worker'].strip()}.lock":
            return False
        return {
            "worker": data["worker"].strip(),
            "ts": ts,
            "ttl": ttl,
            "expired": time.time() >= ts + ttl,
            "path": path,
        }
    except (OSError, ValueError):
        return None


def _holders(claims, uc):
    found = list(claims.glob(f"{uc}.*.lock")) if claims.exists() else []
    parsed = [_claim(p, uc) for p in found]
    parsed = [row for row in parsed if row is not False]
    if any(x is None for x in parsed):
        raise RuntimeError("invalid existing claim")
    return parsed


def acquire(ws, uc, name, ttl, force=False) -> list[str]:
    if not _valid(name):
        raise ValueError("invalid worker")
    try:
        ttl = float(ttl)
    except (TypeError, ValueError):
        raise ValueError("invalid ttl") from None
    if not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("invalid ttl")
    claims, mutex = _paths(ws, uc)
    with lock(mutex):
        current = _holders(claims, uc)
        others = [x for x in current if x["worker"] != name]
        if others and not force and any(not x["expired"] for x in others):
            raise RuntimeError("lease held")
        displaced = [x["worker"] for x in others]
        if displaced:
            why = "forced" if force else "expired"
            append_json(
                Path(ws) / "board" / "facts.jsonl",
                {
                    "ts": int(time.time()),
                    "ch": uc,
                    "kind": "fail",
                    "src": name,
                    "text": f"lease transferred from {', '.join(displaced)} ({why})",
                },
            )
            for old in displaced:
                event(ws, "leases", old, "fail", "displaced", "lease transferred")
        for row in current:
            row["path"].unlink(missing_ok=True)
        p = claims / f"{uc}.{name}.lock"
        write_text(p, f"worker: {name}\nts: {time.time():.6f}\nttl: {ttl:.6f}\n")
    return displaced


def renew(ws, uc, name) -> bool:
    if not _valid(name):
        return False
    try:
        claims, mutex = _paths(ws, uc)
    except ValueError:
        return False
    with lock(mutex):
        try:
            rows = _holders(claims, uc)
        except RuntimeError:
            return False
        if len(rows) != 1 or rows[0]["worker"] != name or rows[0]["expired"]:
            return False
        row = rows[0]
        write_text(
            row["path"],
            f"worker: {name}\nts: {time.time():.6f}\nttl: {row['ttl']:.6f}\n",
        )
        return True


def owned(ws, uc, name) -> bool:
    """Check an unexpired sole lease without extending it."""
    if not _valid(name):
        return False
    try:
        claims, mutex = _paths(ws, uc)
    except ValueError:
        return False
    with lock(mutex):
        try:
            rows = _holders(claims, uc)
        except RuntimeError:
            return False
        return len(rows) == 1 and rows[0]["worker"] == name and not rows[0]["expired"]


def release(ws, uc, name) -> bool:
    if not _valid(name):
        return False
    try:
        claims, mutex = _paths(ws, uc)
    except ValueError:
        return False
    with lock(mutex):
        try:
            rows = _holders(claims, uc)
        except RuntimeError:
            return False
        mine = [x for x in rows if x["worker"] == name]
        if len(mine) != 1 or len(rows) != 1:
            return not rows
        mine[0]["path"].unlink(missing_ok=True)
        return True


def inspect(ws, uc) -> list[dict]:
    claims, mutex = _paths(ws, uc)
    with lock(mutex):
        rows = _holders(claims, uc)
        return [{k: row[k] for k in ("worker", "ts", "ttl", "expired")} for row in rows]
