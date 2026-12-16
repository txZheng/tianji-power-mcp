# 变更记录

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

本仓库只有一个版本号，同时写在三处（`pyproject.toml`、`src/tianji_power_mcp/__init__.py`、`dsh-bundles/tianji-power/package.json`），改的时候一起改。

## [未发布]

## [0.9.1] - 2026-12-16

### 修复

- fix(history): 移除已作废的历史 `timeEnd ≥ 链路锚点 +16h` 本地最小终点校验（2026-12-16）。服务端已放开该限制：前置真实复测 2 次历史链接调用均 `code=200`、2 行、`links=1` / `actual_calls=1`——08 锚 `baseTime=2026121508` + `timeStart=202612152200`（+14h）/ `timeEnd=202612152300`（+15h）→ `22:00`–`23:00`；20 锚 `baseTime=2026121520` + `202612160600`（+10h）/ `202612160700`（+11h）→ 次日 `06:00`–`07:00`（比旧下界 `202612161200` 早 5h 且跨日）。`src/tianji_power_mcp/history.py` 删除 `TIME_WINDOW_MIN_END_OFFSET_HOURS` / `validate_time_window_availability()` / 多锚点最严格终点校验及旧注释；`time_start` / `time_end` 仍原样透传，缓存键、链接网格、计费与历史台账不变。`server.py` 无需改动：12 位 `yyyyMMddHHmm` 格式、日历合法性、start≤end 与非法值 fail-fast 全部保留，工具签名与行为不变。先写 3 条新测试确认红（旧 +16h 文案）后实现转绿；4 条旧拒绝断言改为透传、删除 1 条旧多锚点严格拒绝测试；全量离线 `.venv/bin/python -m unittest discover -s tests -t .` → 389 → **391 项 OK**。文档同步：`docs/CONVERSATION_TESTS.md` CT-012 / CT-016 / §3.1–3.4；`HANDOFF.md` §9 加 superseded 注记、§11 口径更新、新增 §13；`scripts/probe_history_confirm.py` 仅加历史注记。三处 MCP 版本由 0.9.0 升至 **0.9.1**；发布过程零真实天机 API 请求（服务端放开的前置真实复测 2 次属修复工单，证据见本地 HANDOFF §13）。**未确认**：新下界具体值、`hist_sub_id2`、更早 `timeEnd`、仅传 `timeEnd` 的组合均未实测，不外推；CT 用例未做 WorkBuddy 真机对话复测。

## [0.9.0] - 2026-12-15

### 规则调研（第二轮，只读、零真实 API 请求）

- 第二轮只读规则调研完成：A 类 4 项按晋能源电力发〔2025〕260号《电力市场规则体系（V16.0）》现行公开文本内置为 **provisional**；V16.0 的 2026-04 修订（晋能源电力函〔2026〕142号）官方原文仍未取得（仅转载），**142 未复核风险保留**，未取得原文并双人复核前不得升 `official`。
- 规则当前 `status=provisional`、`rulebook_version=shanxi-provisional-v2`、`content_hash=0538d9791c27`（文件字节 SHA-256 前 12 位）、`effective_date=2026-12-01`（占位，非官方发布日）。A 类取值：`time_segments.resolution_minutes=15` / `points_per_day=96`；`declaration.price_limits_yuan_per_mwh={min:0.0, max:1500.0}`（占位下限 −50 与官方冲突，已改 0）；`declaration.deadline="D-1 09:30"`（新能源场站 D-1 08:00 报次日 96 点功率预测曲线属另一主体与用途，另述）；`deviation.settlement_cycle="daily_clear_monthly_settle"`（批发日清月结，零售按月另述）。
- **B 类**（按官方真实偏差 / 超额获利回收 / 偏差公式重构策略）经用户拍板**不纳入 0.9.0**，后续单开版本；C / internal / experience 字段（`point_map`、`segment_prices`、power / energy limits、`station.*`、`uncertainty.*`、`load_index.*`、`risk_flags.*`）保留占位并补标注。非 `official` 一律继续输出「占位规则，不可用于正式申报，须以交易中心正式规则为准」警示。规则变更明细见 `rules/shanxi/CHANGELOG.md`，与本节口径一致。

### 新工程能力（离线、零真实 API 请求）

