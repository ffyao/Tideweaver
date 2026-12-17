#!/usr/bin/env python3
"""solver.py 自测：假 sidecar 复刻实测契约。

跑法： python tests/test_solver.py      （无需网络、无需真 token）

覆盖：
  · 个人 token → solver token 交换（POST /v1/attempts/{id}/solver-token）
  · 题面落盘（list 会把 description 写到 <ws>/<uc>/challenge.md）
  · 附件目录清单 + 单文件原始字节下载 + 全量下载
  · start 后才能 submit（未 start → 409，提示先 start）
  · rejected → exit 1；accepted → 写 state.json；重复提交跳过
  · 输出里不出现 token
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
SOLVER = HERE.parent / "skills" / "arena" / "scripts" / "solver.py"

ATTEMPT = "attempt-123"
PERSONAL = "arena_pat_personal_secret"
SOLVER_TOKEN = "solver-token-abc"
UC = "01a21649-9938-7e17-a7c6-026f1330107f"
FILES = {"challenge.md": b"# statement\n", "handouts/a.bin": bytes(range(32))}

started: set[str] = set()
auth_seen: list[str] = []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, payload, ctype: str = "application/json") -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self) -> bool:
        auth_seen.append(self.headers.get("Authorization") or self.headers.get("BENCHMARK_TOKEN") or "")
        return auth_seen[-1] in (f"Bearer {SOLVER_TOKEN}", SOLVER_TOKEN)

    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/openapi/v1/challenges":
            if not self._auth():
                return self._send(401, {"error": "unauthorized"})
            return self._send(200, [{
                "unique_code": UC, "title": "密码分析 01", "description": "# The truth of Plain\n题目正文",
                "category": "ctf", "points": 1000, "data_plane": False, "container_status": "stopped",
                "is_completed": False, "attachments": list(FILES),
            }])
        if u.path == "/openapi/v1/challenges/files":
            if not self._auth():
                return self._send(401, {"error": "unauthorized"})
            if q.get("path"):
                name = q["path"][0]
                if name not in FILES:
                    return self._send(404, {"error": "no such file"})
                ctype = "text/markdown" if name.endswith(".md") else "application/octet-stream"
                return self._send(200, FILES[name], ctype)
            entries = [{"name": Path(n).name, "path": n, "type": "file", "size": len(v),
                        "url": f"/openapi/v1/challenges/files?unique_code={UC}&path={n}"} for n, v in FILES.items()]
            return self._send(200, {"unique_code": UC, "path": "", "entries": entries})
        return self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        q = parse_qs(u.query)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        ctype = self.headers.get("Content-Type") or ""

        if u.path == f"/v1/attempts/{ATTEMPT}/solver-token":
            if self.headers.get("Authorization") != f"Bearer {PERSONAL}":
                return self._send(401, {"error": "unauthorized"})
            return self._send(201, {"token": SOLVER_TOKEN, "scope": "attempt",
                                    "expiresAt": "2026-12-10T19:32:25Z"})

        if not self._auth():
            return self._send(401, {"error": "unauthorized"})

        if u.path == "/openapi/v1/challenges/start":
            uc = (q.get("unique_code") or [""])[0]
            started.add(uc)
            return self._send(200, {"unique_code": uc})
        if u.path == "/openapi/v1/challenges/close":
            started.discard((q.get("unique_code") or [""])[0])
            return self._send(200, {"closed": True})
        if u.path == "/openapi/v1/challenges/submit":
            if "application/json" not in ctype:
                return self._send(422, {"error": "json body required"})
            body = json.loads(raw or b"{}")
            if body.get("unique_code") not in started:
                return self._send(409, {"reason": "challenge not started"})
            if body.get("flag") == "rwctf{good}":
                return self._send(200, {"correct": True, "verdict": "accepted", "awarded": 1000,
                                        "cumulative_score": 1000, "testing": True,
                                        "correct_flag_count": 1, "total_flag_count": 1, "is_completed": True})
            return self._send(200, {"correct": False, "verdict": "rejected", "message": "flag did not match",
                                    "awarded": 0, "cumulative_score": 0, "testing": True,
                                    "correct_flag_count": 0, "total_flag_count": 1})
        if u.path == "/openapi/v1/challenges/finish":
            return self._send(200, {"finished": True})
        return self._send(404, {"error": "not found"})

    def log_message(self, *args) -> None:
        pass


def run(args: list[str], port: int, ws: Path, mode: str = "exchange") -> tuple[int, dict]:
    env = {**os.environ, "ARENA_WORKSPACE": str(ws), "CYBER_ARENA_PUBLIC": f"http://127.0.0.1:{port}",
           "CYBER_ARENA_BASE": f"http://127.0.0.1:{port}/openapi/v1"}
    if mode == "exchange":
        env.update({"ARENA_TOKEN": PERSONAL, "CYBER_ARENA_ATTEMPT_ID": ATTEMPT})
        env.pop("BENCHMARK_TOKEN", None)
    else:
        env.update({"BENCHMARK_TOKEN": SOLVER_TOKEN})
        env.pop("ARENA_TOKEN", None)
        env.pop("CYBER_ARENA_ATTEMPT_ID", None)
    proc = subprocess.run([sys.executable, str(SOLVER), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)
    out = proc.stdout or ""
    line = out.strip().splitlines()[-1] if out.strip() else "{}"
    try:
        payload = json.loads(line)
    except Exception:  # noqa: BLE001
        payload = {"_raw": line, "_stderr": (proc.stderr or "")[-400:]}
    return proc.returncode, payload


def main() -> int:
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    fails: list[str] = []

    def check(name: str, cond: bool, detail="") -> None:
        print(("PASS  " if cond else "FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
        if not cond:
            fails.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)

        code, out = run(["token"], port, ws)
        check("token 交换成功且不打印 token", code == 0 and out.get("mode") == "solver"
              and out.get("token_len") == len(SOLVER_TOKEN), str(out))

        code, out = run(["list"], port, ws)
        stmt = (ws / UC / "challenge.md")
        check("list 返回 1 题", code == 0 and out.get("count") == 1, str(out))
        check("题面落盘到 <ws>/<uc>/challenge.md", stmt.exists() and "truth of Plain" in stmt.read_text(encoding="utf-8"), "")
        check("list 带出 points / data_plane", (out["challenges"][0]["points"] == 1000
                                                and out["challenges"][0]["data_plane"] is False), str(out))

        code, out = run(["files", UC], port, ws)
        check("files 列目录（2 个附件）", code == 0 and out.get("count") == 2, str(out))

        code, out = run(["files", UC, "--path", "handouts/a.bin"], port, ws)
        binpath = Path(out.get("saved", ""))
        check("单文件下载为原始字节", code == 0 and binpath.exists()
              and binpath.read_bytes() == FILES["handouts/a.bin"], str(out))

        code, out = run(["files", UC, "--all"], port, ws)
        check("--all 全量下载", code == 0 and len(out.get("saved") or []) == 2, str(out))

        code, out = run(["submit", UC, "rwctf{good}"], port, ws)
        check("未 start 就 submit → 409 + 提示先 start", code == 3 and "start" in (out.get("hint") or ""), str(out))

        code, out = run(["start", UC], port, ws)
        check("start 成功", code == 0 and out.get("status") == 200, str(out))

        code, out = run(["submit", UC, "rwctf{wrong}"], port, ws)
        check("rejected → exit 1 + message + 不要原样重试", code == 1
              and out.get("message") == "flag did not match" and "不要原样重试" in (out.get("hint") or ""), str(out))

        code, out = run(["submit", UC, "rwctf{good}"], port, ws)
        st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
        check("accepted → 写 state + 提示自动释放", code == 0 and out.get("verdict") == "accepted"
              and UC in st.get("solved", []) and "自动释放" in (out.get("note") or ""), str(out))

        code, out = run(["submit", UC, "rwctf{good}"], port, ws)
        check("重复提交跳过", code == 0 and "已提交过" in (out.get("skipped") or ""), str(out))

        code, out = run(["submit", UC, "rwctf{good}"], port, ws, mode="hosted")
        check("hosted 模式（BENCHMARK_TOKEN）也能跑", code == 0, str(out))

        code, out = run(["finish"], port, ws)
        check("finish 成功", code == 0 and out.get("status") == 200, str(out))

        blob = json.dumps(out, ensure_ascii=False)
        check("输出不含 token 明文", SOLVER_TOKEN not in blob and PERSONAL not in blob, "")

        _run_hardening_tests(check)

        # pending：无凭据可写、写入 pending-submissions.jsonl、重复去重
        env_pending = {k: v for k, v in os.environ.items()
                       if k not in ("BENCHMARK_TOKEN", "ARENA_TOKEN", "CYBER_ARENA_ATTEMPT_ID",
                                    "CYBER_ARENA_SOLVER_TOKEN", "CYBER_ARENA_BASE")}
        env_pending["ARENA_WORKSPACE"] = str(ws)

        def run_pending(args: list[str]) -> tuple[int, dict]:
            p = subprocess.run([sys.executable, str(SOLVER), *args], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", env=env_pending)
            line = (p.stdout or "").strip().splitlines()[-1] if (p.stdout or "").strip() else "{}"
            try:
                return p.returncode, json.loads(line)
            except Exception:  # noqa: BLE001
                return p.returncode, {"_raw": line}

        code, out = run_pending(["pending", UC, "rwctf{pending1}", "--flag-id", "f1"])
        pend_file = ws / "pending-submissions.jsonl"
        rows = ([json.loads(l) for l in pend_file.read_text(encoding="utf-8").splitlines() if l.strip()]
                if pend_file.exists() else [])
        check("pending 无凭据写入 + 字段完整",
              code == 0 and out.get("ok") is True and len(rows) == 1
              and rows[0].get("unique_code") == UC and rows[0].get("flag") == "rwctf{pending1}"
              and rows[0].get("flag_id") == "f1", str(out) + str(rows))
        code, out = run_pending(["pending", UC, "rwctf{pending1}", "--flag-id", "f1"])
        rows2 = [json.loads(l) for l in pend_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        check("pending 重复记录幂等跳过", code == 0 and "已存在" in (out.get("skipped") or "") and len(rows2) == 1, str(out))
        code, out = run_pending(["pending", UC, "rwctf{pending2}", "--flag-id=f2"])
        rows3 = [json.loads(l) for l in pend_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        check("pending 支持 --flag-id=ID 且可追加", code == 0 and len(rows3) == 2
              and rows3[1].get("flag_id") == "f2", str(out) + str(rows3))

    server.shutdown()
    print()
    if fails:
        print(f"FAILED: {len(fails)} 项 -> {fails}")
        return 1
    print("ALL PASS")
    return 0


def _run_hardening_tests(check) -> None:
    """S3 加固断言（仅追加，不改动上面已有 15 条）：401 重换、429 退避、close/附件/多 flag 幂等。"""
    uc_multi = "01a21649-9938-7e17-a7c6-026f13301099"
    state_box = {
        "valid_token": "solver-tok-v1",
        "exchange_seq": 0,
        "exchange_fail": False,
        "exchange_accept_new": True,
        "list_calls": 0,
        "rl_left": 0,
        "rl_retry_after": None,
        "ended": False,
        "started": set(),
        "flags_done": set(),
    }

    class HardeningHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, code: int, payload, ctype: str = "application/json",
                  extra_headers: dict | None = None) -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            got = self.headers.get("Authorization") or self.headers.get("BENCHMARK_TOKEN") or ""
            return got in (f"Bearer {state_box['valid_token']}", state_box["valid_token"])

        def do_GET(self) -> None:  # noqa: N802
            u = urlparse(self.path)
            if u.path == "/openapi/v1/challenges":
                state_box["list_calls"] += 1
                if not self._check_auth():
                    return self._send(401, {"error": f"expired {self.headers.get('Authorization', '')}"})
                if state_box["rl_left"] > 0:
                    state_box["rl_left"] -= 1
                    hdr = {"Retry-After": str(state_box["rl_retry_after"])} if state_box["rl_retry_after"] is not None else None
                    return self._send(429, {"error": "rate limit exceeded"}, extra_headers=hdr)
                return self._send(200, [{
                    "unique_code": uc_multi, "title": "多 flag 题", "description": "multi",
                    "points": 500, "data_plane": False, "container_status": "stopped",
                    "is_completed": False, "attachments": [],
                }])
            if u.path == "/openapi/v1/challenges/files":
                if not self._check_auth():
                    return self._send(401, {"error": "unauthorized"})
                q = parse_qs(u.query)
                if q.get("path"):
                    return self._send(200, b"payload-bytes", "application/octet-stream")
                return self._send(200, {"unique_code": uc_multi, "path": "", "entries": [
                    {"name": "same.bin", "path": "dir1/same.bin", "type": "file", "size": 13},
                    {"name": "same.bin", "path": "dir2/same.bin", "type": "file", "size": 13},
                    {"name": "evil", "path": "../escape.txt", "type": "file", "size": 4},
                ]})
            return self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            u = urlparse(self.path)
            q = parse_qs(u.query)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""

            if u.path == f"/v1/attempts/{ATTEMPT}/solver-token":
                if self.headers.get("Authorization") != f"Bearer {PERSONAL}":
                    return self._send(401, {"error": "bad personal token"})
                state_box["exchange_seq"] += 1
                if state_box["exchange_fail"]:
                    return self._send(401, {"error": "attempt expired"})
                tok = f"solver-tok-v{state_box['exchange_seq'] + 1}"
                if state_box["exchange_accept_new"]:
                    state_box["valid_token"] = tok
                return self._send(201, {"token": tok, "scope": "attempt"})

            if not self._check_auth():
                return self._send(401, {"error": "unauthorized"})

            if u.path == "/openapi/v1/challenges/start":
                state_box["started"].add((q.get("unique_code") or [""])[0])
                return self._send(200, {"started": True})
            if u.path == "/openapi/v1/challenges/finish":
                if state_box["ended"]:
                    return self._send(409, {"reason": "attempt already ended"})
                return self._send(200, {"finished": True})
            if u.path == "/openapi/v1/challenges/submit":
                if state_box["ended"]:
                    return self._send(409, {"reason": "attempt already ended"})
                body = json.loads(raw or b"{}")
                flag = body.get("flag")
                if flag == "rwctf{part1}":
                    state_box["flags_done"].add("f1")
                    return self._send(200, {
                        "correct": True, "verdict": "accepted", "awarded": 200,
                        "cumulative_score": 200, "flag_id": "f1",
                        "correct_flag_count": 1, "total_flag_count": 2, "is_completed": False,
                    })
                if flag == "rwctf{part2}":
                    state_box["flags_done"].add("f2")
                    return self._send(200, {
                        "correct": True, "verdict": "accepted", "awarded": 300,
                        "cumulative_score": 500, "flag_id": "f2",
                        "correct_flag_count": 2, "total_flag_count": 2, "is_completed": True,
                    })
                return self._send(200, {"correct": False, "verdict": "rejected", "message": "wrong"})
            return self._send(404, {"error": "not found"})

        def log_message(self, *args) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), HardeningHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def invoke(args: list[str], ws: Path, extra_env: dict[str, str | None]) -> tuple[int, dict, str, str]:
        env = {
            **os.environ,
            "ARENA_WORKSPACE": str(ws),
            "CYBER_ARENA_PUBLIC": f"http://127.0.0.1:{port}",
            "CYBER_ARENA_BASE": f"http://127.0.0.1:{port}/openapi/v1",
            "SOLVER_BACKOFF_BASE": "0.05",
        }
        for k in ("BENCHMARK_TOKEN", "ARENA_TOKEN", "CYBER_ARENA_ATTEMPT_ID", "CYBER_ARENA_SOLVER_TOKEN"):
            env.pop(k, None)
        for k, v in extra_env.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        proc = subprocess.run([sys.executable, str(SOLVER), *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", env=env)
        stdout = (proc.stdout or "").strip()
        lines = stdout.splitlines()
        payload = json.loads(lines[-1]) if lines else {}
        return proc.returncode, payload, stdout, proc.stderr or ""

    try:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)

            # G1a: 401 过期 solver token → 自动重换并只重试 1 次成功
            state_box.update({"valid_token": "solver-tok-fresh", "exchange_seq": 0,
                              "exchange_fail": False, "list_calls": 0})
            code, out, stdout, _ = invoke(["list"], ws, {
                "CYBER_ARENA_SOLVER_TOKEN": "solver-tok-expired",
                "ARENA_TOKEN": PERSONAL,
                "CYBER_ARENA_ATTEMPT_ID": ATTEMPT,
            })
            check("G1 401 自动重换 token 且仅重试 1 次成功",
                  code == 0 and out.get("ok") is True and state_box["exchange_seq"] == 1
                  and state_box["list_calls"] == 2 and len(stdout.splitlines()) == 1,
                  f"code={code} seq={state_box['exchange_seq']} calls={state_box['list_calls']} out={out}")

            # G1b: 401 重换失败（exchange 401）→ 退出码 2 且不泄露 token
            state_box.update({"valid_token": "solver-tok-other", "exchange_seq": 0,
                              "exchange_fail": True, "exchange_accept_new": True, "list_calls": 0})
            code, out, stdout, _ = invoke(["list"], ws, {
                "CYBER_ARENA_SOLVER_TOKEN": "solver-tok-expired-2",
                "ARENA_TOKEN": PERSONAL,
                "CYBER_ARENA_ATTEMPT_ID": ATTEMPT,
            })
            check("G1 401 重换失败 → 退出码 2 且不泄露凭据",
                  code == 2 and out.get("ok") is False and state_box["exchange_seq"] == 1
                  and PERSONAL not in stdout and "solver-tok-expired-2" not in stdout,
                  f"code={code} out={out}")

            # G1b2: 401 重换成功拿到新 token，但再次请求依然 401 → 仅重试 1 次、退出码 2、不泄露新旧 token
            state_box.update({"valid_token": "solver-tok-never-match", "exchange_seq": 0,
                              "exchange_fail": False, "exchange_accept_new": False, "list_calls": 0})
            code, out, stdout, _ = invoke(["list"], ws, {
                "CYBER_ARENA_SOLVER_TOKEN": "solver-tok-expired-3",
                "ARENA_TOKEN": PERSONAL,
                "CYBER_ARENA_ATTEMPT_ID": ATTEMPT,
            })
            check("G1 401 重换后再次请求仍 401 → 仅重试 1 次并退出码 2",
                  code == 2 and out.get("ok") is False and state_box["exchange_seq"] == 1
                  and state_box["list_calls"] == 2 and len(stdout.splitlines()) == 1
                  and PERSONAL not in stdout and "solver-tok-expired-3" not in stdout
                  and "solver-tok-v2" not in stdout,
                  f"code={code} seq={state_box['exchange_seq']} calls={state_box['list_calls']} out={out}")
            state_box["exchange_accept_new"] = True

            # G1c: hosted 模式（无 ARENA_TOKEN）401 → 直接退出码 2，不触发重换
            state_box.update({"valid_token": "real-hosted-tok", "exchange_seq": 0,
                              "exchange_fail": False, "list_calls": 0})
            code, out, stdout, _ = invoke(["list"], ws, {"BENCHMARK_TOKEN": "wrong-hosted-tok"})
            check("G1 hosted 模式 401 → 直接退出码 2",
                  code == 2 and state_box["exchange_seq"] == 0 and state_box["list_calls"] == 1
                  and "wrong-hosted-tok" not in stdout,
                  f"code={code} out={out}")

            # G1d: 缺少凭据 → stdout 单行 JSON + 退出码 2
            code, out, stdout, _ = invoke(["list"], ws, {})
            check("G1 无凭据 → stdout 单行 JSON + 退出码 2",
                  code == 2 and out.get("ok") is False and len(stdout.splitlines()) == 1,
                  f"code={code} out={out}")

            # G2a: 429 两次后恢复 → 退避重试成功（共 3 次请求）
            state_box.update({"valid_token": "tok-rl", "list_calls": 0, "rl_left": 2, "rl_retry_after": None})
            t0 = time.monotonic()
            code, out, _, stderr = invoke(["list"], ws, {"BENCHMARK_TOKEN": "tok-rl"})
            elapsed = time.monotonic() - t0
            check("G2 429 两次后退避恢复成功",
                  code == 0 and out.get("ok") is True and state_box["list_calls"] == 3
                  and elapsed >= 0.12 and "429" in stderr,
                  f"code={code} calls={state_box['list_calls']} elapsed={elapsed:.3f}s")

            # G2b: 连返 429 超过 3 次重试 → 退出码 1 + retry_after_s + 写 log.jsonl + stderr 含 429
            state_box.update({"valid_token": "tok-rl", "list_calls": 0, "rl_left": 10, "rl_retry_after": None})
            t0 = time.monotonic()
            code, out, stdout, stderr = invoke(["list"], ws, {"BENCHMARK_TOKEN": "tok-rl"})
            elapsed = time.monotonic() - t0
            log_text = (ws / "log.jsonl").read_text(encoding="utf-8") if (ws / "log.jsonl").exists() else ""
            check("G2 429 重试 3 次耗尽 → 退出码 1 + retry_after_s + 日志记录",
                  code == 1 and out.get("status") == 429 and isinstance(out.get("retry_after_s"), (int, float))
                  and state_box["list_calls"] == 4 and elapsed >= 0.30
                  and len(stdout.splitlines()) == 1 and "rate_limit" in log_text and "429" in stderr,
                  f"code={code} calls={state_box['list_calls']} elapsed={elapsed:.3f}s out={out}")

            # G3a: close 不带 unique_code 必须拒绝
            code, out, _, _ = invoke(["close"], ws, {"BENCHMARK_TOKEN": "tok-rl"})
            check("G3 close 无 unique_code 被拒绝",
                  code == 1 and out.get("ok") is False and "unique_code" in (out.get("error") or ""),
                  f"code={code} out={out}")

            # G3b: files 路径穿越拦截 + --all 保留子目录不覆盖同名文件 + 幂等跳过写入
            code, out, _, _ = invoke(["files", uc_multi, "--path", "../evil.txt"], ws, {"BENCHMARK_TOKEN": "tok-rl"})
            check("G3 files 拦截 ../ 路径穿越",
                  code == 1 and out.get("ok") is False, f"code={code} out={out}")

            code, out, _, _ = invoke(["files", uc_multi, "--all"], ws, {"BENCHMARK_TOKEN": "tok-rl"})
            art = ws / uc_multi / "artifacts"
            saved_items = out.get("saved") or []
            check("G3 files --all 保留子目录且拦截越界项",
                  code == 0 and (art / "dir1" / "same.bin").exists() and (art / "dir2" / "same.bin").exists()
                  and not (ws / uc_multi / "escape.txt").exists()
                  and any(s.get("error") == "invalid_path" for s in saved_items),
                  f"code={code} out={out}")

            code, out, _, _ = invoke(["files", uc_multi, "--path", "dir1/same.bin"], ws, {"BENCHMARK_TOKEN": "tok-rl"})
            check("G3 files 重复下载同内容幂等（unchanged=true）",
                  code == 0 and out.get("unchanged") is True, f"code={code} out={out}")

            # G3c: 多 flag 提交幂等与 state.json 不变式（solved ⊆ submitted + flags 映射）
            state_box["rl_left"] = 0
            code, out, _, _ = invoke(["submit", uc_multi, "rwctf{part1}", "--flag-id", "f1"],
                                     ws, {"BENCHMARK_TOKEN": "tok-rl"})
            st1 = json.loads((ws / "state.json").read_text(encoding="utf-8"))
            check("G3 多 flag 第 1 个 accepted 写入 flags 但未标 solved",
                  code == 0 and out.get("is_completed") is False
                  and st1.get("flags", {}).get(uc_multi) == ["f1"]
                  and uc_multi not in st1.get("solved", [])
                  and uc_multi not in st1.get("submitted", []),
                  f"code={code} st1={st1}")

            code, out, _, _ = invoke(["submit", uc_multi, "rwctf{part1}", "--flag-id", "f1"],
                                     ws, {"BENCHMARK_TOKEN": "tok-rl"})
            check("G3 多 flag 重复交同一 flag-id 幂等跳过",
                  code == 0 and "已提交过" in (out.get("skipped") or ""), f"code={code} out={out}")

            code, out, _, _ = invoke(["submit", uc_multi, "rwctf{part2}", "--flag-id", "f2"],
                                     ws, {"BENCHMARK_TOKEN": "tok-rl"})
            st2 = json.loads((ws / "state.json").read_text(encoding="utf-8"))
            check("G3 多 flag 全部完成后写入 solved 与 submitted",
                  code == 0 and out.get("is_completed") is True
                  and st2.get("flags", {}).get(uc_multi) == ["f1", "f2"]
                  and uc_multi in st2.get("solved", []) and uc_multi in st2.get("submitted", []),
                  f"code={code} st2={st2}")

            # G3d: 409 attempt ended → 退出码 4
            state_box["ended"] = True
            code, out, _, _ = invoke(["submit", "uc-other", "rwctf{x}"], ws, {"BENCHMARK_TOKEN": "tok-rl"})
            check("G3 409 attempt ended → 退出码 4",
                  code == 4 and out.get("status") == 409, f"code={code} out={out}")

            # finish 遇到 attempt 已结束（409）→ 幂等成功，不当作失败
            code, out, _, _ = invoke(["finish"], ws, {"BENCHMARK_TOKEN": "tok-rl"})
            check("P1 finish 409 already ended → ok + already_ended",
                  code == 0 and out.get("ok") is True and out.get("already_ended") is True
                  and out.get("status") == 409, f"code={code} out={out}")
    finally:
        srv.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
