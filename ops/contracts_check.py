#!/usr/bin/env python3
"""contracts_check.py —— 契约（v1.4）的机械校验（只读，不改任何文件）。

用法：
  python3 ops/contracts_check.py --workspace /path/to/ws
  python3 ops/contracts_check.py --workspace . --strict   # 缺文件也算失败

校验内容：
  state.json     字段类型、tiers 结构、solved ⊆ submitted
  board/facts.jsonl  必填字段、kind 枚举、ch 允许空、text ≤200
  claims/*.lock  三行格式（worker/ts/ttl）
  queue.json / queue.sync.json  必填字段与 category 枚举
  inbox.jsonl    seq 单调递增、必填字段
  status.json    last_seq 是整数（旧的 inbox_consumed 允许共存）

退出码：0 全过；1 有违规；2 参数错误。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

CATEGORIES = {"web", "pwn", "crypto", "rev", "misc", "mixed"}
FACT_KINDS = {"fact", "intent", "fail", "handoff"}

issues: list[str] = []


def bad(where: str, msg: str) -> None:
    issues.append(f"{where}: {msg}")


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        bad(str(path), f"JSON 解析失败：{exc}")
        return None


def check_state(ws: Path) -> None:
    p = ws / "state.json"
    if not p.exists():
        return
    st = load_json(p)
    if not isinstance(st, dict):
        return bad(str(p), "顶层必须是对象")
    for key, typ in (("solved", list), ("submitted", list), ("given_up", list),
                     ("parked", dict), ("intel", list)):
        if key in st and not isinstance(st[key], typ):
            bad(str(p), f"{key} 应为 {typ.__name__}")
    solved, submitted = st.get("solved") or [], st.get("submitted") or []
    missing = [c for c in solved if c not in submitted]
    if missing:
        bad(str(p), f"违反不变式 solved ⊆ submitted：{missing[:3]}")
    tiers = st.get("tiers")
    if tiers is not None:
        if not isinstance(tiers, dict):
            bad(str(p), "tiers 应为对象")
        else:
            # flash-only 不再写 smart 账；旧状态里存在时仍做类型校验。
            smart = tiers.get("smart")
            if smart is not None and not isinstance(smart, dict):
                bad(str(p), "tiers.smart 应为对象")
            elif isinstance(smart, dict) and not isinstance(smart.get("spawned", 0), int):
                bad(str(p), "tiers.smart.spawned 应为整数")
    flags = st.get("flags")
    if flags is not None and not isinstance(flags, dict):
        bad(str(p), "flags 应为对象")


def check_facts(ws: Path) -> None:
    p = ws / "board" / "facts.jsonl"
    if not p.exists():
        return
    for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:  # noqa: BLE001
            bad(f"{p}:{i}", "不是合法 JSON")
            continue
        if e.get("ch") is None:
            bad(f"{p}:{i}", "缺 ch（允许空串，但不允许缺字段）")
        if e.get("kind") not in FACT_KINDS:
            bad(f"{p}:{i}", f"kind={e.get('kind')!r} 不在 {sorted(FACT_KINDS)}")
        if not e.get("src"):
            bad(f"{p}:{i}", "缺 src")
        text = e.get("text") or ""
        if len(text) > 200:
            bad(f"{p}:{i}", f"text 超过 200 字符（{len(text)}）")


def check_claims(ws: Path) -> None:
    cdir = ws / "claims"
    if not cdir.exists():
        return
    for lock in cdir.glob("*.lock"):
        lines = lock.read_text(encoding="utf-8", errors="replace").splitlines()
        kv = {}
        for line in lines:
            if ":" in line:
                k, v = line.split(":", 1)
                kv[k.strip()] = v.strip()
        for key in ("worker", "ts", "ttl"):
            if key not in kv:
                bad(str(lock), f"缺 {key}（租约三行）")
        for key in ("ts", "ttl"):
            if key in kv:
                try:
                    int(float(kv[key]))
                except ValueError:
                    bad(str(lock), f"{key} 不是数字：{kv[key]!r}")


def check_queue(ws: Path) -> None:
    for name in ("queue.json", "queue.sync.json"):
        p = ws / name
        if not p.exists():
            continue
        data = load_json(p)
        if data is None:
            continue
        if not isinstance(data, list):
            bad(str(p), "顶层必须是数组")
            continue
        for i, item in enumerate(data, 1):
            if not isinstance(item, dict):
                bad(f"{p}:{i}", "元素必须是对象")
                continue
            for key in ("id", "name"):
                if not item.get(key):
                    bad(f"{p}:{i}", f"缺 {key}")
            cat = item.get("category")
            if cat is not None and cat not in CATEGORIES:
                bad(f"{p}:{i}", f"category={cat!r} 不在 {sorted(CATEGORIES)}")
            if name == "queue.json" and "needs_env" in item and not isinstance(item["needs_env"], bool):
                bad(f"{p}:{i}", "needs_env 应为布尔")
            if "ttl_s" in item:
                try:
                    int(item["ttl_s"])
                except (TypeError, ValueError):
                    bad(f"{p}:{i}", "ttl_s 应为整数")


def check_inbox_and_status(ws: Path) -> None:
    runs = ws / "runs"
    if not runs.exists():
        return
    for d in sorted(p for p in runs.iterdir() if p.is_dir()):
        inbox = d / "inbox.jsonl"
        if inbox.exists():
            seqs = []
            for i, line in enumerate(inbox.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:  # noqa: BLE001
                    bad(f"{inbox}:{i}", "不是合法 JSON")
                    continue
                if not isinstance(e.get("seq"), int):
                    bad(f"{inbox}:{i}", "缺整数 seq")
                else:
                    seqs.append(e["seq"])
            if seqs != sorted(seqs) or len(set(seqs)) != len(seqs):
                bad(str(inbox), f"seq 必须严格递增且唯一：{seqs}")

        st = d / "status.json"
        if st.exists():
            s = load_json(st)
            if isinstance(s, dict):
                if "last_seq" in s and not isinstance(s["last_seq"], int):
                    bad(str(st), "last_seq 应为整数")
                if "tier" in s and s["tier"] not in ("flash", "smart"):
                    bad(str(st), f"tier={s['tier']!r} 非法")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", default=".")
    ap.add_argument("--strict", action="store_true", help="缺 state.json 也算失败")
    args = ap.parse_args(argv)

    ws = Path(args.workspace)
    if not ws.exists():
        print(f"workspace 不存在：{ws}", file=sys.stderr)
        return 2

    if args.strict and not (ws / "state.json").exists():
        bad(str(ws), "缺 state.json（--strict）")

    check_state(ws)
    check_facts(ws)
    check_claims(ws)
    check_queue(ws)
    check_inbox_and_status(ws)

    if issues:
        print(f"FAILED: {len(issues)} 处违约")
        for it in issues[:40]:
            print("  -", it)
        return 1
    print("OK: 契约校验通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