- `rulebook.diff(old, new)`：逐字段比较输出 `[{field_path, old, new, placeholder_changed}]`；`*__source_notes` 旁注键不单独成条，仅用于判定 `placeholder_changed`，结果按 `field_path` 排序；只报变化，不判断对错。
- `scripts/backtest.py` 新增离线 `compare_rulebooks(cases_path, old_rulebook_path, new_rulebook_path=None)` 与 CLI `--compare-with` / `--new-rulebook`；摘要字段 `affected_hours` / `declared_delta_mwh` / `exposure_delta_yuan`（方向 `new − old`；敞口取 `strategy.daily.total_exposure_estimate_yuan` 的 p50；电量按逐小时申报电量差值合计）。旧 `shanxi-placeholder-v1` → 新 `shanxi-provisional-v2` 的 fixture 摘要为 `periods=4, hours=10, affected_hours=0, declared_delta_mwh=0.0, exposure_delta_yuan=0.0`——`strategy` 实际使用的数值字段未变，不是对比失效；非零回归用改 `reference_price_value` 或 `lead_time` 验证。
- `get_rulebook(market="shanxi", compare_with="")` 留空时默认输出不变；给定本地旧规则路径（JSON 直读；YAML 仅 PyYAML 可用时经构建期 convert，缺依赖报错提示转换）时新增 `rulebook_compare`（old/new 的 version / hash / status / path、`diff`、上述摘要），零额度、只读本地文件。
- `derive.py` 新增 `hdd` / `cdd` / `apparent_temperature`（Steadman 经验式：`td = dew_point(t2m, rh2m)`，`e = 6.105*exp(17.27*td/(237.7+td))`，`AT = t2m + 0.33e − 0.70ws10m − 4.00`）；internal / experience 占位，非人体舒适度、非负荷预测；`t2m` / `rh2m` / `ws10m` 任一为 `None` 时返回 `None`，不静默补 0。
- `trading_snapshot` 新增可选 `hdd_base_c` / `cdd_base_c`（显式入参 > `rulebook.load_index` > 默认 18 / 26）；`load_index` 为 12 键紧凑对象（`points` / `step_hours` / `hdd_base_c` / `cdd_base_c` / `hdd_mean_c` / `cdd_mean_c` / `hdd_degree_hours` / `cdd_degree_hours` / `apparent_temperature_c{mean,min,max}` / `placeholder` / `source` / `note`），fixture 默认 `points=96`、`step_hours=0.25`，25℃ 常量 HDD/CDD=0，override hdd=26/cdd=20 得 mean 1/5、degree_hours 24/120；body 中「负荷侧指数未实现」缺口改为该紧凑对象 + 内部占位 / 非官方 / 非负荷预测警示。ramp 算法仍由风光理论出力差值计算，`load_index` 仅作背景，`_RAMP_PROXY` 已更新；旧顶层键集合不变。

### 测试与额度

- 三处版本号 0.8.3 → 0.9.0；离线测试 369 → **389 项 OK**（含新 fixture：`rulebook_diff_summary.golden.json`、`backtest_rulebook_compare.golden.json`、`rulebook_shanxi_placeholder_v1.json`），全部金样本、`scripts/rulebook_to_json.py --check` 两副本一致、stdio 冒烟 11 工具 / 13 要素 / `calls_used=0` 均通过。
- 真实天机 API 请求 **0 次**（全程离线 fixture / 零额度验证）；P10/P50/P90 为经验近似、非统计分位数，理论出力为演示模型，不声称功率预测精度；占位规则不可用于正式申报。

### 风险与后续

- `status=provisional` 而非 `official`：142 号官方原文未取得、A 类未双人复核，不可用于正式申报；B 类公式重构后续单开版本；基于历史预报−实测误差统计的分位数升级仍为**后续规划，本版未实现**。

## [0.8.3] - 2026-12-15

- docs: 对话回归测试集更新日期约定并新增 CT-016/CT-017
- test: 固定 `trading_snapshot` 缓存测试（`tests/test_tools_080.py` 的 `TradingSnapshotCacheTest`）的日期基准——把 `server.parse_period` 钉在固定 `NOW`，使「明天」恒解析为 2026-12-05，消除墙钟时间随真实今天漂移导致缓存断言失效的时间炸弹；断言语义不变，零真实请求
- fix(history): 修正历史时间窗本地校验——本轮 10 次真实历史调用（6 次共线探测 + A/B/C/D 4 次判别）证明 10006 的真实约束是 `timeEnd ≥ 链路锚点+16h`，`timeStart` 无本地下界：起点 +10h/+4h/+1h 配终点 ≥+16h 均 200，起点 +14h 配终点 +15h 仍 10006；此前「08 锚点起点 +14h / 20 锚点起点 +10h」系 start/end 同步平移造成共线的误判，已作废。`history.py` 以 `TIME_WINDOW_MIN_END_OFFSET_HOURS=16` 只校验 12 位且日历合法的 `time_end`（只传 `time_start` 不校验），按「日期 × init_hours」展开全部链接锚点取最严格可用终点（默认 [8,20] 时要求 ≥ 次日 12:00），修掉多时次网格只按首个时次校验的漏拦；错误文案改为终点口径并保留替代锚点/去掉时间过滤建议。`tests/test_history.py` 更新终点边界、起点无下界、单边参数、多时次严格校验测试；`scripts/probe_history_confirm.py` 保留 `a08_*`/`a08_disc_*` 探针资产并更正注释；`docs/CONVERSATION_TESTS.md` CT-012 改为 12-13 18:00–次日 00:00 共 7 行、CT-016 终点改为 `202612140000`、§3.3 同步。离线 365 → 369 项全绿（期间 `tests/test_tools_080.py` 的时效预存失败由并行工单 `541996d` 修复，本工单未越界改动该文件）。不升版本号、不 push、不 tag

