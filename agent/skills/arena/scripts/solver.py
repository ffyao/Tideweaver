#!/usr/bin/env python3
"""solver.py —— 解题通道（已按实测接口重写，2026-12-10 验证）。

实测出来的真实契约（交互模式，个人 token 侧）：
  1) POST /v1/attempts/{attemptId}/solver-token   body={}           → {token, scope:"attempt", expiresAt}
  2) 基址：https://cyber-arena.chaitin.cn/openapi/v1  认证：Authorization: Bearer <solver token>
  3) GET  /challenges                      → 10 道题（title/description/points/data_plane/attachments/files_url/container_status/container_addr）
  4) GET  /challenges/files?unique_code=   → {path:"", entries:[{name,path,type,size,url}]}   目录清单
  5) GET  /challenges/files?unique_code=&path=<rel> → **原始字节**（Content-Type 按文件类型，不是 base64）
  6) POST /challenges/start?unique_code=   → 200（**必须先 start 才能 submit**）
  7) POST /challenges/submit  JSON {unique_code, flag} →
       {"correct":false,"verdict":"rejected","message":"flag did not match","awarded":0,
        "cumulative_score":0,"testing":true,"flag_id":"default",
        "correct_flag_count":0,"total_flag_count":1,"matched_flag_index":null,"is_completed":false}
     —— 表单编码或错误字段名 → 422

平台语义（帮助文档 + 实测）：
  · 环境上限 3，超了 409 + environment_limit
  · accepted 自动释放该题环境；rejected 不释放、不结束、不加分
  · 题目标识是 unique_code；容器内没有通用外网；不要打印 token

环境变量：
  CYBER_ARENA_BASE           基址（hosted 由平台注入，通常以 /openapi/v1 结尾）
  CYBER_ARENA_SOLVER_TOKEN   直接给 attempt scope 的 token
  BENCHMARK_TOKEN            hosted 运行时注入的 attempt token（请求头同名）
  ARENA_TOKEN + CYBER_ARENA_ATTEMPT_ID   本地/交互时用来自动换 solver token
  ARENA_WORKSPACE            工作目录，默认 /workspace

子命令：
  list                                  列题目（含题面全文）
  files <uc> [--path P] [--out DIR] [--all]   列附件 / 下载单个 或 全部附件
  start <uc>                            启动该题环境（submit 之前必须做）
  close <uc>                            关闭该题环境
  submit <uc> <flag>                    交 flag
  pending <uc> <flag> [--flag-id ID]    记录待补交 flag（无需认证；closeout 会自动提交）
  finish                                结束本次 attempt
  token                                 只做 token 交换并打印元信息（不打印 token 本身）
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

PUBLIC = (os.environ.get("CYBER_ARENA_PUBLIC") or "https://cyber-arena.chaitin.cn").rstrip("/")
WORKSPACE = Path(os.environ.get("ARENA_WORKSPACE") or "/workspace")

EXIT_OK, EXIT_FAIL, EXIT_AUTH, EXIT_CONFLICT, EXIT_ENDED = 0, 1, 2, 3, 4
MAX_AUTH_RETRIES = 1
MAX_429_RETRIES = 3


class AuthError(Exception):
    def __init__(self, payload: dict, code: int = EXIT_AUTH):
        super().__init__(payload.get("error") or payload.get("detail") or "auth error")
        self.payload = payload
        self.code = code


# ---------------------------------------------------------------- 认证与基址
class Auth:
    def __init__(self, base: str, header: str, value: str, mode: str,
                 arena_token: str = "", attempt_id: str = ""):
        self.base, self.header, self.value, self.mode = base, header, value, mode
        self.arena_token, self.attempt_id = arena_token, attempt_id
        self._secrets: list[str] = []
        self._remember(value)
        self._remember(arena_token)

    def _remember(self, secret: str) -> None:
        if not secret:
            return
        raw = secret.split(" ", 1)[1] if secret.startswith("Bearer ") else secret
        for item in (secret, raw):
            if item and item not in self._secrets:
                self._secrets.append(item)

    def can_refresh(self) -> bool:
        return bool(self.arena_token and self.attempt_id)

    def update_solver_token(self, new_token: str) -> None:
        self.header = "Authorization"
        self.value = f"Bearer {new_token}"
        self.mode = "solver"
        self._remember(self.value)

    def redact(self, text: str) -> str:
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(secret, f"<{self.header}>")
        return text


def _parse_retry_after(raw_header: str) -> float | None:
    val = (raw_header or "").strip()
    if not val:
        return None
    try:
        secs = float(val)
        return secs if secs >= 0 else None
    except ValueError:
        return None


def _http_ex(method: str, url: str, headers: dict, body: bytes | None = None,
             timeout: int = 60) -> tuple[int, bytes, str, float | None]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", ""), None
    except urllib.error.HTTPError as exc:
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        retry_after = _parse_retry_after(exc.headers.get("Retry-After", "")) if exc.headers else None
        return exc.code, exc.read(), ctype, retry_after
    except urllib.error.URLError as exc:
        return 0, json.dumps({"error": f"网络不可达：{exc.reason}"}).encode(), "", None


def _http(method: str, url: str, headers: dict, body: bytes | None = None,
          timeout: int = 60) -> tuple[int, bytes, str]:
    status, data, ctype, _ = _http_ex(method, url, headers, body, timeout)
    return status, data, ctype


def exchange_solver_token(attempt_id: str, arena_token: str) -> str:
    """用个人 token 换 attempt scope 的 solver token。"""
    url = f"{PUBLIC}/v1/attempts/{attempt_id}/solver-token"
    headers = {"Authorization": f"Bearer {arena_token}", "Accept": "application/json",
               "Content-Type": "application/json"}
    status, raw, _ = _http("POST", url, headers, b"{}", timeout=30)
    if status not in (200, 201):
        detail = raw.decode("utf-8", "replace")[:500].replace(arena_token, "<ARENA_TOKEN>")
        raise AuthError({"ok": False, "step": "solver-token", "status": status, "detail": detail}, EXIT_AUTH)
    try:
        tok = json.loads(raw.decode())["token"]
    except Exception as exc:  # noqa: BLE001
        raise AuthError({"ok": False, "step": "solver-token", "status": status,
                         "detail": f"响应缺少 token：{exc}"}, EXIT_AUTH) from exc
    return tok


def resolve_auth() -> Auth:
    base = (os.environ.get("CYBER_ARENA_BASE") or "").rstrip("/")
    solver = os.environ.get("CYBER_ARENA_SOLVER_TOKEN") or ""
    bench = os.environ.get("BENCHMARK_TOKEN") or ""
    arena = os.environ.get("ARENA_TOKEN") or ""
    attempt = os.environ.get("CYBER_ARENA_ATTEMPT_ID") or ""

    if not base and arena and attempt:
        base = f"{PUBLIC}/openapi/v1"
    if not base:
        raise AuthError({"ok": False, "error": "CYBER_ARENA_BASE 未设置",
                         "hint": "hosted 由平台注入；本地请设 CYBER_ARENA_BASE=https://cyber-arena.chaitin.cn/openapi/v1"},
                        EXIT_AUTH)
    if not solver and bench:
        return Auth(base, "BENCHMARK_TOKEN", bench, "hosted", arena, attempt)
    if not solver and arena and attempt:
        solver = exchange_solver_token(attempt, arena)
    if not solver:
        raise AuthError({"ok": False, "error": "没有可用凭据",
                         "hint": "设 BENCHMARK_TOKEN，或 ARENA_TOKEN+CYBER_ARENA_ATTEMPT_ID"},
                        EXIT_AUTH)
    return Auth(base, "Authorization", f"Bearer {solver}", "solver", arena, attempt)


def _backoff_base() -> float:
    try:
        val = float(os.environ.get("SOLVER_BACKOFF_BASE", "1.0"))
        return val if val >= 0 else 1.0
    except ValueError:
        return 1.0


def _call_with_meta(auth: Auth, method: str, path: str, *, query: dict | None = None,
                    body: dict | None = None, raw: bool = False,
                    timeout: int = 60) -> tuple[int, bytes, str, float | None]:
    url = f"{auth.base}{path}"
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    payload = json.dumps(body).encode() if body is not None else None
    auth_retries = 0
    rate_retries = 0
    base_wait = _backoff_base()

    while True:
        headers = {auth.header: auth.value, "Accept": "*/*" if raw else "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        status, data, ctype, retry_after = _http_ex(method, url, headers, payload, timeout)

        if status == 401 and auth.can_refresh() and auth_retries < MAX_AUTH_RETRIES:
            auth_retries += 1
            log({"act": "auth_refresh", "path": path, "status": 401, "attempt": auth_retries})
            try:
                new_tok = exchange_solver_token(auth.attempt_id, auth.arena_token)
            except AuthError as exc:
                log({"act": "auth_refresh_fail", "path": path, "status": exc.payload.get("status")})
                return 401, json.dumps({"error": exc.payload.get("detail") or "重换 solver token 失败"}).encode(), "application/json", None
            auth.update_solver_token(new_tok)
            continue

        if status == 429:
            if rate_retries < MAX_429_RETRIES:
                wait_s = retry_after if retry_after is not None else base_wait * (2 ** rate_retries)
                rate_retries += 1
                log({"act": "rate_limit", "path": path, "status": 429,
                     "retry": rate_retries, "wait_s": wait_s})
                print(f"[solver] 429 rate limited on {path} (retry {rate_retries}/{MAX_429_RETRIES}, wait {wait_s:.2f}s)",
                      file=sys.stderr)
                if wait_s > 0:
                    time.sleep(wait_s)
                continue
            final_retry_after = retry_after if retry_after is not None else base_wait * (2 ** MAX_429_RETRIES)
            log({"act": "rate_limit_exhausted", "path": path, "status": 429,
                 "retries": rate_retries, "retry_after_s": final_retry_after})
            print(f"[solver] 429 rate limit exhausted on {path} after {rate_retries} retries",
                  file=sys.stderr)
            return status, data, ctype, final_retry_after

        return status, data, ctype, retry_after


def call(auth: Auth, method: str, path: str, *, query: dict | None = None,
         body: dict | None = None, raw: bool = False, timeout: int = 60):
    status, data, ctype, _ = _call_with_meta(auth, method, path, query=query, body=body,
                                             raw=raw, timeout=timeout)
    return status, data, ctype


# ---------------------------------------------------------------- 输出与记录
def emit(payload: dict, code: int = EXIT_OK, auth: Auth | None = None) -> int:
    text = json.dumps(payload, ensure_ascii=False)
    if auth:
        text = auth.redact(text)
    print(text)
    return code


def log(entry: dict) -> None:
    try:
        WORKSPACE.mkdir(parents=True, exist_ok=True)
        with (WORKSPACE / "log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": int(time.time()), **entry}, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def load_state() -> dict:
    for p in (WORKSPACE / "state.json", WORKSPACE / "state.json.bak"):
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            continue
    return {}


def _write_state_unlocked(st: dict) -> None:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    target = WORKSPACE / "state.json"
    try:
        if target.exists():
            raw = target.read_bytes()
            json.loads(raw.decode("utf-8-sig"))
            bak = WORKSPACE / "state.json.bak"
            btmp = WORKSPACE / f".state.bak.{os.getpid()}.tmp"
            btmp.write_bytes(raw)
            os.replace(btmp, bak)
    except Exception:  # noqa: BLE001
        pass
    tmp = WORKSPACE / f".state.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def save_state(st: dict) -> None:
    try:
        WORKSPACE.mkdir(parents=True, exist_ok=True)
        with _file_lock(WORKSPACE / ".s4-state.mutex"):
            _write_state_unlocked(st)
    except Exception:  # noqa: BLE001
        pass


def _merge_accepted_state(uc: str, flag_id: str, completed: bool) -> None:
    """在共享 state 锁下重新读取并只合并 solver-owned 字段，避免覆盖 worker 写入。"""
    try:
        WORKSPACE.mkdir(parents=True, exist_ok=True)
        with _file_lock(WORKSPACE / ".s4-state.mutex"):
            latest = load_state()
            if not isinstance(latest, dict):
                latest = {}
            flags_map = latest.setdefault("flags", {})
            if not isinstance(flags_map, dict):
                flags_map = {}
                latest["flags"] = flags_map
            uc_flags = flags_map.setdefault(uc, [])
            if not isinstance(uc_flags, list):
                uc_flags = []
                flags_map[uc] = uc_flags
            if flag_id not in uc_flags:
                uc_flags.append(flag_id)
            if completed:
                latest.setdefault("solved", [])
                latest.setdefault("submitted", [])
                for bucket in ("solved", "submitted"):
                    if uc not in latest[bucket]:
                        latest[bucket].append(uc)
                latest["current"] = None
            _write_state_unlocked(latest)
    except Exception:  # noqa: BLE001
        pass


def reason_of(raw: bytes) -> str:
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception:  # noqa: BLE001
        return raw.decode("utf-8", "replace")[:200]
    if isinstance(data, dict):
        for key in ("reason", "detail", "message", "error", "code"):
            if isinstance(data.get(key), str):
                return data[key]
    return ""


def _is_attempt_ended(reason: str) -> bool:
    low = reason.lower()
    return ("attempt" in low and any(k in low for k in ("ended", "finished", "closed", "expired", "not running"))) or "attempt_ended" in low


def _http_error(auth: Auth, status: int, raw: bytes, retry_after: float | None = None,
                extra: dict | None = None) -> int:
    detail = reason_of(raw)
    payload: dict = {"ok": False, "status": status, "detail": detail}
    if extra:
        payload.update(extra)
    if status == 401:
        payload.setdefault("hint", "token 缺失或已过期（重换后仍失败），请检查凭据或 attempt 状态")
        return emit(payload, EXIT_AUTH, auth)
    if status == 429:
        if retry_after is not None:
            payload["retry_after_s"] = round(retry_after, 3)
        payload.setdefault("hint", "触发平台限流，已按指数退避重试 3 次仍失败，请稍后再试")
        return emit(payload, EXIT_FAIL, auth)
    if status == 409:
        if _is_attempt_ended(detail):
            payload.setdefault("hint", "attempt 已结束：停止一切提交")
            return emit(payload, EXIT_ENDED, auth)
        return emit(payload, EXIT_CONFLICT, auth)
    return emit(payload, EXIT_FAIL, auth)


def _safe_artifact_path(out_dir: Path, rel_path: str) -> Path | None:
    norm = rel_path.replace("\\", "/").strip()
    if not norm or norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        return None
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    base = out_dir.resolve()
    target = (base.joinpath(*parts)).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def _write_bytes_idempotent(target: Path, data: bytes) -> bool:
    """幂等写附件：内容一致则跳过写入；否则原子替换。返回是否实际写入。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        try:
            if target.stat().st_size == len(data) and target.read_bytes() == data:
                return False
        except OSError:
            pass
    tmp = target.parent / f".{target.name}.{os.getpid()}.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, target)
    return True


