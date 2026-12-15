# 工具清单（镜像 `tideweaver:v1`；版本以镜像内 `versions.txt` + `verify.sh` 为准）

> 只写"怎么调"和"本镜像的坑"；不写该拿它打什么。

## 语言运行时

| 工具 | 版本 | 调用 | 备注 |
|---|---|---|---|
| python3 | 3.11.2 | `python3 -X utf8` | 所有技能脚本都用它；`-X utf8` 防编码问题 |
| node | 22.24.0 | `node` | pi 的运行时要 ≥22.19 |
| npm | 10.9.9 | `npm` | **离线不可装包**，仅 `npm ls -g` 查已装 |
| pi | 1.6.1 | `pi -p "..."` | 模型入口；容器内已配好 key 时可直接调 |
| pip3 | 随 get-pip | `pip3 show pwntools` | 只能查已装；无外网，`pip3 install` 不可用 |
| python3 stdlib | 3.11.2 | `import socket, ctypes, base64, hashlib, itertools, json, subprocess` | 无需安装 |

## Python 库（已装，直接 import）

| 库 | 版本 | 最小示例 |
|---|---|---|
| pwntools | 4.15.1 | `from pwn import *; r=remote(host,port); r.sendline(b"x")` |
| pycryptodome | 4.7.0 | `from Crypto.Util.number import *; from Crypto.Cipher import AES` |
| z3-solver | 5.5.0.0 | `from z3 import *; s=Solver(); x=Int('x'); s.add(x>3); s.check()` |
| requests | 2.34.2 | `requests.get(url, timeout=10, verify=False)` |

> 无 `pycryptodomex`、无 `sympy`、无 `gmpy2`。大整数用 python 原生 `int`。

## pwntools CLI（已随 pwntools 安装）

| 命令 | 最小示例 | 用途 |
|---|---|---|
| pwn checksec | `pwn checksec ./bin` | 查 PIE/NX/Canary/RELRO |
| pwn cyclic | `pwn cyclic 200` | 生成/查找偏移 |
| pwn asm | `pwn asm -c amd64 'nop'` | 汇编 |
| pwn disasm | `pwn disasm -c amd64 '90'` | 反汇编 |
| pwn shellcraft | `pwn shellcraft -l` | 列 shellcode 模板 |
| ROPgadget | `ROPgadget --binary ./bin --only "pop\|ret"` | gadget 搜索 |

## pwntools 依赖库（已装，可 import）

| 库 | import | 用途 |
|---|---|---|
| capstone | `import capstone` | 反汇编 |
| pyelftools | `from elftools.elf.elffile import ELFFile` | ELF 解析 |
| ropgadget | `import ropgadget` | gadget（CLI 见上） |
| unicorn | `import unicorn` | 模拟执行 |

> capstone 固定 `<6`：bookworm 的 binwalk 依赖 5.x API；capstone 6 把 `CS_ARCH_ARM64` 改名，会把 binwalk 弄坏。

### 版本核对（唯一可信来源：镜像内 `versions.txt` + `verify.sh`）

> 镜像内实际 pip 版本固化在 `/opt/agent/toolbox/versions.txt`（构建时 `pip3 freeze` 生成）；本表是摘要，冲突时以该文件 + `verify.sh` 为准。

一键自查（镜像内）：`bash /opt/agent/toolbox/verify.sh`；宿主机用 `docker run --rm --entrypoint bash "${TAG:-tideweaver:v1}" /opt/agent/toolbox/verify.sh`（只读；缺失项或冒烟失败退出码非 0）。

```bash
python3 -m pip show pwntools pycryptodome z3-solver requests | rg '^(Name|Version):'
rg '^(pwntools|pycryptodome|z3-solver|requests|capstone)==' /opt/agent/toolbox/versions.txt
node --version && npm --version && (pi --version 2>/dev/null || pi -v)
gdb --version | head -1
```

> 本表为 2026-12-13 镜像实测摘要（构建 tag `tideweaver:v2`；发布 tag 以 `tideweaver:v1` 为准）；最终以镜像内 `versions.txt` + `verify.sh` 输出为准，冲突时回填本表。

## HTTP / 网络