## [0.8.2] - 2026-12-05

- 新增 `docs/CONVERSATION_TESTS.md`：对话回归测试集（LLM 客户端人工对话测试，与 unittest 并行），定义六字段用例格式与维护纪律，固化 0.8.1 首批 15 条用例（覆盖 11 个工具 + 额度对账）；本轮仅文档、零代码改动、零真实请求，不升版本号
- 落实用户 2026-12-05 两项行为口径：`get_history` description / docstring 增补「口语化时间范围无法唯一确定起止时先向用户提问确认、不得自行推断补齐后出数」与「取数前先说明预计消耗（链接数 = 日期数 × 时次数）」；`forecast_revision` description 增补「空 Δ / 存在 `data_gaps` 时必须原样转述缺口、禁止自行计算或估算数值补位」（0.8.1 CT-011 模型编数的缓解）。同步 `tests/test_history_params.py` 描述断言与 `tests/test_tools_080.py` 新增描述守护；`docs/TRADING_DESIGN.md` §6.2 追加 2026-12-05 线性插值决议（保留 step_hold 原文痕迹）；`docs/CONVERSATION_TESTS.md` CT-005 linear 措辞、CT-011 补「自行计算 Δ」、CT-013 改「先问用户 + 自行推断出数判错」、§4 追加 description 口径同步纪律。零真实请求、不升版本号、不 push 不 tag
- 15min 重采样默认方法由 `step_hold` 改为 `linear`（**覆盖 0.7.0 前置决议**，2026-12-05 用户拍板「各分辨率独立计算、不对照、接受细微差别」）：`derive.resample_1h_to_15min` 默认线性插值，连续数值字段按 0/0.25/0.5/0.75 插值、风向 `wd10m`/`wd100m` 等环形量保持阶跃、末行保持；显式 `method="step_hold"` 仍可用且行为不变，非法 method 仍 fail-fast
- 回退标注更新：`RESAMPLE_METHOD="linear"`，`RESAMPLE_DATA_GAP` 改为「上游未授权 15min，由 1h 线性插值重采样（各分辨率独立计算，允许细微差别，不得当作原生 15min 数据）」（与 CT-005 预期要点逐字一致）；保留缺口显性化与「不得当作原生 15min/不声称精度」红线，`trading.py` 的 1h 路径跟随默认
- 测试：跨分辨率精确守恒/精确相等断言改为量级 sanity 或改锁新实测值（阈值按 0.6.0/本轮实测选定并注释「用户拍板接受细微差别」），纯函数自身断言仍严格；离线测试 350 → 361 项全绿（本工单 +6 项 linear 口径单测，其余来自同批并行工单），零网络零额度、真实请求 0 次；`trading_snapshot_golden.json` 按重生成命令复核（原生 15min 输入、字节不变、红线词扫描 CLEAN）
- 本批不升版本号（保持 0.8.1）、不 push、不 tag，留待 0.8.2 发版工单统一收口
- 查清 0.8.1 对话中 `get_history` 12 位 `timeStart/timeEnd` 被拒 code=10006 的根因并做最小修复：10 次真实历史调用的最小矩阵显示 10006 的 `detail=forecast time window is unavailable`，两订阅同参同样被拒（证伪「订阅路由差异」），同一锚点把窗口起点从 +4h/+6h/+8h 换成 +10h/+11h/+12h 即 200，换用前一日 08:00 锚点亦 200——根因是**时间窗早于该锚点的可用预报窗**。`history.py` 新增 `validate_time_window_availability()`：12 位时间窗早于 `baseTime+10h`（实测安全侧；边界在 +8h~+10h，+9h 因预算用尽未测）时本地 fail-fast（零请求、零额度），文案给出可用起点与替代锚点建议；路由层 `choose_subscription` 未改。`tests/test_history.py` +4 项；探针脚本扩展 `rc_*` 复测矩阵。离线 365 项全绿，不升版本号、不 push 不 tag；本轮 10 次真实调用绕过 `usage_history.jsonl`，控制台对账累计额外 +18（含前两轮探针 8 次）
- `server.py` 回退 reason 与五处工具描述措辞随 linear 决议同步：reason 由「已本地阶跃保持重采样」改为复用 `derive.RESAMPLE_DATA_GAP` 派生的「已本地线性插值重采样（各分辨率独立计算，允许细微差别，不得当作原生 15min 数据）」；`_resample_series` docstring 与 `README.md`、`docs/CONVERSATION_TESTS.md` §1.3 异常示例中的旧「阶跃保持」措辞一并改为线性口径，`step_hold` 仅作可选方法。零真实请求、不升版本号、不 push 不 tag
- 修复 `daily_summary` 的 `tp_sum_mm`：15min（step_hours=0.25）路径此前未把 tp 小时率乘步长，96 行日降水虚高 4 倍（实测 10.0 mm vs 正确 2.5 mm）；日级与 totals 均改为按 step_hours 换算，与 `rain_hours` 口径一致，1h 路径逐字不变；新增 tests/test_daily_tp.py 4 项离线回归（缺陷来源：0.8.1 实测对话发现）