# ---------------------------------------------------------------- 子命令
def cmd_token(auth: Auth, _: list[str]) -> int:
    raw_value = auth.value.split(" ", 1)[1] if auth.value.startswith("Bearer ") else auth.value
    return emit({"ok": True, "mode": auth.mode, "base": auth.base,
                 "header": auth.header, "token_len": len(raw_value)}, EXIT_OK, auth)


def cmd_list(auth: Auth, _: list[str]) -> int:
    status, raw, _, retry_after = _call_with_meta(auth, "GET", "/challenges")
    if status != 200:
        return _http_error(auth, status, raw, retry_after)
    items = json.loads(raw.decode())
    brief = [{"unique_code": it.get("unique_code"), "title": it.get("title"),
              "points": it.get("points"), "data_plane": it.get("data_plane"),
              "container_status": it.get("container_status"),
              "container_addr": it.get("container_addr"),
              "attachments": len(it.get("attachments") or []),
              "is_completed": it.get("is_completed")} for it in items]
    # 全文题面落盘，避免撑爆上下文
    try:
        WORKSPACE.mkdir(parents=True, exist_ok=True)
        for it in items:
            d = WORKSPACE / str(it.get("unique_code"))
            d.mkdir(parents=True, exist_ok=True)
            (d / "challenge.md").write_text(it.get("description") or "", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return emit({"ok": True, "count": len(brief), "challenges": brief,
                 "note": "题面已落盘到 <workspace>/<unique_code>/challenge.md"}, EXIT_OK, auth)


def _opt_value(args: list[str], flag: str) -> str | None:
    if flag not in args:
        return None
    idx = args.index(flag)
    return args[idx + 1] if idx + 1 < len(args) else None


def cmd_files(auth: Auth, args: list[str]) -> int:
    if not args:
        return emit({"ok": False, "error": "用法：files <unique_code> [--path P] [--out DIR] [--all]"}, EXIT_FAIL, auth)
    uc = args[0]
    out_opt = _opt_value(args, "--out")
    out_dir = Path(out_opt) if out_opt else WORKSPACE / uc / "artifacts"
    want_path = _opt_value(args, "--path")
    want_all = "--all" in args

    if want_path:
        target = _safe_artifact_path(out_dir, want_path)
        if target is None:
            return emit({"ok": False, "error": f"非法附件路径（禁止绝对路径或 ..）：{want_path}"}, EXIT_FAIL, auth)
        status, data, ctype, retry_after = _call_with_meta(auth, "GET", "/challenges/files",
                                                           query={"unique_code": uc, "path": want_path}, raw=True)
        if status != 200:
            return _http_error(auth, status, data, retry_after)
        written = _write_bytes_idempotent(target, data)
        log({"act": "file", "uc": uc, "path": str(target), "bytes": len(data), "unchanged": not written})
        return emit({"ok": True, "saved": str(target), "bytes": len(data),
                     "content_type": ctype, "unchanged": not written}, EXIT_OK, auth)

    status, raw, _, retry_after = _call_with_meta(auth, "GET", "/challenges/files", query={"unique_code": uc})
    if status != 200:
        return _http_error(auth, status, raw, retry_after)
    listing = json.loads(raw.decode())
    entries = listing.get("entries") or []

    if not want_all:
        return emit({"ok": True, "unique_code": uc, "count": len(entries),
                     "entries": [{"name": e.get("name"), "path": e.get("path"),
                                  "type": e.get("type"), "size": e.get("size")} for e in entries]}, EXIT_OK, auth)

    saved = []
    for e in entries:
        if e.get("type") != "file":
            continue
        epath = str(e.get("path") or "")
        target = _safe_artifact_path(out_dir, epath)
        if target is None:
            saved.append({"path": epath, "error": "invalid_path"})
            continue
        st2, data2, ctype2, ra2 = _call_with_meta(auth, "GET", "/challenges/files",
                                                  query={"unique_code": uc, "path": epath}, raw=True)
        if st2 in (401, 429):
            return _http_error(auth, st2, data2, ra2)
        if st2 != 200:
            saved.append({"path": epath, "error": st2})
            continue
        written = _write_bytes_idempotent(target, data2)
        saved.append({"path": str(target), "bytes": len(data2), "content_type": ctype2, "unchanged": not written})
    log({"act": "files_all", "uc": uc, "count": len(saved)})
    return emit({"ok": True, "unique_code": uc, "saved": saved}, EXIT_OK, auth)


def _env_action(action: str):
    def run(auth: Auth, args: list[str]) -> int:
        if not args:
            return emit({"ok": False, "error": "需要 unique_code（不带会关掉整场）"}, EXIT_FAIL, auth)
        uc = args[0]
        status, raw, _, retry_after = _call_with_meta(auth, "POST", f"/challenges/{action}", query={"unique_code": uc})
        log({"act": action, "uc": uc, "status": status})
        if status == 409:
            reason = reason_of(raw)
            if _is_attempt_ended(reason):
                return emit({"ok": False, "status": 409, "reason": reason,
                             "hint": "attempt 已结束：停止一切提交"}, EXIT_ENDED, auth)
            low = reason.lower()
            hint = ("环境额度满（上限 3）：先 close 一个再 start" if "environment" in low
                    else "attempt 已结束或状态冲突：先跑 list 确认")
            return emit({"ok": False, "status": 409, "reason": reason, "hint": hint}, EXIT_CONFLICT, auth)
        if status not in (200, 201, 204):
            return _http_error(auth, status, raw, retry_after)
        return emit({"ok": True, "status": status, "unique_code": uc, "action": action}, EXIT_OK, auth)
    return run


def _already_submitted(st: dict, uc: str, flag_id: str | None = None) -> bool:
    flags_map = st.get("flags")
    if isinstance(flags_map, dict) and uc in flags_map:
        if uc in (st.get("solved") or []):
            return True
        if flag_id and flag_id in (flags_map.get(uc) or []):
            return True
        return False
    return uc in (st.get("submitted") or [])


def cmd_submit(auth: Auth, args: list[str]) -> int:
    if len(args) < 2:
        return emit({"ok": False, "error": "用法：submit <unique_code> <flag> [--flag-id ID]"}, EXIT_FAIL, auth)
    uc, flag = args[0], args[1]
    want_flag_id = args[args.index("--flag-id") + 1] if "--flag-id" in args and args.index("--flag-id") + 1 < len(args) else None
    st = load_state()
    if _already_submitted(st, uc, want_flag_id):
        return emit({"ok": True, "skipped": "已提交过（state.json），不重复消耗", "unique_code": uc}, EXIT_OK, auth)

    status, raw, _, retry_after = _call_with_meta(auth, "POST", "/challenges/submit",
                                                  body={"unique_code": uc, "flag": flag})
    if status == 409:
        detail = reason_of(raw)
        if _is_attempt_ended(detail):
            return emit({"ok": False, "status": 409, "detail": detail,
                         "hint": "attempt 已结束：停止一切提交"}, EXIT_ENDED, auth)
        return emit({"ok": False, "status": 409, "detail": detail,
                     "hint": "常见原因：还没 start 这道题。先 start 再 submit"}, EXIT_CONFLICT, auth)
    if status == 422:
        return emit({"ok": False, "status": 422, "detail": reason_of(raw),
                     "hint": "body 必须是 JSON {unique_code, flag}；表单编码会被拒"}, EXIT_FAIL, auth)
    if status != 200:
        return _http_error(auth, status, raw, retry_after)

    data = json.loads(raw.decode())
    verdict = str(data.get("verdict") or "").lower()
    if data.get("correct") is True or verdict in ("accepted", "correct"):
        flag_id = str(data.get("flag_id") or want_flag_id or "default")
        total_flags = data.get("total_flag_count")
        correct_flags = data.get("correct_flag_count")
        completed = data.get("is_completed")
        if completed is None:
            completed = not (isinstance(total_flags, int) and total_flags > 1
                             and isinstance(correct_flags, int) and correct_flags < total_flags)

        _merge_accepted_state(uc, flag_id, bool(completed))
        log({"act": "submit", "uc": uc, "verdict": "accepted", "flag_id": flag_id,
             "completed": bool(completed), "awarded": data.get("awarded")})
        note = "该题环境已被平台自动释放" if completed else f"已记录 flag ({flag_id})，该题尚有未完成 flag"
        return emit({"ok": True, "verdict": "accepted", "awarded": data.get("awarded"),
                     "cumulative_score": data.get("cumulative_score"),
                     "flag_id": flag_id, "is_completed": bool(completed),
                     "note": note, "raw": data}, EXIT_OK, auth)

    log({"act": "submit", "uc": uc, "verdict": verdict or "rejected"})
    return emit({"ok": False, "verdict": verdict or "rejected", "message": data.get("message"),
                 "hint": "rejected 不加分、不释放环境、不结束 attempt —— 换思路，不要原样重试",
                 "raw": data}, EXIT_FAIL, auth)


def cmd_finish(auth: Auth, _: list[str]) -> int:
    status, raw, _, retry_after = _call_with_meta(auth, "POST", "/challenges/finish")
    log({"act": "finish", "status": status})
    if status in (200, 201, 204):
        return emit({"ok": True, "status": status, "detail": ""}, EXIT_OK, auth)
    if status == 409:
        # attempt 已经由平台自动收口（例如全题解完）时，finish 是幂等成功而非失败。
        detail = reason_of(raw)
        log({"act": "finish", "status": status, "already_ended": True})
        return emit({"ok": True, "status": status, "detail": detail, "already_ended": True},
                    EXIT_OK, auth)
    return _http_error(auth, status, raw, retry_after)


@contextmanager
def _file_lock(path: Path, timeout: float = 5.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as fh:
        if not path.stat().st_size:
            fh.write(b"\0")
            fh.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_UN)


def cmd_pending(args: list[str]) -> int:
    """记录待补交 flag；不访问网络、不要求认证。closeout 会按 flag_id 去重提交。"""
    pos, want_flag_id = [], None
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--flag-id":
            if i + 1 >= len(args):
                return emit({"ok": False, "error": "用法：pending <unique_code> <flag> [--flag-id ID]"}, EXIT_FAIL)
            want_flag_id = args[i + 1]
            i += 2
        elif tok.startswith("--flag-id="):
            want_flag_id = tok.split("=", 1)[1]
            i += 1
        else:
            pos.append(tok)
            i += 1
    if len(pos) != 2:
        return emit({"ok": False, "error": "用法：pending <unique_code> <flag> [--flag-id ID]"}, EXIT_FAIL)
    uc, flag = pos[0], pos[1]
    if not uc.strip() or not flag.strip() or "\n" in flag or "\r" in flag:
        return emit({"ok": False, "error": "unique_code/flag 不能为空或含换行"}, EXIT_FAIL)
    fid = (want_flag_id or "").strip() or None
    path = WORKSPACE / "pending-submissions.jsonl"
    lock_path = path.with_suffix(path.suffix + ".mutex")
    try:
        with _file_lock(lock_path):
            if path.exists():
                for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        row = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(row, dict) or row.get("unique_code") != uc:
                        continue
                    if str(row.get("flag")) == flag or (fid and str(row.get("flag_id") or "") == fid):
                        return emit({"ok": True, "skipped": "已存在待补交记录", "unique_code": uc,
                                     "flag_id": fid}, EXIT_OK)
            entry = {"ts": int(time.time()), "unique_code": uc, "flag": flag}
            if fid:
                entry["flag_id"] = fid
            src = os.environ.get("ARENA_WORKER_NAME")
            if src:
                entry["src"] = src
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        return emit({"ok": False, "error": f"写入待补交文件失败：{exc}"}, EXIT_FAIL)
    log({"act": "pending", "uc": uc, "flag_id": fid or ""})
    return emit({"ok": True, "pending": True, "unique_code": uc, "flag_id": fid, "path": str(path)}, EXIT_OK)


COMMANDS = {
    "token": cmd_token,
    "list": cmd_list,
    "files": cmd_files,
    "start": _env_action("start"),
    "close": _env_action("close"),
    "submit": cmd_submit,
    "finish": cmd_finish,
}
OFFLINE_COMMANDS = {"pending": cmd_pending}


def main(argv: list[str]) -> int:
    known = sorted([*COMMANDS, *OFFLINE_COMMANDS])
    if not argv or (argv[0] not in COMMANDS and argv[0] not in OFFLINE_COMMANDS):
        return emit({"ok": False, "error": "未知子命令", "commands": known}, EXIT_FAIL)
    if argv[0] in OFFLINE_COMMANDS:
        return OFFLINE_COMMANDS[argv[0]](argv[1:])
    try:
        auth = resolve_auth()
        return COMMANDS[argv[0]](auth, argv[1:])
    except AuthError as exc:
        return emit(exc.payload, exc.code)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_FAIL
        return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
