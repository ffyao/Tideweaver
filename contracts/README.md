# contracts/

运行时文件格式与命令接口契约。

- [`contracts-v1.md`](contracts-v1.md) — 当前版本 v1.2（add-only）
- [`CHANGELOG.md`](CHANGELOG.md) — 版本变更记录

规则：

1. 每个字段只有一个写者，其他模块只读；
2. 新增字段/命令可以，修改已有字段语义需提升版本号并更新变更记录；
3. 状态文件改动需运行 `python3 ops/contracts_check.py --workspace <ws>`。