## [0.8.1] - 2026-12-04

### 变更

- 15min 工具层回退从「仅新工具接入」扩展到全部接受 `t_res` 的既有工具：`theoretical_power`、`wind_solar_snapshot`、`get_dataset`、`daily_summary` 统一走 `_series_for_resolution`。已知未授权（能力申报不含 15min）时零 15min 请求、只取 1h 一次并本地阶跃保持重采样；能力未知时尝试 15min，遇 20010 再回退；非法 `t_res` 一律 fail-fast
- 上述工具在 15min 回退路径的返回 `data` 中补 `resample`（`source=resampled_from_1h`、`interpolation/method=step_hold`、`from_t_res=1h`、`to_t_res=15min`、`reason` 与 `data_gap`）与 `data_gaps` 条目，显性标注、不静默；`step_hours` 仍按 `t_res=15min` 取 0.25，电量与 1h 守恒。默认 1h 路径逐字节不变，`daily_summary` 未新增聚合功能
- `get_history` 暴露末尾可选参数 `time_start` / `time_end`（默认空串、旧调用逐字不变），原样透传为历史端点 `timeStart` / `timeEnd`。经两轮真实探针实测，格式确认为 12 位 `yyyyMMddHHmm`、闭区间含两端：非空值按 `[0-9]{12}` + `datetime.strptime` 日历合法性校验、两者皆非空时要求 start≤end，任一失败在工具层 fail-fast（0 次取数，错误文案含「12 位 yyyyMMddHHmm（如 202612040000）」）；工具描述/docstring 同步为「格式已实测、闭区间含两端、非法值本地拒绝不发请求」；数据层 `history.py` 不变
- 新增 `scripts/probe_history_confirm.py`：默认 dry-run 只打印链接网格/参数/预算/判读方法（真实请求 0 次、不读凭据）；显式 `--yes` 才经既有凭据发现与 client 请求机制发起，6 条链接硬上限、`--budget` 超限整体中止、响应脱敏落盘 `.runtime/probe_history/` 并支持读盘复用；第二轮补测追加 `--links` 子集参数（2 次真实调用）确认 `yyyyMMddHHmm` 被服务端接受、timeStart/timeEnd 端点包含，判读与额度对账记于 HANDOFF §9（合计 8 次探针调用未入本地台账），发布版本身零真实请求
- 测试断言随参数扩展更新：`tests/test_tools_080.py` 的 `get_history` 期望参数列表末尾追加 `time_start` / `time_end`（其余参数名/顺序/默认值断言保持原样）；`tests/test_15min.py` 中 `theoretical_power` 的旧「15min 透传」断言改为「已知未授权零 15min 请求 + 1h 重采样 + 标注」

### 测试

- 离线测试 332 → 350 项（新增 `tests/test_15min_fallback_tools.py` 7 项、`tests/test_history_params.py` 11 项，含格式/日历/区间校验与文案断言），unittest 全绿，全程 fake client + socket 打桩、真实请求 0 次；stdio 冒烟 11 工具 `calls_used=0`、退出码 0

## [0.8.0] - 2026-12-04

### 新增

