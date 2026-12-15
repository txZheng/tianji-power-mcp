# 山西 rulebook 规则变更记录

本文件只记录规则内容变更（§5.4），与 MCP 版本号纪律分开；改规则不升 MCP 版本，改代码走既有三处版本号 + tag + 根目录 CHANGELOG。

## shanxi-provisional-v2（2026-12-15）

- `status` 由 `placeholder` 升 `provisional`，`rulebook_version` 递增；`effective_date` 保持 `2026-12-01` 占位（internal），非官方发布日。content_hash（文件字节 SHA-256 前 12 位）：`0538d9791c27`。
- A 类按晋能源电力发〔2025〕260号《电力市场规则体系（V16.0）》现行公开文本 provisional 化：`time_segments.resolution_minutes=15`（计量结算实施细则 6.3，PDFPAGE 440/印刷页 442）、`time_segments.points_per_day=96`（修订表 7.1.2.6，PDFPAGE 64；计量结算 11.1，PDFPAGE 372–373）、`declaration.price_limits_yuan_per_mwh={min:0.0, max:1500.0}`（现货实施细则 5.4.1.1，PDFPAGE 288/印刷页 290；出清限价见计量结算 6.5.4，PDFPAGE 443；占位 -50 与官方冲突）、`declaration.deadline="D-1 09:30"`（现货实施细则 5.4.1.1，PDFPAGE 286；新能源场站功率预测曲线 D-1 08:00 见修订表 7.1.2.6，PDFPAGE 46，属另一主体与用途）、`deviation.settlement_cycle="daily_clear_monthly_settle"`（计量结算 6.2.1，PDFPAGE 440；批发日清月结，零售按月不在本字段表达）。
- 官方文本来源：通知页 https://nyj.shanxi.gov.cn/zfxxgk/fdzdgknr/sjwj/202601/t20260126_10048484.shtml ；官方 PDF https://nyj.shanxi.gov.cn/zfxxgk/fdzdgknr/sjwj/202601/P020260126580126975301.pdf 。A 类字段逐条标注 provisional / 占位待核对 / 双人复核前不得升 official / 142号未复核。
- 142 号（晋能源电力函〔2026〕142号）官方原文未取得、未复核；A 类取值在取得原文并逐条复核前不得升 official。顶层与字段 source_notes 均保留不可用于正式申报警示。
- B 类（`deviation.tolerance_band_pct`、`band_basis`、`excess_charge.*`）与 C 类（point_map、segment_prices、power/energy limits、station.*、uncertainty.*、load_index.*、risk_flags.*）值不变，仅补 internal / experience 标注并保留「占位待核对」。

## shanxi-placeholder-v1（2026-12-04）

- 初始化占位版：按 `docs/TRADING_DESIGN.md` §5.2 落盘 `rulebook.source.yaml`（96 点时段映射、申报约束、偏差考核、场站约束、不确定度系数、负荷侧指数、风险阈值、免责）。
- 全部字段 `status: placeholder`，`source` 含「占位」字样，注释逐字段标注「占位待核对」；仅作 schema 与演示口径，**禁止用于正式申报**。
- `rulebook.json` 由构建脚本 `scripts/rulebook_to_json.py` 从 YAML 转写生成；CI 跑转写后校验 `git diff --exit-code rules/`，防止两边漂移。
- 后续拿到官方文本：逐字段替换 → 更新 `source_notes` / `effective_date` / `rulebook_version` → `status` 升 `provisional`（双人复核后再升 `official`）→ 用 `rulebook.diff()` 生成变化摘要 → 在此追加一条记录。
