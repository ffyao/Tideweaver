"""Offline reports generated from one supplied metric snapshot."""

from __future__ import annotations
from html import escape
from pathlib import Path
import time

try:
    from storage import read_json, write_json, write_text
except ImportError:
    from .storage import read_json, write_json, write_text


def _show(x, s=""):
    if x is None:
        return "暂无数据"
    return (f"{x:.3f}" if isinstance(x, float) else str(x)) + s


def _stamp(x):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(float(x)))
    except (TypeError, ValueError):
        return "暂无数据"


def _finish(summary, snap):
    official = snap.get("official") if isinstance(snap.get("official"), dict) else {}
    value = official.get("finish_confirmed", summary.get("finish_confirmed"))
    closeout = (
        summary.get("closeout", {}) if isinstance(summary.get("closeout"), dict) else {}
    )
    verification = closeout.get("verification")
    verified = verification == "finish_confirmed"
    # An explicit official false is a contradiction, never a successful finish.
    return "finish 已确认" if verified and value is not False else "finish 未确认"


def _sections(summary, s):
    f = s.get("flags", {})
    t = s.get("time", {})
    u = s.get("tokens", {})
    o = s.get("official", {}) if isinstance(s.get("official"), dict) else {}
    result = [
        f"团队：完整题 {f.get('full_challenges', 0)}，部分题 {f.get('partial_challenges', 0)}，未知 {f.get('unknown_challenges', 0)}。",
        f"已确认 Flag：{_show(f.get('confirmed'))}（{'精确' if f.get('exact') else '不精确'}）。",
        f"官方：分数 {_show(o.get('score'))}；排名 {_show(o.get('rank'))}；{_finish(summary, s)}。",
    ]
    timeline = [
        f"全场答题时长：{_show(t.get('attempt_s') / 60 if t.get('attempt_s') is not None else None, ' 分钟')}；去重运行：{_show(t.get('union_s') / 60 if t.get('union_s') is not None else None, ' 分钟')}。",
        f"指标：Flag/分钟 {_show(s.get('flags_per_min'))}；去重运行 Flag/分钟 {_show(t.get('union_flags_per_min'))}；放弃率 {_show(s.get('abandon_rate'))}。",
        f"Token：全场 {_show(u.get('total'))}；完整题小计 {_show(u.get('completed_challenges'))}；Token/Flag {_show(s.get('tokens_per_flag'))}。",
    ]
    for item in s.get("per_challenge", []):
        for interval in item.get("intervals", []):
            timeline.append(
                f"{item['challenge']} / {interval['worker']}：{_stamp(interval['start_ts'])} → {_stamp(interval['end_ts'])}。"
            )
    tasks = [
        [
            p.get("challenge"),
            p.get("completion"),
            _show(p.get("confirmed_flags")) + "/" + _show(p.get("total_flags")),
            _show(p.get("natural_s") / 60 if p.get("natural_s") is not None else None),
            _show(
                p.get("worker_effort_s") / 60
                if p.get("worker_effort_s") is not None
                else None
            ),
            _show(p.get("union_s") / 60 if p.get("union_s") is not None else None),
        ]
        for p in s.get("per_challenge", [])
    ]
    left = [f"{k}：{v}。" for k, v in s.get("metric_reasons", {}).items()]
    outcomes = (summary.get("closeout") or {}).get("outcomes") or {}
    for key, value in (outcomes.get("submissions") or {}).items():
        if value.get("submit") == "missing_flag_id":
            left.append(f"补交 {key}：缺少可区分的 Flag ID，未提交；需复核。")
        elif value.get("submit") != "ok":
            left.append(f"补交 {key}：{value.get('submit', 'unknown')}；需复核。")
    for name, value in (outcomes.get("workers") or {}).items():
        if not all(value.values()):
            left.append(f"工位 {name} 停止未确认；需复核进程。")
    timeline.append(
        f"重复题比例 {_show(s.get('duplicate_rate'))}；重复工时比例 {_show(s.get('duplicates', {}).get('duplicate_effort_rate'))}。"
    )
    ex = s.get("exceptions", {})
    left.append(
        f"异常汇总：{ex.get('count', 0)} 次，涉及 {ex.get('workers', 0)} 个匿名工位。"
    )
    left += [
        f"{x.get('module')} / 工位 {x.get('worker') or '全局'} / {x.get('kind')}：{x.get('count')} 次，{_stamp(x.get('first_ts'))} 至 {_stamp(x.get('last_ts'))}；{x.get('summary')}。"
        for x in ex.get("rows", [])
    ]
    return result, timeline, tasks, left


def _markdown(summary, s):
    a, b, tasks, d = _sections(summary, s)
    lines = (
        ["## 结果"]
        + ["- " + x for x in a]
        + ["", "## 时间线"]
        + ["- " + x for x in b]
        + [
            "",
            "## 每题",
            "|题目|完成度|Flag|自然分钟|累计工位分钟|去重分钟|",
            "|---|---|---|---:|---:|---:|",
        ]
    )
    lines += [
        "|"
        + "|".join(
            escape(str(x)).replace("|", "&#124;").replace("\n", " ") for x in row
        )
        + "|"
        for row in tasks
    ] or ["|暂无数据||||||"]
    return "\n".join(lines + ["", "## 遗留"] + ["- " + x for x in d]) + "\n"


def _html(summary, s):
    a, b, tasks, d = _sections(summary, s)
    rows = (
        "".join(
            "<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>"
            for row in tasks
        )
        or "<tr><td colspan=6>暂无数据</td></tr>"
    )
    maxv = max([p.get("union_s") or 0 for p in s.get("per_challenge", [])] + [1])
    bars = "".join(
        f'<div><span>{escape(str(p.get("challenge")))}</span><i style="width:{int(100 * (p.get("union_s") or 0) / maxv)}%"></i></div>'
        for p in s.get("per_challenge", [])
    )
    lis = lambda xs: "".join(f"<li>{escape(str(x))}</li>" for x in xs)
    return f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Tideweaver summary</title><style>body{{font:14px system-ui;margin:2rem;max-width:70rem}}h2{{border-bottom:1px solid #ccc}}table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #ccc;padding:.35rem;text-align:left}}i{{display:inline-block;background:#478;height:.65rem;margin-left:.5rem}}.bar span{{display:inline-block;width:10rem}}</style><body><h2>结果</h2><ul>{lis(a)}</ul><h2>时间线</h2><ul>{lis(b)}</ul><div class="bar">{bars}</div><h2>每题</h2><table><tr><th>题目</th><th>完成度</th><th>Flag</th><th>自然分钟</th><th>累计工位分钟</th><th>去重分钟</th></tr>{rows}</table><h2>遗留</h2><ul>{lis(d)}</ul></body>\n'


def write_reports(ws, summary, snapshot):
    ws = Path(ws)
    old = read_json(ws / "summary.json", {})
    result = dict(old) if isinstance(old, dict) else {}
    result.update(summary if isinstance(summary, dict) else {})
    result["snapshot"] = snapshot
    md = _markdown(result, snapshot)
    write_json(ws / "summary.json", result)
    write_text(ws / "summary.md", md)
    write_text(ws / "summary.html", _html(result, snapshot))
    return {
        "json": str(ws / "summary.json"),
        "markdown": str(ws / "summary.md"),
        "html": str(ws / "summary.html"),
    }