- 三个新工具：`forecast_revision`（零额度，本地对比最新起报与上一期快照，输出风速/辐照/理论电量 ΔMWh 与爬坡时刻漂移，包装为日内预期差信号，仅读本地缓存、不发请求）、`trading_snapshot`（按山西 96 点时段表聚合风光理论出力与电量，标注负电价/深谷高危窗口与晚高峰净负荷爬坡；规则占位，不可用于正式申报）、`get_history`（按日期区间与起报时次返回逐时行与覆盖情况，供回测与误差统计复用）
- `history.py` 历史取数数据层：9 要素白名单、`hist_sub_id` / `hist_sub_id2` 双订阅路由（新增 `hist_sub_id2` 配置键，单次跨度 ≤10 天）、前置校验（仅 `t_res=1h`、08/20 起报、坐标范围）、独立长期缓存与按订阅分账的额度台账；`ws50m` 任何路径都不下发；两订阅均仅 1h；真实调用需按次授权（按链接计费），本版零真实请求
- `scripts/backtest.py` 回测 harness 默认离线档：本地 fixture → 策略纯函数 → 小时口径对账 → JSON + markdown；只写仓库内指定目录、不读凭据、零联网零额度；真实历史回测档只留接口说明、未实现

### 变更

- 15min 工具层回退：请求 15min 且订阅未授权（上游 20010）时不发 15min 请求，改为本地 1h→15min 阶跃保持重采样（`step_hold`）并在返回中显性标注（`reason` / `interpolation`）；未知 `t_res` fail-fast，不静默回退到 1h
- `render.py` 的 `t_res` → `step_hours` 贯通：`three_day_outlook` / `day_ahead_trading_brief` 两 profile 的电量累计按实际步长（1h=1.0、15min=0.25），payload 新增 `t_res` / `step_hours`；成稿 `format_version` 不变（`three_day_outlook` 仍 1、`day_ahead_trading_brief` 仍 2），金样本未重做
- `client.py` 的 `_request` 新增 `path` 参数并接入历史数据层；既有工具对外签名与口径不变，`daily_summary` 未动

### 测试

- 离线测试 222 → 332 项（+110：revision 20 + backtest 9 + trading 20 + history 37 + step_hours 6 + tools_080 18），unittest 全绿，零网络零额度；stdio 冒烟 11 工具、`calls_used=0`、退出码 0；真实请求 0 次

## [0.7.1] - 2026-12-04

### 变更（成稿格式，day_ahead_trading_brief format_version 1→2）

- 时段表标注各档时间范围：由 rulebook `point_map` 程序推导（半开区间，末段到 24:00，多段「、」连接），首列如「深谷 00:00–06:00」「低谷 06:00–08:00、12:00–14:00」；payload 每段新增 `time_spans` 与口径注记
- 敞口估算列从申报档单值（构造性恒 0）改为三档并列 `p10 / p50 / p90`（合计行同步三档），payload 新增 `exposure_note`；敞口口径不变（越带电量×占位系数×参考价，估算非结算值）
- 金样本 `render_day_ahead_trading_brief.golden.md` 重生成；`three_day_outlook` 与既有工具、strategy/rulebook/derive 一字未动

### 测试

- 离线测试 216 → 222 项（+6），unittest 全绿，零网络零额度

## [0.7.0] - 2026-12-04

### 新增

- 策略层 `strategy.py`：条件化经验区间 P10/P50/P90（rulebook 占位系数四条件叠加 + k_cap 封顶）、考核带免考核区间与越带电量、三档敞口金额估算、判据引用逐条回溯（rule/value/placeholder/source/triggered）；纯函数纪律（零文件 IO/零网络/零墙钟）；口径红线「经验近似，非统计分位数；上游无集合预报」，不声称功率预测精度
- `render_report` 新 profile `day_ahead_trading_brief`（日前交易盘前简报，format_version=1）+ 金样本 `tests/fixtures/render_day_ahead_trading_brief.golden.md`；固定段序含「规则依据」（rulebook_version/content_hash/判据引用）与两段免责
- `render_report` 新增 `t_res`（默认 "1h"，当前订阅仅授权 1h，15min 回退排期 0.8.0）与 `rulebook_version` 参数（指定历史版本暂不支持，当前无版本快照，不匹配即报错）
- `derive.resample_1h_to_15min(rows, method="step_hold")`：1h→15min 阶跃保持重采样（0.7.0 前置决议：电量守恒实测精确相等，线性插值不守恒故不实现），配标注常量供 0.8.0 工具层回退复用

### 测试

- 离线测试 162 → 216 项（新增 54：strategy 24 + resample 17 + trading profile 13），unittest 全绿，零网络零额度

## [0.6.3] - 2026-12-04

### 修复

- `get_capability` 的 `limits.t_res_allowed` 从「文档口径」改为「订阅实际口径」，只报 `["1h"]`：15min 见于 API 文档但当前订阅未授权（上游 20010「时间分辨率未授权: 15min」），不再列入能力申报；`limits` 新增 `t_res_note` 说明该口径与「请求路径保留、授权后可直接使用」
- 只动能力申报，不动请求路径：`normalize_t_res` 的格式校验仍接受 15min（格式合法），15min 计算链路（`power.py` / `pv.py` / `daily.py` 的 `step_hours=0.25`）一行未删；8 个工具对外签名、`render.py` 的 `format_version` 与金样本、`three_day_outlook` 金样本均不变

