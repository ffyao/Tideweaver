"""工作区文件存储边界：原子写、跨进程互斥、简短脱敏事件（标准库）。"""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import subprocess

TERMINAL = {"killed", "timeout", "wrapped", "failed", "finished"}


@contextmanager
def lock(path, timeout=5):
    """内核释放文件锁，进程崩溃后不留下需要强删的逻辑锁。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        if not path.stat().st_size:
            f.write(b"\0")
            f.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("文件锁超时，操作未执行") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            if os.name == "nt":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


def read_json(path, default=None):
    """读取 JSON；文件缺失/损坏时尝试 .bak，仍失败返回 default（不抛异常）。"""
    path = Path(path)
    for candidate in (path, path.with_name(path.name + ".bak")):
        try:
            return json.loads(candidate.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError, ValueError, TypeError):
            continue
    return default


def all_challenges_solved(ws, state=None) -> bool:
    """state.solved 覆盖本轮题单全部 unique_code 时返回 True（用于提前收口）。"""
    ws = Path(ws)
    if state is None:
        state = read_json(ws / "state.json", {}) or {}
    if not isinstance(state, dict):
        return False
    solved = {str(x) for x in (state.get("solved") or []) if x is not None}
    if not solved:
        return False
    for name in ("challenges.json", "queue.sync.json", "queue.json"):
        data = read_json(ws / name, None)
        if not isinstance(data, list) or not data:
            continue
        ids = set()
        for item in data:
            if not isinstance(item, dict):
                continue
            uid = item.get("unique_code") or item.get("id")
            if uid:
                ids.add(str(uid))
        if ids:
            return ids <= solved
    return False


def _backup_valid_json(path: Path) -> None:
    """只备份当前仍是合法 JSON 的文件，避免用坏文件覆盖最后的 .bak。"""
    try:
        raw = path.read_bytes()
        json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeError, ValueError, TypeError):
        return
    bak = path.with_name(path.name + ".bak")
    tmp = path.with_name(path.name + ".bak.tmp")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, bak)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        newline="\n",
        dir=path.parent,
        suffix=".tmp",
        delete=False,
    ) as f:
        f.write(text)
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def write_json(path, value):
    path = Path(path)
    _backup_valid_json(path)
    write_text(
        path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    )


def append_json(path, value):
    path = Path(path)
    with lock(path.with_suffix(path.suffix + ".mutex")):
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")


def redact(text):
    text = re.sub(
        r"(?i)(?:bearer\s+\S+|(?:sk-|ghp_|arena_pat_|github_pat_)[\w-]+)",
        "[redacted]",
        str(text),
    )
    text = re.sub(r"(?i)(?:flag|rwctf)\{[^}]*\}", "[redacted]", text)
    text = re.sub(
        r"(?i)\b(?:token|key|password|secret|flag)\b\s*[:=]\s*\S+", "[redacted]", text
    )
    return text[:200]


def event(ws, module, worker, kind, state, summary):
    # 不收集 exception repr / 请求正文；调用方传固定错误说明。
    row = {
        "ts": time.time(),
        "act": "storage_error",
        "module": module,
        "worker": sha256(str(worker).encode()).hexdigest()[:10] if worker else "",
        "kind": kind,
        "state": state,
        "summary": redact(summary),
    }
    append_json(Path(ws) / "log.jsonl", row)


def _linux_proc_state(pid: int) -> str:
    """读取 /proc/<pid>/stat 的进程状态字母；读不到返回空串。"""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read()
        # comm 可能含空格/括号，从最后一个 ')' 之后取状态字段
        tail = data.rsplit(b")", 1)
        if len(tail) == 2:
            field = tail[1].strip().split(None, 1)
            if field:
                return field[0].decode("ascii", "ignore")[:1]
    except OSError:
        pass
    return ""


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.restype = ctypes.c_void_p
        api.GetExitCodeProcess.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        api.CloseHandle.argtypes = [ctypes.c_void_p]
        h = api.OpenProcess(0x1000, False, pid)
        if not h:
            return ctypes.get_last_error() == 5
        code = ctypes.c_ulong()
        ok = api.GetExitCodeProcess(h, ctypes.byref(code))
        api.CloseHandle(h)
        return not ok or code.value == 259
    if sys.platform.startswith("linux"):
        # 已退出但未被父进程回收的 zombie 仍能通过 kill(pid, 0)，但不算活着。
        if _linux_proc_state(pid) in ("Z", "X"):
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def stop_tree(pid: int) -> bool:
    """Stop one process group and confirm it is gone; never report a failed stop as done."""
    if not pid_alive(pid):
        return True
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=3,
            )
        else:
            import signal

            os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (OSError, subprocess.TimeoutExpired):
        pass
    until = time.monotonic() + 0.75
    while time.monotonic() < until:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    if os.name != "nt":
        try:
            import signal

            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            pass
    until = time.monotonic() + 0.5
    while time.monotonic() < until:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)
