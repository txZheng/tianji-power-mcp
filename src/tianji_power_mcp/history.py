"""历史取数数据层（设计 3.5 / 9.5）。

本模块只做「数据层地基」：历史端点、9 要素白名单、双订阅路由、前置校验、
独立长期缓存、按订阅分账的额度台账与错误码使用约定。``get_history`` 工具的
注册在后续独立工单；本模块不依赖 server.py，也不发任何真实请求（测试注入
伪传输层 ``TianjiClient._request``）。

口径纪律（全部来自设计文档，不臆造）：
- 端点 ``GET <base_url>/history/point``；鉴权 key 与两历史订阅共用同一 AppKey。
- 两订阅均仅 ``t_res=1h``；其余分辨率在客户端前置拦截、零请求、零额度。
- ``baseTime`` 为北京时间 ``yyyyMMddHH``、仅 08/20 起报；``tz=8``。
- 坐标范围：经度 73.5~135.5、纬度 3.5~53.6。
- 每请求最多 20 要素；``hist_sub_id2`` 单次跨度 ≤10 天。
- ``ws50m`` 文档示例有、两订阅清单均无，任何路径都不下发。
- ``timeStart`` / ``timeEnd`` 文档只给参数名、未给格式：**待联调确认**，本层只透传。

单位口径（实测 2026-12-04）：历史侧 ``t2m`` 直接为 °C、``ssrd`` W/㎡、
``cldt`` 0~1、``prei`` mm；不套数据集表的 K→°C 或 PRATEsfc×3600 映射。
``prei`` 为固态降水，不等价覆冰。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import elements
from .client import (
    ApiNotEnabled,  # noqa: F401  （错误码 20014，供调用方按类型捕获）
    AuthError,
    FieldDenied,
    RegionDenied,
    ResolutionDenied,  # noqa: F401  （错误码 20010）
    Series,
    TianjiClient,
    TianjiError,
    _atomic_write_text,
    _coverage,
    normalize_t_res,
    parse_location,
)
from .derive import parse_iso_datetime
from .window import CST, Window, iso

HISTORY_ENDPOINT_PATH = "/history/point"
MAX_FIELDS_PER_REQUEST = 20
MAX_FULL_SPAN_DAYS = 10          # hist_sub_id2 单次查询跨度上限
RUN_HOURS = (8, 20)              # baseTime 支持的北京时起报时次
REQUIRED_TZ = 8                  # 历史套餐东八区（客户端前置校验）
# 任务 082/083 实测（HANDOFF §9）：12 位 timeStart 早于「baseTime + 可用窗起点」时服务端回
# code=10006 / detail="forecast time window is unavailable"，两订阅一致，与路由无关。
# 任务 083 判别实验（HANDOFF §9）：真正受服务端约束的是 **timeEnd ≥ 链路锚点 +16h**，
# 不是 timeStart 下界。初版 a08_* 链接让 start/end 同步平移，造成「起点 +14h」假象；
# 追加 A/B/C/D 解耦后：start=+10h/end=+17h、start=+4h/end=+17h、start=+1h/end=+18h 均 200，
# 而 start=+14h/end=+15h 仍 10006。20 时锚点 +16h（202612041200）旧探针亦 200。
TIME_WINDOW_MIN_END_OFFSET_HOURS = 16

# hist_sub_id：控制台 2026-12-04 实测授权的 9 个码。初始化清单，保留 20003 动态剔除兜底。
PRIMARY_FIELDS: tuple[str, ...] = (
    "t2m", "rh2m", "psz", "tp", "ssrd", "ws10m", "ws100m", "wd100m", "wd10m",
)

# hist_sub_id2：按字段族维护的全要素白名单（控制台 3.5 对照表关键独有项）。
# 多层风廓线按 5m 一层生成；ws50m 虽落在 5m 序列里但两订阅均无授权，显式剔除。
_MULTI_LEVEL = tuple(
    f"{prefix}{height}m"
    for prefix in ("ws", "wd")
    for height in range(30, 171, 5)
    if not (prefix == "ws" and height == 50)
)
FULL_EXTRA_FIELDS: tuple[str, ...] = (
    "pres", "prer", "preg", "prei",
    "cldt", "cldh", "cldm", "cldl",
    "ddsf_ave", "bdsf_ave", "DSWRFsfc", "DLWRFsfc", "USWRFsfc", "ULWRFsfc",
    "gust", "cape", "qnh", "slp", "dpt2m", "TMPsfc",
    "u10m", "v10m", "u100m", "v100m", "t70m",
    "base_reflectivity", "max_reflectivity", "dust_conc",
) + _MULTI_LEVEL
FULL_FIELDS: tuple[str, ...] = PRIMARY_FIELDS + FULL_EXTRA_FIELDS

PRIMARY_SET = frozenset(PRIMARY_FIELDS)
FULL_SET = frozenset(FULL_FIELDS)
WHITELISTS: dict[str, frozenset[str]] = {
    "hist_sub_id": PRIMARY_SET,
    "hist_sub_id2": FULL_SET,
}
_SUBSCRIPTION_NAMES = ("auto", "hist_sub_id", "hist_sub_id2")


@dataclass
class HistorySeries:
    """一次历史取数的产物：行 + 覆盖 + 额度口径 + 订阅标识。"""

    rows: list[dict] = field(default_factory=list)
    units: dict[str, str] = field(default_factory=dict)
    fields: list[str] = field(default_factory=list)
    time_init: str | None = None
    subscription: str = "hist_sub_id"
    links: int = 0
    calls: int = 0               # 本次实际发出的请求数；缓存命中为 0
    cached: bool = False
    dropped: list[str] = field(default_factory=list)
    coverage: dict = field(default_factory=dict)
    quota_usage: dict = field(default_factory=dict)
    time_start: str = ""
    time_end: str = ""

    def limited(self, limit: int) -> "HistorySeries":
        """按行数截断（只影响返回，不影响缓存里的完整数据）。"""
        try:
            n = int(limit)
        except (TypeError, ValueError):
            n = 0
        if n <= 0 or len(self.rows) <= n:
            return self
        trimmed = self.__class__(**{k: v for k, v in self.__dict__.items() if k != "rows"})
        trimmed.rows = self.rows[:n]
        return trimmed

    def as_dict(self) -> dict:
        return {
            "rows": self.rows,
            "units": self.units,
            "fields": self.fields,
            "time_init": self.time_init,
            "subscription": self.subscription,
            "links": self.links,
            "calls": self.calls,
            "cached": self.cached,
            "dropped": self.dropped,
            "coverage": self.coverage,
            "quota_usage": self.quota_usage,
            "time_start": self.time_start,
            "time_end": self.time_end,
        }


# ---------- 前置校验 ----------

def parse_base_time(value: str) -> datetime:
    """把 ``yyyyMMddHH`` 解析成北京时 datetime；仅允许 08/20 起报。"""
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{10}", text):
        raise TianjiError(f"baseTime 必须是 yyyyMMddHH（10 位数字、北京时间），收到 {value!r}")
    try:
        moment = datetime.strptime(text, "%Y%m%d%H").replace(tzinfo=CST)
    except ValueError as exc:
        raise TianjiError(f"baseTime 不是合法日期时间：{value!r}") from exc
    if moment.hour not in RUN_HOURS:
        raise TianjiError(f"baseTime 仅支持 08/20 起报，收到小时 {moment.hour:02d}")
    return moment


def normalize_init_hours(init_hours: list[int] | None) -> list[int]:
    """链接网格的起报时次；默认 [8, 20]，与文档「7 天 × 2 时次 = 14 链接」一致。"""
    if init_hours is None:
        return list(RUN_HOURS)
    if not isinstance(init_hours, (list, tuple)) or not init_hours:
        raise TianjiError("init_hours 必须是非空列表（仅允许 8 / 20）")
    out: list[int] = []
    for raw in init_hours:
        try:
            hour = int(raw)
        except (TypeError, ValueError) as exc:
            raise TianjiError(f"init_hours 必须是整数小时，收到 {raw!r}") from exc
        if hour not in RUN_HOURS:
            raise TianjiError(f"init_hours 仅支持 8/20，收到 {raw!r}")
        if hour not in out:
            out.append(hour)
    return out


def validate_location_range(location: str) -> str:
    """历史端点仅中国区：经度 73.5~135.5、纬度 3.5~53.6。"""
    lon, lat = parse_location(location)
    if not 73.5 <= lon <= 135.5 or not 3.5 <= lat <= 53.6:
        raise RegionDenied(
            f"历史端点仅支持中国区（经度 73.5~135.5、纬度 3.5~53.6），收到 {location!r}"
        )
    return f"{lon:.4f},{lat:.4f}"


def validate_t_res(t_res: str) -> str:
    """两订阅统一仅 1h；其余分辨率前置拦截，不发请求、不耗额度。"""
    text = normalize_t_res(t_res)  # 先做格式校验（1h/15min）
    if text != "1h":
        raise ResolutionDenied(
            f"历史两个订阅均仅授权 1h，t_res={text!r} 已在客户端拦截（不发请求、不耗额度）"
        )
    return text


def validate_tz(tz: int) -> int:
    try:
        value = int(tz)
    except (TypeError, ValueError) as exc:
        raise TianjiError(f"tz 必须是整数 8，收到 {tz!r}") from exc
    if value != REQUIRED_TZ:
        raise TianjiError(f"历史端点 tz 仅支持 {REQUIRED_TZ}，收到 {value!r}")
    return value


def validate_time_window_availability(
    anchor: datetime | list[datetime] | tuple[datetime, ...],
    time_start: str, time_end: str, base_time: str = ""
) -> None:
    """12 位 timeEnd 早于链路锚点 +16h 时本地 fail-fast（零请求、零额度）。

    只对「12 位 yyyyMMddHHmm 且日历合法」的值生效；其它字符串保持原样透传
    （工具层 server.get_history 已做格式校验，数据层不重复拦截）。
    `time_start` 不受本地下界约束（实测 +1h 亦可，只受数据覆盖与 start≤end）；只传
    `time_start` 时不校验。可传单个锚点，也可传「日期 × init_hours」生成的全部锚点，
    此时取**最晚的可用终点**（最严格链接）校验，避免多时次网格只按首个时次校验导致
    后续链接仍触发 10006。错误文案给出最严格锚点、可用终点与替代锚点建议。
    """
    anchors = list(anchor) if isinstance(anchor, (list, tuple)) else [anchor]
    strict_anchor, earliest = max(
        ((item, item + timedelta(hours=TIME_WINDOW_MIN_END_OFFSET_HOURS))
         for item in anchors),
        key=lambda pair: pair[1],
    )
    strict_base = strict_anchor.strftime("%Y%m%d%H")
    text = str(time_end or "").strip()
    if not re.fullmatch(r"\d{12}", text):
        return
    try:
        moment = datetime.strptime(text, "%Y%m%d%H%M").replace(tzinfo=CST)
    except ValueError:
        return
    if moment < earliest:
        raise TianjiError(
            f"time_end={text} 早于 baseTime={base_time or strict_base} 链路 "
            f"的可用预报窗终点 {earliest.strftime('%Y%m%d%H%M')}"
            f"（baseTime+{TIME_WINDOW_MIN_END_OFFSET_HOURS}h）；"
            "服务端会回 code=10006 / forecast time window is unavailable（两订阅一致）。"
            "请改用能覆盖该时段的前一日起报锚点（如 2026120308）或只用单一 08 时起报锚点，"
            "或去掉时间过滤后本地筛选（HANDOFF §9）"
        )


def _canonical(code: str) -> str | None:
    """别名 → 码；历史白名单内的码大小写不敏感（ws50m 永不解析）。"""
    text = str(code or "").strip()
    if not text:
        return None
    if text in elements.ALIASES:
        return elements.ALIASES[text]
    lower = text.lower()
    if lower in elements.ALIASES:
        return elements.ALIASES[lower]
    for known in WHITELISTS["hist_sub_id2"]:
        if known.lower() == lower:
            return known
    return None


def resolve_history_fields(fields: list[str] | None) -> list[str]:
    """把人话/别名解析为历史码表，去重保序；未知要素 fail-fast。"""
    if not fields:
        return list(PRIMARY_FIELDS)
    out: list[str] = []
    unknown: list[str] = []
    for raw in fields:
        code = _canonical(raw)
        if code is None:
            unknown.append(str(raw))
        elif code not in out:
            out.append(code)
    if unknown:
        raise FieldDenied(unknown, f"历史要素未授权（不在任一历史白名单）: {', '.join(unknown)}")
    return out


def choose_subscription(fields: list[str] | None, span_days: int, requested: str = "auto") -> str:
    """双订阅路由：跨度 >10 天或仅需 9 粗要素 → hist_sub_id；否则 hist_sub_id2。"""
    if requested not in _SUBSCRIPTION_NAMES:
        raise TianjiError(
            f"subscription 只能是 {' / '.join(_SUBSCRIPTION_NAMES)}，收到 {requested!r}"
        )
    span = int(span_days)
    if span < 1:
        raise TianjiError(f"fcst_days 至少为 1，收到 {span_days!r}")
    resolved = resolve_history_fields(fields)
    needs_full = [code for code in resolved if code not in PRIMARY_SET]

    if requested == "hist_sub_id2" and span > MAX_FULL_SPAN_DAYS:
        raise TianjiError(
            f"hist_sub_id2 单次查询跨度上限 {MAX_FULL_SPAN_DAYS} 天（收到 {span} 天）；"
            "请分块滚动回测（档案自 2025-01-01 起可任意滚动取，不是只能查最近 10 天）"
        )
    if requested == "hist_sub_id":
        if needs_full:
            raise FieldDenied(
                needs_full,
                f"hist_sub_id 仅有 9 要素白名单，{', '.join(needs_full)} 不在其中；"
                "需这些要素时改用 hist_sub_id2（≤10 天）",
            )
        return "hist_sub_id"

    # auto：需要全要素族但跨度超限 -> 两个订阅都不能满足，直接拒绝而非拿 20003 烧额度
    if needs_full and span > MAX_FULL_SPAN_DAYS:
        raise TianjiError(
            f"所需要素（{', '.join(needs_full)}）仅在 hist_sub_id2 可用，"
            f"但其单次跨度上限 {MAX_FULL_SPAN_DAYS} 天（收到 {span} 天）；请分块滚动回测"
        )
    if needs_full:
        return "hist_sub_id2"
    return "hist_sub_id"


def validate_subscription_fields(subscription: str, fields: list[str]) -> list[str]:
    """选定订阅后再校验一次要素越界；超过 20 个 fail-fast。"""
    allowed = WHITELISTS[subscription]
    denied = [code for code in fields if code not in allowed]
    if denied:
        raise FieldDenied(
            denied,
            f"{subscription} 未授权要素: {', '.join(denied)}（字段级拒权，客户端已拦截）",
        )
    if len(fields) > MAX_FIELDS_PER_REQUEST:
        raise TianjiError(
            f"单请求最多 {MAX_FIELDS_PER_REQUEST} 个要素，收到 {len(fields)} 个；请分批请求"
        )
    return fields


# ---------- 历史专用缓存（订阅隔离、不过起报翻页、无 24h 上限） ----------

def history_cache_key(
    subscription: str,
    location: str,
    t_res: str,
    base_time: str,
    fcst_days: int,
    fcst_hours: int,
    time_start: str = "",
    time_end: str = "",
    init_hours: list[int] | None = None,
    fields: list[str] | None = None,
) -> tuple[str, ...]:
    """缓存键：订阅标识 + loc + t_res + 日期区间 + baseTime + fcst_hours（+ 链接网格/要素）。

    「日期区间」由 baseTime 锚点与 fcst_days 共同表达；init_hours/fields 改变链接数或
    返回列，故一并纳入，避免不同路由/投影共用同一条目。不含 limit：截断是返回时投影。
    """
    hours = init_hours if init_hours is not None else list(RUN_HOURS)
    return (
        "history",
        subscription,
        location,
        t_res,
        str(base_time),
        str(int(fcst_days)),
        str(int(fcst_hours)),
        str(time_start or ""),
        str(time_end or ""),
        ",".join(str(int(h)) for h in hours),
        ",".join(fields or []),
    )


def _cache_path(client: TianjiClient, key: tuple[str, ...]) -> Path:
    digest = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode("utf-8")).hexdigest()
    return client.cache_dir / "history" / f"{digest}.json"


def _load_cache(client: TianjiClient, key: tuple[str, ...]) -> HistorySeries | None:
    hit = client._history_cache.get(key)
    if hit is not None:
        cached = HistorySeries(**json.loads(json.dumps(hit.as_dict(), ensure_ascii=False)))
        cached.cached = True
        cached.calls = 0
        cached.quota_usage = {**cached.quota_usage, "cache_hit": True, "actual_calls": 0}
        return cached
    if not client.settings.disk_cache:
        return None
    path = _cache_path(client, key)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        return None
    allowed = set(HistorySeries.__dataclass_fields__)
    series = HistorySeries(**{k: v for k, v in payload.items() if k in allowed})
    series.cached = True
    series.calls = 0
    series.quota_usage = {**series.quota_usage, "cache_hit": True, "actual_calls": 0}
    client._history_cache[key] = series
    return series


def _save_cache(client: TianjiClient, key: tuple[str, ...], series: HistorySeries) -> None:
    """内存必写、磁盘按 TJW_DISK_CACHE；无起报比对、无 TTL，落盘长期复用。"""
    stored = HistorySeries(**{k: v for k, v in series.as_dict().items() if k != "calls"})
    stored.calls = 0
    stored.cached = False
    client._history_cache[key] = stored
    if not client.settings.disk_cache:
        return
    try:
        path = _cache_path(client, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # saved_at 只做审计标记：历史缓存不设 TTL、不按起报翻页失效，长期复用
        _atomic_write_text(
            path, json.dumps({**stored.as_dict(), "saved_at": time.time()}, ensure_ascii=False)
        )
    except (OSError, TypeError, ValueError):
        pass


# ---------- 按订阅分账的历史台账 ----------

def history_usage_store(client: TianjiClient) -> Path:
    """与预报 usage.jsonl 并列的文件：预报/历史分账，绝不混写。"""
    return client.usage_store.with_name("usage_history.jsonl")


def _log_history_usage(
    client: TianjiClient,
    subscription: str,
    location: str,
    days: int,
    outcome: str,
) -> None:
    try:
        store = history_usage_store(client)
        store.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": iso(client._now()),
            "kind": "history",
            "subscription": subscription,   # 订阅标签，不是凭据值
            "loc": location,
            "days": int(days),
            "t_res": "1h",
            "outcome": outcome,
        }
        with store.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def usage_summary(client: TianjiClient) -> dict:
    """历史台账汇总：总量/今日/成功，以及按订阅标签分账。"""
    store = history_usage_store(client)
    total = today = today_ok = 0
    by_sub: dict[str, int] = {}
    today_key = iso(client._now())[:10]
    if store.is_file():
        try:
            for line in store.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                total += 1
                sub = str(entry.get("subscription") or "unknown")
                by_sub[sub] = by_sub.get(sub, 0) + 1
                if str(entry.get("ts", "")).startswith(today_key):
                    today += 1
                    if entry.get("outcome") == "ok":
                        today_ok += 1
        except OSError:
            pass
    return {
        "file": str(store),
        "total_calls": total,
        "today_calls": today,
        "today_ok": today_ok,
        "by_subscription": by_sub,
        "note": "历史台账（含失败尝试），按订阅分账；与预报 usage.jsonl 不混写",
    }


# ---------- 凭据与链接 ----------

def _credentials_for(
    client: TianjiClient, subscription: str, credentials: dict[str, str] | None
) -> tuple[str, str]:
    """取本订阅的订阅标识；只接受注入或凭据发现机制的候选键，不回显任何值。"""
    given = credentials or {}
    api_key = str(given.get("api_key") or client.settings.api_key or "")
    if subscription == "hist_sub_id":
        sub_id = str(
            given.get("hist_sub_id")
            or os.environ.get("TJW_HIST_SUB_ID")
            or os.environ.get("hist_sub_id")
            or ""
        )
        names = "hist_sub_id / TJW_HIST_SUB_ID"
    else:
        sub_id = str(
            given.get("hist_sub_id2")
            or client.settings.hist_sub_id2
            or os.environ.get("TJW_HIST_SUB_ID2")
            or os.environ.get("hist_sub_id2")
            or ""
        )
        names = "hist_sub_id2 / TJW_HIST_SUB_ID2"
    if not api_key or not sub_id:
        raise AuthError(
            f"缺少历史订阅凭据（{subscription}）：请注入 credentials 或配置 {names}；"
            "值不回显、不落日志"
        )
    return api_key, sub_id


def _build_links(
    anchor: datetime,
    span_days: int,
    init_hours: list[int],
    common: dict[str, object],
    fields: list[str],
) -> list[dict[str, object]]:
    """「日期 × 起报时次」网格：N 天 × M 时次 = N×M 条链接，每条即一次请求。"""
    links: list[dict[str, object]] = []
    for offset in range(span_days):
        day = anchor + timedelta(days=offset)
        for hour in init_hours:
            links.append({
                **common,
                "baseTime": day.replace(hour=hour).strftime("%Y%m%d%H"),
                "fcst_days": 1,   # 每条链接查询其自身的 1 天（probe 口径）
                "fields": ",".join(fields),
            })
    return links


def _sort_key(stamp: object):
    """ISO 时间解析走 derive.parse_iso_datetime（兼容 CI 的 Python 3.10）。"""
    try:
        return parse_iso_datetime(str(stamp))
    except (ValueError, TypeError):
        return datetime.min.replace(tzinfo=CST)


# ---------- 主入口 ----------

def series_for_history(
    client: TianjiClient,
    location: str,
    base_time: str,
    fields: list[str] | None,
    fcst_days: int,
    fcst_hours: int = 0,
    t_res: str = "1h",
    time_start: str = "",
    time_end: str = "",
    *,
    init_hours: list[int] | None = None,
    subscription: str = "auto",
    limit: int = 0,
    credentials: dict[str, str] | None = None,
    tz: int = REQUIRED_TZ,
) -> HistorySeries:
    """历史逐时取数（数据层地基，不注册工具）。

    - ``base_time``：北京时 ``yyyyMMddHH`` 锚点，只接受 08/20；链接网格从该日期起
      按 ``fcst_days`` 个自然日 × ``init_hours``（默认 08/20）生成，每条链接一次调用。
    - ``time_start`` / ``time_end``：**待联调确认**——文档只列参数名、未给格式，
      本层原样透传（空串由请求层过滤，不发送）。
    - ``limit``：>0 时截断返回行数；缓存始终保存完整结果，截断不产生额外调用。
    - ``subscription``：auto | hist_sub_id | hist_sub_id2；显式指定仍做跨度/要素校验。
    """
    loc = validate_location_range(location)   # 经纬度范围 fail-fast，零请求
    t_res = validate_t_res(t_res)              # 两订阅均仅 1h，零请求
    validate_tz(tz)
    anchor = parse_base_time(base_time)
    span = int(fcst_days)
    if span < 1:
        raise TianjiError(f"fcst_days 至少为 1，收到 {fcst_days!r}")
    hours = normalize_init_hours(init_hours)
    # 与 _build_links 完全同形地展开「日期 × init_hours」锚点，按最严格链接校验时间窗；
    # 只按 base_time 单个锚点校验会让同一网格里更晚起报的链接仍打向 10006。
    anchors = [
        (anchor + timedelta(days=offset)).replace(hour=hour)
        for offset in range(span)
        for hour in hours
    ]
    validate_time_window_availability(anchors, time_start, time_end)
    try:
        hours_offset = int(fcst_hours)
    except (TypeError, ValueError) as exc:
        raise TianjiError(f"fcst_hours 必须是整数，收到 {fcst_hours!r}") from exc

    resolved = resolve_history_fields(fields)
    chosen = choose_subscription(fields, span, subscription)
    wanted = validate_subscription_fields(chosen, resolved)
    # 20003 运行时动态剔除兜底（历史侧独立，不污染预报 dynamic_denied）
    already_denied = [name for name in wanted if name in client._history_denied]
    dropped = list(already_denied)
    wanted = [name for name in wanted if name not in client._history_denied]
    if not wanted:
        raise FieldDenied(dropped, f"历史要素全被运行时拒权清单剔除：{', '.join(dropped)}")

    key = history_cache_key(
        chosen, loc, t_res, str(base_time), span, hours_offset,
        time_start, time_end, hours, resolved,
    )
    hit = _load_cache(client, key)
    if hit is not None:
        return hit.limited(limit)

    api_key, sub_id = _credentials_for(client, chosen, credentials)
    common: dict[str, object] = {
        "key": api_key,
        "subscriptionId": sub_id,
        "loc": loc,
        "fcst_hours": hours_offset,
        "t_res": t_res,
        "tz": tz,
    }
    if time_start:
        common["timeStart"] = time_start
    if time_end:
        common["timeEnd"] = time_end
    links = _build_links(anchor, span, hours, common, wanted)

    merged: dict[str, dict] = {}
    units: dict[str, str] = {}
    time_init: str | None = None
    used: list[str] = []
    actual_calls = 0

    for link in links:
        attempt = list(wanted)
        while attempt:
            params = {**link, "fields": ",".join(attempt)}
            client._spend()
            actual_calls += 1
            try:
                payload = client._request(params, path=HISTORY_ENDPOINT_PATH)
            except FieldDenied as exc:
                _log_history_usage(client, chosen, loc, span, "denied_fields")
                removed = [name for name in exc.fields if name in attempt]
                rest = [name for name in attempt if name not in exc.fields]
                if not removed or not rest:
                    raise
                dropped.extend(removed)
                for name in removed:
                    client._history_denied[name] = str(exc)
                attempt = rest
                continue
            except TianjiError as exc:
                _log_history_usage(client, chosen, loc, span, f"failed:{type(exc).__name__}")
                raise
            _log_history_usage(client, chosen, loc, span, "ok")
            data = payload.get("data") or {}
            time_init = time_init or data.get("time_init")
            units.update(data.get("units") or {})
            for row in data.get("data") or []:
                stamp = row.get("time")
                if stamp is None:
                    continue
                merged.setdefault(str(stamp), {"time": stamp}).update(
                    {k: v for k, v in row.items() if k != "time"}
                )
            used.extend(attempt)
            break
        else:
            raise FieldDenied(
                attempt, f"{chosen} 链接 {link['baseTime']} 所有要素均被拒权，未取得数据"
            )

    rows = [merged[stamp] for stamp in sorted(merged, key=_sort_key)]
    window = Window(
        start=anchor + timedelta(hours=1),
        end=anchor + timedelta(hours=span * 24 + hours_offset),
        label=f"history:{base_time}:{span}d",
        kind="history",
    )
    probe = Series(rows=rows, time_init=time_init, fcst_days=span)
    coverage = _coverage(probe, window, timedelta(hours=1)).describe()
    quota = {
        "links": len(links),
        "actual_calls": actual_calls,
        "cache_hit": False,
        "max_calls_per_process": client.settings.max_calls,
        "max_query_days": client.settings.max_fetch_days,
        "max_query_days_note": (
            "hist_sub_id2 单次查询跨度上限 10 天；档案自 2025-01-01 起可滚动取，非仅最近 10 天"
        ),
        "subscription": chosen,
        "ledger": str(history_usage_store(client)),
    }
    series = HistorySeries(
        rows=rows,
        units={name: units[name] for name in units if name in used or name in wanted},
        fields=list(dict.fromkeys(used)),
        time_init=time_init,
        subscription=chosen,
        links=len(links),
        calls=actual_calls,
        dropped=list(dict.fromkeys(dropped)),
        coverage=coverage,
        quota_usage=quota,
        time_start=str(time_start or ""),
        time_end=str(time_end or ""),
    )
    _save_cache(client, key, series)
    return series.limited(limit)
