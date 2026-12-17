"""worker 状态枚举与统一写入（避免各模块分散写 status.json 造成覆盖）。"""

from __future__ import annotations

from pathlib import Path

try:
    from .storage import TERMINAL, lock, read_json, write_json
except ImportError:
    from storage import TERMINAL, lock, read_json, write_json

# 与 storage.TERMINAL 保持兼容：exited 是“异常结束但 watchdog 可重启一次”的中间态，
# 不是不可逆终态；budget_over/round_timeout 同理交给 watchdog 处理。
ACTIVE = {"running", "budget_over", "round_timeout"}
ALL = ACTIVE | TERMINAL | {"exited", "wrap_failed"}


def read_status(d: Path) -> dict:
    value = read_json(Path(d) / "status.json", {})
    return value if isinstance(value, dict) else {}


def normalize(st: dict) -> dict:
    """校验状态字符串；未知状态降级为 failed，保留原值到 previous_state。"""
    if not isinstance(st, dict):
        return {}
    out = dict(st)
    state = out.get("state")
    if state is not None and state not in ALL:
        out["previous_state"] = state
        out["state"] = "failed"
        out.setdefault("error", f"invalid worker state: {state!r}")
    return out


def update_status(d: Path, changes: dict, generation: float | None = None) -> dict:
    """在锁内合并局部 changes；terminal / 代次不匹配时拒绝覆盖。"""
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    with lock(d / ".status.mutex"):
        current = read_status(d)
        if generation is not None and float(current.get("started_ts") or 0) != float(generation):
            return current
        if current.get("state") in TERMINAL:
            return current
        changes = dict(changes)
        if current.get("ended_ts") and changes.get("ended_ts"):
            changes["ended_ts"] = max(float(current["ended_ts"]), float(changes["ended_ts"]))
        current.update(changes)
        current = normalize(current)
        write_json(d / "status.json", current)
        return current


def write_status(d: Path, st: dict, terminal_override: bool = False) -> dict:
    """整份写入（持锁）；默认不允许覆盖已终态记录。"""
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    with lock(d / ".status.mutex"):
        current = read_status(d)
        if current.get("state") in TERMINAL and not terminal_override:
            return current
        st = normalize(dict(st))
        write_json(d / "status.json", st)
        return st


def write_status_locked(d: Path, st: dict, terminal_override: bool = True) -> dict:
    """调用方已持有 .status.mutex 时使用；仍做状态校验与终态保护。"""
    d = Path(d)
    current = read_status(d)
    if current.get("state") in TERMINAL and not terminal_override:
        return current
    st = normalize(dict(st))
    write_json(d / "status.json", st)
    return st