### 测试

- 离线测试 160 → 162 项（新增 2 项：`t_res_allowed` 只含 1h、`t_res_note` 存在且含「未授权」）；原 `normalize_t_res("15min")` 及 15min 步长/电量/fixture 用例全部仍绿

## [0.6.2] - 2026-12-04

### 变更

- bundle 包名 `@local/tianji-power-mcp` → `tianji-power-mcp`（去 scope，与 dsh-approval-ping / dsh-multitask 命名一致）；安装规格不变（`github:txZheng/tianji-power-mcp#path:dsh-bundles/tianji-power`），MCP 服务注册仍在 profile 层 cordis.patch.yml

## [0.6.1] - 2026-12-04

### 修复

- 规则文件随包分发，修复非 editable 安装（运行环境 venv）下 `get_rulebook` 因 `parents[2]` 定位落空而报「rulebook 文件不存在」的部署缺口：`scripts/rulebook_to_json.py` 同一次转写同时生成仓库内 `rules/shanxi/rulebook.json`（CI 校验锚点）与包内 `src/tianji_power_mcp/rules/shanxi/rulebook.json`（随包分发，供运行环境加载）两处字节一致的副本

### 变更

- `pyproject.toml` 的 package-data 增列 `rules/shanxi/*.json`，运行时依赖仍只有 `mcp>=2.0`；`rulebook.py` 默认路径改为优先包内、缺失回退仓库根（源码/CI/测试兼容），`content_hash` 基于文件字节、两处一致故不漂移；CI 一致性校验扩展为两处 JSON 均校验（`--check` + `git diff`），防止双副本漂移
- 三处版本号 0.6.0 → 0.6.1（`pyproject.toml`、`__init__.py`、bundle `package.json`）

### 测试

- 离线测试 153 → 160 项（新增包内默认路径与模拟非 editable 安装加载、双副本字节一致/hash 稳定、仓库根回退与优先包内共 7 项）；现有 8 个工具签名、`three_day_outlook` 金样本与 `render.py` 的 `format_version` 均不动

## [0.6.0] - 2026-12-04

### 新增

- `rulebook.py`：L2 规则层引擎——加载仅支持 `shanxi`、只读本地 JSON；按设计 §5.3 的 20 条规则 fail-fast 校验（错误带 `field=<路径>`）；`check_effective(today)` 可注入日期、`diff(old,new)` 字段级变化、`content_hash`（SHA-256 前 12 位）、`to_dict()` 溯源
- `rules/shanxi/rulebook.source.yaml`（仓库内维护）+ 构建期转写脚本 `scripts/rulebook_to_json.py`（支持 `--check`）+ 生成的 `rules/shanxi/rulebook.json`（全部占位）与 `rules/shanxi/CHANGELOG.md`
- 新工具 `get_rulebook`：查看当前生效规则版本、内容哈希、96 点时段表、申报与考核参数及逐字段 source 标注；非 `shanxi` 返回错误并列出支持清单；加载失败 `ok:false` 且 error 含字段路径；**只读本地文件、零额度、不发请求**；金样本 `tests/fixtures/get_rulebook_shanxi.golden.json` 锁定字段顺序与占位标注
- 缓存保留上一期起报快照：按起报翻页归档，默认 N=2（`TJW_SNAPSHOT_MAX` 可配），为后续零额度预期差信号留数据（0.8.0）

### 变更

- 15min 分辨率端到端贯通：`power.py` / `pv.py` 统一 `step_hours`，能量按每行 0.25 小时累计；`theoretical_power` 暴露 `t_res="1h" | "15min"` 并透传
- 定位文案同步：`__init__.py:1-4`、`server.py:1-4`、README 改为「点位级电力气象提示、要素取数与风电/光伏理论出力演示 + 面向山西电力现货的盘前决策支持（规则占位版）」；红线不变——理论出力为演示模型，非功率预测，不声称预测精度，占位规则不可用于正式申报
- 版本号三处同升 0.5.3 → 0.6.0（`pyproject.toml`、`__init__.py`、bundle `package.json`），成稿 `format_version` 与 `three_day_outlook` 金样本不动，现有 7 个工具对外签名不变

### 修复

- `daylight_hours` 口径 bug：`pv.py` / `daily.py` 在 15min 与逐日电量换算中按实际步长累计，不再把每行当 1 小时

### 测试

- 离线测试 92 → 153 项（新增 15min 贯通 10 项、快照 13 项、rulebook 引擎 27 项、`get_rulebook` 11 项）；金样本锁定 `get_rulebook` 输出；全部离线、零真实请求

