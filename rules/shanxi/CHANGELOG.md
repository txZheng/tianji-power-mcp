# 山西 rulebook 规则变更记录

本文件只记录规则内容变更（§5.4），与 MCP 版本号纪律分开；改规则不升 MCP 版本，改代码走既有三处版本号 + tag + 根目录 CHANGELOG。

## shanxi-placeholder-v1（2026-12-04）

- 初始化占位版：按 `docs/TRADING_DESIGN.md` §5.2 落盘 `rulebook.source.yaml`（96 点时段映射、申报约束、偏差考核、场站约束、不确定度系数、负荷侧指数、风险阈值、免责）。
- 全部字段 `status: placeholder`，`source` 含「占位」字样，注释逐字段标注「占位待核对」；仅作 schema 与演示口径，**禁止用于正式申报**。
- `rulebook.json` 由构建脚本 `scripts/rulebook_to_json.py` 从 YAML 转写生成；CI 跑转写后校验 `git diff --exit-code rules/`，防止两边漂移。
- 后续拿到官方文本：逐字段替换 → 更新 `source_notes` / `effective_date` / `rulebook_version` → `status` 升 `provisional`（双人复核后再升 `official`）→ 用 `rulebook.diff()` 生成变化摘要 → 在此追加一条记录。
