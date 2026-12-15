# 天机气象 · 电力提示 MCP

把天机气象 `/v2` 的预报要素，转成**面向电力资产的天气提示**，通过 [Model Context Protocol](https://modelcontextprotocol.io) 交给任意支持 MCP 的 agent 调用。

不是又一个"给个坐标返回一堆数"的天气接口——它直接回答电力行业的问题：这里明天有没有大风、会不会覆冰、光伏几点被云挡住、理论出力大概多少；并在**山西电力现货盘前决策支持（规则 provisional，仍占位待核对）**方向上提供当前生效规则、96 点时段表与申报/考核参数的可审计视图。

**口径红线：** 理论出力为演示模型，非功率预测，不声称任何预测精度；规则当前 `status=provisional`（非 `official`），142 号官方原文未取得，不可用于正式申报。

> **English summary** — A Model Context Protocol server that turns TIANJI Weather `/v2` forecasts into power-sector advisories (high wind, icing, extreme temperature, heavy rain, cloud cover) plus a demonstrative theoretical power model for wind and PV. It also exposes a provisional Shanxi day-ahead rulebook (zero quota, not valid for formal market declaration; official text of the 2026 No.142 revision has not been obtained). Python 3.10+, STDIO transport, one API request per location/window, and every result carries its trigger thresholds and data gaps.

---

## 它做什么，不做什么

**做**：

- 六类电力场景提示，按事件合并，附触发条件、证据数值、时间窗
- 逐时要素快照（含露点、轮毂风速、风力等级等派生量）
- 理论出力演示：风电按功率曲线（切入/额定/切出/轮毂高度/容量可调），光伏按辐照度 × 性能比 × 温度修正
- 山西现货盘前规则视图：`get_rulebook` 展示规则版本、内容哈希、96 点时段表与申报/考核参数及逐字段 source 标注；`compare_with` 可传本地旧规则做零额度差异对比（规则 provisional，零额度）
- 明确的 `data_gaps` / `rulebook_gaps`：这次判定缺了哪些要素、规则是否占位或未生效，结论因此打了多少折扣

**不做**：

- 不做功率预测，不声称任何功率/电价预测精度，不做发电量考核口径，不含尾流、限电、机组可用率
- 不拿占位规则进入正式申报，不输出"上期规则/规则变化"列（本服务沿用无参考期口径）
- 不做资产台账管理，输入是坐标而不是场站
- 不替代正式气象预报——所有结果都是**参考提示**

## 特性

- **一次取齐，按需计算**：同一坐标 + 同一窗口只发一次 API 请求，之后所有工具复用缓存，零额外请求；结果同时落盘，跨进程复用、按起报翻页（05:00 / 17:00）失效
- **要素注册表驱动**：未授权要素在组装请求前就被挡掉，不会因为一个坏字段让整次请求失败
- **起报对齐**：自动识别最新起报（05:00 / 17:00 切换）与可取时长，多要余量后裁到请求窗口；覆盖不足会明确报告，而不是悄悄少给
- **逐日汇总**：`daily_summary` 按自然日聚合出日表，首/末日不足整天会标注时段，降水按小时率求和；可附逐日理论电量（演示模型）
- **固版输出**：`render_report` 按模板把分析固化成**字节稳定**的成稿，要点由规则生成，警示与免责位置固定（金样本测试锁格式，改格式必须升 `format_version`）
- **额度自保护**：进程级调用预算、缓存 TTL、非法参数在发请求前拦截；每次真实请求落盘台账，`get_capability` 可查今日用量
- **离线可测**：389 项离线测试（真实响应 fixture + 合成数据 + 规则金样本），不联网、不需要凭据；push 到 GitHub 后 CI 自动再跑一遍

## 安装

三种方式任选其一，都要求 **Python ≥ 3.10**。

### 方式一：下载压缩包（不想装 git 的用户）

```bash
curl -LO https://github.com/txZheng/tianji-power-mcp/archive/refs/heads/main.zip
unzip main.zip && cd tianji-power-mcp-main
python3 -m venv .venv
.venv/bin/pip install -e .
```

如果 Releases 页面提供了打包好的版本，也可以直接下载对应 zip 解压。

### 方式二：git clone

```bash
git clone https://github.com/txZheng/tianji-power-mcp.git
cd tianji-power-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
```

### 方式三：pip 直接安装（不用克隆）

```bash
pip install "git+https://github.com/txZheng/tianji-power-mcp.git"
```

装完会得到 `tianji-power-mcp` 命令，可以直接作为宿主的启动命令：

```bash
tianji-power-mcp
```

用 [uv](https://docs.astral.sh/uv/) 的话可以更省事，连虚拟环境都不用建：

```bash
uvx --from "git+https://github.com/txZheng/tianji-power-mcp.git" tianji-power-mcp
```

> 方式三装进 uv 的缓存目录，通常定位不到你的 `.tjweather-rc`，凭据建议通过宿主的环境变量注入（见下文各宿主配置里的 `env` 字段）。

## 配置凭据

还没有 API 凭据的话，先到天机气象官网申请：

- [API-KEY 申请与权益查询](https://www.tjweather.com/info/doc/video/tutorial1.html) —— 注册、申请 API-KEY、查看订阅权益
- [天机 API 概览](https://www.tjweather.com/info/doc/download/api/readme.html) —— 端点、错误码、调用频率
- [JSON 格式 API 文档](https://www.tjweather.com/info/doc/download/api/weather/json.html) —— 要素码表与参数说明

拿到 key 之后，凭据由服务自己读取，**宿主的 JSON 配置里不需要出现任何密钥**：

- 读取顺序：环境变量 > `TJW_CREDENTIAL_FILE` 指定的文件 > 凭据文件 `.tjweather-rc`（兼容旧的 `.env`）
- 服务从**包自身所在位置逐级向上**查找 `.tjweather-rc`（最多 8 层），因此**与宿主把工作目录设成什么无关**：
  - `pip install -e .`（源码方式）→ 向上命中仓库根目录；
  - 装进部署目录的 venv（如 `<运行目录>/.venv/...`）→ 向上命中该运行目录；
  - `pip install git+...` / `uvx` 装进与凭据无关的位置 → 找不到凭据文件，走环境变量或 `TJW_CREDENTIAL_FILE`
- 本地状态目录 `.runtime`（落盘缓存、额度台账）锚定在凭据文件所在目录；找不到任何凭据文件时退回包的 `PROJECT_ROOT`
- 找不到凭据时的报错会列出全部搜索过的位置，按提示三选一即可

`.tjweather-rc` 已被 git 忽略。建议再收紧权限，避免同机其它用户读到：

```bash
chmod 600 .tjweather-rc
```

内容格式：

```bash
cp .tjweather-rc.example .tjweather-rc
# 编辑 .tjweather-rc，填入你自己的 key 与订阅 ID
```

| 变量 | 必填 | 说明 |
|---|---|---|
| `TJW_API_KEY` | ✅ | 天机气象 API key |
| `TJW_SUBSCRIPTION_ID` | ✅ | `/v2` 端点必需的订阅 ID（也接受 `real_sub_id`） |
| `TJW_CREDENTIAL_FILE` | ❌ | 凭据文件绝对路径；不设则自动从包位置逐级向上查找 `.tjweather-rc` |
| `TJW_BASE_URL` | ❌ | 默认 `https://api.tjweather.com/v2` |
| `TJW_MAX_CALLS` | ❌ | 进程级调用预算，默认 20 |
| `TJW_RUN_LAG_HOURS` | ❌ | 起报可用滞后，默认 9（08 时起报 17:00 可用、20 时起报次日 05:00 可用） |
| `TJW_PAD_HOURS` | ❌ | 取数时多要的余量小时，默认 3 |
| `TJW_MAX_FETCH_DAYS` | ❌ | 单次最多取几天，默认 10（订阅上限常见 5/10/15/30/45） |
| `TJW_DISK_CACHE` | ❌ | 落盘缓存开关，默认开（设 `0` 关闭）：整段结果写盘跨进程复用，起报翻页（05:00/17:00）失效 |

## 启动

这个服务走 **STDIO 传输**：没有端口、没有网页、没有交互界面，由宿主作为子进程拉起并对话。

```bash
tianji-power-mcp
# 或：python -m tianji_power_mcp.server
```

在终端里直接运行会**静默等待**（在等 stdin 上的 JSON-RPC 消息），这是正常的，`Ctrl+C` 退出。想确认它是否健康，跑自检脚本（不消耗额度）：

```bash
python scripts/smoke_stdio.py
```

## 接入宿主

所有宿主都需要这三个参数，只是写法不同：

| 字段 | 值 |
|---|---|
| `command` | `tianji-power-mcp`（pip 安装）或 `<REPO_DIR>/.venv/bin/python`（源码安装） |
| `args` | pip 安装留空；源码安装为 `["-m", "tianji_power_mcp.server"]` |
| `env` | 通常留空（服务自己定位凭据文件）；定位不到时给 `TJW_CREDENTIAL_FILE`，或 `TJW_API_KEY`+`TJW_SUBSCRIPTION_ID` |

### 让 agent 自己接入（推荐）

不想手改配置的话，把下面这段整段发给你正在用的 agent（DeepSeek Harness、WorkBuddy、Cursor 等），它会自己完成下载、安装、注册和自检。

```text
请帮我接入「天机气象 · 电力提示」MCP 服务，按下面步骤做，每步做完简短回报：

1. 安装
   git clone https://github.com/txZheng/tianji-power-mcp ~/mcp/tianji-power-mcp
   cd ~/mcp/tianji-power-mcp && python3 -m venv .venv && .venv/bin/pip install -e .

2. 凭据：向我索取 API key 和订阅 ID（不要自己编，也不要写进任何会进 git 的文件），
   写入 ~/mcp/tianji-power-mcp/.tjweather-rc：
     TJW_API_KEY=...
     TJW_SUBSCRIPTION_ID=...

3. 按你所在宿主注册这个 stdio 服务，服务名用 tianji-power：
   - DeepSeek Harness：按 git 规格 github:txZheng/tianji-power-mcp#path:dsh-bundles/tianji-power
     装 bundle，服务注册写在 profile 的 cordis.patch.yml（见下文 DeepSeek Harness 一节）
   - WorkBuddy：写进 ~/.workbuddy/mcp.json 的 mcpServers
   - Claude Desktop / Cursor：写进各自的 mcpServers 配置
   启动参数统一为：
     command = ~/mcp/tianji-power-mcp/.venv/bin/python
     args    = ["-m", "tianji_power_mcp.server"]
     cwd     = ~/mcp/tianji-power-mcp

4. 自检（不消耗 API 额度）
   cd ~/mcp/tianji-power-mcp && .venv/bin/python scripts/smoke_stdio.py
    应列出 11 个工具，其中包含 get_dataset、get_rulebook、trading_snapshot 与 daily_summary。

5. 回报：安装路径、服务名、工具列表、以及 get_capability 返回的已授权要素数量。
   注意：不要为了验证去跑 scripts/smoke_live.py，它会消耗 API 调用额度。
```

只需要装好、凭据你自己后面再填的话，一句话就够：

```text
帮我接入天机电力气象 MCP：git clone https://github.com/txZheng/tianji-power-mcp ~/mcp/tianji-power-mcp 并
`pip install -e .`，然后按你当前宿主的 MCP 配置注册 stdio 服务
（command 用 .venv/bin/python，args 用 -m tianji_power_mcp.server），凭据我稍后提供。
```

agent 执行过程中可能会请你确认路径、Key、以及是否写入宿主配置——这些是正常的安全确认，确认后它会自己跑完自检。

### DeepSeek Harness

仓库里的 [`dsh-bundles/tianji-power`](dsh-bundles/tianji-power) 是一个纯元数据 bundle（locale / 图标 / 文档，不含 JS 代码），按 git 规格直接安装：

```
github:txZheng/tianji-power-mcp#path:dsh-bundles/tianji-power
```

MCP 服务注册放在 profile 层的 `cordis.patch.yml`（command 路径是宿主机特有的，所以不进 bundle；bundle 自带的 patch 刻意保持为空列表）：

```yaml
- insert:
    - id: tianji-power-mcp
      name: "@deepseek-ai/dsh-mcp-client"
      config:
        serverName: power
        transport: stdio
        command: ~/mcp/tianji-power-mcp/.venv/bin/python   # 换成你的实际路径
        args: ["-m", "tianji_power_mcp.server"]
        cwd: ~/mcp/tianji-power-mcp
        failOnStartupError: true
```

装好后重启，工具会以 `mcp__power__*` 的名字出现。

### WorkBuddy

WorkBuddy 支持两级 MCP 配置，按需选一个：

| 级别 | 路径 | 适用 |
|---|---|---|
| 用户级 | `~/.workbuddy/mcp.json` | 所有项目复用 |
| 项目级 | `<项目目录>/.workbuddy/mcp.json` | 只在当前项目生效 |

也可以在客户端里走可视化入口：侧边栏 **插件 → MCP 服务器**，然后填同样的配置。

配置文件内容：

```json
{
  "mcpServers": {
    "tianji-power": {
      "type": "stdio",
      "command": "/absolute/path/to/.venv/bin/python",
      "args": ["-m", "tianji_power_mcp.server"],
      "cwd": "/absolute/path/to/tianji-power-mcp",
      "description": "天机气象 · 电力提示"
    }
  }
}
```

**凭据不写在这里。** 服务启动时会自己去仓库目录读 `.tjweather-rc`（上文的读取顺序），所以这份 JSON 里没有任何秘密，可以放心备份、截图、分享。只有在你用 `pip install git+...` 没克隆仓库时，才需要额外补 `"env": {"TJW_API_KEY": "...", "TJW_SUBSCRIPTION_ID": "..."}`。

用 pip 安装的话把 `command` 改成 `tianji-power-mcp`、`args` 留空即可。配置格式参见 [WorkBuddy MCP 文档](https://www.workbuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/MCP-Guide)。

### 其它 JSON 型宿主（Claude Desktop / Cursor）

```json
{
  "mcpServers": {
    "tianji-power": {
      "command": "/absolute/path/to/.venv/bin/python",
      "args": ["-m", "tianji_power_mcp.server"],
      "cwd": "/absolute/path/to/tianji-power-mcp"
    }
  }
}
```

- Claude Desktop：`~/Library/Application Support/Claude/claude_desktop_config.json`（macOS）
- Cursor：`~/.cursor/mcp.json`

### 接入后怎么问

接好之后直接用自然语言提问，不需要记参数：

- 「大同未来 3 天风光情况如何」（`render_report` 出固版成稿；要结构数据则用 `daily_summary`）
- 「用山西规则给我一份日前交易盘前简报」（`render_report` 的 `day_ahead_trading_brief` profile；规则 provisional，不可用于正式申报）
- 「112.55,37.87 明天有没有覆冰条件」
- 「用切入 3、额定 13、切出 20、容量 5MW 算一下这里的理论出力」
- 「这个点位光伏这周理论出力多少」
- 「用仓库里那份旧规则对比一下现在这版规则变了什么」（`get_rulebook` 的 `compare_with`；零额度，只接受本地旧规则文件）
- 「明天太原盘前快照里的负荷侧指数是什么口径？基准温度能按 26/20 算吗？」（`trading_snapshot` 的 `hdd_base_c` / `cdd_base_c`；`load_index` 为内部占位，非负荷预测）

坐标格式统一为 `经度,纬度`（经度在前）。工具返回里的 `data_gaps` 请一并转述，它说明这次判定缺了哪些要素。

## 工具

| 工具 | 用途 | 是否发请求 |
|---|---|---|
| `get_capability` | 已授权要素、已知不可用要素、调用预算、缓存策略 | 否 |
| `get_rulebook` | 山西现货当前生效规则：版本 / 内容哈希 / 完整 96 点时段表 / 申报与考核参数 / 逐字段 source 标注；`compare_with` 传本地旧规则路径时新增 `rulebook_compare`（diff + 回测摘要）；**provisional，不可用于正式申报**，仅 `market="shanxi"` | 否（零额度，只读本地文件） |
| `get_dataset` | **唯一取数入口**，返回时段内全部已授权要素；`period` 定窗口、`fields` 投影列、`limit` 截断返回行数 | 首次 1 次 |
| `power_weather_hint` | 六类提示，按事件合并，带触发条件与证据 | 首次 1 次 |
| `wind_solar_snapshot` | 风电/光伏关键要素逐时快照 | 首次 1 次 |
| `theoretical_power` | 理论出力演示，`kind="wind"` 或 `kind="pv"` | 首次 1 次 |
| `daily_summary` | 逐日汇总：按自然日聚合成日表（首/末日标注时段、降水求和），`kind=wind/pv/both` 附逐日理论电量 | 首次 1 次，之后复用缓存 |
| `render_report` | 固版输出：按 profile 渲染字节稳定的成稿（`three_day_outlook`：三日风光展望；`day_ahead_trading_brief`：日前交易盘前简报，规则 provisional）；另有 `t_res`（默认 `1h`）与 `rulebook_version` 参数 | 首次 1 次，之后复用缓存 |
| `forecast_revision` | 零额度：本地对比最新起报与上一期快照，输出风速/辐照/理论电量 ΔMWh 与爬坡漂移；仅读本地快照、不发请求，空 Δ / 缺口原样转述 | 否 |
| `trading_snapshot` | 按 96 点时段表聚合风光理论出力与电量，标注负电价 / 深谷高危窗口与晚高峰净负荷爬坡；可选 `hdd_base_c` / `cdd_base_c` 覆盖基准温度，返回 `load_index` 紧凑汇总（内部占位，非负荷预测）；规则 provisional，不可用于正式申报 | 首次 1 次，之后复用缓存 |
| `get_history` | 按日期区间与起报时次返回逐时行与覆盖情况，供回测与误差统计复用；两订阅自动路由、仅 `t_res=1h`；真实调用按链接次数计费、需按次授权 | 真实取数时按链接计费（本地校验失败为 0） |

### 规则状态与版本替换

当前规则 `status=provisional`、`rulebook_version=shanxi-provisional-v2`、`content_hash=0538d9791c27`（文件字节 SHA-256 前 12 位）、`effective_date=2026-12-01`（占位，非官方发布日）。A 类 4 项按晋能源电力发〔2025〕260号《电力市场规则体系（V16.0）》现行公开文本 provisional 内置：15 分钟 / 96 点；现货申报价 0–1500 元/MWh（占位下限 −50 与官方冲突，已改 0）；日前申报截止 `D-1 09:30`（新能源场站 D-1 08:00 报次日 96 点功率预测曲线属另一主体与用途）；结算周期 `daily_clear_monthly_settle`（批发日清月结，零售按月另述）。晋能源电力函〔2026〕142号（V16.0 2026-04 修订）官方原文仍未取得、未复核，**142 风险保留**；B 类（官方偏差 / 超额获利回收公式重构策略）经用户拍板不纳入 0.9.0，后续单开版本；其余字段保留 internal / experience 占位并标注。`status=official` 之前，输出一律保留「占位规则，不可用于正式申报」警示。

离线替换演练（零真实请求、零额度；旧规则 fixture `tests/fixtures/rulebook_shanxi_placeholder_v1.json`，新规则为当前随包 provisional）：

1. 人工维护源 `rules/shanxi/rulebook.source.yaml` 逐字段替换并更新 `source_notes` / `effective_date` / `rulebook_version`；用 `scripts/rulebook_to_json.py` 转写，再跑 `.venv/bin/python scripts/rulebook_to_json.py --check` 确认两处 JSON 一致。
2. `rulebook.diff(old, new)` 看字段级变化（`field_path` / `old` / `new` / `placeholder_changed`）；或调用 `get_rulebook(compare_with="tests/fixtures/rulebook_shanxi_placeholder_v1.json")` 看零额度的 `rulebook_compare`。
3. `.venv/bin/python scripts/backtest.py --compare-with tests/fixtures/rulebook_shanxi_placeholder_v1.json`（新规则默认当前随包，可用 `--new-rulebook` 指定）看 `affected_hours` / `declared_delta_mwh` / `exposure_delta_yuan`。旧 fixture → 当前 provisional 的摘要为 `periods=4, hours=10, affected_hours=0, declared_delta_mwh=0.0, exposure_delta_yuan=0.0`，因策略实际使用的数值字段未变，不是对比失效。
4. 更新受影响金样本与 `rules/shanxi/CHANGELOG.md`；规则替换只升 `rulebook_version`，不升 MCP 版本。**双人复核并取得 142 号官方原文前不得升 `official`。**

**升级路径（后续规划，未实现）：** 待历史取数能力落地并确认套餐包含可用实测 / 再分析要素后，P10/P50/P90 可从当前「气象条件化经验近似」升级为基于「历史预报 − 实测」误差统计的分位数；在升级完成前，不得把 P10/P50/P90 表述为预测区间或置信区间，也不声称功率预测精度。

### 窗口怎么定：`period` 与 `hours`

所有工具都接受 `period`（人话时段）和 `hours`（从现在起算的小时数），`period` 优先，留空才用 `hours`。

| `period` 写法 | 解析成 |
|---|---|
| `未来24小时` / `未来72小时` | 从此刻起的滚动窗口 |
| `未来3天` / `未来一周` | 今晚剩余 + 明天起的 3 / 7 个完整自然日（到第 N 天 24:00），最后一天不会缺尾 |
| `今天` / `明天` / `后天` | 当天 00:00 – 次日 00:00 |
| `明天下午` / `今天白天` / `后天夜间` | 当天对应时段（下午 12–18、白天 8–20、夜间 20–24） |
| `2026-12-01` | 当天 00:00 – 24:00 |
| `2026-12-01~2026-12-03`、`2026-12-01T08:00~2026-12-02T08:00` | 显式区间 |

### 数据锚在起报时刻

天机接口只返回**最新一次起报**（北京时 08:00 / 20:00，分别在 17:00 / 次日 05:00 可用），请求参数里没有选择起报时次的开关；返回的数据从 `time_init + 1 小时` 开始。

所以客户端不是「要多少天就取多少天」，而是：

1. 按 `05:00 / 17:00` 的切换规律估算此刻能拿到的最新起报
2. 取数天数 = ⌈(窗口结束 − 起报估算) / 24⌉ + 安全余量（`TJW_PAD_HOURS`）
3. 拿到数据后，用响应里的 `time_init` 与首末时间**校验覆盖**，末尾不够自动补取一次
4. 最后把数据**裁到请求窗口内**，各工具只分析窗口里的行

响应里的 `api.coverage` 说明覆盖情况：

- `complete: true`：请求窗口被完整覆盖
- `missing_head_hours > 0`：窗口开头早于最新起报，**补不回来**（接口没有历史或指定起报的能力），只能如实报告
- `missing_tail_hours > 0`：超出可取预报时长（订阅上限，接口错误码 20009）

### `limit` 的语义

`get_dataset` 的 `limit` 只截断本次返回的行数，不改变取数窗口、不影响缓存、更不影响其他工具计算所用的完整数据。

- `window_rows`：请求窗口内的行数
- `total_rows`：这次取回的完整数据集行数（起报锚定，含窗口外余量）
- `returned_rows`：实际返回的行数（受 `limit` 影响）
- `truncated`：`returned_rows < window_rows`，即 `limit` 真的截断了这次返回

## 取数模型

天机 `/v2` 一次返回该点位该窗口的全部要素，服务端不做字段级筛选。因此客户端的设计是：

1. 首次访问某坐标时，把**全部已授权要素**拼成一个请求发出去
2. 结果进两级缓存（键只含 `(坐标, 分辨率)`）：内存 TTL 10 分钟；落盘条目锚定起报，05:00 / 17:00 翻页才失效，跨进程复用
3. 之后风电、光伏、理论出力、原始取数都从这份缓存里投影出需要的列
4. 缓存比请求窗口长（起报锚定 + 余量），工具始终只取窗口内的行

所以「先问风光提示，再问理论出力」总共只有 **1 次** API 调用；重启进程、换个会话再问，只要还没过翻页点，仍然是这 1 次。

## 支持的要素

| 要素 | 含义 | 单位 |
|---|---|---|
| `t2m` | 2 米温度 | °C |
| `rh2m` | 2 米相对湿度 | % |
| `psz` | 地表气压 | Pa |
| `tp` | 总降水 | mm/hr |
| `pres` | 降雪量 | mm |
| `ssrd` | 地表向下短波辐射（GHI） | W/㎡ |
| `ws10m` / `ws100m` | 10 米 / 100 米风速 | m/s |
| `wd100m` | 100 米风向 | ° |
| `cldt` / `cldh` / `cldm` / `cldl` | 总 / 高 / 中 / 低云量 | 0~1 |

**按订阅授权**：要素可用性取决于你的订阅，`get_capability` 会返回当前实际可用的清单。已知常见的未授权要素（如 `gust`、`cape`、`dpt2m`、`prei`、`ddsf_ave`、`bdsf_ave`）在本仓库的注册表里被显式标注，不会进入请求。

## 设计原则

1. **注册表驱动**：`elements.py` 是唯一要素来源，未授权要素在请求组装前就被挡掉
2. **降级而不失败**：缺要素时返回 `data_gaps` 说明影响，而不是整次请求 403
3. **阈值透明**：判定阈值随结果一起返回，可按自己的运行规程覆盖
4. **代理判据显式标注**：没有能见度要素时雾是代理判据；没有液态水含量与冻雨要素时覆冰是气象条件代理、**不代表冰厚**
5. **理论出力只是演示**：按功率曲线由风速/辐照映射，不含机组可用率、尾流与调度约束

## 局限与免责

- 所有输出均为**参考提示，非正式气象预报，不构成生产指令**
- 覆冰、大雾为**代理判据**，不是物理量；重冰区、航空放行等场景不足以支撑决策
- 理论出力是**未标定的演示模型**，实际发电量还需乘可用率、扣尾流与限电，并按现场标定
- 光伏按水平面 GHI 计算，未做倾斜面转换（可用 `tilt_gain` 显式补偿）
- 数据来源：中科天机气象 API，使用请遵守对应服务条款
- 规则当前为 `provisional`（A 类按 V16.0 公开文本 provisional 内置，142 号官方原文未取得、未复核），**不可用于正式申报**；B 类偏差 / 超额获利回收公式重构不纳入 0.9.0，后续单开版本
- `trading_snapshot.load_index` 的 HDD/CDD 基准温度与 Steadman 体感经验式为 internal / experience 占位，非官方规则、非负荷预测；任一气象要素缺测时对应派生量为 `None`，不静默补 0

## 项目结构

```
.tjweather-rc.example  凭据模板（复制成 .tjweather-rc 后填写）
LICENSE          MIT
SECURITY.md      凭据处理与漏洞报告约定
CHANGELOG.md     版本变更记录
dsh-bundles/     DeepSeek Harness 用的配置型 bundle
.github/         CI：push / PR 自动跑离线测试
src/tianji_power_mcp/
  config.py     配置与凭据（环境变量 > .tjweather-rc）
  elements.py   要素注册表（ALL_FIELDS / 已授权 / 已拒 / 别名）
  client.py     /v2 客户端：一次取齐 + 投影、预算、缓存、要素剔除
  derive.py     派生量：露点、风切变、轮毂风速、风力等级、降水相态；1h→15min 线性插值重采样（step_hold 可选）
  daily.py      逐日汇总（自然日聚合 + 可选逐日理论电量）
  render.py     固版输出（profile 注册表 + 字节稳定成稿）
  rulebook.py   规则引擎（加载/校验/占位版 rules/shanxi；get_rulebook 零额度）
  rules/shanxi/ 山西现货规则（shanxi-provisional-v2，A 类 provisional / 142 未取得，不可用于正式申报）
  strategy.py   策略层（条件化 P10/P50/P90、考核带、敞口、判据引用）
  hints.py      提示规则引擎与事件合并
  power.py      风电理论出力（功率曲线）
  pv.py         光伏理论出力（辐照 × PR × 温度修正）
  server.py     MCP 工具定义
tests/          389 项离线测试 + 真实响应 fixture + 固版金样本
scripts/        fetch_fixture.py（1 次额度）/ smoke_stdio.py（零额度）/ smoke_live.py（1 次额度）
```

## 开发与测试

```bash
.venv/bin/python -m unittest discover -s tests -t .   # 离线，零额度
.venv/bin/python scripts/smoke_stdio.py               # 冒烟：握手 + tools/list
.venv/bin/python scripts/smoke_live.py                # 端到端（消耗 1 次额度；盘上有有效条目时为 0 次）
```

推送后 GitHub Actions（`.github/workflows/ci.yml`）会在 Python 3.10 / 3.13 上自动跑同一套离线测试。

另有一类并行的**人工对话回归测试**：在 DSH / WorkBuddy 客户端逐条粘贴自然语言话术、对答案并核对额度，发版前全量跑，见 [docs/CONVERSATION_TESTS.md](docs/CONVERSATION_TESTS.md)。

固版格式由金样本锁定（`tests/fixtures/*.golden.md`）。**有意**修改格式时：升 `format_version` → 重生成金样本 → 人工审阅 → CHANGELOG 记一条。两个 profile 各有一条重生成命令：

`three_day_outlook`（三日风光展望，format_version 1）：

```bash
.venv/bin/python -c "import tests.test_offline as t; from tianji_power_mcp import render; s,w=t.RenderProfileTest._fixture(); open('tests/fixtures/render_three_day_outlook.golden.md','w',encoding='utf-8').write(render.render_profile(s,w,'112.55,37.87')['markdown'])"
```

`day_ahead_trading_brief`（日前交易盘前简报，0.7.1 起 format_version 2；命令逐字摘自 `tests/test_trading_profile.py` 模块 docstring）：

```bash
.venv/bin/python - <<'PY'
from pathlib import Path
from tests import test_offline
from tianji_power_mcp import render, rulebook

series, window = test_offline.RenderProfileTest._fixture()
rb = rulebook.load(
    "shanxi", path="tests/fixtures/rulebook_shanxi_fixture.json", today="2026-12-05"
)
out = render.render_profile(
    series, window, "112.55,37.87", "day_ahead_trading_brief", rulebook=rb
)
Path("tests/fixtures/render_day_ahead_trading_brief.golden.md").write_text(
    out["markdown"], encoding="utf-8"
)
PY
```

写入前先按 `tests/test_trading_profile.py` docstring 的口径人工审阅成稿：不得出现禁用的统计宣传措辞，必须出现「经验近似 / 非统计分位数」与「占位 / 不可用于正式申报」，末列为敞口估算三档并列（p10/p50/p90）。

调试时**不要用 `print()`** 往 stdout 写东西——stdio 传输下 stdout 就是协议通道，会污染协议流。日志请写 `sys.stderr`。

## 版本

版本号只有一个，写在三处，发布时一起改：

| 文件 | 作用 |
|---|---|
| `pyproject.toml` | Python 包元数据，`pip show` / PyPI 上显示的值 |
| `src/tianji_power_mcp/__init__.py` | 运行时版本，MCP 握手时作为 `serverInfo.version` 上报 |
| `dsh-bundles/tianji-power/package.json` | DSH 插件包的 npm 版本，与包版本保持一致 |

改完代码按[语义化版本](https://semver.org/lang/zh-CN/)递增（修 bug 加第三位、加功能加第二位、不兼容升主版本），在 [CHANGELOG.md](CHANGELOG.md) 记一条，再打同名 tag（如 `v0.1.1`）。当前：**0.9.0**。

从 0.6.0 到 0.9.0 依次补上规则引擎与 15min 口径、策略层与 `day_ahead_trading_brief` profile、时段表各档时间范围与敞口三档并列（format_version 2）、历史取数 / 预期差 / 盘前快照三工具、规则 provisional 化与 `rulebook.diff` / 回测规则对比 / 负荷侧指数，细节见 [CHANGELOG.md](CHANGELOG.md)。

0.6.0 同时同步了定位文案：点位级气象提示 + 山西现货盘前决策支持（规则 provisional，占位待核对）；理论出力仍是演示模型，非功率预测，不声称预测精度。`get_rulebook` 只读本地规则文件，零额度；规则替换只升 `rulebook_version` 并记 `rules/shanxi/CHANGELOG.md`，不升 MCP 版本，可用 `compare_with` 与 `scripts/backtest.py --compare-with` 做离线差异演练。

## 许可

[MIT](LICENSE)
