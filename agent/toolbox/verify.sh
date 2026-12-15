#!/usr/bin/env bash
# 只读检查：核对 toolbox 清单与镜像实际能力。不安装、不联网、不修改文件。
set -u

fail=0
have() { command -v "$1" >/dev/null 2>&1; }
say() { printf '%s\n' "$*"; }

say "== system =="
if [ -r /etc/os-release ]; then
  . /etc/os-release
  say "os: ${PRETTY_NAME:-unknown}"
else
  say "os: unknown"
fi
say "arch: $(uname -m)"
say "python: $(python3 -V 2>&1 || echo missing)"
say "node: $(node --version 2>&1 || echo missing)"
say "npm: $(npm --version 2>&1 || echo missing)"
say "pi: $(pi --version 2>&1 || pi -v 2>&1 || echo missing)"

say "== python packages =="
if have python3; then
  python3 -m pip show pwntools pycryptodome z3-solver requests 2>/dev/null | grep -E '^(Name|Version):' || say "pip show: no output"
  python3 - <<'PY'
mods = [("pwn", "pwntools"), ("Crypto", "pycryptodome"), ("z3", "z3-solver"), ("requests", "requests")]
for mod, name in mods:
    try:
        __import__(mod)
        print(f"import {mod}: ok ({name})")
    except Exception as exc:
        print(f"import {mod}: FAIL ({exc})")
PY
else
  say "python3 missing"
  fail=$((fail + 1))
fi

say "== versions.txt =="
VERSIONS=/opt/agent/toolbox/versions.txt
if [ -f "$VERSIONS" ]; then
  say "ok   $VERSIONS"
  for pkg in pwntools pycryptodome z3-solver requests capstone; do
    line=$(grep -iE "^${pkg//-/_}==|^${pkg}==" "$VERSIONS" 2>/dev/null | head -1 || true)
    if [ -n "$line" ]; then
      say "ok   $line"
    else
      say "MISSING $pkg in versions.txt"
      fail=$((fail + 1))
    fi
  done
else
  say "MISSING versions.txt（构建时应由 pip3 freeze 生成）"
  fail=$((fail + 1))
fi

say "== pwntools deps =="
if have python3; then
  python3 - <<'PY' || fail=$((fail + 1))
mods = [("capstone", "capstone"), ("elftools", "pyelftools"), ("ropgadget", "ropgadget"), ("unicorn", "unicorn")]
missing = []
for mod, name in mods:
    try:
        __import__(mod)
        print(f"import {mod}: ok ({name})")
    except Exception as exc:
        print(f"import {mod}: FAIL ({exc})")
        missing.append(mod)
raise SystemExit(1 if missing else 0)
PY
fi

say "== required tools =="
for t in curl wget jq file unzip xxd rg tmux git gdb as ld nm ar strip objcopy addr2line size strace ltrace patchelf nc socat dig host nslookup ip ss pgrep pkill free top python3 pip3 node npm pi ROPgadget gcc g++ cc make qemu-i386 qemu-x86_64 nmap sqlmap ffuf 7z sqlite3 openssl binwalk; do
  if have "$t"; then
    say "ok   $t"
  else
    say "MISS $t"
    fail=$((fail + 1))
  fi
done

say "== expected absent (inventory.md) =="
for t in ssh scp rsync r2 ghidra one_gadget seccomp-tools ropper masscan gobuster nuclei hydra john hashcat; do
  if have "$t"; then
    say "UNEXPECTED $t"
    fail=$((fail + 1))
  else
    say "ok   $t absent"
  fi
done

say "== smoke (execute once) =="
smoke() {
  desc="$1"; shift
  if timeout 20 "$@" >/dev/null 2>&1; then
    say "ok   $desc"
  else
    say "FAIL $desc"
    fail=$((fail + 1))
  fi
}
smoke "gcc --version" gcc --version
smoke "g++ --version" g++ --version
smoke "make --version" make --version
smoke "qemu-i386 --version" qemu-i386 --version
smoke "qemu-x86_64 --version" qemu-x86_64 --version
smoke "nmap --version" nmap --version
smoke "sqlmap --version" sqlmap --version
smoke "ffuf -V" ffuf -V
smoke "7z --help" 7z --help
smoke "sqlite3 --version" sqlite3 --version
smoke "openssl version" openssl version
smoke "binwalk --help" binwalk --help
smoke "python imports" python3 -c "import pwn, Crypto, z3, requests, capstone"

say "== summary =="
if [ "$fail" -eq 0 ]; then
  say "all checks passed"
else
  say "failures: $fail"
fi
exit "$fail"