| 工具 | 版本 | 最小示例 | 本镜像的坑 |
|---|---|---|---|
| curl | 7.88.1 | `curl -i --max-time 10 http://HOST/` | 容器内**无通用外网**，只能打题目地址 |
| wget | 1.21.3 | `wget -qO- http://HOST/` | 同上 |
| nc | openbsd | `nc -vz HOST PORT` | 默认无 `-e`；反弹 shell 需要 `-c` 或改用 socat |
| socat | 1.8 | `socat - TCP:HOST:PORT` | 更稳的连接/转发工具 |
| dig | bind9 | `dig +short HOST` | DNS 走容器内解析器 |
| host / nslookup | bind9 | `host HOST` / `nslookup HOST` | 与 dig 同属 dnsutils |
| ip | iproute2 | `ip -brief addr` | 查本机地址/路由 |
| ss | iproute2 | `ss -lntup` | 查监听端口/连接 |

> HTTPS 信任库由 `ca-certificates` 提供；curl/wget 可访问 https 题目地址。

## 二进制 / 逆向

| 工具 | 版本 | 最小示例 | 备注 |
|---|---|---|---|
| gdb | 13.1 | `gdb -q -batch -ex 'info files' -ex 'run' ./bin` | **无 pwndbg/gef**，纯 gdb；脚本化用 `-batch -ex` |
| readelf | binutils 2.40 | `readelf -hW ./bin; readelf -lW ./bin` | 查 PIE/NX/RELRO |
| objdump | 2.40 | `objdump -d -M intel ./bin \| head -100` | 反汇编 |
| strings | 2.40 | `strings -a ./bin \| rg -i 'flag\|http'` | — |
| patchelf | 0.14.3 | `patchelf --print-interpreter ./bin` | 改 interpreter/rpath |
| strace | 6.1 | `strace -f -e trace=network ./bin` | 观察系统调用 |
| ltrace | 0.7.3 | `ltrace -f ./bin` | 库调用（对静态链接程序无效） |
| as / ld | binutils 2.40 | `as --version`; `ld --version` | 汇编/链接；`pwn.asm()` 依赖 `as` |
| nm / objcopy / strip / addr2line | 2.40 | `nm -an ./bin`; `addr2line -e ./bin 0xADDR` | 符号、改二进制、定位崩溃 |

## 编译 / 运行

| 工具 | 版本 | 最小示例 | 备注 |
|---|---|---|---|
| gcc / g++ | 12.2.0 | `gcc -O2 -o a a.c` | 编译 C/C++ |
| make | 4.3 | `make -j2` | — |
| qemu-i386 / qemu-x86_64 | 7.2.22 | `qemu-i386 ./bin32` | 跑 32 位/跨架构 ELF |
| 32 位库 | libc6-i386 / lib32z1 / lib32stdc++6 | `qemu-i386 /bin/true` | 32 位动态链接依赖 |

## Web / 服务

| 工具 | 版本 | 最小示例 | 备注 |
|---|---|---|---|
| nmap | 7.93 | `nmap -sV -p- HOST` | 端口/服务识别 |
| sqlmap | 1.7.2 | `sqlmap -u URL --batch` | SQLi |
| ffuf | 2.1.0 | `ffuf -u URL/FUZZ -w wordlist.txt` | 镜像内无自带字典 |
| sqlite3 | 3.40.1 | `sqlite3 db.sqlite '.tables'` | — |
| openssl | 3.0.22 | `openssl s_client -connect HOST:443` | — |
| binwalk | 2.3.4 | `binwalk ./firmware.bin` | 依赖 capstone 5.x；pip 侧已钉 `<6` |

## 文本 / 文件

| 工具 | 版本 | 最小示例 |
|---|---|---|
| jq | 1.6 | `curl -s URL \| jq .` |
| rg | 13.0.0 | `rg -n 'flag\{' .` |
| file | 5.44 | `file ./sample` |
| unzip | 6.00 | `unzip -o a.zip -d out/` |
| xxd | vim-common | `xxd -l 64 ./bin` |
| 7z | 26.02（p7zip 16.02） | `7z x a.7z -oout/` |

## 进程 / 会话

| 工具 | 版本 | 最小示例 | 备注 |
|---|---|---|---|
| tmux | 3.3a | `tmux new -d -s work 'bash'` | 长任务放这里，别阻塞当前轮 |
| ps / procps | — | `ps aux \| rg python` | — |
| git | 2.39.5 | `git status` | 无远端，仅本地 |
| pgrep / pkill | procps | `pgrep -af python`; `pkill -f name` | — |
| free / top | procps | `free -h`; `top -b -n1 \| head` | — |

## 本仓库自带

| 路径 | 用途 |
|---|---|
| `/root/.agents/skills/arena/scripts/solver.py` | 平台解题通道（list/files/start/submit/close/finish） |
| `/root/.agents/skills/arena/scripts/tick.py` | 节拍器：剩余时间与 ADVICE |
| `/opt/agent/commander/worker.py` | 指挥官的手（worker 一般不需要直接调） |