## [0.5.3] - 2026-12-03

### 变更

- DSH bundle 改造为纯元数据包：`dsh-bundles/tianji-power` 的 `cordis.patch.yml` 置为空列表——其中 `<REPO_DIR>` 是宿主机路径模板，无法随包分发，此前需要手工替换后才能部署（bundle 清单要求声明 `dsh.bundle.patch`，故保留空文件）。现在 bundle 可直接按 git 规格安装（`github:txZheng/tianji-power-mcp#path:dsh-bundles/tianji-power`），MCP 服务注册改放到 profile 层 `cordis.patch.yml`（与 mcp-zhuanbao 同一机制），README 的 DeepSeek Harness 一节同步更新

## [0.5.2] - 2026-11-20

### 修复

- 凭据定位与宿主工作目录（cwd）彻底解耦：服务从包自身位置**逐级向上**查找 `.tjweather-rc`（最多 8 层）——源码运行命中仓库根；被 pip 装进运行目录的 venv 时向上命中运行目录本身。起因：装进 venv 后 `PROJECT_ROOT` 落在 `.venv/lib/pythonX.Y`，凭据查找只剩 cwd 兜底，宿主把 cwd 设成会话工作区就会报「缺少 API key」，还被外层包装成笼统的 Error executing tool（面板显示已连接的假活）
- `TJW_CREDENTIAL_FILE` 显式指定仍为最高优先级；`.env` 兜底不再遮蔽真正的 `.tjweather-rc`（所有 `.tjweather-rc` 候选先于所有 `.env`，读到不含凭据的文件会继续往后找）
- 找不到凭据时的报错列出全部搜索过的位置与三条出路，不再只有一句「缺少 API key」
- 本地状态目录 `.runtime`（落盘缓存 / 额度台账 / 要素拒绝清单）锚点从 `PROJECT_ROOT` 改为凭据文件所在目录（`RUNTIME_ROOT`）：装进 venv 时落在运行目录而非 venv 内部，**venv 重建不再丢缓存与台账**；源码运行时等于仓库根，行为不变

### 测试

- 离线测试 86 → 92 项（新增凭据发现：向上搜索优先于 cwd、cwd 无关加载、状态根锚定、无凭据回退、无遮蔽继续查找、报错自解释）

## [0.5.1] - 2026-11-20

### 修复

- 构建元数据现代化（PEP 639）：`license` 改为 SPDX 表达式 `"MIT"` 并声明 `license-files`，移除弃用的 `License :: OSI Approved :: MIT License` classifier，构建要求升到 `setuptools>=77`。`promote.sh` / CI 构建不再刷屏 BuildBackendWarning（setuptools 官方 2027-02-18 后不再支持旧写法）

## [0.5.0] - 2026-11-19

### 新增

- 固版输出：新工具 `render_report`，按 profile 把分析固化成**字节稳定**的 markdown 成稿——同一份取数产出一字不差的输出；「要点」由规则从数据计算（极值 / 阈值命中 / 缺口声明），口径、警示与免责的位置固定；工具描述要求成稿原样转述，数字与警示不得改写删减
- 首个 profile：`three_day_outlook`（三日风光展望：逐日表 + 规则要点 + 数据说明，风光双算，功率参数可指定，`period` 默认「未来3天」）
- `daily_summary` 的风电 / 光伏日块新增 `peak_time`（首个峰值出现时刻）
- 金样本测试：`tests/fixtures/render_three_day_outlook.golden.md` 锁定格式；**有意**改格式必须升 `format_version`、重做金样本并记 CHANGELOG，CI 看护

### 设计契约

- profile 是纯函数；溯源只写数据属性（起报时刻、窗口），不写渲染时间
- 返回 markdown 的同时携带结构化 payload（daily / events / data_gaps），供追问与非 LLM 消费者复用

### 测试

- 离线测试 77 → 86 项

## [0.4.0] - 2026-11-19

### 新增

- 落盘缓存：整段取数结果原子写入 `.runtime/cache/`，跨进程复用；失效锚定起报——05:00 / 17:00 翻页即失效（另设 24 小时硬上限），两次切换点之间重问同一坐标不再消耗额度；`TJW_DISK_CACHE=0` 可关闭
- `get_capability` 的 `limits` 新增 `disk_cache`（开关、目录、失效规则）
- 工程：GitHub Actions CI（push / PR 自动跑全部离线测试，不联网零额度）；`scripts/smoke_live.py` 增加覆盖校验与 PASS/FAIL 退出码

### 测试

- 离线测试 72 → 77 项（新增落盘缓存五组：跨进程复用 / 翻页失效 / 窗口变长续取 / 开关 / 损坏容错）

## [0.3.0] - 2026-11-19

