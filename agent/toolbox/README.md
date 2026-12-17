# toolbox/

环境事实手册：只记录“有什么工具、怎么调用、不能做什么”，不写解题打法或步骤建议。

## 文件

| 文件 | 内容 |
|---|---|
| `ENVIRONMENT.md` | 给 worker 的环境卡（派活时注入任务书） |
| `inventory.md` | 全量工具清单（版本 / 路径 / 用途） |
| `limits.md` | 硬限制：无外网、无包管理器、缺失工具等 |
| `verify.sh` | 只读自查：工具、版本与缺失项 |

## 规则

- 不写“先扫端口再打后台”这类顺序建议；
- 每条工具说明必须可复制执行，示例命令应实际跑过；
- 缺失工具明确写“没有”，避免模型反复尝试；
- 镜像工具或版本变化后，运行 `verify.sh` 并同步更新 `inventory.md` 与 `ENVIRONMENT.md`。

## 镜像自查

镜像内：

```bash
bash /opt/agent/toolbox/verify.sh
```

宿主机：

```bash
docker run --rm --entrypoint bash "${TAG:-tideweaver:v1}" /opt/agent/toolbox/verify.sh
```

脚本只读地列出工具、版本和缺失项；缺失或与 `inventory.md` 不符时返回非 0。
