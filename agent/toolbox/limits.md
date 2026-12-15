# 硬限制（事实与可用替代）

| 限制 | 具体表现 | 可用替代 / 事实 |
|---|---|---|
| **无通用外网** | `curl https://pypi.org` 超时；只有题目 `container_addr` 与平台 API 可达 | 镜像内已装工具（见 `inventory.md`） |
| **无联网安装** | `pip install x` 无法访问源；`apt-get install` 无网络 | 运行期依赖已冻结，使用 `inventory.md` 已列库 |
| **无 web_search** | 平台禁用 | 信息源仅有题面、附件、黑板事实 |
| **无 MCP 解题通道** | 平台明确不提供；`/mcp` 只服务产品面 | 解题通道只有 `solver.py`（HTTP） |
| **无 pwndbg / gef** | `gdb` 是裸的 | `gdb -q -batch -ex ...` 可用 |
| **无 ssh / scp / rsync** | `ssh` → command not found | 文件传输走附件/平台，连接只用 HTTP 与 `solver.py` |
| **无重型逆向 GUI** | 无 `r2` / `ghidra` / `ida` | 可用 `objdump` / `readelf` / `gdb` / `capstone` / `binwalk` |
| **无 Ruby 逆向工具** | 无 `one_gadget` / `seccomp-tools` / `ropper` | 可用 `ROPgadget`（pwntools 自带） |
| **无常见扫描/爆破器** | 无 `masscan` / `gobuster` / `nuclei` / `hydra` / `john` / `hashcat` | Web 用 `curl` / `requests` / `ffuf`；端口用 `nmap` / `nc` / `socat` |
| **工作目录** | `/workspace`；`state.json` / `board/` / `notes/` 都在这 | 大文件路径：`<uc>/artifacts/` |
| **进程会被强杀** | 单题到点由外部 kill | 事实：未落盘内容会丢失 |

> **3GiB 口径**：平台上限是**上传的 tar.gz 包**，不是 `docker image inspect .Size`（未压缩）。用 `docker save <tag> | gzip -9 | wc -c` 或 `ops/build.sh` 判定。

## 平台语义（容易踩的）

| 现象 | 含义 |
|---|---|
| `409 environment_limit` | 同时最多 3 个题目环境；可用 `solver.py close <uc>` 释放一个 |
| `409 start the challenge before submitting` | **离线题也必须先 `start`** |
| `rejected` | 判定正常，不加分不释放 |
| `401` | token 缺失/过期；先确认 attempt 是否已结束 |
| `429` | 限流；solver.py 自动退避重试，耗尽后先等 |
| `accepted` + `is_completed=true` | 该题全部 flag 已交，平台自动释放环境 |
| `accepted` + `is_completed=false` | 只记录当前 flag；环境保留，继续找剩余 flag |