### 新增

- 新工具 `daily_summary`：按自然日聚合窗口内的逐时数据（温度/湿度/风速/辐照/云量/降水），首/末日不足 24 小时用 `span` 标注实际时段；降水为小时率，日量按**逐时求和**（不取最大）；`kind=wind/pv/both` 可附加逐日理论电量、容量因子与零出力小时，参数口径同 `theoretical_power`，复用同一份缓存、不新增 API 请求
- 额度台账：每次真实请求（含失败尝试与补取）追加写入 `.runtime/usage.jsonl`，`get_capability` 返回 `usage`（累计/今日调用数），方便本地对账

### 变更

- `SECURITY.md` 报告渠道改为 GitHub 私密安全报告，专用邮箱暂缺如实说明

### 测试

- 离线测试 56 → 72 项（新增逐日聚合口径、`daily_summary` 工具层、额度台账三组）

## [0.2.1] - 2026-11-19

### 修复

- 「未来 N 天」改为按自然日：从此刻起（含今晚剩余的小时）到第 N 天的 24:00，保证明天起的 N 个整天被完整覆盖；此前是滚动 N×24 小时，今天的剩余时间会挤占总量，导致最后一天缺尾
- 缓存不足以覆盖请求窗口时，自动按「缓存天数 + 1」重新取数；此前会直接返回不够长的数据

### 测试

- 离线测试 52 → 56 项

## [0.2.0] - 2026-11-19

### 新增

- `period` 参数：支持「未来24小时」「未来7天」「未来一周」「今天 / 明天 / 后天」「明天下午 / 后天夜间」「2026-12-01」「2026-12-01~2026-12-03」；`hours` 保留为「从现在起 N 小时」
- 起报锚定取数：按 05:00 / 17:00 的切换规律估算最新起报，取数天数按「窗口结束 − 起报」计算并加余量，拿回后裁到窗口
- 响应新增 `api.coverage`：请求区间、实际数据区间、起报时刻、是否完整、缺失小时数；末尾不足会自动补取一次
- `get_capability` 新增 `run_anchor`（当前时刻、预期起报、切换规则）
- 新增配置 `TJW_RUN_LAG_HOURS`、`TJW_PAD_HOURS`、`TJW_MAX_FETCH_DAYS`

### 修复

- 「未来 N 小时」此前实际返回「起报 +1 小时起 N 小时」，最坏只有 3 小时落在未来（起报前有约 21 小时是过去）
- `start_hour` 参数此前按 `fcst_hours`（总时长）传入又被截断，对结果完全无效，已移除

### 变更（不兼容）

- 工具签名：去掉 `start_hour`，新增 `period`
- 缓存键改为 `(坐标, 分辨率)`，TTL 10 分钟；同一坐标的不同窗口优先复用
- 离线测试 43 → 52 项

## [0.1.1] - 2026-11-19

### 修复

- 各工具现在只分析调用方请求的 `hours` 窗口。此前 `power_weather_hint` / `wind_solar_snapshot` / `theoretical_power` 会把按整天缓存的数据整段拿去计算，问 6 小时实际分析了 24 小时，事件时间窗与出力汇总都对不上
- `get_dataset` 的 `total_rows` 改为返回缓存中的完整行数；此前误报为本次窗口行数
- `get_dataset` 的 `truncated` 改为表示「返回行数 < 窗口行数」，只反映 `limit` 是否真的截断

### 新增

- `Series.dataset_rows` 记录缓存完整行数，`Series.window(hours)` 按请求时段裁行（缓存本身不变，仍按整天取数以复用额度）
- `get_dataset` 新增 `window_rows` 字段，`note` 会说明窗口余量与截断情况

### 行为变化

- 调用方式不变；返回值多了 `window_rows`，`total_rows`、`truncated` 的语义按上修正
- 若下游代码依赖旧的 `total_rows` 语义，需要相应调整

### 测试

- 离线测试 37 → 43 项，新增窗口语义与缓存口径的回归用例

## [0.1.0] - 2026-11-19

首个版本。

### 新增

- 5 个 MCP 工具：`get_capability`、`power_weather_hint`、`wind_solar_snapshot`、`theoretical_power`、`get_dataset`
- 六类电力场景提示（大风 / 覆冰 / 低温 / 高温 / 强降水 / 云遮挡），带触发条件、证据数值与 `data_gaps`
- 风电与光伏理论出力演示（功率曲线；辐照 × 性能比 × 温度修正）
- 一次取齐 + 整天缓存 + 进程级调用预算 + 要素注册表剔除重试
- DeepSeek Harness 配置型 bundle（`dsh-bundles/tianji-power`）
- 离线测试与真实响应 fixture、stdio 冒烟脚本
