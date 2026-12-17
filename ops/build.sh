#!/usr/bin/env bash
# 构建并导出 Tideweaver 镜像。
#
# 用法：
#   bash ops/build.sh
#   TAG=tideweaver:v2 bash ops/build.sh
#
# 产物：dist/<tag>.tar.gz 与 .sha256
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TAG="${TAG:-tideweaver:v1}"
OUT="${ROOT}/dist"
LIMIT_BYTES=$((3 * 1024 * 1024 * 1024))

mkdir -p "$OUT"

# 密钥扫描：命中常见真实凭据形态就中止。
echo "== 密钥扫描（arena_pat_ / sk- / BENCHMARK_TOKEN= 明文）=="
if grep -rInE '(arena_pat_[A-Za-z0-9_-]{16,}|\bsk-[A-Za-z0-9]{24,}|BENCHMARK_TOKEN=[A-Za-z0-9])' \
     "${ROOT}/agent" "${ROOT}/contracts" 2>/dev/null; then
  echo "!! 上面这些文件里疑似有真实凭据，先清掉再构建" >&2
  exit 2
fi
echo "   扫描通过"

echo "== 构建 $TAG（linux/amd64）=="
docker build \
  --platform linux/amd64 \
  -f "${ROOT}/agent/Dockerfile" \
  -t "$TAG" \
  "${ROOT}/agent"

echo "== 体积检查（未压缩）=="
docker image inspect "$TAG" --format '{{.Size}}' | awk '{printf "image size: %.2f GiB\n", $1/1024/1024/1024}'

PKG="${OUT}/$(echo "$TAG" | tr '/:' '__').tar.gz"
echo "== 导出 $PKG =="
docker save "$TAG" | gzip -9 > "$PKG"

SIZE=$(wc -c < "$PKG")
printf "package: %.2f GiB  (%s bytes)\n" "$(echo "$SIZE" | awk '{print $1/1024/1024/1024}')" "$SIZE"
if [ "$SIZE" -gt "$LIMIT_BYTES" ]; then
  echo "!! 导出包超过 3 GiB，请按需精简镜像内容" >&2
fi

echo "== sha256 =="
sha256sum "$PKG" | tee "${PKG}.sha256"

cat <<'TIP'

使用方式：
  - 本地加载：docker load -i <package.tar.gz>
  - 或推送到容器镜像仓库后部署
  - 镜像自检：docker run --rm --entrypoint bash <tag> /opt/agent/toolbox/verify.sh

部署与环境变量说明见 docs/DEPLOYMENT.md。
TIP
