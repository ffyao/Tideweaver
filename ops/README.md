# ops/

运维与发布脚本。

| 文件 | 用途 |
|---|---|
| `build.sh` | 构建 linux/amd64 镜像，扫描凭据，导出 `dist/*.tar.gz` 与 `.sha256` |
| `contracts_check.py` | 校验工作区状态文件是否符合 `contracts/contracts-v1.md` |

## 使用

```bash
# 构建镜像（默认 tag tideweaver:v1）
bash ops/build.sh
TAG=tideweaver:v2 bash ops/build.sh

# 校验工作区
python3 ops/contracts_check.py --workspace /path/to/workspace
python3 ops/contracts_check.py --workspace /path/to/workspace --strict
```

镜像说明与部署步骤见 [`docs/DEPLOYMENT.md`](../docs/DEPLOYMENT.md)。
