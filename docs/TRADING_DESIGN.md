# 电力交易盘前决策增强（方向 B）设计文档

> **文档状态：设计稿（本设计计划／待实施）。** 本文描述的是尚待施工的方案，不代表任何功能已经实现或已经验证。文中所有规则数值均为**占位待核对**，不是政策事实，不可用于正式申报。
>
> 基线版本：`tianji-power-mcp` 0.5.3（Python ≥3.10，仅依赖 `mcp>=2.0`，stdio 传输）。
> 适用市场：首版仅山西；其他市场首版明确不做。
> 目标：本文可直接作为后续多个版本的施工依据；每个设计点都在附录 A 对应到现有代码的具体模块。
>
> 2026-12-04 修订：9.4 的待拍板事项已全部拍板；新增上游历史 API 可用这一输入，据此新增 `get_history`（3.5）与「历史 API 规格与差异核对清单」（9.5）。历史 API 规格已按官方文档核对（见 3.5 节首行来源与核对日期）；**套餐实际可调用要素仍以控制台详情页为准**，文中凡未由文档给出的细节均显式标注待确认，不杜撰。

## 目录

1. [定位与边界](#1-定位与边界)
2. [四层混合架构](#2-四层混合架构)
3. [新增工具清单](#3-新增工具清单)
   - [3.5 `get_history`（历史取数，官方文档规格）](#35-get_history--历史历史回溯取数官方文档规格已核对)
   - [3.6 工具总表](#36-工具总表)
4. [前置改造项](#4-前置改造项)
5. [rulebook schema 草案](#5-rulebook-schema-草案)
6. [可审计与回测](#6-可审计与回测)
7. [宣传点／卖点](#7-宣传点卖点)
8. [分阶段里程碑](#8-分阶段里程碑)
9. [风险与开放问题](#9-风险与开放问题)
   - [9.4 已拍板（2026-12-04）](#94-已拍板2026-12-04)
   - [9.5 历史 API 规格与差异核对清单](#95-历史-api-规格与差异核对清单官方文档)
- [附录 A：设计点 → 现有代码映射表](#附录-a设计点--现有代码映射表)
- [附录 B：术语表](#附录-b术语表)
- [附录 C：山西占位值待核对清单](#附录-c山西占位值待核对清单)

---

## 1. 定位与边界

### 1.1 定位演变（用户已决策，本设计据此展开）

现状定位写在 `HANDOFF.md:107`：「不做功率预测，只做提示 + 理论出力演示」；代码的同一口径见 `__init__.py:1-4`、`server.py:1-4`、`power.py:1-5`、`pv.py:1-10`、`render.py:198-200`。现有一律把数值称为「理论出力」，并附免责。

用户本次已明确决定向**电力交易决策支持**演进。定位改写为：

> **新的定位：盘前交易决策支持／申报参考。** 在"气象提示 + 理论出力演示"之上，增加**规则化的市场约束**与**确定性的申报参考计算**，帮助交易员在盘前理解气象不确定性对应的敞口；**仍然不做功率预测**，不声称任何预测精度、不输出"预测准确率"类指标。

定位演变不是对旧约束的否定，而是其适用范围的扩展：

| 维度 | 0.5.x 现状 | 方向 B 目标 |
|---|---|---|
| 数值含义 | 理论出力（演示模型） | 理论出力 + **条件化经验区间** + 敞口金额（均为确定性计算） |
| 规则来源 | `hints.py` 内置常量阈值 | 内置阈值 **+** 外部 rulebook（市场规则，占位待核对） |
| 消费者 | 提示阅读者 | 交易员／申报岗（仍须人工决策） |
| 叙事 | `render_report` 字节稳定成稿 | 沿用同一契约，新增交易简报 profile |
| 预测精度声明 | 无 | **仍无**（红线） |

### 1.2 红线（绝对边界，任何实现不得越过）

1. **不声称功率预测精度。** 新增的 P10/P50/P90 是"气象条件化经验区间"（见 2.3），不是统计校准的分位数，不得写出"覆盖率""准确率""置信区间"等措辞；上游无集合预报成员（授权要素清单 `elements.py:25-43` 无任何 perturbed member），无校准基础。
2. **不自动下单。** 不对接交易客户端、不生成可直投的申报报文、不执行任何写操作到外部系统。工具只返回"建议 + 依据"，申报动作由人完成。
3. **不做实时出清。** 不接实时行情、不声称电价预测；负电价／深谷高危窗口只是**基于 rulebook 占位规则的风险标注**。
4. **所有数字由确定性代码产生。** 数值来自 `hints.py` 规则、`power.py`／`pv.py` 物理模型、新建的 `strategy.py` 纯函数；大模型只做叙事与转述，不得改写、四舍五入、补全或推断数字（沿用 `render.py:3-9` 契约与 `server.py:318` 的工具描述）。
5. **凭据不入明文／代码不外依赖。** 沿用 `HANDOFF.md:105,108`：凭据只来自 `.tjweather-rc` 或环境变量；工作区内代码不依赖其他目录。
6. **规则未核对不得当事实。** 所有 rulebook 数值首版一律 `status: placeholder` 且 `source` 含「占位规则，待核对」；输出中必须同时出现 source 标注与"不可用于正式申报"警示。

### 1.3 免责与缺口显性化机制（复用既有通道，不新造）

- 既有通道：`server.py:18-19` 的 `SOURCE` / `DISCLAIMER`，`server.py:81-92` 的 `_envelope()` 统一把 `source`、`disclaimer`、`api` 放在每个成功响应外层；`hints.detect()` 在 `hints.py:181-191` 返回 `data_gaps`。
- 本设计**扩展同一通道**而非另起炉灶：新增 `rulebook_gaps`（占位规则／未生效／字段缺失／快照缺失），与 `data_gaps` 并列进入 `_envelope()` 的 `extra`，并在新 profile 的成稿"数据说明"段固定位置输出（对齐 `render.py:193-200` 现有位置）。
- `data_gaps` 与 `rulebook_gaps` 不得省略、不得由模型概括。模型若补充解读，只能在成稿之外另起说明（沿用 `server.py:318-319`）。
- 免责文本扩展为两段：既有"理论出力非功率预测" + 新增"申报参考基于占位规则，非正式申报指令，须以交易中心正式规则为准"。

### 1.4 地域与市场边界

- 首版只支持山西：rulebook 放在 `rules/shanxi/`，策略引擎按 `market` 枚举拒绝其他市场（见 5.3 校验）。
- 非山西请求返回 `ok: false` 并提示"首版仅支持山西；rulebook 待补充"，而不是静默用占位值计算。
- 单点位起步：沿用 fixture 代表点 `112.55,37.87`（`tests/fixtures/sample.json`），不做区域多站聚合（见 9.3）。

## 2. 四层混合架构

### 2.0 总览

```
L4 叙事层   模型只解读字节稳定成稿；原样转述，数字与警示不得改写
            （沿用 render_profile / day_ahead_trading_brief profile）
                              ▲ markdown + payload
L3 策略层   纯代码：条件化经验区间 P10/P50/P90 → 套考核带 → 申报建议 + 敞口估算
            （新建 strategy.py；每条输出带 rulebook_version + 判据引用）
                              ▲ rows + rulebook
L2 规则层   rulebook 配置化：rules/shanxi/*.json（YAML 表述见 5.2）
            （新建 rulebook.py 加载/校验；热更新不升 MCP 版本）
                              ▲ rows（含 time_init / coverage）
L1 数据层   现有 7 工具 + client.py 取数缓存 + power/pv/daily/hints/derive
            （不改动对外契约；仅做 4.1~4.3 的前置改造）
```

**分层铁律：** 上层只能调用下层确定性接口；L3 不得自行发起 API 请求；L4 不得读取除 profile 输出以外的任何数据源；L2 的规则文件不得包含可执行代码。

### 2.1 L1 数据层（复用，不重建）

- 取数：`client.py` 的 `TianjiClient.series_for_window()`（内部 `_fetch_days()`，`client.py:434-438` 已支持 `t_res=15min`，按天数 ×4 取行），一次取齐 13 个已授权要素（`elements.py:25-43,92-106`）；**现有预报端点**只返回最新起报（08/20 时起报，05:00/17:00 切换）。历史数据由**独立端点** `GET https://api.tjweather.com/v2/history/point` 提供（官方文档规格见 3.5、9.5），不与预报端点混用；本设计的 `forecast_revision` 仍不调用任何 API，只比本地快照。
- 缓存：`client.py:336-386` 内存 TTL 600s + 磁盘缓存（键 `(loc,t_res)`，文件名 `client.py:232-234`，起报翻页即失效，24h 硬上限 `client.py:43`）+ JSONL 额度台账；额度计数在 `client.py:388-394`。历史取数另行设计长期缓存（键含日期区间、不过期失效，见 3.5），不与预报缓存混用。
- 物理模型：`power.py`（三次方／自定义曲线，单机演示口径）、`pv.py`（GHI×PR×NOCT 温度修正，`tilt_gain` 默认 1.0）、`daily.py`（按自然日聚合，`step_hours` 已支持 0.25）、`derive.py`（露点、风切变、蒲福等级、白天判定）。
- 风险提示：`hints.py` 常量阈值表（`hints.py:19-37`）、4 场景灾种集（`hints.py:40-45`）、逐行判据（`hints.py:75-143`）、事件合并与 `data_gaps`（`hints.py:146-192`）。
- 现有 7 个 MCP 工具（`server.py`，设计时的历史清单）：`get_capability`、`power_weather_hint`、`wind_solar_snapshot`、`theoretical_power`、`daily_summary`、`render_report`、`get_dataset`；stdio 入口 `server.py:445-450`。（0.7.1 现状 8 个，新增 `get_rulebook`；本行为方向 B 的基线描述，按时间点保留。）方向 B 的新工具必须继续复用这里的 `_envelope()` / `_error()` / `_window_for()` / `_client()`。

### 2.2 L2 规则层：rulebook 配置化（新模块）

- 目录：`rules/shanxi/`，运行时文件为 JSON（格式取舍见 4.4），YAML 表述见 5.2。
- 内容至少四类：①分时段划分（尖峰／高峰／平段／低谷／深谷，96 点映射表）；②申报约束（申报截止时刻、出力／电量上下限、报价上下限）；③偏差考核（免考核带宽 ±X%、超带单价公式）；④场站约束（检修计划、限电优先级）。另含第五类"不确定度系数"供 L3 使用（5.2）。
- 每个字段带 `source` 标注；首版全部为「占位规则，待核对」。建议获取官方文本的渠道：山西电力交易中心平台的现货交易实施细则、考核细则、月度交易公告及结算细则类文件；山西省发改委／能源局与国家能源局山西监管办公开文件。拿到文本后按附录 C 的替换流程逐字段更新。
- 加载器 `rulebook.py`（计划新建）：`load(market)` → `Rulebook` 数据类；`validate()` 逐字段校验，失败 **fail-fast** 抛 `RulebookError("field=<路径>: <原因>")`；`check_effective()` 返回生效状态与缺口；`diff(old, new)` 供 6.3 使用。
- **热更新规则：** 修改 `rules/shanxi/*.json` 不升 MCP 版本；每次加载计算 `rulebook_version` 与 `content_hash` 并随输出返回。代码（含加载器／策略／工具）变更走既有版本纪律：一个版本号写 `pyproject.toml` / `__init__.py` / bundle `package.json` 三处 + git tag + CHANGELOG（`CHANGELOG.md:5`、`HANDOFF.md:113`）。

### 2.3 L3 策略层：纯代码策略引擎（新模块 `strategy.py`）

**输入：** 逐时行 `rows`（来自 L1，含 `time`、气象要素、`time_init`）、`Rulebook`、场站参数（`capacity_mw`、功率曲线）；不接外部行情。

**第一步，P50 基准：** 对每行用 `power.pu_from_wind/pu_from_curve` 与 `pv.pu_from_ghi` 算理论出力，按时段表聚合成 96 点（1h 模式 1 行映射为 4 点，见 4.1），得到 P50 电量序列。

**第二步，条件化经验区间（P10/P90）：** 逐点计算一个不确定度系数 `k ∈ [0, k_cap]`（系数表来自 rulebook，**占位待核对**），四个触发条件：

| 条件 | 判据（复用现有代码） | 系数字段（占位） |
|---|---|---|
| ① 功率曲线陡峭段 | `cut_in < hub_ws < rated`；`power.py:29` 的三次方使 `dpu/dws = 3ws²/(rated³−cut_in³)`，风速误差被放大 | `steep_segment_factor` |
| ② 接近切出 | `hub_ws ≥ 0.8 × cut_out`（沿用 `hints.py:98-100` 的"接近切出"判据） | `near_cutout_factor` |
| ③ 碎云 | `0.3 < cldt < 0.8`（日照时段用 `derive.apparent_daytime()`，`derive.py:59-61`） | `broken_cloud_factor` |
| ④ lead-time 增长 | 按距起报天数 D+1 < D+2 < D+3 线性增长（无集合预报，仅经验近似） | `lead_time_growth_per_day` |

`k = min(k_cap, Σ触发系数 + lead_time_growth × 天数)`；`P10 = P50 × (1−k)`、`P90 = P50 × (1+k)`（下限 0）。这些是**经验带宽**，不是统计分位数；成稿与 payload 中必须写明该口径与"上游无集合预报"。

> **历史回测的云量口径（按订阅路由，2026-12-04）：** `hist_sub_id`（9 要素）没有云量，条件③碎云判据只能降级为 **`ssrd` 时序变率代理**（逐时辐照波动幅度，标 `proxy: true`）；`hist_sub_id2`（全要素，单次 ≤10 天）有真实 `cldt`/`cldh`/`cldm`/`cldl`，可直接按 `0.3<cldt<0.8` 计算 `broken_cloud_factor`。前向盘前仍用预报侧 `cldt`；两种历史口径分别标注，不得混算。

> **全要素订阅的数据地基（仅 `hist_sub_id2` 路由可用，控制台截图 2026-12-04）：** ①多层风廓线 `ws30m`~`ws170m`／`wd30m`~`wd170m`（约每 5m 一层）可用于 `derive.wind_at_height()` 轮毂风速外推误差的**直接校准**，是后续向偏差修正演进的关键数据（仅≤10 天窗口）；②`ddsf_ave`（散射）/`bdsf_ave`（直接）支持**真散射分离 POA 回测**，优于当前 `pv.py` 的 Erbs 经验分离与 `tilt_gain=1.0` 保守口径；③`dpt2m`/`t2m`/`rh2m` + `prei`/`pres` 可强化覆冰**组合代理**判据（用户口径：`prei` 为固态降水，与覆冰不等价）。

**分位数口径的演进路径（历史 API 接入后）：** **0.7.0 首版仍为气象条件化经验近似**，不声称统计意义。历史 API 的端点／参数／分辨率／计费已按官方文档核对（3.5、9.5）；**待 3.5 的历史取数能力落地、且控制台确认已申请套餐包含可用的实测／再分析风速辐照要素后**，可升级为基于"历史预报 − 实测"误差统计的分位数，列入后续里程碑或 0.9.0 后规划。**0.9.0 收口状态：该升级仍是后续规划，本版未实现**（见 8.1）。这是本设计向真实功率预测靠拢的**唯一合规路径**，即便升级，定位仍为**交易决策支持**，不声称预测精度、不自动下单。在升级完成前，不得把 P10/P50/P90 表述为"预测区间"或"置信区间"。

**第三步，套考核带：** 以申报电量 `Q_dec`（默认取 P50，可按风险偏好选 P10/P90，参数显式）为基准，按 rulebook `deviation.tolerance_band_pct`（**占位待核对**）算免考核区间 `[Q_dec×(1−b), Q_dec×(1+b)]`；逐时段判 P10/P50/P90 是否越带，越带电量 `= max(0, |Q_x−Q_dec| − b×Q_dec)`；超带电费按 rulebook 的结构化公式（系数占位）估算。

**第四步，输出：** 每段与全日的申报建议（电量 MWh、可选报价区间、推荐分位）、P10/P50/P90 电量、**敞口金额估算**（三档超带电费，明确标注为估算、非结算值）、`rulebook_version` + `content_hash` + 判据引用列表（字段名 + 是否占位 + 触发条件）。判据引用形如：`{rule:"deviation.tolerance_band_pct", value:5.0, placeholder:true, source:"占位规则，待核对"}`。

**纯函数纪律：** `strategy.py` 不读写文件、不取数、不打日志到外部、不依赖墙钟（时间来自行内 `time` 与 rulebook `effective_date`）；同一输入必得同一输出，便于金样本锁定。

### 2.4 L4 叙事层（沿用既有契约）

- 模型**只解读** profile 产出的字节稳定 markdown；沿用 `render.py:3-9` 的四条契约：纯函数、不写渲染时间、改格式升 `format_version` + 金样本 + CHANGELOG、要点由规则计算。
- 沿用 `server.py:318-319` 的工具描述：「**成稿请原样转述给用户，数字与警示不得改写删减**；如需补充解读，请在成稿之外另起说明」。新 profile `day_ahead_trading_brief` 必须在描述中重复这句话。
- 成稿固定段序：标题 → 起报／窗口 → 时段表 → 要点（规则计算）→ **规则依据（rulebook_version / content_hash / source）** → 数据说明（`data_gaps` + `rulebook_gaps` + 免责）。
- profile 返回 `markdown` 与结构化 `payload`（对齐 `render.py:202-211`），供非 LLM 消费者与回测复用。

## 3. 新增工具清单

> 签名为草案；实现时以 `@server.tool(description=...)` 注册（`server.py:104` 等），并统一走 `_envelope()` / `_error()`。所有输出携带 `rulebook_version`、`content_hash`、`data_gaps`、`rulebook_gaps`。所列"额度代价"按 `client.py:388-394` 的调用计数口径，缓存命中为 0 次。

### 3.1 `get_rulebook` — 查看当前生效规则（零额度）

```python
@server.tool(description="查看当前生效的规则版本、96 点时段表、申报与考核参数及 source 标注。占位规则，不可用于正式申报。零额度。")
def get_rulebook(market: str = "shanxi") -> dict: ...
```

- **输入：** `market`（首版仅 `shanxi`；其他值返回错误并列出支持清单）。
- **输出：** `ok`、`source`、`disclaimer`、`rulebook_version`、`content_hash`、`effective_date`、`status`（`placeholder` / `provisional` / `official`）、`time_segments`（含完整 96 点表）、`declaration`、`deviation`、`station`、`uncertainty`、`source_notes`（逐字段标注）、`rulebook_gaps`（如"规则为占位，待核对"）、`load_errors`（若加载失败则 `ok:false` 并指明字段路径）。
- **额度代价：** 0（只读本地文件）。
- **离线测试：** 用 `tests/fixtures/rulebook_shanxi_placeholder.json` 加载，金样本锁定字段顺序与占位标注；篡改任一必填字段后应 fail-fast 并报出路径；非 `shanxi` 的 market 返回错误。
- **前置改造：** 4.4 的 JSON 加载方案；rulebook.py 校验器。
- **注意：** 不返回"上期规则""规则变化"列——本服务沿用无参考期口径；变化摘要由 6.3 的显式 diff 提供。

### 3.2 `forecast_revision` — 日内预期差信号（零额度）

```python
@server.tool(description="零额度：本地对比最新起报与上一期起报快照，输出风速/辐照/理论电量 ΔMWh 与爬坡时刻漂移，包装为日内预期差信号。无上一期快照时只报告缺口，不发真实请求。")
def forecast_revision(
    location: str,
    hours: int = 24,
    t_res: str = "1h",
    capacity_mw: float = 5.0,
) -> dict: ...
```

- **输入：** 坐标、`hours`（默认 24）、`t_res`、`capacity_mw`；无 `period` 参数（对齐两期同长度窗口，避免窗口差被误读为预报修正）。
- **输出：** `latest_run_init`、`previous_run_init`、`d_ws100m`（m/s，均值/峰值 Δ）、`d_ssrd`（W/㎡）、`d_energy_mwh`（风电/光伏分列，单位 MWh）、`ramp_shift_minutes`（晚高峰爬坡时刻漂移）、`signal`（如"出力上修/下修/基本持平"的**规则判定**，由确定性阈值产生）、`data_gaps` / `rulebook_gaps`（含"上一期快照缺失"分支）、`disclaimer`（"非预测更新，仅为本地两期起报对比"）。
- **额度代价：** 0——两期都必须来自本地缓存；**禁止**因缺快照而回源取数（否则违背零额度承诺）。首次运行必然缺上一期，直接返回缺口说明。
- **缓存改造（关键前置）：** 现 `client.py:359-386` 的 `_load_disk()` 一旦发现 `run_time_init` 与估计起报不一致就返回 `None`，旧快照被覆盖；`_save_disk()` 用固定文件名 `client.py:232-234`，翻页即覆盖。计划改造为：写入新一期前，把现有条目原子复制为 `.runtime/snapshots/<loc>_<t_res>/<run_init>.json`，仅保留最近 N 期（建议 N=2，可配置），主缓存键不变；内存侧同步保留 `prev_series`。快照同样受凭据目录锚定（`RUNTIME_ROOT`），不入版本库、不含凭据。
- **离线测试：** fixture 提供 `run_init` 相邻两期的 `rows`（复用 `sample.json` 结构，复制并整体偏移风速/辐照造出已知 Δ），校验 Δ 数值、爬坡漂移、缺快照分支；金样本锁定输出；0 次真实请求。
- **前置改造：** 4.2 快照保留；4.1 15min 贯通（若 `t_res=15min`）。

### 3.3 `trading_snapshot` — 盘前交易快照（独立新工具，已定）

```python
@server.tool(description="按山西 96 点时段表聚合风光理论出力与电量，标注负电价/深谷高危窗口与晚高峰净负荷爬坡；规则为占位待核对，零额外额度（复用缓存）。")
def trading_snapshot(
    location: str,
    period: str = "明天",
    t_res: str = "15min",
    capacity_mw: float = 5.0,
    pr: float = 0.82,
    tilt_gain: float = 1.0,
    hub_height: float = 100.0,
    curve: list[list[float]] | None = None,
    rulebook_version: str = "",
) -> dict: ...
```

- **输入：** 坐标、人话时段（`_window_for()` 解析，`server.py:54-67`）、分辨率、风光参数、`rulebook_version`（可选，指定历史版本快照；留空取当前生效）。
- **输出：** `window`（对齐 `daily_summary` 的 `server.py:304-309`）、`segments`（按尖峰/高峰/平段/低谷/深谷分组的 96 点电量 MWh、理论出力均值/峰值、P10/P50/P90）、`flags`（负电价风险窗口、深谷高危窗口、晚高峰净负荷爬坡时刻与幅度——**均由规则从数据计算**）、`load_index`（见 4.3 的 HDD/CDD/体感温度，占位阈值）、`rulebook_version` + `content_hash` + 判据引用、`data_gaps` / `rulebook_gaps` / `disclaimer`。
- **额度代价：** 首次调用按窗口取数 1 次；同坐标同分辨率后续调用缓存命中 0 次（与 `get_dataset` / `daily_summary` 共用缓存）。**不因 96 点聚合而多发请求**：聚合在 L3 本地完成。
- **形态已定（2026-12-04 拍板）：独立新工具，不扩展 `daily_summary`。** 理由：`daily_summary` 已有金样本与稳定契约（`server.py:247-255`、`render.py` 金样本），扩展会破坏字节稳定性；独立工具保持旧工具零回归。此决策已记入 9.4，实现阶段不得改为扩展 `daily_summary`。
- **离线测试：** 用 sample fixture 按 15min 重采样（本地插值生成，不发请求）验证 96 点映射、时段边界、flags 触发；校验 P10≤P50≤P90；金样本锁定。
- **前置改造：** 4.1 15min 端到端贯通；4.3 负荷指数；rulebook 加载。

### 3.4 `render_report` 新 profile：`day_ahead_trading_brief`

```python
PROFILES["day_ahead_trading_brief"] = {
    "version": 1,                      # format_version = 1
    "title": "日前交易盘前简报",
    "description": "按山西时段表给出 96 点申报参考、P10/P50/P90、敞口估算与规则依据；"
                   "占位规则，不可用于正式申报。**成稿请原样转述给用户，数字与警示不得改写删减**。",
    "render": _day_ahead_trading_brief,
}
```

- **输入：** `render_report` 现有参数（坐标／`period`／风光参数）+ 新增 `t_res="15min"`、`rulebook_version=""`；profile 名显式指定。
- **实现注记（0.7.0）：** 实际实现默认 `t_res="1h"`：当前订阅仅授权 1h（`15min` 上游报 `20010` 未授权），工具层对 15min 请求回退到 1h；15min 端到端贯通排期 0.8.0。上方设计原文不变，此处只标注实现差异。
- **输出：** 字节稳定 markdown + `payload`（`segments`、`strategy`、`rulebook_version`、`content_hash`、`judgements`、`data_gaps`、`rulebook_gaps`）。固定段序见 2.4。
- **额度代价：** 复用缓存，0 次（必要时仅首次取数 1 次）。
- **离线测试：** 新增金样本 `tests/fixtures/render_day_ahead_trading_brief.golden.md`；CI 看护；改格式升 `format_version` + 重做金样本 + CHANGELOG（`CHANGELOG.md:41`）。
- **前置改造：** 2.2/2.3 模块就绪；4.1 15min 贯通。

### 3.5 `get_history` — 历史／历史回溯取数（官方文档规格已核对）

> **规格来源：官方历史 API 文档 <https://www.tjweather.com/info/doc/download/api/history/instruction.html>，核对日期 2026-12-04。** 另参考其链接的要素说明页 <https://www.tjweather.com/info/doc/factor/tj1hcn.html>（数据集要素表；命名与 API 示例不同，见对照表）。以下参数名、返回字段、约束与计费均来自上述页面；页面未给出的细节显式标注「待确认」，不杜撰。

**端点与鉴权**

- `GET https://api.tjweather.com/v2/history/point`（文档 cURL / Python / JavaScript 三处示例一致）。
- 必填鉴权：`key`（AppKey）+ `subscriptionId`（API 访问标识）。现有预报请求已带这两个参数（`client.py:461-462`）；历史 API 的 AppKey／订阅 ID 是否与预报同一套凭据，以控制台「我的 API → 历史预测」为准（待确认）。
- **接入注意：** 现有 `base_url = https://api.tjweather.com/v2`（`config.py:26`），且 `_request()` 直接把 query 拼到 base_url（`client.py:400`）。历史端点需让请求层支持指定 endpoint path，不能简单复用预报 URL。

**请求参数（文档「5.1 请求参数」原表）**

| 参数名 | 类型 | 默认值 | 必填 | 说明（文档口径） |
|---|---|---|---|---|
| `key` | 字符串 | 无 | 是 | AppKey |
| `loc` | 字符串 | 无 | 是 | 位置坐标「经度,纬度」 |
| `baseTime` | 字符串 | 当前可用起报 | 是 | 起报时间，格式 `yyyyMMddHH`，北京时间 |
| `fcst_days` | 整数 | 10 | 否 | 查询天数 |
| `fcst_hours` | 整数 | 0 | 否 | 时长参数（与 `fcst_days` 配合为 x天x小时；官方文档"起报时次"表述为错误，用户确认 2026-12-04，实测行数佐证） |
| `fields` | 字符串 | 无 | 否 | 逗号分隔的要素列表；每请求最多 20 项 |
| `t_res` | 字符串 | 1h | 否 | 文档列 `1h` / `15min`；**用户确认（2026-12-04，口径为用户所知，非控制台截图）：历史套餐实际仅 `1h` 可用，`15min` 请求预期被拒**。客户端应直接拦截 `t_res != 1h`，不发请求、不耗额度 |
| `tz` | 整数 | 8 | 否 | 时区，东八区为 8 |
| `subscriptionId` | 字符串 | 无 | 是 | API 访问标识 |
| `timeStart` | 字符串 | 无 | 否 | 返回数据开始时间（**文档未给出格式，待联调确认**） |
| `timeEnd` | 字符串 | 无 | 否 | 返回数据结束时间（**文档未给出格式，待联调确认**） |

**约束（文档已给）**

- 坐标范围：经度 73.5~135.5、纬度 3.5~53.6；目前仅中国区。
- 历史数据自 **2025-01-01** 起至今；可选最晚日期为"最新可用起报日"；**具体数据延迟／更新时间文档未给，待实测确认**。
- `baseTime` 格式 `yyyyMMddHH`（如 `2026090108` 表示 2026-09-01 08 时起报），**当前使用北京时间 UTC+8**，支持 08/20 两个起报时次；UTC 支持规划中。
- 预报天数套餐 10 / 15 / 30 / 45 天；试用版仅能选 1 个天数，付费版可多选；页面「查询天数」上限按套餐（示例提示「不能超过 15 天」）。
- 每个请求最多 20 个气象要素；链接按「日期范围 × 起报时次」逐条生成——**7 天 × 2 时次 = 14 条链接，每条链接即一次 API 调用**（额度按此计算）。

**返回与错误码**

- 返回 JSON：`code`（200 成功）、`message`、`data`；`data.units` 为字段→单位映射，`data.data` 为按时间升序的行数组，`data.data[].time` 为带时区的 ISO 串（示例 `2026-05-01T09:00+08:00`），`data.time_init` 为本次起报时间。该结构与现有 `client.py:490-499` 的行合并逻辑一致，可复用。
- 文档错误码：`500`/`10001` 服务异常、`10005` 额度限制、`10006` 数据时效、`10012` 非法 AppKey、`20001` 缺必选参数、`20003` 要素未订阅、`20007`/`20008` 经纬度超范围、`20009` 天数超限、`20014` API 未启用。现有 `_request()`（`client.py:414-430`）已覆盖 10005/10012/20001/20003/20009；需新增 10006/20007/20008/20014 与 500/10001 的映射／重试策略。

**工具签名草案与复用关系**

```python
@server.tool(description="历史气象数据取数：按日期区间与起报时次返回逐时行与覆盖情况，供回测与误差统计复用；双订阅自动路由，按链接调用次数计费，真实调用需按次授权。")
def get_history(
    location: str,
    start_date: str,                   # ISO 日期，工具层转写为 baseTime
    end_date: str,
    init_hours: list[int] | None = None,  # 默认 [8, 20]，须按套餐校验
    t_res: str = "1h",                # 两订阅均仅 1h（hist_sub_id2 实测 20010 拒 15min，2026-12-04）
    fields: list[str] | None = None,
    limit: int = 0,                    # >0 截断返回行数
    subscription: str = "auto",        # auto | hist_sub_id | hist_sub_id2
) -> dict: ...
```

> **分辨率边界（用户确认 2026-12-04）：** `hist_sub_id` 实际仅 `1h` 可用，客户端对其 `t_res != "1h"` 直接报错拦截、不发请求、不耗额度；`hist_sub_id2` 实测亦仅 1h（`t_res=1h` 成功返回 32 行 data，`15min` 被拒 HTTP 403 / `code=20010`「时间分辨率未授权」，2026-12-04 实测）；客户端对**两个订阅**的 `t_res != "1h"` 都直接拦截、不发请求、不耗额度；错误码 `20010` 不在官方文档清单，需新增 client 映射（fail-fast 不重试）。

**双订阅路由（2026-12-04 用户确认 + 控制台要素截图）**

- `.tjweather-rc` 现有 `hist_sub_id`（9 要素、长档案、仅 1h）；用户已新增 `hist_sub_id2`（**全要素**，但**单次查询跨度上限 10 天**；用户明确：这是单次查询跨度上限，档案自 2025-01-01 起可任意滚动取，**不是只能查最近 10 天**）。设计需在配置读取层支持 `hist_sub_id2` 键（与 0.5.x 无关，仅写设计，实施时按既有凭据发现机制 `HANDOFF.md:105,108` 处理，不落明文）。
- 路由规则（`subscription="auto"`）：①长跨度（>10 天）且只需 9 项粗要素 → `hist_sub_id`；②短窗口（≤10 天）且需要云量／覆冰／多层风廓线／散射直接辐射等全要素 → `hist_sub_id2`；③`fields` 含 `hist_sub_id` 清单外要素时**必须**路由 `hist_sub_id2`，否则按 20003 拒权处理；④用户显式指定订阅时，仍校验跨度与要素是否越界，越界则 fail-fast 说明原因。
- 缓存键**必须纳入订阅标识**：同一 `(loc, t_res, 日期区间, baseTime, fcst_hours)` 在两个订阅下返回的要素集不同，不得共用缓存条目；额度台账（JSONL）同样按订阅分账。
- 查询跨度限制在工具层前置校验：`hist_sub_id2` 的 `end_date - start_date > 10` 天直接拒绝并提示"分块滚动回测"（见 9.3），不发请求。

- client 层对应方法（计划）：`series_for_history(location, base_time, fields, fcst_days, fcst_hours, t_res, time_start="", time_end="")`，按「日期 × 起报时次」拆链接、逐条请求、合并行；沿用 `elements.py:123-141` 的别名解析，但**历史要素白名单单独维护**（见对照表），禁止直接把 `elements.ALL_FIELDS` 当作历史可调用清单。**该白名单按控制台 2026-12-04 实测清单初始化为 9 个码：`t2m`、`rh2m`、`psz`、`tp`、`ssrd`、`ws10m`、`ws100m`、`wd100m`、`wd10m`**；仍保留现有 `20003` 运行时动态剔除兜底（`client.py:467-477`）以应对套餐变更，但不得在请求里加入清单外要素。
- 缓存：沿用内存 + 磁盘两级思路，但键须含 `loc`、`t_res`、日期区间、`baseTime` 与 `fcst_hours`，且**不因起报翻页失效、不套 24h 硬上限**（`client.py:43`），落盘长期复用；额度台账（JSONL）区分预报／历史调用。
- 输出：`rows` + `coverage`（对齐 `client.py:693-717`）+ `quota_usage`（链接数、实际调用数、套餐上限）+ 外层 `_envelope()` 的 `source` / `disclaimer` / `api`；保留响应里的 `time_init` 作为起报时刻，不用作"最新起报"失效依据。
- **额度代价：按链接调用次数计费**（试用版 1000 次访问额度、5 QPS、30 天有效期；付费版按需定制）。一次 N 天 × M 起报时次 = N×M 次调用；缓存命中 0 次。真实调用需用户按次授权（见 8.1、9.3）。

**与现有 13 要素的命名／口径对照（client 层映射点）**

| 用途 | 现有预报码（`elements.py:25-43`） | 历史文档出现的码 | 差异 | 接入时的映射／转换点 |
|---|---|---|---|---|
| **白名单总览 · `hist_sub_id`（控制台 2026-12-04）** | 预报 13 项 | 9 项：`t2m`/`rh2m`/`psz`/`tp`/`ssrd`/`ws10m`/`ws100m`/`wd100m`/`wd10m` | **共同 8 项**：`t2m`/`rh2m`/`psz`/`tp`/`ssrd`/`ws10m`/`ws100m`/`wd100m`；**该订阅独有**：`wd10m`；**该订阅缺**：`cldt`/`cldh`/`cldm`/`cldl`/`pres` | 该订阅白名单按 9 项初始化，保留 `20003` 动态剔除兜底；不要把预报 13 项整体下发 |
| **白名单总览 · `hist_sub_id2`（控制台截图 2026-12-04）** | 预报 13 项 | 全要素，**完全覆盖预报 13 项并大幅超出**；关键独有项：`prei`/`preg`/`prer`、`cldt`/`cldh`/`cldm`/`cldl`、`ddsf_ave`/`bdsf_ave`、`gust`/`cape`/`qnh`/`slp`/`dpt2m`、`TMPsfc`/`DLWRFsfc`、`u10m`/`v10m`/`u100m`/`v100m`、`t70m`、`base_reflectivity`/`max_reflectivity`、`dust_conc`、**多层风廓线 `ws30m`~`ws170m` 与 `wd30m`~`wd170m`（约每 5m 一层）** | 覆盖云量、覆冰、散射/直射分离、多层风——此前因 `hist_sub_id` 缺要素而降级的多项判据可在该订阅下恢复 | 单订阅白名单按字段族维护；**单次查询跨度 ≤10 天**；分辨率仅 1h（实测 20010 拒 15min）；缓存键含订阅标识 |
| 气温 | `t2m`（°C） | API 示例 `t2m`；数据集表 `t2mz`（K）；控制台已授权 `t2m` | 示例与控制台同码；数据集表为开尔文 | 直接用 `t2m`；`t2mz` 不在授权清单，无需做 K→°C 映射 |
| 风向（10m） | 预报无 `wd10m` | 控制台已授权 `wd10m`（历史独有） | 历史端点多出 10m 风向 | 只用于历史侧叙事；不要回流到预报工具请求 |
| 湿度 | `rh2m`（%） | 示例 `rh2m`；数据集表同码同单位 | 一致 | 直接映射 |
| 风速／风向 | `ws10m`/`ws100m`/`wd100m`（风速+风向） | `hist_sub_id`：示例 `ws10m`/`ws50m`，控制台授权 `ws10m`/`ws100m`/`wd100m`/`wd10m`；`hist_sub_id2`：另有 `u10m`/`v10m`、`u100m`/`v100m`、`t70m`、`gust` 与 `ws30m`~`ws170m`／`wd30m`~`wd170m` 多层廓线 | `ws50m` 文档示例有、两订阅清单均无；多层风廓线仅 `hist_sub_id2` 可用 | `hist_sub_id` 只用 4 个已授权码；`hist_sub_id2` 可用多层廓线**直接校准轮毂外推误差**（见 2.3、6.2）；两订阅均不发 `ws50m` |
| 辐照 | `ssrd`（W/㎡） | `hist_sub_id`：`ssrd`；`hist_sub_id2` 另有 `ddsf_ave`（散射）、`bdsf_ave`（直接）、`DSWRFsfc`/`DLWRFsfc`、`USWRFsfc`/`ULWRFsfc` | 只有 `hist_sub_id2` 支持真散射/直射分离 | `ssrd` 直接映射；`ddsf_ave`/`bdsf_ave` 可做 POA 回测（优于 Erbs 经验分离，见 2.3、6.2）；单位与时区对齐仍需实测 |
| 降水 | `tp`（mm/hr，小时率） | 数据集表 `PRATEsfc`（kg/m²/s） | 单位与口径不同 | 需转换为 mm/hr（1 kg/m² ≈ 1 mm 水柱，乘以 3600），并确认是瞬时率还是累积；`daily.py` 的"求和"口径不得直接套用 |
| 降雪／固态水 | `pres`（mm，小时量／累积量待实测确认） | `hist_sub_id` 无；`hist_sub_id2` 有 `pres`、`prer`、`preg`、`prei`（控制台标签「降冰量」） | 仅全要素订阅可取；`prei` 语义＝**固态降水，不等价于覆冰**（用户口径 2026-12-04，控制台标签语义待官方文档核实） | 固态降水本身可回测（低温环境／积雪遮挡）；覆冰判定仍走组合代理（见 9.1），不得把 `prei` 当覆冰实况 |
| 露点／覆冰代理 | `dpt2m` 现为未授权（`elements.py:51-53`） | `hist_sub_id` 无；`hist_sub_id2` 有 `dpt2m`、`t2m`、`rh2m`、`prei`/`pres`/`prer` | 仅 `hist_sub_id2` 可回测组合代理判据；直接覆冰证据（液态水含量／冻雨／冰厚）两个订阅都没有 | 按 `hints.py:102-108` 的代理思路强化版回测：低温 + 高湿 + 固态降水 occurring；标注 `proxy: true`，不声称冰厚（见 9.1） |
| 云量／气压 | `cldt`/`cldh`/`cldm`/`cldl`（0~1）、`psz`（Pa） | `hist_sub_id` 只有 `psz`；`hist_sub_id2` 四云量齐全 | 按订阅区分：长窗口 `hist_sub_id` 缺云量，短窗口 `hist_sub_id2` 有真实 `cldt` | `hist_sub_id2` 路径用真实 `cldt` 计算 `broken_cloud_factor`；仅 `hist_sub_id` 长窗口路径降级为 `ssrd` 时序变率代理（见 2.3、6.2） |
| 时间 | `time` 为 ISO 串（含 +08:00） | 示例同为 ISO 串 | 一致 | 复用 `window.CST` / `derive` 解析 |
| 时长参数（`fcst_hours`，原标"起报时次参数"） | 现有 `fcst_hours=0` 固定，语义为"总时长／从起报+1h 起"（`client.py:5,458`） | 文档称 `fcst_hours` 为"起报时次"，示例取 8；**实测（2026-12-04）证明文档表述错误**：`fcst_days=1`+`fcst_hours=8`+`t_res=1h` 返回 32 行、起报+1h 起至起报+32h | **语义一致（冲突已解除）** | 直接按总时长映射，不再当起报时次；缓存键保留 `fcst_hours` |

- **离线测试：** fixture 按文档返回结构（`code`/`data.units`/`data.data[]`/`data.time_init`）构造；校验 `baseTime` 格式、`tz=8`、坐标范围、20 要素上限、链接数 = 日期数 × 起报时次数、字段映射与单位转换、`limit` 截断、同区间二次调用缓存命中（0 次真实请求）、错误码映射；金样本锁定；CI 零联网。
- **前置改造：** `client.py` 支持指定 endpoint path → 历史专用要素白名单与映射 → 长期缓存键 → 额度台账与错误码扩展；排期见 8.1（计划 0.8.0）。

### 3.6 工具总表

| 工具 | 定位 | 额度（缓存命中／冷启动） | 主要前置改造 |
|---|---|---|---|
| `get_rulebook` | 规则查询 | 0 / 0 | rulebook.py + JSON 规则文件 |
| `forecast_revision` | 预期差信号 | 0 / 0（缺快照则不取数） | 起报快照保留 |
| `trading_snapshot` | 盘前快照 | 0 / 1 | 15min 贯通、rulebook、负荷指数 |
| `render_report(day_ahead_trading_brief)` | 字节稳定成稿 | 0 / 1 | 以上全部 + 金样本 |
| `get_history` | 历史取数（官方文档规格已核对） | 缓存命中 0；冷启动**按链接调用次数计费**：N 天 × M 时次 = N×M 次（试用版额度 1000 次／30 天／5 QPS，付费版定制） | client 支持 endpoint path、历史专用要素白名单与映射、长期缓存、额度台账与错误码扩展 |

> 现有 7 个工具保持对外签名与成稿不变；新工具是增量注册，工具总数计划由 7 增至 11（`render_report` 只加 profile 不新增注册）。`get_history` 的注册以控制台实际要素／套餐授权核实为前提（规格本身已核对，见 3.5/9.5）。

## 4. 前置改造项

> 以下均属**本设计计划／待实施**，不改动现有对外契约（除显式说明的参数新增）。

### 4.1 15min 步长端到端贯通（0.6.0）

现状：`client.py:434-438` 已按 `t_res=15min` 取 4 倍行；`daily.py:8,116,129,140-151` 已用 `step_hours=0.25`；但 `power.simulate()`（`power.py:47-104`）与 `pv.simulate()`（`pv.py:53-112`）内部按"每行 1 小时"累计，`theoretical_power` 工具（`server.py:198-244`）未暴露 `t_res`。

计划改动：

1. `power.simulate()` / `pv.simulate()` 新增 `step_hours: float = 1.0`；能量累计改为 `mw * step_hours`，`hours` 改为 `行数 × step_hours`，`zero_hours` / `cut_out_hours` 同步乘步长；`mean_mw` 仍按总能量 / 小时数。
2. **修复 `daylight_hours` 口径 bug：** `pv.py:74` 当前 `daylight_hours += 1`（行数，15min 下会把 4 行算成 4 小时）；`daily.py:105` 的 `daylight += 1`、`daily.py:186` 的 `daylight_hours: len(lit)` 同属"行数冒充小时数"。计划统一改为按 `step_hours` 计小时（`+= step`、`round(len(lit)*step, 2)`），`mean_mw_daylight` 用新小时数作分母。
3. `theoretical_power` 新增 `t_res="1h"`（与 `daily_summary` 的 `server.py:270` 一致），计算 `step_hours = 0.25 if 15min else 1.0` 并透传；`get_dataset` 已有 `t_res`（`server.py:389`），无需改。
4. `check_params()`（`power.py:107-115`、`pv.py:115-125`）增加 `step_hours ∈ {0.25, 1.0}` 校验。
5. 验收：同一窗口的 1h 与 15min 理论电量一致（误差 ≤ 0.1 MWh），`daylight_hours` 一致；新增金样本锁定；离线测试为主，真实请求 0～1 次。

### 4.2 缓存保留上一期起报（0.6.0 改造，0.8.0 消费）

见 3.2 的缓存改造说明。要点：现有失效策略（`client.py:370-371`）保证"最新"正确，方向 B 需要额外保留"上一期"作为对比基准；两者不冲突——主缓存仍按起报失效，归档快照只读不写。存储上限 N=2；`DISK_CACHE_MAX_AGE_SECONDS=86400`（`client.py:43`）对快照同样适用；不新增 API 调用。

### 4.3 负荷侧指数（0.9.0 已实现，零新数据）

在 `derive.py` 增加纯函数（只用已授权 `t2m` / `rh2m` / `ws10m`）：

- `hdd(t2m, base=18.0)`：`max(0, base − t2m)`；`cdd(t2m, base=26.0)`：`max(0, t2m − base)`。基准温度 **占位待核对**，已写入 rulebook 并可在 `trading_snapshot` 调用时覆盖。
- `apparent_temperature(t2m, rh2m, ws10m)`：Steadman 经验式体感温度（℃）——`td = derive.dew_point(t2m, rh2m)`，`e = 6.105*exp(17.27*td/(237.7+td))`（由露点反推水汽压，hPa），`AT = t2m + 0.33*e − 0.70*ws10m − 4.00`；不含辐射与服装修正，**internal/experience 占位待核对**，只用于叙事辅助，不声称人体舒适度或负荷预测。三个入参任一为 `None` 时返回 `None`，不静默补 0。
- 按 96 点聚合为 `load_index`，供 `trading_snapshot` 的"晚高峰净负荷爬坡"标注使用（爬坡仍由风光理论出力差值计算，负荷指数只作背景，`_RAMP_PROXY` 已同步）。`load_index` 为 12 键紧凑对象：`points` / `step_hours` / `hdd_base_c` / `cdd_base_c` / `hdd_mean_c` / `cdd_mean_c` / `hdd_degree_hours` / `cdd_degree_hours` / `apparent_temperature_c{mean,min,max}` / `placeholder` / `source` / `note`；度时 = Σ逐点值 × `step_hours`，fixture 默认 `points=96`、`step_hours=0.25`。基准温度优先级：显式入参 > `rulebook.load_index` > 默认 18 / 26；body 中原「负荷侧指数未实现」缺口改为该紧凑对象 + 内部占位 / 非官方 / 非负荷预测警示，旧顶层键集合不变。

### 4.4 依赖与文件格式（2026-12-04 已定口径）

最终口径：**仓库内人工维护 YAML，构建时转换为 JSON，运行时只读 JSON。**

- 人工维护源：`rules/shanxi/rulebook.source.yaml`（5.2 的 YAML 表述），是人写、人审、带「占位待核对」注释的唯一维护入口。
- 构建产物：`rules/shanxi/rulebook.json`，由 `scripts/rulebook_to_json.py` 从 YAML 转写，运行时 `rulebook.py` 用标准库 `json` **只读加载**，不解析 YAML。CI 应校验"YAML 转写结果与仓库内 JSON 一致"，防止两边漂移。
- 依赖边界：项目运行依赖仍只有 `mcp>=2.0`（`pyproject.toml:14`）。转换脚本所需的 YAML 解析依赖属于**构建期工具依赖**，只在构建／CI 环境安装，**不写入 `[project].dependencies`、不进入 bundle 运行时依赖声明**；不改变现有零新增运行依赖的纪律。
- 该取舍已拍板（9.4 第 1 项），实现阶段不再评估"直接加载 YAML + PyYAML 运行依赖"方案。

### 4.5 新模块清单与依赖方向

| 新文件（计划） | 职责 | 依赖 |
|---|---|---|
| `src/tianji_power_mcp/rulebook.py` | 加载、校验、生效期检查、diff | 标准库 `json` / `dataclasses` |
| `src/tianji_power_mcp/strategy.py` | 条件化区间、考核带、敞口、判据引用 | `rulebook`、`power`、`pv`、`derive` |
| `rules/shanxi/rulebook.source.yaml` | 占位规则的人工维护源（YAML，唯一编辑入口） | — |
| `rules/shanxi/rulebook.json` | 构建时由 YAML 转写；运行时只读（source 标注齐备） | 4.4 构建脚本 |
| `tests/fixtures/rulebook_shanxi_placeholder.json` | 规则 fixture | — |
| `tests/fixtures/render_day_ahead_trading_brief.golden.md` | 新 profile 金样本 | — |
| `tests/fixtures/backtest_cases.json` | 回测输入（见 6.2） | — |
| `tests/fixtures/history_sample.json` | 历史 API fixture（按官方文档返回结构构造的模拟数据） | — |
| `scripts/backtest.py` | 回测 harness（默认离线，可选真实历史模式） | `strategy`、`rulebook`、`get_history`（可选） |
| `scripts/rulebook_to_json.py` | YAML→JSON 构建期转换脚本（构建产物生成器） | 构建期 YAML 解析依赖（不入运行时依赖） |

依赖方向严格单向：`server → render → strategy → rulebook → (power/pv/derive/hints)`；`client.py` 只被 `server.py` 调用，L2/L3 不得触碰。

## 5. rulebook schema 草案

### 5.1 文件布局

```
rules/shanxi/
├── rulebook.source.yaml     # 人工维护源（YAML），唯一编辑入口，带「占位待核对」注释
├── rulebook.json            # 构建时由 YAML 转写的构建产物；运行时只读（4.4 已定口径）
├── schema.json              # 结构化校验约束的机器可读副本（可选，与 rulebook.py 校验规则一致）
└── CHANGELOG.md             # 规则变更记录（与 MCP 版本纪律分开）
```

最终口径（2026-12-04 已定）：**仓库内维护 YAML → 构建脚本转换为 JSON → 运行时只读 JSON**；CI 校验两者一致，运行时不引入 YAML 解析依赖（详见 4.4）。

首版全部字段 `status: placeholder`，`source` 统一含「占位规则，待核对」字样；每个字段的 `source_notes` 说明拟定来源渠道与核对责任人（待填）。**任何字段都不得在没有官方文本的情况下去掉占位标记。** 规则调研为独立工期，由用户另行安排；在此之前占位值仅作 schema 与演示口径（见 9.1、附录 C）。

### 5.2 完整 YAML 示例（山西占位值，逐字段标注「占位待核对」）

> 以下为人工维护的 YAML 表述；运行时只读由 4.4 的构建脚本转写出的同结构 JSON。`# 占位待核对` 是强制标记，转写为 JSON 时改为同级 `source_notes` 字段中的明文字符串（JSON 无注释）。

```yaml
# ===== 文件头：元信息 =====
format_version: 1                       # 占位待核对：rulebook 文件自身格式版本（首版定为 1）
market: shanxi                          # 占位待核对：首版唯一支持的枚举值
rulebook_version: "shanxi-placeholder-v1"  # 占位待核对：规则版本标识，替换规则时递增
effective_date: "2026-12-01"           # 占位待核对：生效日期（占位，非官方发布日）
status: placeholder                     # 占位待核对：placeholder | provisional | official
source: "占位规则，待核对；建议渠道：山西电力交易中心平台现货实施细则/考核细则/结算细则类文件"
source_notes:
  - "全部字段均为占位值，禁止用于正式申报（占位待核对）"
  - "拿到官方文本后逐字段替换并更新 status / effective_date / rulebook_version（占位待核对）"

# ===== 一、分时段划分：96 点映射表（15min × 96 = 24h） =====
time_segments:
  resolution_minutes: 15                # 占位待核对：每段 15 分钟
  points_per_day: 96                    # 占位待核对：24h / 15min = 96
  segment_codes:                        # 占位待核对：五档枚举（名称与档数均待核对）
    deep_valley: "深谷"                 # 占位待核对
    valley: "低谷"                      # 占位待核对
    flat: "平段"                        # 占位待核对
    peak: "高峰"                        # 占位待核对
    sharp_peak: "尖峰"                  # 占位待核对
  # point_map[i] 对应当日第 i 个 15 分钟（p00=00:00~00:15，p95=23:45~24:00）
  # 下表是占位时段划分的展开映射，p00~p95 恰好各出现一次（占位待核对）
  point_map:
    - ["deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley"]  # p00-p07 占位待核对
    - ["deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley"]  # p08-p15 占位待核对
    - ["deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley", "deep_valley"]  # p16-p23 占位待核对
    - ["valley", "valley", "valley", "valley", "valley", "valley", "valley", "valley"]  # p24-p31 占位待核对
    - ["flat", "flat", "flat", "flat", "flat", "flat", "flat", "flat"]  # p32-p39 占位待核对
    - ["peak", "peak", "peak", "peak", "peak", "peak", "peak", "peak"]  # p40-p47 占位待核对
    - ["valley", "valley", "valley", "valley", "valley", "valley", "valley", "valley"]  # p48-p55 占位待核对
    - ["flat", "flat", "flat", "flat", "flat", "flat", "flat", "flat"]  # p56-p63 占位待核对
    - ["flat", "flat", "flat", "flat", "peak", "peak", "peak", "peak"]  # p64-p71 占位待核对
    - ["peak", "peak", "peak", "peak", "sharp_peak", "sharp_peak", "sharp_peak", "sharp_peak"]  # p72-p79 占位待核对
    - ["sharp_peak", "sharp_peak", "sharp_peak", "sharp_peak", "flat", "flat", "flat", "flat"]  # p80-p87 占位待核对
    - ["flat", "flat", "flat", "flat", "flat", "flat", "flat", "flat"]  # p88-p95 占位待核对
  # 等价的紧凑表述（占位待核对，仅便于人工阅读，不参与加载）：
  # deep_valley p00-p23；valley p24-p31、p48-p55；flat p32-p39、p56-p67、p84-p95；
  # peak p40-p47、p68-p75；sharp_peak p76-p83
  segment_prices:                       # 占位待核对：分时电价参考（元/MWh），仅用于风险标注，不做电价预测
    deep_valley: -50.0                  # 占位待核对：负电价风险阈值参考，非官方价格
    valley: 180.0                       # 占位待核对
    flat: 350.0                         # 占位待核对
    peak: 650.0                         # 占位待核对
    sharp_peak: 900.0                   # 占位待核对

# ===== 二、申报约束 =====
declaration:
  deadline: "D-1 10:30"                 # 占位待核对：日前申报截止时刻，须按交易中心公告核对
  deadline_timezone: "Asia/Shanghai"    # 占位待核对：时区口径
  power_limits_mw:                      # 占位待核对：单机演示口径，非场站实际容量
    min: 0.0                            # 占位待核对
    max: 5.0                            # 占位待核对（与 power.DEFAULT_PARAMS.capacity_mw 对齐）
  energy_limits_mwh:                    # 占位待核对：日电量上下限
    min_per_day: 0.0                    # 占位待核对
    max_per_day: 120.0                  # 占位待核对（5MW × 24h 演示值，非政策值）
  price_limits_yuan_per_mwh:            # 占位待核对：报价上下限
    min: -50.0                          # 占位待核对：负价下限仅为风险标注用
    max: 1500.0                         # 占位待核对

# ===== 三、偏差考核 =====
deviation:
  tolerance_band_pct: 5.0               # 占位待核对：免考核带宽 ±X%
  band_basis: "declared_energy"         # 占位待核对：declared_energy | installed_capacity（枚举待核对）
  excess_charge:                        # 占位待核对：超带单价公式（结构化，非可执行字符串）
    formula: "linear"                   # 占位待核对：linear | tiered（枚举待核对）
    coefficient: 1.0                    # 占位待核对：超带电量 × 系数 × 参考价
    reference_price: "monthly_average"  # 占位待核对：monthly_average | day_ahead_clearing（枚举待核对）
    reference_price_value: 350.0        # 占位待核对：元/MWh，仅离线演示用
    cap_yuan: null                      # 占位待核对：null 表示不设上限（待核对）
  settlement_cycle: "monthly"           # 占位待核对：考核结算周期（待核对）

# ===== 四、场站约束 =====
station:
  maintenance: []                       # 占位待核对：首版留空；非空元素格式见下（全部占位）
    # - start: "2026-12-05 00:00"       # 占位待核对
    #   end:   "2026-12-07 24:00"       # 占位待核对
    #   derated_mw: 0.0                 # 占位待核对
    #   source: "占位规则，待核对"
  curtailment_priority:                 # 占位待核对：限电优先级，数值越小越先限
    - {type: "wind", priority: 1, source: "占位规则，待核对"}
    - {type: "pv",   priority: 2, source: "占位规则，待核对"}

# ===== 五、不确定度系数（供 L3 条件化经验区间使用，全部占位待核对） =====
uncertainty:
  steep_segment_factor: 0.12            # 占位待核对：cut_in < hub_ws < rated 的加成
  near_cutout_factor: 0.25              # 占位待核对：hub_ws ≥ 0.8×cut_out 的加成
  broken_cloud_factor: 0.18             # 占位待核对：0.3 < cldt < 0.8 且有日照的加成
  lead_time_growth_per_day: 0.06        # 占位待核对：每远离起报一天的线性增长
  k_cap: 0.45                           # 占位待核对：不确定度系数上限
  method_note: "经验近似，非统计分位数；上游无集合预报（占位待核对）"

# ===== 六、负荷侧指数（零新数据，阈值占位待核对） =====
load_index:
  hdd_base_c: 18.0                      # 占位待核对：供暖度日基准温度
  cdd_base_c: 26.0                      # 占位待核对：制冷度日基准温度
  apparent_temp_note: "经验式，无辐射与服装修正；仅叙事辅助，非负荷预测（占位待核对）"

# ===== 七、风险标注阈值（占位待核对） =====
risk_flags:
  negative_price_window:                # 占位待核对：负电价高危窗口（由分时价与净负荷共同判定）
    price_below_yuan_per_mwh: 0.0       # 占位待核对
    require_segment: ["deep_valley"]    # 占位待核对
  deep_valley_high_risk: true           # 占位待核对：是否标注深谷高危
  evening_ramp_window: "17:00-21:00"    # 占位待核对：晚高峰爬坡观察窗口
  ramp_shift_alert_minutes: 30          # 占位待核对：爬坡漂移告警阈值

# ===== 八、全局免责（沿用 server.py:19 的口径并扩展） =====
disclaimer: "理论出力为演示模型，非功率预测；申报参考基于占位规则，不可用于正式申报，须以交易中心正式规则为准（占位待核对）"
```

### 5.3 校验规则与 fail-fast

加载器 `rulebook.py` 按以下顺序校验；任一失败抛 `RulebookError("field=<路径>: <原因>")`，**禁止静默降级到内置占位值**：

| 序号 | 字段路径 | 规则 |
|---|---|---|
| 1 | `format_version` | 必填整数，等于 `1`（未来升版需显式改加载器） |
| 2 | `market` | 必填，枚举仅 `shanxi`；其他值拒绝 |
| 3 | `rulebook_version` | 必填非空字符串 |
| 4 | `effective_date` | 必填 ISO 日期；若晚于今天，允许加载但输出 `rulebook_gaps: 规则未生效`，并禁止用于正式申报建议 |
| 5 | `status` | 必填，枚举 `placeholder` / `provisional` / `official`；`official` 必须提供官方文本 `source` URL 或文件名，否则拒绝 |
| 6 | `source` | 必填；当 `status=placeholder` 时必须包含「占位」字样，否则拒绝 |
| 7 | `time_segments.point_map` | 必填；展开后恰好 96 项；每项属于 `segment_codes` 的键；索引 0~95 各出现一次 |
| 8 | `time_segments.segment_codes` | 必填；至少含 `deep_valley/valley/flat/peak/sharp_peak` 五档 |
| 9 | `declaration.deadline` | 必填；形如 `D-1 HH:MM` 且分钟合法；时区可解析 |
| 10 | `declaration.power_limits_mw` | `min ≤ max`，均非负 |
| 11 | `declaration.energy_limits_mwh` | `min_per_day ≤ max_per_day`，均非负 |
| 12 | `declaration.price_limits_yuan_per_mwh` | `min ≤ max`（允许负价） |
| 13 | `deviation.tolerance_band_pct` | 必填数值，`0 ≤ x ≤ 100` |
| 14 | `deviation.band_basis` | 枚举 `declared_energy` / `installed_capacity` |
| 15 | `deviation.excess_charge.formula` | 枚举 `linear` / `tiered`；`coefficient` 非负；`reference_price` 属于允许枚举 |
| 16 | `station.maintenance` | 数组；元素含 `start/end/derated_mw/source`，且 `start < end` |
| 17 | `station.curtailment_priority` | 数组；`type` 属于 `wind`/`pv`，`priority` 为非负整数 |
| 18 | `uncertainty.*` | 五个系数均 ∈ [0,1]；`k_cap ≥` 任一单系数 |
| 19 | `risk_flags.evening_ramp_window` | `HH:MM-HH:MM` 格式可解析 |
| 20 | 全文件 | 每个叶子字段须有 `source` 或继承 `source_notes` 中的「占位待核对」标注；缺失则报出首个缺失路径 |

失败时 `get_rulebook` 返回 `ok:false`、`error` 含字段路径；`trading_snapshot` / `render_report(day_ahead_trading_brief)` 直接拒绝运行，不产出任何数字。

### 5.4 热更新与版本纪律

- 规则文件改动只改 `rules/shanxi/`，**不升 MCP 版本**；加载时重新计算 `content_hash`（文件字节 SHA-256 前 12 位）与 `rulebook_version`。
- 代码改动（加载器／策略／工具／profile）走既有纪律：一个版本号写 `pyproject.toml:7`、`src/tianji_power_mcp/__init__.py:8`、`dsh-bundles/tianji-power/package.json:3` 三处 + git tag + CHANGELOG；格式化成稿改动另升 `format_version` + 重做金样本。
- 规则替换流程见 9.1；每次规则替换在 `rules/shanxi/CHANGELOG.md` 记一条，可用 6.3 的 diff 生成变化摘要。
- 发布沿用运行目录 `promote.sh`（默认不杀进程，宿主重连自然换新版本，`HANDOFF.md:113`）。

## 6. 可审计与回测

### 6.1 输出可审计（每条建议可回溯到规则字段）

- 每个数值块（时段、申报建议、敞口）附带：
  - `rulebook_version` + `content_hash`：定位到具体规则文件版本；
  - `judgements[]`：`{rule, field_path, value, placeholder: true, source, trigger}` 列表，说明由哪条判据、哪个字段、哪个触发条件得出；
  - `disclaimer` + `rulebook_gaps` + `data_gaps`：与数字同级返回，不得分离。
- 成稿"规则依据"段固定输出 `rulebook_version` / `content_hash` / `status` / `source`，位置写在"要点"之后、"数据说明"之前（2.4）。
- 由于 profile 是纯函数且金样本看护（`render.py:3-9`、`CHANGELOG.md:41`），同一输入可复现同一成稿，审计方可离线重跑比对。
- **不提供"上期规则环比"列**：本服务口径恒定无参考期；版本间差异由 6.3 的显式 diff 提供。

### 6.2 回测 harness 设计（fixture 离线为主 + 可选真实历史回测）

计划新增 `scripts/backtest.py` + `tests/fixtures/backtest_cases.json`。历史 API 已按官方文档核对（3.5、9.5），使真实历史回测成为可能；其计费为**按链接调用次数**（试用版 1000 次／30 天／5 QPS，付费版定制），因此分两档，**性质不同、不可混为一谈**：

- **默认档（离线 fixture，零额度，CI 必跑）：** 纯本地 fixture 驱动，作为功能正确性的守门测试。
- **可选档（真实历史回测，需按次授权）：** 通过 3.5 的 `get_history` 取历史数据；一次 N 天 × M 时次即 N×M 次调用，**一次性预算、结果落盘复用，避免重复耗额度**；未获按次授权前不得启用。
- **回测粒度（用户确认 2026-12-04）：** 偏差考核对账一律按**小时口径**（与考核结算粒度一致）；`hist_sub_id` 仅 1h，可作为小时基准；`hist_sub_id2` 实测亦仅 1h（20010 拒 15min），两订阅统一小时口径，回测粒度结论不变。15min 的 96 点曲线只来自预报端点的前向输出，历史侧不做原生 15min 回测。
- **数据地基按订阅路由（仅 `hist_sub_id2`，≤10 天窗口）：** 多层风廓线 `ws30m`~`ws170m`／`wd30m`~`wd170m` 用于轮毂外推误差直接校准；`ddsf_ave`/`bdsf_ave` 用于真散射分离 POA 回测（优于 Erbs 经验分离）；真实 `cldt` 用于碎云因子回测；`dpt2m`/`t2m`/`rh2m` + `prei`/`pres` 用于覆冰**组合代理**回测（`prei` 为固态降水、不等价覆冰，见 9.1）。以上均不得在 `hist_sub_id` 路径下声称可用。

1. **历史预报输入：** 默认档的 fixture 存放多期 `rows`（沿用 `sample.json` 结构：`location/fields/units/rows/fetched_at/note`），每期带 `run_init` 与窗口，至少两期用于 3.2 的对比，全部离线构造、**不发真实请求**。可选档改用 `get_history` 按历史日期区间取数——**必须使用历史 API 数据，不得用当前预报 API 的回溯**：现有预报端点只返回最新起报（`server.py:375-442`、`client.py:434-438`），无法构造"历史预报 − 实况"配对。可选档结果落盘到运行目录（如 `.runtime/backtest/<case>/`，按 `RUNTIME_ROOT` 锚定），二次运行优先读盘。
2. **历史规则输入：** 每期指定 `rulebook_version` 快照；若某期规则文件缺失，case 标记 `rulebook_gaps` 并跳过该期，不静默用当前规则回填。
3. **模拟申报：** 调用 `strategy.py` 的纯函数，按该期规则产出 P10/P50/P90 与申报建议 `Q_dec`。
4. **模拟考核电费：** 默认档用 fixture 中的"实况"电量字段计算偏差电量与超带电费；可选档的实况取自历史 API 的可用要素，**按订阅路由区分口径**：`hist_sub_id` 路径无云量，碎云系数按 `ssrd` 时序变率代理并标 `proxy: true`；`hist_sub_id2` 路径（≤10 天）用真实 `cldt` 计算碎云因子，并可用 `dpt2m`/`t2m`/`rh2m` + `prei`/`pres` 回测覆冰**组合代理**判据（`prei` 为固态降水，**不等价于覆冰**，见 9.1）。直接覆冰证据（液态水含量／冻雨／冰厚）两个订阅都没有，永远不能回测直接覆冰。任一档缺实况时以 P50 作代理并显式标记 `actual_proxy: true`，**不得声称策略有效性**。
5. **指标：** 平均绝对偏差、超带率、估算电费与基准（如全额 P50 申报）的差额，按 `rulebook_version` 分组，**并按数据来源（`fixture` / `history`）分开统计、不混算**；结论只描述"在该样本上的计算结果"。
6. **输出：** JSON + markdown 摘要；默认档金样本锁定、CI 零联网运行；可选档结果落盘运行目录、不进金样本、不进 CI。
7. **边界：** 不接真实结算单、不做参数寻优（避免过拟合占位规则）、不输出"胜率"类宣传指标；可选档的真实调用需用户按次授权并计入额度治理（8.1、9.3）。

#### 1h↔15min 口径桥接（用户确认 2026-12-04）

- **小时级考核对账：** 把历史 1h 数据线性插值到 15min、再按小时聚合，与原生小时数据基本一致；偏差考核电费估算以该小时口径为准，结论可靠。
- **亚小时形态：** 风速线性插值经过三次方功率曲线会**抹平爬坡、低估极值**；光伏辐照在晨昏时段呈非线性。因此 96 点形态对比**仅作参考**，所有此类输出强制标注「插值重建」，不得当作原生 15min 数据使用。
- **口径不对称声明：** 预报端点为原生 15min、历史为**插值重建**，亚小时误差统计**系统性偏乐观**；禁止把插值重建对比的结果当作预测精度宣称（联动 1.2 红线：不声称功率预测精度）。

##### 2026-12-05 更新（用户决议：15min 重采样改用线性插值为默认）

> 以下为用户 2026-12-05 新决议，**覆盖上方 2026-12-04 拍板的 step_hold 口径**。上方三条原文保留作历史决议痕迹，不再作为当前默认口径。

- **默认方法改为线性插值：** 15min 请求且订阅未授权时，本地 1h→15min 重采样默认改用线性插值；**各分辨率独立计算功率**，**不要求跨分辨率守恒对照**（细微差别可接受）。
- **step_hold 保留为可选方法：** 阶跃保持不再作为唯一默认，可作为显式指定的可选方法；原「电量与 1h 守恒」的表述仅在该可选方法下成立，不再是线性插值路径的承诺。
- **红线不变：** 线性插值重建的数据**不得用于跨分辨率守恒声称**，**不得当作原生 15min 数据**（延续 2026-12-04 的「插值重建」强制标注要求）；不声称功率预测精度（联动 1.2 红线）。
- **实施归属：** `derive.py` / `trading.py` 的重采样实现与其测试由并行工单 `082-linear-resample` 负责；本工单只更新口径文档、工具描述与对话测试预期，不改动实现文件。

### 6.3 政策漂移检测（0.9.0 已实现）

- `rulebook.diff(old, new)` 逐字段比较，输出 `[{field_path, old, new, placeholder_changed}]`；`*__source_notes` 旁注键不单独成条，只用于判定 `placeholder_changed`（旁注含 provisional / official / 占位依次归类，无旁注的字段继承顶层 `status`），结果按 `field_path` 排序；只报变化，不判断对错。
- `scripts/backtest.py` 新增离线 `compare_rulebooks(cases_path, old_rulebook_path, new_rulebook_path=None)` 与 CLI `--compare-with` / `--new-rulebook`：对同一 `backtest_cases.json` 分别用旧 / 新规则跑一遍 `strategy`，摘要字段 `affected_hours` / `declared_delta_mwh` / `exposure_delta_yuan`（方向 `new − old`；敞口取 `strategy.daily.total_exposure_estimate_yuan` 的 p50；电量按逐小时申报电量差值合计）。旧 `shanxi-placeholder-v1` → 新 `shanxi-provisional-v2` 的 fixture 摘要为 `periods=4, hours=10, affected_hours=0, declared_delta_mwh=0.0, exposure_delta_yuan=0.0`——`strategy` 实际使用的数值字段未变，不是对比失效；非零回归用例通过改 `reference_price_value` 或 `lead_time` 验证。
- 摘要进入 `get_rulebook` 的可选 `compare_with`（零额度）：留空时默认输出不变；给定本地旧规则路径（JSON 直读；YAML 仅 PyYAML 可用时经构建期 convert，缺依赖报错提示转换）时新增 `rulebook_compare`，含 old/new 的 version / hash / status / path、`diff` 与上述摘要；成稿中不自动展示，避免干扰盘前简报的固定段序。
- 用途：拿到官方文本替换占位规则后，量化"政策口径变化对本场站申报参考的影响"，这正是"占位规则不可用于正式申报"的补救路径。**当前规则为 `provisional`、142 号官方原文未取得，diff / 对比摘要只描述口径变化，不构成政策事实或申报依据。**

## 7. 宣传点／卖点

1. **数字不经过大模型之手。** 所有数值由 `hints.py` / `power.py` / `pv.py` / `strategy.py` 的确定性代码产生；profile 为纯函数 + 金样本看护；工具描述要求成稿原样转述、数字与警示不得改写删减（`server.py:318-319`）。模型只负责解读，不负责计算。
2. **每条建议带规则版本可审计。** `rulebook_version` + `content_hash` + 判据字段路径随每块输出返回；离线可复现同一成稿，便于复盘与合规核查。
3. **政策漂移检测。** 新 rulebook 与旧版 diff 后，在同一离线样本上输出申报电量与敞口金额的变化摘要，规则口径一变即可量化影响。
4. **预报修正信号。** 本地对比最新起报与上一期起报，给出风速／辐照／理论电量 ΔMWh 与爬坡时刻漂移——**零额外额度**，不调用任何 API；历史取数由独立工具 `get_history` 承担（官方文档规格已核对，见 3.5/9.5），两者互不混用。
5. **缺口显性化。** 气象侧 `data_gaps`（无能见度、无液态水含量／冻雨，`hints.py:181-184`）与规则侧 `rulebook_gaps`（占位、未生效、缺快照）并列输出，成稿固定位置展示，不允许模型省略或概括。
6. **附加：** 零新增依赖（JSON 方案）、离线 100% 可复现、缓存复用后同坐标追问零额度——均为既有纪律的延续，不是新增承诺。

> 宣传口径红线：不得出现"预测准确率""AI 预测电价""自动申报""稳赚"等表述；上述卖点描述的是**确定性与可审计性**，不是效果保证。

## 8. 分阶段里程碑

### 8.1 版本计划表（全部以离线测试为主，真实验收合计 ≤3 次）

| 版本 | 内容（本设计计划） | 验收口径 | 额度预算 | 状态 |
|---|---|---|---|---|
| **0.6.0** 地基 | `rulebook.py` 加载/校验/diff；`rules/shanxi/rulebook.source.yaml` + 构建转写出的 `rulebook.json`（全占位）；`get_rulebook`；15min 端到端贯通（`power.py`/`pv.py`/`theoretical_power`，修 `daylight_hours` 口径）；缓存快照保留改造 | 离线测试 92 → ≥115；`get_rulebook` 金样本；1h vs 15min 电量一致性（≤0.1 MWh）；fail-fast 覆盖 5.3 全部 20 条；**同步 `__init__.py:1-4`、`server.py:1-4`、README 的定位文案为新口径（保留"不声称功率预测精度"红线）** | 0～1 次（可选一次真实 15min 取数核对口径） | ✅ 已完成 |
| **0.6.1~0.6.3** 补丁 | 规则随包分发与双副本一致性；bundle 包名去 scope；`get_capability.limits.t_res_allowed` 只报 `["1h"]`（15min 未授权） | 见 [CHANGELOG.md](../CHANGELOG.md)；既有 8 个工具签名与金样本不变 | — | ✅ 已完成 |
| **0.7.0** 策略 | `strategy.py`：条件化 P10/P50/P90、考核带、敞口、判据引用（**首版仍为气象条件化经验近似**）；`render_report` 新 profile `day_ahead_trading_brief`（format_version=1）+ 金样本 | 离线 fixture 全链路；金样本 `render_day_ahead_trading_brief.golden.md`；校验 P10≤P50≤P90、判据引用完整、占位标注可见、经验近似口径可见 | 0～1 次 | ✅ 已完成（含前置决议 step_hold 重采样） |
| **0.7.1** 格式 | `day_ahead_trading_brief` format_version 1→2：时段表标注各档时间范围、敞口三档并列 p10/p50/p90 | 金样本重生成；离线测试 216 → 222 项，unittest 全绿；`three_day_outlook` 与既有工具不动 | — | ✅ 已完成（时段标注 + 敞口三档并列，format_version 2） |
| **0.8.0** 信号 | `forecast_revision`（零额度）；`trading_snapshot`（96 点时段聚合、负价/深谷、晚高峰爬坡）；`scripts/backtest.py` + `backtest_cases.json`（默认离线档）；**`get_history`（按官方文档规格实现；历史白名单按控制台已确认的 9 要素初始化；真实调用需按次授权）** | 两期起报 fixture 的 Δ 数值与缺快照分支；回测默认档离线零联网；`get_history` fixture 校验 `baseTime` 格式／`tz=8`／坐标范围／20 要素上限／链接数=日期×时次／**9 要素白名单映射（hist_sub_id，不发清单外要素）；hist_sub_id2 白名单见 3.5 对照表**／`limit`／缓存命中；碎云/覆冰代理回测按订阅路由（hist_sub_id 走 `ssrd` 代理；hist_sub_id2 ≤10 天窗口走真实 `cldt` 与组合代理，`prei` 按固态降水口径使用）；**粒度验收＝小时口径对账 + 96 点参考对比（插值重建标注）**；可选真实回测档落盘复用演练（默认不耗额度）；金样本锁定 | 0～1 次（常规预报核对）；**历史取数按链接次数计费（试用版 1000 次），真实回测单列为需用户按次授权** | ✅ 已完成（据 HANDOFF §十一；0.8.x 共 11 工具） |
| **0.9.0** 收口 | 第二轮只读规则调研（142 号官方原文仍未取得；A 类按 V16.0 晋能源电力发〔2025〕260号 provisional 内置；B 类官方超额获利回收 / 偏差公式重构经用户拍板不纳入 0.9.0，后续单开版本；C / internal / experience 保留占位并标注）；`rulebook.diff()` 政策漂移摘要 + `get_rulebook(compare_with)` + `scripts/backtest.py --compare-with` 离线回测对比；`derive.py` 的 HDD / CDD / Steadman 体感 + `trading_snapshot.load_index` 与基准覆盖；规则替换流程演练；将"基于历史预报−实测误差统计的分位数升级"列入后续规划（2.3，本版未实现） | 离线测试 369 → 389 项全绿 + 全部金样本通过；diff 摘要 / 回测 compare 金样本；`scripts/rulebook_to_json.py --check` 两副本一致；stdio 冒烟 11 工具 / `calls_used=0`；文档与三处版本号一致（0.9.0）；升级路径在文档中明示且未声称已实现 | 0 次（全程离线 fixture；四阶段常规真实请求合计 ≤3 次的上限不变） | ✅ 已完成（2026-12-15；`provisional` 非 `official`，142 未取得） |

**`get_history` 排期（0.8.0）与理由：** ①其历史缓存键／长期落盘与 0.6.0 已完成的快照归档同属 `client.py` 状态层改造，连续施工成本低；②6.2 的可选真实历史回测档与 0.8.0 的 backtest harness 同版集成，避免跨版本返工；③0.9.0 留给政策漂移与收口。**官方规格与控制台 9 要素授权清单均已核对（3.5/9.5），历史专用白名单不再是硬阻塞项：按 9 要素初始化并保留 `20003` 动态剔除兜底；覆冰按组合代理回测、仅 hist_sub_id2 路径可行（9.1）。仅 9.5 列出的待确认项共 6 项（timeStart/End 格式、hist_sub_id2 计费口径等；分辨率/key 共用性/fcst_hours 语义均已实测确认，15min 对两订阅均排除）待确认，确认前只做 fixture 与占位映射。**

每阶段的"真实请求"只用于口径核对，不做效果宣传；若离线测试已覆盖，优先用 0 次。**常规真实请求合计 ≤3 次的上限不变；历史取数按链接调用次数计费（试用版 1000 次／30 天／5 QPS，付费版定制），一次历史回测可达数十次调用，故不在该额度内，需用户按次授权。**

### 8.2 版本纪律（沿用既有，不新造）

- 一个版本号写三处：`pyproject.toml:7`、`src/tianji_power_mcp/__init__.py:8`、`dsh-bundles/tianji-power/package.json:3`；变更记录在 `CHANGELOG.md`；发布打 git tag；发布后跑运行目录 `promote.sh`（默认不杀进程，`HANDOFF.md:113`）。
- 成稿格式变更额外升 `format_version` + 重做金样本 + CHANGELOG 记一笔（`render.py:6`、`CHANGELOG.md:41`）。
- 规则文件变更不升 MCP 版本，只升 `rulebook_version` 并写 `rules/shanxi/CHANGELOG.md`。
- 新增代码必须离线可测：禁止在离线测试里触发 `TianjiClient` 的真实取数；沿用 `tests/fixtures/sample.json`（山西 `112.55,37.87`，24 行）与 92 项离线测试的 fixture 体系。

### 8.3 明确不做清单（首版）

- 不自动下单、不生成直投申报报文、不对接交易系统写接口。
- 不做实时出清／行情接入／电价预测。
- 不支持非山西市场（rulebook 只提供 `rules/shanxi/`）。
- 不声称任何功率预测或电价预测精度，不输出准确率／胜率。
- 不接真实结算单做参数校准；不做策略寻优。
- `forecast_revision` 不调用任何 API、只用本地快照；历史取数由独立工具 `get_history` 承担（官方文档规格已核对，见 3.5/9.5），不混入盘前工具。
- 首版不做基于历史误差统计的分位数升级，也不接真实结算单做参数校准。
- 不引入新第三方运行依赖（YAML 解析仅为构建期工具依赖，见 4.4）。
- 不修改现有 7 个工具的对外签名与 `three_day_outlook` 金样本（`trading_snapshot` 独立成工具，见 3.3）。

## 9. 风险与开放问题

### 9.1 业务风险：占位规则与真实细则不一致（最高优先级）

> **规则调研为独立工期，由用户另行安排；在此之前，本节与附录 C 的占位值仅作 schema 与演示口径，不是政策事实，不得进入正式申报。** 2026-12-04 拍板仅确认"调研另排工期"，并未提供官方文本或真实数值；占位值保持不变。

**2026-12-15 更新（第二轮只读规则调研后，0.9.0 现状；不推翻上方历史结论）：** 规则文件当前 `status=provisional`、`rulebook_version=shanxi-provisional-v2`、`content_hash=0538d9791c27`、`effective_date=2026-12-01`（占位、非官方发布日）。A 类 4 项按晋能源电力发〔2025〕260号《电力市场规则体系（V16.0）》现行公开文本 provisional 写入：15 分钟 / 96 点；现货申报价 0–1500 元/MWh（占位下限 −50 与官方冲突，已改 0）；日前申报截止 `D-1 09:30`（新能源场站 D-1 08:00 报次日 96 点功率预测曲线属另一主体与用途，另述）；结算周期 `daily_clear_monthly_settle`（批发日清月结；零售按月另述）。**晋能源电力函〔2026〕142号（V16.0 2026-04 修订）官方原文仍未取得、未复核，142 未复核风险保留；A 类未双人复核前不得升 `official`。** B 类（按官方真实偏差 / 超额获利回收 / 偏差公式重构策略）经用户拍板不纳入 0.9.0，后续单开版本；C / internal / experience 字段保留占位并标注。上方 5.2 的 YAML 示例与附录 C 的旧占位值保留作 schema / 历史记录，当前生效值以 `rules/shanxi/rulebook.json`（及 `rules/shanxi/CHANGELOG.md`）为准；非 `official` 输出一律保留「占位规则，不可用于正式申报」警示。

- **数据边界（非缺陷，2026-12-04 控制台确认，按订阅区分）：** `hist_sub_id`（9 要素白名单）不含 `prei`/`pres`/`dpt2m` 与四个云量码，其下**云量／固态降水／覆冰代理均不可回测**，碎云判据改用 `ssrd` 时序变率代理（2.3、6.2）；`hist_sub_id2`（全要素，单次查询跨度 ≤10 天窗口）下可用真实 `cldt` 与覆冰**组合代理**回测（`dpt2m`/`t2m`/`rh2m` + `prei`/`pres`，标 `proxy: true`）。**直接覆冰证据（液态水含量／冻雨／冰厚）任何订阅都没有**，永远无法回测直接覆冰。`prei` 为**固态降水、不等价于覆冰**（用户口径 2026-12-04；控制台标签「降冰量」语义待官方文档核实）。这是上游授权范围的数据边界，不是模型缺陷或漏实现；输出中应显式标注该边界，禁止用预报侧要素回填历史侧。
- **风险：** 5.2 的时段划分、考核带宽 ±5%、申报截止 D-1 10:30、报价上下限等全部是占位值；若被当作政策事实使用，可能导致错误申报。
- **缓解：** ①每个字段带「占位规则，待核对」`source`；②输出同时出现 `status: placeholder` 与"不可用于正式申报"警示；③附录 C 的待核对清单明确字段／渠道／责任人；④`get_rulebook` 与成稿均展示 source；⑤校验规则第 5/6 条强制 official 必须有官方文本来源。
- **拿到官方文本后的替换流程：** 下载山西电力交易中心平台（现货实施细则／考核细则／结算细则类）正式文件 → 在 `source` 填文件标题、发布日期、URL 或存档路径 → 逐字段替换占位值并更新对应 `source_notes` → `status` 由 `placeholder` 升 `provisional`（双人复核后再升 `official`）→ 更新 `effective_date` → 递增 `rulebook_version` → 跑 6.3 的 diff 输出变化摘要 → 更新受影响金样本与 `rules/shanxi/CHANGELOG.md` → 视是否改代码决定升不升 MCP 版本。**在 `status=official` 之前，任何输出都不得去掉占位警示。**

**0.9.0 离线替换演练（零真实请求、零额度，不升 `official`）：** 旧规则 fixture `tests/fixtures/rulebook_shanxi_placeholder_v1.json`，新规则为当前随包 `shanxi-provisional-v2`：①`rulebook.diff(old, new)` 看字段级变化（`field_path` / `old` / `new` / `placeholder_changed`）；②`get_rulebook(market="shanxi", compare_with="tests/fixtures/rulebook_shanxi_placeholder_v1.json")` 看零额度 `rulebook_compare`（本地路径，JSON 直读）；③`.venv/bin/python scripts/backtest.py --compare-with tests/fixtures/rulebook_shanxi_placeholder_v1.json`（新规则默认当前随包，可用 `--new-rulebook` 指定）看 `affected_hours` / `declared_delta_mwh` / `exposure_delta_yuan`。旧 → 新 fixture 摘要为 `periods=4, hours=10, affected_hours=0, declared_delta_mwh=0.0, exposure_delta_yuan=0.0`，因 `strategy` 实际使用的数值字段未变，不是对比失效。演练只量化口径变化，不替代官方文本与双人复核。

### 9.2 方法风险：经验区间不是统计分位数

- 授权要素（`elements.py:25-43`）无集合预报成员，无法构造真正的概率预测；P10/P50/P90 由四个气象条件触发的经验系数叠加而成。
- 因此不得声称"90% 置信区间"或任何覆盖率；成稿与 payload 必须写"经验近似，上游无集合预报"。
- `hub_ws` 来自 `derive.wind_at_height()` 外推，非机组实际测风；功率曲线为演示曲线（`power.py:11-17`），非具体机型。
- `power_weather_hint` 已有"无能见度／无冻雨"缺口声明（`hints.py:181-184`），方向 B 必须原样继承，不得因新增交易功能而弱化。

### 9.3 额度约束与多点位区域聚合取舍

- 现有预报端点只返回最新起报；历史数据由独立端点 `GET /v2/history/point` 提供（3.5），不再视为"上游没有"。额度有限（`HANDOFF.md:106`），离线测试一律用 fixture。
- **历史取数的预算策略（按官方文档计费）：** 按**链接调用次数**计费，不是按点数；链接按「日期 × 起报时次」生成（7 天 × 2 时次 = 14 条 = 14 次调用）。试用版 1000 次访问额度、5 QPS、30 天有效期且只能选 1 个预报天数；付费版按需定制。因此：①烟测先用 1 天 × 1 时次 = 1 次链接；②结果落盘到 `.runtime/backtest/<case>/` 长期复用，禁止重复取同一区间；③每次真实历史取数单独列为**需用户按次授权**，不并入"≤3 次"的常规预报核对预算；④同一日期的 08/20 两个时次是否都必要，由回测 case 显式声明，默认只取 08 时以省额度；⑤`hist_sub_id2` 单次查询跨度 ≤10 天——回测按**分块滚动窗口**设计：每个窗口 ≤10 天，计费=窗口数 × 起报时次；首批建议 ≤4 个窗口（08 时单时次则 ≤4 次调用，双时次 ≤8 次），结果落盘 `.runtime/backtest/` 终身复用，扩展窗口逐批请用户授权；⑥跨度 >10 天的请求在工具层前置拒绝并提示分块，不发请求。
- **首版单点位**（代表点 `112.55,37.87`）。若要省级区域聚合，计划：①只在**已有缓存**的点位间聚合，绝不因聚合多发请求；②限制点位数上限（类似 `points_per_region` 思路），并在结果中列明实际参与点位与缺口；③超出上限时返回 `rulebook_gaps`/`data_gaps` 说明，而非静默少算。
- `forecast_revision` 缺上一期快照时只报缺口、不回源；这是零额度承诺的硬边界。
- 15min 取数行数是 1h 的 4 倍，虽然额度按请求次数计（`client.py:388-394`），但响应体更大；窗口长度需有上限（建议 ≤72h，与 `render_report` 的 `server.py:342` 一致），超出应提示拆分。

### 9.4 已拍板（2026-12-04）

> 原「待用户拍板」事项已由用户拍板／确认，以下为结论，实现阶段按此执行，不再重复征询。

1. **规则文件格式与依赖：** 采纳运行时 JSON、仓库内维护 YAML、构建时转换；运行时零新增依赖，YAML 解析仅为构建期工具依赖（4.4、5.1）。
2. **`trading_snapshot` 形态：** 定为独立新工具，不扩展 `daily_summary`（3.3、工具总表）。
3. **前置改造顺序：** 15min 口径 bug（`pv.py:74`、`daily.py:105,186`）与缓存保留上一期起报快照，均列为 0.6.0 前置项；正文顺序保持不变。
4. **规则调研：** 独立工期，由用户另行安排；在此之前所有占位值仅作 schema 与演示口径，不是政策事实（9.1、附录 C）。
5. **定位文案同步：** 列入 0.6.0 验收项——同步 `__init__.py:1-4`、`server.py:1-4`、README 的定位文案为新口径，保留"不声称功率预测精度"红线（8.1）。

**本轮未另行修改、按本文既定方案执行的默认口径：** 起报快照保留 N=2、置于凭据目录锚定的 `.runtime/snapshots/`；负电价窗口判据为"价格 <0 且深谷"；敞口按 P10/P50/P90 三档元值展示。历史 API 规格已按官方文档核对，见 9.5。

### 9.5 历史 API 规格与差异核对清单（官方文档）

> **规格来源：<https://www.tjweather.com/info/doc/download/api/history/instruction.html>，核对日期 2026-12-04。** 状态分为「已确认」「部分确认」「待确认」；已确认项可直接施工，待确认项不得臆造。

| # | 核对项 | 状态 | 文档给出的结论 | 仍需核实（实现前） |
|---|---|---|---|---|
| 1 | 端点与认证 | 部分确认（实测补充） | `GET https://api.tjweather.com/v2/history/point`；`key`（AppKey）与 `subscriptionId` 必填；实测端点可达、订阅被识别；**实测（2026-12-04）：同一 `TJW_API_KEY` 配 `hist_sub_id2` 拿到 `code=200` data，key 与两历史订阅／预报共用性已确认** | 2026-12-04 实测：历史用凭据文件中独立的 `hist_sub_id`，与预报 `real_sub_id` 不是同一条（回显订阅标识含 `hist46`）；`hist_sub_id2` 与 `real_sub_id`、`hist_sub_id` 值均不同；`real_sub_id` 是否同样可用未测 |
| 2 | 可取要素范围 | **已确认（控制台 2026-12-04 + 实测补充）** | 控制台「46 天气象要素」页搜索过滤显示 9/9，**`hist_sub_id` 实际授权 9 个**：`ws10m`、`wd10m`、`wd100m`、`ws100m`、`t2m`、`psz`、`rh2m`、`tp`、`ssrd`；每请求最多 20 要素。**实测（2026-12-04，`hist_sub_id2`）：`t2m`/`ws100m`/`ssrd`/`cldt`/`prei` 五要素全部返回且无 20003，与其控制台「全要素」一致** | 首轮 `hist_sub_id` 的 `cldt` 拒权根因已明确＝**该套餐不含云量**，不是参数错误；`ws50m` 不在其列；全要素订阅可用 `cldt`/`prei`（本轮实测）。`hist_sub_id` 的 `wd10m` 为历史端点独有（预报 13 要素之外） |
| 3 | 时间跨度与起始年份 | 已确认 | 自 **2025-01-01** 起至今；套餐 10/15/30/45 天，试用版仅 1 个；**`hist_sub_id2` 单次查询跨度 ≤10 天（用户确认 2026-12-04；档案自 2025-01-01 起可任意滚动取，不是只能查最近 10 天）** | 已申请套餐的查询天数上限（页面示例「不能超过 15 天」） |
| 4 | 分辨率 | **已确认（两订阅均仅 1h；用户确认 2026-12-04 + 实测 2026-12-04）** | 文档列 `t_res` 支持 `1h` / `15min`；`hist_sub_id` 仅 `1h`（用户确认）；**实测：`hist_sub_id2` 的 `t_res=1h` 成功返回 data，`t_res=15min` 被拒 HTTP 403 / `code=20010`「时间分辨率未授权: 15min」，`data=null`** | 无分辨率待确认项；`15min` 对两订阅均由客户端直接拦截、不发上游；错误码 `20010` 不在文档清单内，需补入 client 映射 |
| 5 | 额度计费与预算上限 | 已确认 | **按链接调用次数计费**（非按点数）；7 天 × 2 时次 = 14 条链接 = 14 次；试用版 1000 次／30 天／5 QPS，付费版按需定制 | 付费版单价与上限 |
| 6 | 数据时区与延迟 | 部分确认（时间格式实测） | `tz=8`；`baseTime` 为北京时间 `yyyyMMddHH`；**实测返回 `time`/`time_init` 为带 +08:00 的 ISO 串（如 `2026-12-03T09:00+08:00`）**；最晚日期为"最新可用起报日" | 具体延迟小时数／更新时间（**用户确认 2026-12-04**：类比预报端点约 9h 滞后、05:00/17:00 切换起报，**非精确实测**）；UTC 支持时间 |
| 7 | 是否支持多点位 | **已确认（用户确认 2026-12-04）** | `loc` 为单个「经度,纬度」；链接按日期 × 时次生成；未见多点位批量参数；**用户确认：不支持多点位，单点位设计坐实** | 无（按单点位设计） |
| 8 | `fcst_hours` 语义 | **已确认（实测 2026-12-04，用户口径同）** | 文档称"起报时次"、示例取 8，**该表述错误（用户确认 2026-12-04）**；实为时长参数，与 `fcst_days` 配合为 x天x小时，与现有预报"总时长／从起报+1h 起"（`client.py:5,458`）语义一致 | 无（实测：`fcst_days=1`+`fcst_hours=8`+`t_res=1h` 返回 32 行，起报+1h 起至起报+32h；直接按总时长映射） |
| 9 | `timeStart`/`timeEnd` 格式 | 待确认 | 文档仅列出参数名与"返回数据开始／结束时间"，未给格式 | 联调确认后再组装参数 |
| 10 | hist_sub_id2 订阅 | 部分确认（控制台+用户+实测 2026-12-04） | 全要素（清单见 3.5 对照表）；单次查询跨度 ≤10 天；档案 2025-01-01 起滚动。**实测补充：与 `hist_sub_id`／预报共用同一 key；分辨率仅 1h（15min 报 `20010`）** | 分辨率、key 共用性均已实测确认；**仅计费口径仍待确认** |

> 第 1~7 项为上一轮「历史 API 待确认清单」的原有条目，第 8~9 项是本轮核对文档时新发现的口径冲突。凡标注「待确认」者，实现时只用 fixture 与占位映射，不得发真实请求。

**实测（2026-12-04，探针 `scripts/probe_history.py`，2 次真实调用，详见 `scripts/probe_history_result.md`）：**

两次请求均只发往 `GET /v2/history/point`，绕过 `client.py` 的 JSONL 额度台账（预期行为，不补写）。凭据：环境变量未设置，按 `config.py` 的候选机制命中仓库根 `.tjweather-rc`，选用其中**专用的 `hist_sub_id`**（key 前 4 位 `tj_l***`、sub 前 4 位 `sub_***`，完整值不落盘）。两次都用 `loc=112.55,37.87`、`baseTime=2026120208`、`fcst_days=2`、`fcst_hours=8`、`t_res=1h`、`tz=8`：Call 1 的 `fields` 为 `t2m,rh2m,psz,tp,ssrd,ws10m,ws100m,wd100m,cldt`，Call 2 去掉 `cldt`、加入 `ws50m`。两次均返回 **HTTP 403 / `code=20003`「订阅未授权要素」**，`data=null`，被点名要素分别是 `cldt`、`ws50m`。这是**要素级授权拒绝**，不是鉴权失败（订阅被服务端识别并回显），故按计划用满 2 次后停止。

| # | 核对项 | 实测结论（2026-12-04） | 更新后状态 |
|---|---|---|---|
| 1 | 端点与认证 | 端点可达；`hist_sub_id` 被识别，与预报 `real_sub_id` 不是同一条订阅；`real_sub_id` 是否也能调用历史未测 | 部分确认 |
| 2 | 可取要素范围 | `cldt` 与 `ws50m` 实测返回 20003；**2026-12-04 控制台清单已补齐结论**：实际授权 9 项（见上表第 2 行），`cldt` 因套餐不含云量、`ws50m` 因不在清单；`wd10m` 为历史独有 | 已确认（控制台 2026-12-04） |
| 3 | 时间跨度与起始年份 | 无 data，套餐天数上限未测 | 已确认（仅文档口径） |
| 4 | 分辨率 | 仅 `t_res=1h` 发出且被要素拒权先行中止；`15min` 不再实测——**用户确认（2026-12-04）历史套餐仅 1h，15min 已排除** | 已排除 15min（用户确认 2026-12-04） |
| 5 | 额度计费与预算上限 | 2 次均计为真实调用；拒权响应是否计费未知；探针绕过台账未补写 | 已确认（文档口径） |
| 6 | 数据时区与延迟 | 无 data；`time` 格式／延迟／UTC 支持未测 | 部分确认（未变） |
| 7 | 是否支持多点位 | 未测 | 部分确认（未变） |
| 8 | `fcst_hours` 语义 | 无 data，无法从返回行起始时刻反推；仍禁止照搬 0 或 8 | 待确认（未变） |
| 9 | `timeStart`/`timeEnd` 格式 | 未测（剩余额度优先用于拿到一次成功 data 响应） | 待确认（未变） |
| 10 | 单位口径（`t2m` K/°C、`ssrd`、`tp`） | 无 `data.units`；K→°C、PRATEsfc→mm/hr 仅为文档映射建议，不得声称实测（`pres` 已确认不在历史清单，故不列入） | 待确认（9 项之一，待最小要素集探针） |
| 11 | 覆冰 `prei` / `u100m`,`v100m` 分量 | `prei`/`pres`/`dpt2m`/u,v 分量不在 **hist_sub_id** 9 要素清单（实测确认）；**hist_sub_id2 提供上述全部要素**（控制台 2026-12-04）；`prei` 为固态降水、不等价覆冰（用户口径）；覆冰仍无直接实况，组合代理可在 hist_sub_id2 回测 | 已确认（分订阅） |
| 12 | hist_sub_id2 分辨率/计费 | 未测（首轮） | 待最小要素集探针 | 待确认（首轮；分辨率已由下方 probe_history2 实测确认） |

**实测（2026-12-04，探针 `scripts/probe_history2.py`，2 次真实调用，hist_sub_id2，详见 `scripts/probe_history_result2.md`）：**

两次请求均只发往 `GET /v2/history/point`，绕过 `client.py` 的 JSONL 额度台账（预期行为，不补写）。凭据按 `config.py:70-123` 的候选机制命中仓库根 `.tjweather-rc`，选用 `hist_sub_id2`（key 前 4 位 `tj_l***`、sub 前 4 位 `sub_***`；完整值不落盘，临时原始响应脱敏）。两次均 `loc=112.55,37.87`、`baseTime=2026120308`、`tz=8`、`fields=t2m,ws100m,ssrd,cldt,prei`：Call 1 `fcst_days=1`/`fcst_hours=8`/`t_res=1h` → **HTTP 200 / `code=200`，32 行 data**，首行 `time=2026-12-03T09:00+08:00`（起报+1h）、末行 `2026-12-04T16:00+08:00`（起报+32h），`time_init=2026-12-03T08:00+08:00`；Call 2 仅改 `t_res=15min`、`fcst_hours=0` → **HTTP 403 / `code=20010`「时间分辨率未授权: 15min」**，`data=null`。硬上限 2 次已用满，未发第 3 次。

| 核对项 | 实测结论（2026-12-04，probe_history2.py，hist_sub_id2） | 更新后状态 |
|---|---|---|
| 端点与认证／key 共用性 | 同一 `TJW_API_KEY` 配 `hist_sub_id2` 成功拿到 data；key 与 `hist_sub_id`／预报共用性已确认；`hist_sub_id2` 与 `real_sub_id`、`hist_sub_id` 值均不同 | 部分确认（key 共用性已确认；`real_sub_id` 能否调历史未测） |
| 可取要素范围 | `t2m`/`ws100m`/`ssrd`/`cldt`/`prei` 五要素全部返回、无 20003，与控制台「全要素」一致 | 已确认（控制台+实测） |
| `fcst_hours` 语义 | **时长参数**：`fcst_days=1`+`fcst_hours=8`+`t_res=1h` 返回 32 行（24h+8h），时间自起报+1h 连续到起报+32h，与预报端点「总时长／从起报+1h 起」一致；文档「起报时次」表述错误（用户确认 2026-12-04） | 已确认（实测行数佐证） |
| 单位口径 | `data.units`：`t2m`=**°C**（非 K）、`ws100m`=m/s、`ssrd`=W/㎡、`cldt`=`1`（0~1 比例）、`prei`=mm；历史侧不套用 K→°C／PRATEsfc×3600 映射 | 已确认（5 要素） |
| `prei` 返回形态 | 32 行中 15 行精确 0、17 行 1e-17~1e-12 mm 量级浮点残差，最大 `5.5370127e-12 mm`（12-04 04:00，`t2m≈-0.72 °C`、`cldt=0.05`）；最低温行（07:00，`t2m≈-1.90 °C`）仅 `8.48e-16 mm`。**无可辨识的有效固态降水信号，不得解读为覆冰实况；`prei` 口径仍为「固态降水，不等价覆冰」（用户口径）**，实测只描述数值、不越界解读 | 返回已确认；物理口径按用户口径 |
| `cldt` 范围 | 0~0.05（0~1 比例），32 行中仅 3 行非零 | 已确认（实测） |
| `hist_sub_id2` 分辨率 | `t_res=1h` 成功；`t_res=15min` 被拒 HTTP 403 / `code=20010`「时间分辨率未授权: 15min」，`data=null`。`20010` 不在文档错误码清单，需新增映射；两订阅统一仅 `1h` | 已确认（实测） |
| 数据时区与延迟 | `time`/`time_init` 为带 +08:00 的 ISO 串；返回末端晚于探针执行时刻，本轮未做延迟实测。**用户确认（2026-12-04）**：类比预报端点约 9h 滞后、05:00/17:00 切换起报，**非精确实测** | 时区已确认；延迟为用户口径、未实测 |
| 多点位 | **用户确认（2026-12-04）不支持多点位**，单点位设计坐实；本轮仅发单点 `loc` | 已确认（用户口径） |
| `timeStart`/`timeEnd` 格式 | 未测（2 次硬上限优先用于分辨率这一关键缺口） | 待确认 |
| 计费口径 | 响应无法推断；`hist_sub_id2` 计费口径仍待确认 | 待确认 |

**用户确认（2026-12-04）三条口径（来源：用户；非控制台截图、非精确实测）：** ①**数据延迟**：历史端点与预报端点类似（约 9 小时滞后、05:00/17:00 切换起报），标注「用户口径，与预报端点类比」，不得写成实测值；②**多点位**：不支持，单点位设计坐实；③**`fcst_hours` 语义**：官方文档写错，不是「起报时次」而是与 `fcst_days` 配合的时长参数（查询 x 天 x 小时），与现有预报端点的时长语义一致（参照 `HANDOFF.md` 0.2.0「`fcst_hours` 是总时长不是偏移」），本轮实测 32 行予以佐证。

**对施工的影响（2026-12-04 控制台清单后更新）：** 0.6.0 前置改造顺序不变。3.5 的「历史专用白名单」**不再是硬阻塞项**——已获控制台实际授权清单，白名单按订阅分表维护：hist_sub_id 按 9 要素（`t2m`/`rh2m`/`psz`/`tp`/`ssrd`/`ws10m`/`ws100m`/`wd100m`/`wd10m`），hist_sub_id2 按控制台全要素清单；两者均保留 `20003` 运行时动态剔除兜底，禁止下发清单外要素。

**probe_history2 实测补充（2026-12-04）：** `fcst_hours` 时长语义坐实（3.5 两处冲突标注已解除）；两订阅统一仅 `1h`，客户端对 `t_res != 1h` 前置拦截；错误码映射新增 `20010`（时间分辨率未授权，与 `20003` 同属订阅未授权、fail-fast 不重试）；`t2m` 实测为 °C、`ssrd` W/㎡、`cldt` 0~1、`prei` mm，不套数据集表的 K→°C／PRATEsfc×3600 映射；`prei` 返回全为浮点残差，只按「固态降水」描述、不等价覆冰，覆冰仍走组合代理（标 `proxy: true`）；key 可复用，配置层只需新增 `hist_sub_id2` 订阅标识。0.6.0/0.8.0 排期不变，无其他推翻既有设计的事实。

**剩余待确认项（probe_history2 实测后更新，共 6 项）：** ①`timeStart`/`timeEnd` 格式（两轮探针均未测）；②`hist_sub_id2` 计费口径（响应无法推断）；③精确数据延迟／更新时间（用户口径已给：类比预报约 9h、05:00/17:00 切换；非实测）；④`real_sub_id` 是否也能调用历史；⑤拒权响应（`20003`/`20010`）是否计入额度（探针绕过台账，未补写）；⑥全要素中其他字段（`ddsf_ave`/`bdsf_ave`、`u100m`/`v100m`、多层风廓线、`dpt2m` 等）的单位与取值形态（本轮仅覆盖 5 要素）。**已确认项：** key 共用性、`fcst_hours` 时长语义、`hist_sub_id2` 分辨率（仅 1h）、5 要素单位、`prei` 返回形态、`cldt` 范围、多点位不支持（用户口径）、时区格式。**15min 对两订阅均已排除（用户确认 + `hist_sub_id2` 实测 `20010`），不再列入探针计划**；后续探针（若获授权）应优先 `timeStart`/`timeEnd` 格式与计费口径的旁证。**未获授权前只做 fixture 与占位映射，不发真实请求**。

**对设计的实质影响：**
1. **历史无云量（按订阅路由）：** `hist_sub_id`（9 要素）不含 `cldt`/`cldh`/`cldm`/`cldl`，其回测模式下 PV 的 `broken_cloud_factor` 无法由历史云量计算，降级为 **`ssrd` 时序变率代理**并标注 `proxy: true`（见 2.3、6.2）；`hist_sub_id2` 有真实 `cldt`/`cldh`/`cldm`/`cldl`（≤10 天窗口），可直接计算 `broken_cloud_factor`（见 2.3、6.2）；前向盘前模式仍用预报侧 `cldt`，各口径分别标注、不得混算。
2. **覆冰无历史实况：** 覆冰无直接实况要素（任何订阅均无液态水含量／冻雨／冰厚）；`hist_sub_id2`（≤10 天窗口）可用 `dpt2m`/`t2m`/`rh2m` + `prei`/`pres` 回测组合代理判据（`prei` 为固态降水，**不等价覆冰**，用户口径 2026-12-04，标 `proxy: true`）；`hist_sub_id` 长窗口路径只能前向提示。这是上游授权范围的**数据边界，不是缺陷**，输出中显式声明，禁止用预报侧要素回填历史侧（见 9.1）。

---

## 附录 A：设计点 → 现有代码映射表

| 设计点（章节） | 现有代码位置（已核实） | 复用方式 / 变更后归属 |
|---|---|---|
| 定位与免责（1.1~1.4） | `HANDOFF.md:107`、`__init__.py:1-4`、`server.py:18-19,81-92,318-319` | 沿用 `SOURCE`/`DISCLAIMER`/`_envelope()`；新增 `rulebook_gaps` 进同一 envelope |
| 数据缺口显性化（1.3） | `hints.py:181-191`、`server.py:24` | 原样继承 `data_gaps`，并列新增 `rulebook_gaps` |
| L1 取数（2.1） | `client.py:434-438`、`elements.py:25-43,92-106`、`server.py:375-442` | 不重建；新工具复用 `_client()` / `_window_for()` / `series_for_window()` |
| L1 缓存与额度（2.1、3.2、4.2） | `client.py:43,232-234,336-394`、`HANDOFF.md:106` | 主缓存失效策略不变；新增只读快照归档（4.2） |
| L1 物理模型（2.1、2.3） | `power.py:20-104`、`pv.py:25-112`、`daily.py:70-109` | `strategy.py` 直接调用 `pu_from_wind/pu_from_curve/pu_from_ghi`，不改模型口径 |
| L1 风险提示（2.1、2.3） | `hints.py:19-45,75-192` | 阈值表可覆盖机制保留；"接近切出"判据 `hints.py:98-100` 被 L3 复用 |
| L1 派生量（2.1、4.3） | `derive.py:12-79` | `wind_at_height`/`apparent_daytime`/`dew_point` 复用；新增 HDD/CDD/体感温度 |
| L2 规则层（2.2、5） | `render.py:214-221`（PROFILES 注册表范式）、`CHANGELOG.md:5` | 新建 `rulebook.py` + `rules/shanxi/`；版本纪律沿用三处版本号 |
| L3 策略层（2.3） | `power.py:29`（三次方）、`hints.py:98-100`（接近切出）、`derive.py:59-61`（白天） | 新建 `strategy.py`；不碰 `client.py` |
| L4 叙事层（2.4、3.4） | `render.py:3-9,202-221`、`server.py:313-372`、`tests/fixtures/render_three_day_outlook.golden.md` | 新增 `day_ahead_trading_brief` 条目 + 独立金样本；契约不变 |
| `get_rulebook`（3.1） | `server.py:104-117`（get_capability 范式） | 新注册工具，零额度 |
| `forecast_revision`（3.2） | `client.py:359-386`（起报失效） | 新增快照层；零额度硬边界 |
| `trading_snapshot`（3.3） | `server.py:257-310`（daily_summary 范式）、`server.py:54-67`（period 解析） | 独立工具；复用 `step_hours` 逻辑与 `_envelope()` |
| 新 profile（3.4） | `render.py:224-229`（render_profile 分发） | 注册表新增条目；未知 profile 报错范式沿用 |
| `get_history`（3.5） | `config.py:26`（base_url）、`client.py:400,414-430,490-499`（请求／错误码／行解析）、`elements.py:123-141`（别名解析） | 新增 endpoint path 支持与历史专用白名单／映射；官方文档规格见 3.5/9.5；按链接调用次数计费 |
| 15min 贯通（4.1） | `client.py:438`、`daily.py:8,116,129,140-151`、`power.py:47-104`、`pv.py:53-112`、`server.py:198-244,270,290` | 仅加 `step_hours`/`t_res` 参数；修 `pv.py:74`、`daily.py:105,186` 行数冒充小时数 |
| 回测与金样本（6.2、8.1） | `tests/fixtures/sample.json`、`tests/test_offline.py`（92 项）、`CHANGELOG.md:41` | 默认离线 fixture + 可选真实历史档（`get_history`），按数据来源分组；不混算 |
| 定位文案同步（8.1） | `__init__.py:1-4`、`server.py:1-4`、README.md | 0.6.0 验收项；保留"不声称功率预测精度"红线 |
| 政策漂移（6.3） | `rules/shanxi/CHANGELOG.md`（拟建） | `rulebook.diff()` 纯函数；不进成稿固定段 |
| 版本与发布（8.2） | `pyproject.toml:7`、`__init__.py:8`、bundle `package.json:3`、`CHANGELOG.md:5`、`HANDOFF.md:113` | 纪律原样沿用 |
| 规则 provisional 化与负荷侧指数（4.3、6.3、9.1） | `rulebook.py`（`diff`）、`server.py`（`get_rulebook.compare_with`）、`derive.py`（HDD/CDD/体感）、`trading.py`（`load_index` / 基准覆盖）、`scripts/backtest.py`（`--compare-with`） | 0.9.0 已实现；142 号官方原文未取得、B 类不纳入，保留占位警示 |

## 附录 B：术语表

| 术语 | 本文含义 |
|---|---|
| 理论出力 | 由功率曲线／辐照×PR×温度修正映射出的演示值，非功率预测（`power.py:1-5`、`pv.py:1-10`） |
| 条件化经验区间 | 由气象条件触发的经验系数算出的 P10/P50/P90 带宽，非统计分位数 |
| rulebook | 市场规则配置文件（山西首版），含时段表、申报约束、考核、场站约束与不确定度系数；首版全占位 |
| 占位待核对 | 数值无官方依据、须以交易中心正式文本替换的强制标记 |
| 96 点映射 | 15 分钟粒度下 24 小时的点位索引 0~95 到五档时段的映射 |
| 免考核带宽 | 申报电量与考核电量之间允许免于考核的相对偏差 ±X%（占位） |
| 敞口金额 | 按 P10/P50/P90 三档估算的超带电费，非实际结算值 |
| 起报快照 | 上一期 `run_time_init` 对应的取数结果归档，用于零额度对比 |
| 日内预期差信号 | 两期起报之间风速／辐照／电量变化与爬坡漂移的规则判定，非预测更新 |
| 历史 API | 独立端点 `GET /v2/history/point`（官方文档，2026-12-04 核对）；`key` + `subscriptionId` 鉴权；按链接调用次数计费 |
| 链接 | 历史 API「日期 × 起报时次」生成的一条调用 URL，每条即一次计费调用；7 天 × 2 时次 = 14 条 |
| data_gaps / rulebook_gaps | 气象要素缺口 / 规则侧缺口，二者并列显性化 |

## 附录 C：山西占位值待核对清单

> **规则调研为独立工期，由用户另行安排；在此之前占位值仅作 schema 与演示口径，不是政策事实，不得用于正式申报。** 全部为**占位待核对**；核对渠道建议：山西电力交易中心平台现货实施细则／考核细则／结算细则类文件，以及省发改委／能源局、国家能源局山西监管办公开文件。**2026-12-15 更新：A 类 4 项已按 V16.0 公开文本 provisional 化（见 9.1）；下表保留首轮占位值作历史记录，当前生效值以 `rules/shanxi/rulebook.json` / `rules/shanxi/CHANGELOG.md` 为准；142 号官方原文未取得、B 类不纳入 0.9.0。**

| # | 字段（5.2 路径） | 占位值 | 核对要点 | 来源渠道（建议） |
|---|---|---|---|---|
| 1 | `time_segments.point_map` | 深谷 p00-p23；低谷 p24-p31、p48-p55；平段 p32-p39、p56-p67、p84-p95；高峰 p40-p47、p68-p75；尖峰 p76-p83 | 分档名称、档数、逐点边界 | 现货交易实施细则（分时段的划分条款） |
| 2 | `time_segments.segment_prices.*` | −50 / 180 / 350 / 650 / 900 元/MWh | 是否存在官方分时价格或仅作风险标注 | 现货实施细则、月度交易公告 |
| 3 | `declaration.deadline` | D-1 10:30 | 日前申报截止时刻与时区 | 交易公告／交易日历 |
| 4 | `declaration.power_limits_mw` | 0~5 MW | 单机演示容量，非场站实际容量 | 场站并网协议（内部口径） |
| 5 | `declaration.energy_limits_mwh` | 0~120 MWh/日 | 日电量上下限 | 交易公告／考核细则 |
| 6 | `declaration.price_limits_yuan_per_mwh` | −50~1500 元/MWh | 报价上下限、负价是否允许 | 现货实施细则 |
| 7 | `deviation.tolerance_band_pct` | ±5% | 免考核带宽 X% | 考核细则 |
| 8 | `deviation.band_basis` | `declared_energy` | 带宽基准（申报电量／装机） | 考核细则 |
| 9 | `deviation.excess_charge.*` | linear×1.0×月度均价 350 元/MWh | 超带单价公式、参考价、上限 | 结算细则 |
| 10 | `deviation.settlement_cycle` | monthly | 考核结算周期 | 结算细则 |
| 11 | `station.maintenance` | 空列表 | 检修计划字段格式与降容口径 | 场站生产计划（内部口径） |
| 12 | `station.curtailment_priority` | 风 1 / 光 2 | 限电优先级顺序 | 调度规则／并网协议 |
| 13 | `uncertainty.*` | 0.12 / 0.25 / 0.18 / 0.06 / 0.45 | 经验系数需历史误差统计校准；首版无依据 | 内部历史误差复盘（如有） |
| 14 | `load_index.hdd_base_c / cdd_base_c` | 18 / 26 ℃ | 度日基准温度 | 行业协会／调度口径（内部确认） |
| 15 | `risk_flags.negative_price_window` | 价格 <0 且深谷 | 负电价高危判据 | 现货实施细则／历史出清复盘 |
| 16 | `risk_flags.evening_ramp_window` | 17:00–21:00 | 晚高峰观察窗口 | 调度运行规程（内部确认） |
| 17 | `risk_flags.ramp_shift_alert_minutes` | 30 分钟 | 爬坡漂移告警阈值 | 内部风控口径 |
| 18 | `effective_date` | 2026-12-01 | 规则生效日期（占位，非官方发布日） | 官方文件发布日期 |

> 清单中任何一项在拿到官方文本并双人复核前，都不得把 `status` 改为 `official`，也不得在成稿中去掉占位警示。
