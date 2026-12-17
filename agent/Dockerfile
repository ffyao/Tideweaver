# 镜像模板 —— 契约说明用，不是唯一做法。
#
# 与平台 UI 的对应关系（见 docs/image-deploy.md）：
#   Command 填 /opt/agent/entrypoint.sh   → 替换 ENTRYPOINT，接管入口
#   Args 留空                             → 替换 CMD，我们用不到
#   环境变量映射                          → 把平台模型供应商字段接到 DEEPSEEK_API_KEY 等
#
# 2026-12-12 构建实测修掉的三处硬伤（都在 classic builder 下踩到）：
#   1. Node：pi@1.6.1 声明 engines.node >= 22.19.0，bookworm 自带 18.20.4 →
#      `pi` 启动即崩（node:module 没有 enableCompileCache）。这里装官方 Node 22 LTS。
#   2. pip：bookworm-slim 不带 pip3，原来 `pip3 ... 2>/dev/null || true` 静默失败 →
#      pwntools/pycryptodome/z3 全没装上。现在显式装 pip 并断言能 import。
#   3. guest-abi.json：原来用 heredoc（RUN cat <<'JSON'）在 classic builder 下写出 0 字节
#      → 平台会当 legacy guest。改成 printf + 写入后自检。

FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    HOME=/root \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    ARENA_WORKSPACE=/workspace \
    WINDOW_S=18000 \
    WRAPUP_S=1200 \
    MAX_WORKERS=4

# 运行期无外网：所有工具必须烧进镜像
# 构建期使用国内镜像源加速（apt / pip / npm / node / ffuf）
RUN sed -i 's|deb.debian.org|mirrors.aliyun.com|g; s|security.debian.org|mirrors.aliyun.com|g' \
      /etc/apt/sources.list /etc/apt/sources.list.d/*.sources 2>/dev/null || true \
    && apt-get update && apt-get install -y --no-install-recommends \
      python3 curl wget ca-certificates jq \
      git file unzip xxd ripgrep tmux procps \
      gdb binutils strace ltrace patchelf \
      netcat-openbsd socat dnsutils iproute2 \
      gcc g++ make libc6-dev \
      qemu-user libc6-i386 lib32z1 lib32stdc++6 \
      nmap sqlmap binwalk sqlite3 openssl p7zip-full \
    && rm -rf /var/lib/apt/lists/*

# ① Node 22 LTS：直接装官方包，不再装 Debian 的 nodejs/npm（会被覆盖且白占空间）
ARG NODE_VERSION=22.24.0
RUN curl -fsSL "https://npmmirror.com/mirrors/node/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.gz" \
      -o /tmp/node.tar.gz \
    && tar -xzf /tmp/node.tar.gz -C /usr/local --strip-components=1 \
    && rm -f /tmp/node.tar.gz \
    && node --version && npm --version \
    && node -e "const v=process.versions.node.split('.').map(Number); if(v[0]<22||(v[0]==22&&v[1]<19)) { console.error('node 版本不够 pi 用'); process.exit(1) }"

# ② pip（bookworm-slim 没有 pip3）
RUN curl -fsSL https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py \
    && python3 /tmp/get-pip.py --break-system-packages --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
    && rm -f /tmp/get-pip.py \
    && pip3 --version

# 常用 python 库（pwn/rev 高频）；按 2026-12-13 实测钉版本，避免重建漂移
# capstone<6：bookworm 的 binwalk 依赖 5.x API；capstone 6 把 CS_ARCH_ARM64 改名，会把 binwalk 弄坏
RUN pip3 install --no-cache-dir --break-system-packages --retries 5 --timeout 60 \
      -i https://pypi.tuna.tsinghua.edu.cn/simple \
      pwntools==4.15.1 pycryptodome==4.7.0 z3-solver==5.5.0.0 requests==2.34.2 'capstone<6'
RUN python3 -c "import pwn, Crypto, z3, requests; print('py libs ok')"

# 对齐比赛骨架版本（不要 latest）
RUN npm i -g @earendil-works/pi-coding-agent@1.6.1 --registry=https://registry.npmmirror.com \
    && npm i -g @chaitin-ai/agent-compose-runtime --registry=https://registry.npmmirror.com \
    && npm cache clean --force \
    && rm -rf /root/.npm
# 自检：pi 的入口第一行就 require('node:module').enableCompileCache（Node ≥22.1 才有）
RUN node -e "const m=require('node:module'); if(typeof m.enableCompileCache!=='function'){console.error('node 缺少 enableCompileCache，pi 会崩'); process.exit(1)} console.log('node ok', process.version)" \
    && node -e "console.log('pi', require('/usr/local/lib/node_modules/@earendil-works/pi-coding-agent/package.json').version)" \
    && command -v pi

# ffuf：Debian 未打包，构建期下静态二进制（运行期无外网）
ARG FFUF_VERSION=2.1.0
RUN curl -fsSL "https://github.com/ffuf/ffuf/releases/download/v${FFUF_VERSION}/ffuf_${FFUF_VERSION}_linux_amd64.tar.gz" \
      -o /tmp/ffuf.tgz \
    && tar -xzf /tmp/ffuf.tgz -C /usr/local/bin ffuf \
    && chmod +x /usr/local/bin/ffuf \
    && rm -f /tmp/ffuf.tgz

# 工具链自检：dash 的 command -v 只检查第一个参数，循环确保缺一个就构建失败
RUN for c in gcc g++ cc make qemu-i386 qemu-x86_64 nmap sqlmap binwalk ffuf 7z sqlite3 openssl; do \
      command -v "$c" >/dev/null || { echo "missing: $c" >&2; exit 1; }; \
    done \
    && python3 -c "import pwn, Crypto, z3, requests, capstone"

# pi 在容器里不需要 Git Bash（Linux 原生），但保留 powershell 兜底无意义，故用默认工具

# 我们的东西
COPY entrypoint.sh            /opt/agent/entrypoint.sh
COPY main.py                  /opt/agent/main.py
COPY commander/               /opt/agent/commander/
COPY system-prompt.md         /opt/agent/system-prompt.md
COPY queue.json               /opt/agent/queue.json
COPY toolbox/                 /opt/agent/toolbox/

# 固化镜像内实际 pip 版本；inventory.md 以这个文件和 verify.sh 为准
RUN pip3 freeze > /opt/agent/toolbox/versions.txt \
    && grep -q '^pwntools==' /opt/agent/toolbox/versions.txt \
    && grep -qE '^z3[-_]solver==' /opt/agent/toolbox/versions.txt

# 技能必须落在 $HOME/.agents/skills/<name>/SKILL.md（平台 --skill <name> 按此解析）
COPY skills/                  /root/.agents/skills/

# ③ guest ABI 自声明：缺了会被当 legacy guest（用 printf，避免 heredoc 在 classic builder 下落空）
RUN mkdir -p /etc/agent-compose \
    && printf '%s\n' '{"guestAbi":1,"providers":{"pi":{"version":"1.6.1","features":["skills","mcp","codemode"]}}}' \
         > /etc/agent-compose/guest-abi.json \
    && python3 -c "import json; d=json.load(open('/etc/agent-compose/guest-abi.json')); assert d['providers']['pi']['version']=='1.6.1', d; print('abi ok', d)"

RUN chmod +x /opt/agent/entrypoint.sh

WORKDIR /workspace

# 平台 Command 填同一个路径；这里也设默认，两条路都能起
ENTRYPOINT ["/opt/agent/entrypoint.sh"]
