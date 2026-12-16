#!/usr/bin/env python3
"""历史 API 联调前确认探针（§9.5 剩余待确认项；默认 dry-run，真实请求 0 次）。

用法（宿主侧，仓库根执行）：
    .venv/bin/python scripts/probe_history_confirm.py                # dry-run：只打印完整网格
    .venv/bin/python scripts/probe_history_confirm.py --yes          # 真实发起，最多 8 条链接
    .venv/bin/python scripts/probe_history_confirm.py --yes --budget 4  # 硬上限保护
    .venv/bin/python scripts/probe_history_confirm.py --yes --force   # 忽略已落盘结果重取
    .venv/bin/python scripts/probe_history_confirm.py --links time_minute_start,time_minute_both --budget 2 --yes
                                                                    # 本轮（task 081 probe-real-2）子集补测：仅 2 条新链接
    .venv/bin/python scripts/probe_history_confirm.py --links rc_repro_conv,rc_conv_no_time,rc_conv_sub2 --budget 3 --yes
                                                                      # task 082 口径冲突复测：只跑 rc_* 子集
    .venv/bin/python scripts/probe_history_confirm.py --links a08_s13h,a08_s14h --budget 2 --yes
                                                                       # task 083：08 时锚点 start/end 共线探测（历史链接名保留；判读见 a08_disc_A/B/C/D）

额度纪律（设计 3.5 / §9.5）：链接数 = 调用次数；脚本硬上限 PROBE_BUDGET_LINKS = 8。
task 082 复测矩阵 6 条在该上限内，本工单真实调用预算 ≤10 次（用户授权），由 --links 子集 + --budget 双重约束。
每条链接只发 1 次 GET /history/point，不重试、不拆链接、不取预报端点。
本轮新增 2 条的真实调用硬上限靠 --links 子集 + --budget 2 双重约束：待发数 > --budget 时整体中止（退出码 3），
已落盘链接（原 6 条）一律读盘跳过，不重复真实请求。
默认 dry-run 不读凭据、不联网；只有显式 --yes 才走 config/history 既有凭据发现机制。
凭据值不落代码、不写盘、不回显（输出与落盘文件只保留前 4 位 + ***）；
落盘"原文"仅把凭据字符串替换成 <MASKED>。已落盘链接在重复运行时直接读盘跳过。

覆盖的待确认项（§9.5「剩余待确认项」编号）：
  ① timeStart/timeEnd 格式：1 条基线 + 3 种候选格式 = 4 条（上一轮，均已落盘）
  ④ real_sub_id 能否调用历史：1 条（上一轮，已落盘）
  ⑥ hist_sub_id2 其他字段的单位/取值形态：1 条（上一轮，已落盘）
  ①-b（本轮 probe-real-2 补测）：yyyyMMddHHmm 12 位格式 2 条
     time_minute_start（仅 timeStart）/ time_minute_both（timeStart+timeEnd 同形）
未纳入（有限预算下响应无法判读，HANDOFF 说明留待正式回测）：
  ② hist_sub_id2 计费口径（响应无信号，需控制台账单对账）
  ③ 精确数据延迟/更新时间（需不同墙钟时刻多次取样；用户口径已给）
  ⑤ 拒权响应是否计费（需控制台额度前后对账，响应无计费字段）
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tianji_power_mcp import client as client_module  # noqa: E402
from tianji_power_mcp import derive, history  # noqa: E402
from tianji_power_mcp.config import RUNTIME_ROOT, load_settings  # noqa: E402

ENDPOINT_PATH = "/history/point"       # client._request 只接受这种单次 path
PROBE_BUDGET_LINKS = 8                  # 网格总链接数硬上限（原 6 + 本轮新增 2）；链接数 = 调用次数（§3.5）
OUT_DIR = RUNTIME_ROOT / ".runtime" / "probe_history"
LOC = "112.55,37.87"                    # 与既往探针同一单点位
BASE_TIME = "2026120308"                # 2026-12-03 08 起报：既往探针已拿到 data
FCST_DAYS = 1
FCST_HOURS = 8
T_RES = "1h"
TZ = 8
BASE_FIELDS = ("t2m",)                  # 最小要素集：基线/格式候选/real_sub_id
EXTRA_FIELDS = (                        # 6 项，远低于每请求 20 要素上限
    "ddsf_ave", "bdsf_ave", "u100m", "v100m", "dpt2m", "ws30m",
)

# 三种候选格式：文档只给参数名、未给格式（§9.5-9），逐一实测，不臆造。
TIME_FORMAT_CANDIDATES = (
    ("compact", "2026120309", "2026120316"),                 # 与 baseTime 同形 yyyyMMddHH
    ("iso_offset", "2026-12-03T09:00+08:00", "2026-12-03T16:00+08:00"),
    ("sql_datetime", "2026-12-03 09:00:00", "2026-12-03 16:00:00"),
)

# 本轮 probe-real-2 补测：上一轮三种候选的 detail 均为 "timeStart must use yyyyMMddHHmm"（12 位），
# 但 yyyyMMddHHmm 本身未实测。取值依据：上一轮 time_base 已落盘的数据窗口为
# 2026-12-03T09:00+08:00 ~ 2026-12-04T16:00+08:00（逐小时，共 32 行）。
# start 取 202612040000（12-04 00:00，12 位），落在窗口内且明显截短行范围（预期首行=00:00）；
# end 取 202612040600（12-04 06:00，12 位）递进收窄，两条 start 相同便于对比行数变化。
MINUTE_START = "202612040000"
MINUTE_END = "202612040600"

# task 082 口径冲突复测矩阵：对齐 0.8.1 对话里 code=10006 的真实参数（transcript msg19 tool7）。
# 对话侧：server.get_history(location='112.5500,37.8700', start_date='2026-12-03',
#   end_date='2026-12-03', init_hours=[20], t_res='1h',
#   time_start='202612040000', time_end='202612040600')；fields 未传 → 默认 9 要素 →
#   auto 路由 hist_sub_id；baseTime=2026120320，fcst_days=1，fcst_hours=0。
# 探针侧 200（time_minute_both）：hist_sub_id2、单要素 t2m、baseTime=2026120308、
#   fcst_hours=8、同样的 12 位 timeStart/timeEnd。两侧有 4 个变量不同，逐条隔离。
CONV_FIELDS = history.PRIMARY_FIELDS          # 9 个粗要素（对话默认，auto → hist_sub_id）
MIN_FIELDS = ("t2m",)                          # 探针已落盘的最小要素集
CONV_BASE = "2026120320"                       # 对话 12-03 20 起报锚点
PROBE_BASE = BASE_TIME                         # 2026120308，探针已落盘的 08 起报锚点
LATER_START = "202612040800"                   # 时效假设：同为 12-04 但更晚的窗口 08~14
LATER_END = "202612041400"
BND6_START, BND6_END = "202612040200", "202612040800"   # 边界探测：锚点 +6h 起（02~08）
BND8_START, BND8_END = "202612040400", "202612041000"   # 边界探测：锚点 +8h 起（04~10）
BND10_START, BND10_END = "202612040600", "202612041200"  # 边界探测：锚点 +10h 起（06~12）
BND11_START, BND11_END = "202612040700", "202612041300"  # 边界探测：锚点 +11h 起（07~13）
RC_BUDGET = 6                                  # 复测矩阵链接数（两批：3 + 3，合计 ≤10 含旧探针 8）

@dataclass(frozen=True)
class Link:
    key: str
    item: str
    question: str
    sub_key: str                         # hist_sub_id2 / real_sub_id / hist_sub_id
    fields: tuple[str, ...]
    time_start: str = ""
    time_end: str = ""
    base_time: str = BASE_TIME           # task 082 复测可变锚点；旧链接保持 2026120308
    fcst_hours: int = FCST_HOURS         # task 082 复测可变总时长；旧链接保持 8
    loc: str = LOC                       # task 082 复测精确对齐对话坐标串

    def raw_name(self) -> str:
        return f"{self.key}.json"


LINKS: tuple[Link, ...] = (
    Link(
        "time_base", "§9.5-9", "timeStart/timeEnd 基线（不带这两个参数，用于对比行范围）",
        "hist_sub_id2", BASE_FIELDS,
    ),
    *(
        Link(
            f"time_format_{name}", "§9.5-9",
            f"timeStart/timeEnd 候选格式 {name}：{start} ~ {end}",
            "hist_sub_id2", BASE_FIELDS, start, end,
        )
        for name, start, end in TIME_FORMAT_CANDIDATES
    ),
    Link(
        "real_sub_id", "§9.5-剩余④", "预报订阅 real_sub_id 能否调用历史端点",
        "real_sub_id", BASE_FIELDS,
    ),
    Link(
        "full_fields", "§9.5-剩余⑥", "hist_sub_id2 其他要素的单位与取值形态（只描述、不解释物理含义）",
        "hist_sub_id2", EXTRA_FIELDS,
    ),
    # 本轮 probe-real-2 补测（只跑这两条，--links + --budget 2）：
    Link(
        "time_minute_start", "§9.5-9 补测", "yyyyMMddHHmm 格式 timeStart 单独传入：是否被接受、首行是否含端点",
        "hist_sub_id2", BASE_FIELDS, MINUTE_START,
    ),
    Link(
        "time_minute_both", "§9.5-9 补测", "yyyyMMddHHmm 格式 timeStart+timeEnd 同传：timeEnd 是否生效、末行是否含端点",
        "hist_sub_id2", BASE_FIELDS, MINUTE_START, MINUTE_END,
    ),
)

# task 082 口径冲突复测矩阵（6 条），每条只变一个变量，按 --links 子集分批跑：
#   rc_repro_conv / rc_conv_no_time / rc_conv_sub2  第一批（3 条，核心隔离）
#   rc_probe_sub_id / rc_sub_id_later / rc_sub_id_fcst8  第二批（3 条，排混淆/时效）
RECHECK_LINKS: tuple[Link, ...] = (
    Link(
        "rc_repro_conv", "§9 复测①", "对话同款参数 + 12 位 timeStart/timeEnd：复现 code=10006",
        "hist_sub_id", CONV_FIELDS, MINUTE_START, MINUTE_END,
        base_time=CONV_BASE, fcst_hours=0, loc="112.5500,37.8700",
    ),
    Link(
        "rc_conv_no_time", "§9 复测②", "对话同款参数去掉 timeStart/timeEnd：若 200 则锁死「时间参数 × 该订阅」",
        "hist_sub_id", CONV_FIELDS,
        base_time=CONV_BASE, fcst_hours=0, loc="112.5500,37.8700",
    ),
    Link(
        "rc_conv_sub2", "§9 复测③", "对话同款参数换 hist_sub_id2：若 200 则锁死订阅差异",
        "hist_sub_id2", CONV_FIELDS, MINUTE_START, MINUTE_END,
        base_time=CONV_BASE, fcst_hours=0, loc="112.5500,37.8700",
    ),
    Link(
        "rc_probe_sub_id", "§9 复测④", "探针已 200 的参数仅换 hist_sub_id：隔离订阅（字段/锚点/fcst_hours 与探针一致）",
        "hist_sub_id", MIN_FIELDS, MINUTE_START, MINUTE_END,
        base_time=PROBE_BASE, fcst_hours=FCST_HOURS,
    ),
    Link(
        "rc_sub_id_later", "§9 复测⑤", "时效假设：hist_sub_id 查更晚的 12-04 08~14 窗口（其余同复现）",
        "hist_sub_id", CONV_FIELDS, LATER_START, LATER_END,
        base_time=CONV_BASE, fcst_hours=0, loc="112.5500,37.8700",
    ),
    Link(
        "rc_sub_id_fcst8", "§9 复测⑥", "隔离 fcst_hours：hist_sub_id + 对话字段/锚点，fcst_hours=8（其余同复现）",
        "hist_sub_id", CONV_FIELDS, MINUTE_START, MINUTE_END,
        base_time=CONV_BASE, fcst_hours=8, loc="112.5500,37.8700",
    ),
    # 边界补测（task 082 追加 2 条，累计 8 次真实调用）：锚点 2026120320，窗口起点 +6h / +8h。
    Link(
        "rc_boundary_06", "§9 边界⑦", "时效边界：窗口起点=锚点+6h（02~08），检验 +8h 门槛",
        "hist_sub_id", CONV_FIELDS, BND6_START, BND6_END,
        base_time=CONV_BASE, fcst_hours=0, loc="112.5500,37.8700",
    ),
    Link(
        "rc_boundary_08", "§9 边界⑧", "时效边界：窗口起点=锚点+8h（04~10），检验 +8h 门槛",
        "hist_sub_id", CONV_FIELDS, BND8_START, BND8_END,
        base_time=CONV_BASE, fcst_hours=0, loc="112.5500,37.8700",
    ),
    Link(
        "rc_boundary_10", "§9 边界⑨", "时效边界：窗口起点=锚点+10h（06~12）",
        "hist_sub_id", CONV_FIELDS, BND10_START, BND10_END,
        base_time=CONV_BASE, fcst_hours=0, loc="112.5500,37.8700",
    ),
    Link(
        "rc_boundary_11", "§9 边界⑩", "时效边界：窗口起点=锚点+11h（07~13）",
        "hist_sub_id", CONV_FIELDS, BND11_START, BND11_END,
        base_time=CONV_BASE, fcst_hours=0, loc="112.5500,37.8700",
    ),
)

# task 083 早期共线探测（2026-12-15）：主日期 2026121308、复核日期 2026121008，
# 每条 9 要素 / hist_sub_id / fcst_hours=0，与失败对话 Q15 同形状，仅平移窗口。
# 注意：这些链接把 start 与 end 同步平移（end=start+2h），start 与 end 完全共线；
# 由此得出的「起点 +14h 边界」已被 a08_disc_A/B/C/D 判别实验证伪——当时判读为
# timeEnd ≥ 链路锚点+16h。链接名保留作为历史探针资产，不再用于阈值判读。
# superseded（2026-12-16）：该 +16h 服务端限制已复测解除（HANDOFF §13），本地最小终点
# 校验已移除；上面的 10006 记录只作历史实验原始证据，不代表现行规则。
A08_MAIN_BASE = "2026121308"
A08_VERIFY_BASE = "2026121008"
A08_LOC = "112.5500,37.8700"


def _a08_window(base: str, hours: int) -> tuple[str, str]:
    """返回锚点 +N h 起的 12 位起点与 +2h 终点（闭区间）。"""
    start = datetime.strptime(base, "%Y%m%d%H").replace(tzinfo=timezone.utc)
    begin = start + timedelta(hours=hours)
    return begin.strftime("%Y%m%d%H%M"), (begin + timedelta(hours=2)).strftime("%Y%m%d%H%M")


A08_LINKS: tuple[Link, ...] = (
    *(
        Link(
            f"a08_s{hours}h", "§9 边界（08 锚点）",
            f"08 时锚点 {A08_MAIN_BASE}：start/end 同步平移到 +{hours}h/+{hours+2}h（共线探测，链接名保留）",
            "hist_sub_id", CONV_FIELDS, *_a08_window(A08_MAIN_BASE, hours),
            base_time=A08_MAIN_BASE, fcst_hours=0, loc=A08_LOC,
        )
        for hours in (11, 12, 13, 14, 15, 16)
    ),
    *(
        Link(
            f"a08_verify_s{hours}h", "§9 边界跨日期复核",
            f"复核锚点 {A08_VERIFY_BASE}：start/end 同步平移到 +{hours}h/+{hours+2}h（共线探测）",
            "hist_sub_id", CONV_FIELDS, *_a08_window(A08_VERIFY_BASE, hours),
            base_time=A08_VERIFY_BASE, fcst_hours=0, loc=A08_LOC,
        )
        for hours in (13, 14)
    ),
    Link(
        "a08_s14h_start_only", "§9 单边参数复核",
        "08 时锚点 +14h 只传 timeStart（不带 timeEnd），确认起点单独是否同样可用",
        "hist_sub_id", CONV_FIELDS, _a08_window(A08_MAIN_BASE, 14)[0], "",
        base_time=A08_MAIN_BASE, fcst_hours=0, loc=A08_LOC,
    ),
)

# task 083 判别实验（lead 2026-12-15 复核）：先前 a08_* 链接的 start/end 同步平移，
# 「起点阈值」与「终点阈值」完全共线。追加 A/B/C/D 只改窗口形状，不共享 start+2h=end。
A08_DISC_LINKS: tuple[Link, ...] = (
    Link(
        "a08_disc_A", "§9 判别实验 A",
        "start=+10h（18:00）、end=+17h（次日 01:00）：start 早但 end 晚，检验终点约束",
        "hist_sub_id", CONV_FIELDS, "202612131800", "202612140100",
        base_time=A08_MAIN_BASE, fcst_hours=0, loc=A08_LOC,
    ),
    Link(
        "a08_disc_B", "§9 判别实验 B",
        "start=+14h（22:00）、end=+15h（23:00）：start 晚但 end 早，检验终点约束",
        "hist_sub_id", CONV_FIELDS, "202612132200", "202612132300",
        base_time=A08_MAIN_BASE, fcst_hours=0, loc=A08_LOC,
    ),
    Link(
        "a08_disc_C", "§9 判别实验 C",
        "start=+4h（12:00）、end=+17h（次日 01:00）：把起点压到最早数据附近，end 保持已成功值",
        "hist_sub_id", CONV_FIELDS, "202612131200", "202612140100",
        base_time=A08_MAIN_BASE, fcst_hours=0, loc=A08_LOC,
    ),
    Link(
        "a08_disc_D", "§9 判别实验 D",
        "start=+1h（09:00）、end=+18h（次日 02:00）：起点取历史首行，检验数据起点是否也可过滤",
        "hist_sub_id", CONV_FIELDS, "202612130900", "202612140200",
        base_time=A08_MAIN_BASE, fcst_hours=0, loc=A08_LOC,
    ),
)

ALL_LINKS: tuple[Link, ...] = LINKS + RECHECK_LINKS + A08_LINKS + A08_DISC_LINKS

NOT_INCLUDED = (
    ("§9.5-剩余②", "hist_sub_id2 计费口径", "响应无计费字段，需控制台账单对账；不得从 data 推断"),
    ("§9.5-剩余③", "精确数据延迟/更新时间", "需不同墙钟时刻重复取样，超出本探针链接预算；用户口径已标注为非实测"),
    ("§9.5-剩余⑤", "拒权响应是否计入额度", "响应无计费信号，需控制台额度前后对账；响应只判读授权结果"),
)


def _mask(value: str) -> str:
    return f"{value[:4]}***" if value else "<未配置>"


def _params(link: Link, key: str, sub: str) -> dict[str, object]:
    """参数形状与 history.series_for_history 的 common/link 拼装逐字一致。"""
    params: dict[str, object] = {
        "key": key,
        "subscriptionId": sub,
        "loc": link.loc,
        "baseTime": link.base_time,
        "fcst_days": FCST_DAYS,
        "fcst_hours": link.fcst_hours,
        "t_res": T_RES,
        "tz": TZ,
        "fields": ",".join(link.fields),
    }
    if link.time_start:
        params["timeStart"] = link.time_start
    if link.time_end:
        params["timeEnd"] = link.time_end
    return params


def _preview_params(link: Link) -> dict[str, object]:
    return _params(link, "<from credentials>", f"<from credentials:{link.sub_key}>")


def _subscription(client, settings, link: Link) -> str:
    """既有凭据发现机制：仅 --yes 调用；值不回显。"""
    if link.sub_key == "real_sub_id":
        sub = str(settings.subscription_id or "")
        if not sub:
            raise RuntimeError("缺少预报订阅标识（real_sub_id），请检查既有凭据配置")
        return sub
    chosen = "hist_sub_id2" if link.sub_key == "hist_sub_id2" else link.sub_key
    _, sub = history._credentials_for(client, chosen, None)
    return sub


class _Capture:
    """透传 client._request 的 urlopen；只旁路留存响应原文，不改变请求与错误映射。"""

    def __init__(self, urlopen):
        self._urlopen = urlopen
        self.body = ""

    def __call__(self, request, *args, **kwargs):
        try:
            response = self._urlopen(request, *args, **kwargs)
        except urllib.error.HTTPError as exc:
            body = exc.read()
            self.body = body.decode("utf-8", "replace")
            # 重新构造等价 HTTPError，client 的错误映射与原来完全一致
            raise urllib.error.HTTPError(
                exc.url, exc.code, exc.reason, exc.headers, io.BytesIO(body)
            ) from None
        body = response.read()
        self.body = body.decode("utf-8", "replace")
        headers, status = response.headers, response.status
        response.close()
        return urllib.request.addinfourl(io.BytesIO(body), headers, request.full_url, status)


def _verdict(link: Link, payload: dict | None, error: str, baseline: dict | None) -> str:
    """只输出 确认 / 证伪 / 意外响应（及必要的关键字段形状），不做越界推断。"""
    if link.key.startswith(("rc_", "a08_")):
        # task 082/083 复测：只报事实（code / detail / 行数 / 首末时间），判读写入 HANDOFF。
        code = payload.get("code") if payload else None
        detail = (payload or {}).get("detail") or (payload or {}).get("message") or ""
        if code != 200:
            return f"非 200：code={code}，detail={detail}；{link.question}"
        rows = ((payload or {}).get("data") or {}).get("data") or []
        first, last = _time_bounds(rows)
        return f"code=200，{len(rows)} 行，首={first}，末={last}；{link.question}"
    if payload is None or payload.get("code") != 200:
        if link.key == "time_base":
            return "意外响应：基线未拿到 data，其余格式对比失真"
        if link.key.startswith("time_format_"):
            return "证伪：该格式被服务端拒绝（非 200）"
        if link.key == "real_sub_id":
            return "证伪：real_sub_id 不能调用历史端点" if error.startswith(
                ("订阅未授权", "API 未启用", "鉴权失败", "订阅参数缺失")
            ) else "意外响应：非授权类错误，不能直接判定订阅可用性"
        if link.key == "full_fields":
            return "证伪：全要素字段请求被拒（见错误码）"
        if link.key in ("time_minute_start", "time_minute_both"):
            return "非 200：yyyyMMddHHmm 被服务端拒绝（code/detail 见 error 与 raw）"
        return "意外响应"
    if link.key == "time_base":
        rows = ((payload.get("data") or {}).get("data") or [])
        return f"参考基线：code=200，{len(rows)} 行（不单独构成确认）"
    if link.key.startswith("time_format_"):
        rows = ((payload.get("data") or {}).get("data") or [])
        if baseline is None or not isinstance(baseline.get("rows"), int):
            return "意外响应：缺可用基线，无法判读格式是否生效"
        if len(rows) == baseline["rows"] and _time_bounds(rows) == tuple(baseline["bounds"]):
            return "证伪：返回与基线一致，参数可能被忽略（不能据此确认格式有效）"
        if rows and not link.key.endswith("iso_offset"):
            return "确认（旁证）：code=200 且行数相对基线变化；非 ISO 格式无法按 ISO 解析核界"
        if rows and _inside_window(rows, link.time_start, link.time_end):
            return "确认：code=200 且行范围落在请求窗口内，该格式被服务端接受"
        return "意外响应：code=200 但行范围不符合请求窗口"
    if link.key == "real_sub_id":
        return "确认：code=200，real_sub_id 可调用历史端点（本要素集）"
    if link.key == "full_fields":
        units = (payload.get("data") or {}).get("units") or {}
        seen = {name for name in EXTRA_FIELDS if name in units}
        return (
            f"确认：code=200，units 覆盖 {len(seen)}/{len(EXTRA_FIELDS)} 项待查字段"
            if seen else "意外响应：data 中未见待查字段的 units"
        )
    if link.key in ("time_minute_start", "time_minute_both"):
        rows = ((payload.get("data") or {}).get("data") or [])
        if not rows:
            return "code=200 但无数据行（需人工复核）"
        first, last = _time_bounds(rows)
        return (
            "格式被接受：code=200，yyyyMMddHHmm 未再触发 20005；"
            f"{len(rows)} 行，首={first}，末={last}；端点包含性据首末行判读（详见 HANDOFF §9）"
        )
    return "意外响应"


def _time_bounds(rows: list[dict]) -> tuple[str, str]:
    times = [str(row.get("time", "")) for row in rows if row.get("time")]
    return (times[0], times[-1]) if times else ("", "")


def _inside_window(rows: list[dict], start: str, end: str) -> bool:
    """用 derive.parse_iso_datetime 解析返回时间，兼容 3.10（§9.5 时区口径）。"""
    try:
        lower = derive.parse_iso_datetime(start)
        upper = derive.parse_iso_datetime(end)
    except (TypeError, ValueError):
        # 非 ISO 候选（compact / sql）无法按 ISO 解析：仅以行数变化 + code=200 作旁证
        return True
    stamps = []
    for row in rows:
        try:
            stamps.append(derive.parse_iso_datetime(str(row.get("time", ""))))
        except (TypeError, ValueError):
            return False
    return bool(stamps) and all(lower <= stamp <= upper for stamp in stamps)


def _shape(payload: dict | None) -> dict:
    if payload is None:
        return {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    rows = data.get("data") if isinstance(data.get("data"), list) else []
    units = data.get("units") if isinstance(data.get("units"), dict) else {}
    return {
        "code": payload.get("code"),
        "detail": payload.get("detail") or payload.get("message") or "",
        "rows": len(rows),
        "first_time": _time_bounds(rows)[0] if rows else "",
        "last_time": _time_bounds(rows)[1] if rows else "",
        "time_init": data.get("time_init", ""),
        "units": {k: units[k] for k in EXTRA_FIELDS if k in units},
    }


def _print_grid(active_links: tuple[Link, ...]) -> None:
    print("== 历史 API 联调前确认探针（dry-run）==")
    print(f"设计预算：{PROBE_BUDGET_LINKS} 条链接（§3.5 链接数 = 调用次数）；每条 1 次 GET {ENDPOINT_PATH}")
    print("真实请求：0 次；未读凭据、未联网、未写盘")
    print(f"结果落盘（仅 --yes）：{OUT_DIR}（按链接名；重复运行优先读盘跳过）")
    print("覆盖：① 格式 = 1 基线 + 3 候选 + 本轮 2 条 yyyyMMddHHmm 补测 = 6 条；④ real_sub_id = 1 条；⑥ 其他字段单位 = 1 条")
    print("未纳入：" + "；".join(f"{no} {name}（{why}）" for no, name, why in NOT_INCLUDED))
    subset_note = (
        f"本轮 --links 子集：{len(active_links)} 条（{','.join(link.key for link in active_links)}）"
        if len(active_links) != len(LINKS) else "完整网格"
    )
    print(f"{subset_note}（1 天 × 1 起报时次，每条 1 次调用）：")
    for index, link in enumerate(active_links, 1):
        cached = "读盘跳过" if _load_result(link) is not None else "待发"
        print(f"  [{index}] {link.key} | {link.item} | {link.question} | {cached}")
        print(f"      GET {ENDPOINT_PATH} params={json.dumps(_preview_params(link), ensure_ascii=False, sort_keys=True)}")
        print(f"      result={OUT_DIR / link.raw_name()}")
    print(f"合计 {len(active_links)} 条链接 = 预算 {len(active_links)} 次调用；dry-run 退出码 0")


def _load_result(link: Link) -> dict | None:
    path = OUT_DIR / link.raw_name()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or "verdict" not in data:
        return None
    return data


def _report(link: Link, record: dict, cached: bool) -> None:
    print(
        f"[{link.key}] {link.item} | {'读盘复用' if cached else '本次请求'} | "
        f"判读：{record.get('verdict', '意外响应')}"
    )
    shape = record.get("shape") or {}
    print(
        "  关键字段形状："
        + json.dumps(shape, ensure_ascii=False, sort_keys=True)
        + (" | 错误：" + str(record.get("error", ""))[:160] if record.get("error") else "")
    )


def _run_yes(active_links: tuple[Link, ...], budget: int, force: bool) -> int:
    pending = [link for link in active_links if force or _load_result(link) is None]
    print(
        f"设计预算 {PROBE_BUDGET_LINKS} 条；本轮子集 {len(active_links)} 条"
        f"（{','.join(link.key for link in active_links)}）；--budget={budget}；"
        f"待发 {len(pending)} 条；已落盘 {len(active_links) - len(pending)} 条"
    )
    if len(active_links) > PROBE_BUDGET_LINKS or budget > PROBE_BUDGET_LINKS:
        print("STOP：子集链接数或预算超过硬上限，拒绝执行")
        return 3
    if len(pending) > budget:
        print(f"STOP：待发 {len(pending)} 条 > --budget={budget}，一条都不发（请提高预算或读盘复用）")
        return 3
    if not pending:
        print("全部选中链接已有落盘结果，真实请求 0 次；如需重取请显式 --force")
        return 0

    settings = load_settings()            # 既有凭据发现机制；仅 --yes 触碰
    client = client_module.TianjiClient(replace(settings, max_calls=len(pending)))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    secrets: tuple[str, ...] = ()
    # 基线始终从已落盘的 time_base 读取（即使本轮只跑新增子集），供格式判读对照。
    base_link = next((link for link in LINKS if link.key == "time_base"), None)
    base_cached = _load_result(base_link) if base_link else None
    baseline: dict | None = (base_cached or {}).get("shape") or None
    for link in active_links:
        cached = _load_result(link)
        if cached is not None:
            if link.key == "time_base":
                baseline = cached.get("shape") or None
            _report(link, cached, True)
            continue
        sub = _subscription(client, settings, link)
        api_key = str(settings.api_key or "")
        secrets = tuple(value for value in (api_key, sub) if value)
        params = _params(link, api_key, sub)
        capture = _Capture(client_module.urllib.request.urlopen)
        error = ""
        payload: dict | None = None
        client._spend()
        try:
            with mock.patch.object(client_module.urllib.request, "urlopen", capture):
                payload = client._request(params, path=ENDPOINT_PATH)
        except Exception as exc:            # 错误映射后的类型统一记录文本，不回显凭据
            error = f"{type(exc).__name__}: {exc}"
            for value in secrets:
                error = error.replace(value, "<MASKED>")
        verdict = _verdict(link, payload, error, baseline)
        shape = _shape(payload) if isinstance(payload, dict) else {}
        if link.key == "time_base":
            baseline = shape or None
        raw = capture.body
        for value in secrets:
            raw = raw.replace(value, "<MASKED>")
        record = {
            "link": link.key,
            "item": link.item,
            "verdict": verdict,
            "shape": shape,
            "error": error,
            "raw": raw,                     # 原文，仅替换凭据字符串
            "params": _preview_params(link),
            "credentials": {"api_key": _mask(api_key), "subscription_id": f"{sub[:4]}***"},
            "note": "链接数=调用次数；错误响应原文按 client 映射记录，未重试",
        }
        (OUT_DIR / link.raw_name()).write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _report(link, record, False)
    print(f"本次真实请求：{client.calls} 次（上限 {budget}）；原文目录：{OUT_DIR}")
    return 0


def _select_links(raw: str) -> tuple[Link, ...]:
    """--links 逗号分隔子集；按给定顺序返回，未指定则取完整网格。未知名字直接中止。"""
    if not raw.strip():
        return LINKS
    wanted = [name.strip() for name in raw.split(",") if name.strip()]
    known = {link.key: link for link in ALL_LINKS}
    unknown = [name for name in wanted if name not in known]
    if unknown:
        print(f"STOP：--links 含未知链接名 {unknown}；可用：{','.join(known)}")
        raise SystemExit(3)
    return tuple(known[name] for name in wanted)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--yes", action="store_true", help="显式授权真实请求；默认只 dry-run")
    parser.add_argument("--budget", type=int, default=PROBE_BUDGET_LINKS, help="本次链接上限（默认 8）")
    parser.add_argument("--force", action="store_true", help="忽略已落盘结果重取（仍受 --budget 限制）")
    parser.add_argument("--links", default="", help="逗号分隔的链接名子集；本轮补测只跑 2 条新增链接")
    args = parser.parse_args()
    if args.budget < 1:
        print("STOP：--budget 必须 >= 1")
        return 3
    active_links = _select_links(args.links)
    if not args.yes:
        _print_grid(active_links)
        return 0
    return _run_yes(active_links, args.budget, args.force)


if __name__ == "__main__":
    sys.exit(main())
