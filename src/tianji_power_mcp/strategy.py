"""L3 策略层：气象条件化经验区间的确定性策略引擎（纯函数，非功率预测）。

定位：消费 L1 的逐时 rows 与 L2 的 Rulebook，产出按时段分组与全日的
P10/P50/P90 电量、申报电量 Q_dec、免考核带、越带电量与敞口金额估算，
并附判据引用（字段路径 + 占位标记 + 触发条件/次数）。供 L4 叙事层与新 profile
直接消费；不接外部行情、不取数、不下单。

口径红线（不可越过）：
- P10/P50/P90 是「经验带宽/经验近似（非统计分位数）」，由四个气象条件触发的
  占位系数叠加并封顶得到；上游无集合预报成员，不声称功率预测精度。
- 统一使用「经验带宽/经验近似（非统计分位数）」表述，不使用统计区间或
  效果率类措辞；敞口金额均为「估算非结算值」。
- 规则系数全部占位待核对，不可用于正式申报；不做策略寻优、不自动下单、
  不生成申报报文。

纯函数纪律：
- 不读写文件、不发网络请求、不打日志；时间只来自行内 time 与 time_init 参数，
  不依赖墙钟。同一输入必得同一输出。
- 仅依赖标准库与同包确定性模块（power / pv / derive / window）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, TYPE_CHECKING

from . import power, pv
from .derive import apparent_daytime, parse_iso_datetime, wind_at_height
from .window import CST

if TYPE_CHECKING:  # 仅为类型标注，运行时不加载规则文件
    from .rulebook import Rulebook

PLACEHOLDER_SOURCE = "占位规则，待核对"
QUANTILE_CAVEAT = "经验近似，非统计分位数；上游无集合预报"
DISCLAIMER = (
    "理论出力为演示模型，非功率预测；申报参考基于占位规则，不可用于正式申报，"
    "须以交易中心正式规则为准"
)
_ESTIMATE_NOTE = "估算非结算值；占位系数，不可用于正式申报"
_QUANTILES = ("p10", "p50", "p90")
_CONDITIONS = ("steep_segment", "near_cutout", "broken_cloud", "lead_time")


def _number(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _r(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _validated_step(step_hours: float) -> float:
    try:
        step = float(step_hours)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"step_hours 只能是 0.25 或 1.0，收到 {step_hours!r}") from exc
    if step not in (0.25, 1.0):
        raise ValueError(f"step_hours 只能是 0.25 或 1.0，收到 {step_hours!r}")
    return step


def _parse_time(stamp: Any) -> datetime | None:
    """解析行内时间；无时区按东八区补齐，不用墙钟。"""
    if not stamp:
        return None
    try:
        moment = parse_iso_datetime(str(stamp))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CST)
    return moment.astimezone(CST)


def _flat_point_map(rulebook: Rulebook) -> list[str]:
    ts = rulebook.data.get("time_segments", {}) or {}
    point_map = ts.get("point_map", []) or []
    flat: list[str] = []
    for row in point_map:
        if isinstance(row, list):
            flat.extend(str(item) for item in row)
        elif row is not None:
            flat.append(str(row))
    return flat


def _segment_order(rulebook: Rulebook) -> list[str]:
    """按 point_map 首次出现顺序给出时段代码，保证输出顺序确定。"""
    order: list[str] = []
    for code in _flat_point_map(rulebook):
        if code not in order:
            order.append(code)
    return order


def segment_code_for_time(stamp: Any, rulebook: Rulebook) -> str | None:
    """把时刻映射到 rulebook 的 96 点时段代码；无法解析返回 None。

    1h 行按其时刻落入的时段归组（09:00 → p36；10:00 → p40），
    15min 行则逐点落入各自时段，两种分辨率口径一致。
    """
    moment = _parse_time(stamp)
    if moment is None:
        return None
    ts = rulebook.data.get("time_segments", {}) or {}
    resolution = _number(ts.get("resolution_minutes"), 15.0)
    points = _number(ts.get("points_per_day"), 96.0)
    if resolution <= 0 or points <= 0:
        return None
    index = (moment.hour * 60 + moment.minute) // int(resolution)
    if index < 0 or index >= int(points):
        return None
    flat = _flat_point_map(rulebook)
    if index >= len(flat):
        return None
    code = flat[index]
    return code if code in (rulebook.data.get("time_segments", {}).get("segment_codes", {}) or {}) else None


def uncertainty_for_row(
    row: dict[str, Any],
    rulebook: Rulebook,
    *,
    cut_in: float = 3.0,
    rated: float = 12.0,
    cut_out: float = 25.0,
    hub_height: float = 100.0,
    time_init: Any = None,
) -> dict[str, Any]:
    """逐行算不确定度系数 k 与四个条件的触发情况；纯函数，不取数、不用墙钟。

    k = min(k_cap, Σ触发系数 + lead_time_growth_per_day × D)，
    D = 行日期 − 起报日期（当天 0，次日起 1，负数按 0 截断）。
    """
    u = rulebook.data.get("uncertainty", {}) or {}
    steep = _number(u.get("steep_segment_factor"))
    near = _number(u.get("near_cutout_factor"))
    cloud = _number(u.get("broken_cloud_factor"))
    growth = _number(u.get("lead_time_growth_per_day"))
    cap = _number(u.get("k_cap"), 1.0)

    hub_ws = wind_at_height(row.get("ws10m"), row.get("ws100m"), hub_height)
    t_steep = hub_ws is not None and cut_in < hub_ws < rated
    t_near = hub_ws is not None and hub_ws >= 0.8 * cut_out and hub_ws < cut_out
    cldt = row.get("cldt")
    try:
        t_cloud = cldt is not None and 0.3 < float(cldt) < 0.8 and apparent_daytime(row.get("ssrd"))
    except (TypeError, ValueError):
        t_cloud = False

    init_value = time_init if time_init is not None else row.get("time_init")
    init_dt, row_dt = _parse_time(init_value), _parse_time(row.get("time"))
    if init_dt is not None and row_dt is not None:
        lead_days = max(0, (row_dt.date() - init_dt.date()).days)
    else:
        lead_days = 0

    lead_term = growth * lead_days
    raw = (steep if t_steep else 0.0) + (near if t_near else 0.0) + (cloud if t_cloud else 0.0) + lead_term
    cap = max(0.0, cap)
    k = min(max(0.0, raw), cap)
    return {
        "k": k,
        "hub_ws": hub_ws,
        "lead_days": lead_days,
        "lead_term": lead_term,
        "triggers": {
            "steep_segment": bool(t_steep),
            "near_cutout": bool(t_near),
            "broken_cloud": bool(t_cloud),
            "lead_time": lead_days > 0 and growth > 0,
        },
        "capped": raw > cap,
    }


def estimate_excess_charge(excess_mwh: float, charge: dict[str, Any]) -> float | None:
    """按 rulebook 的结构化公式估算超带电费；公式字段缺失时返回 None，不编造。

    仅支持 formula=linear：超带电量 × coefficient × reference_price_value，
    cap_yuan 非 None 时取上限。tiered 等未定义公式一律返回 None。
    """
    if not isinstance(charge, dict):
        return None
    if charge.get("formula") != "linear":
        return None
    coefficient, price = charge.get("coefficient"), charge.get("reference_price_value")
    if coefficient is None or price is None:
        return None
    try:
        result = max(0.0, float(excess_mwh)) * float(coefficient) * float(price)
    except (TypeError, ValueError):
        return None
    cap = charge.get("cap_yuan")
    if cap is not None:
        try:
            result = min(result, float(cap))
        except (TypeError, ValueError):
            pass
    return result


def build_strategy(
    rows: list[dict[str, Any]],
    rulebook: Rulebook,
    *,
    capacity_mw: float = 5.0,
    cut_in: float = 3.0,
    rated: float = 12.0,
    cut_out: float = 25.0,
    curve: list[list[float]] | None = None,
    pr: float = 0.82,
    tilt_gain: float = 1.0,
    gamma: float = -0.004,
    noct: float = 45.0,
    hub_height: float = 100.0,
    step_hours: float = 1.0,
    declared_quantile: str = "p50",
    time_init: Any = None,
) -> dict[str, Any]:
    """纯函数：逐时 rows + Rulebook → 时段/全日经验区间、考核带、敞口与判据引用。

    `declared_quantile` 取 p10/p50/p90 之一，决定 Q_dec；默认 p50（中性口径）。
    `time_init` 显式参数优先，其次取行内 time_init；两者皆无则 lead-time D=0。
    返回 dict 可直接供 L4 profile / 回测消费，字段见 docstring 模块头。
    """
    step = _validated_step(step_hours)
    if declared_quantile not in _QUANTILES:
        raise ValueError(f"declared_quantile 只能是 {'/'.join(_QUANTILES)}，收到 {declared_quantile!r}")

    data = rulebook.data
    u = data.get("uncertainty", {}) or {}
    status = str(data.get("status", "placeholder"))
    placeholder = status != "official"
    source = PLACEHOLDER_SOURCE if placeholder else str(data.get("source", ""))
    ts = data.get("time_segments", {}) or {}
    dev = data.get("deviation", {}) or {}
    exc = dev.get("excess_charge", {}) or {}
    band_pct = _number(dev.get("tolerance_band_pct"))
    band_basis = str(dev.get("band_basis", ""))
    b = band_pct / 100.0

    init = time_init
    if init is None:
        for row in rows:
            if row.get("time_init") is not None:
                init = row.get("time_init")
                break

    buckets: dict[str, dict[str, Any]] = {}
    trigger_counts = {name: 0 for name in _CONDITIONS}
    capped_count = 0
    skipped = 0
    for row in rows:
        code = segment_code_for_time(row.get("time"), rulebook)
        if code is None:
            skipped += 1
            continue
        hub_ws = wind_at_height(row.get("ws10m"), row.get("ws100m"), hub_height)
        wind_pu = power.pu_from_curve(hub_ws, curve) if curve else power.pu_from_wind(
            hub_ws, cut_in, rated, cut_out
        )
        pv_pu = pv.pu_from_ghi(
            row.get("ssrd"), row.get("t2m"), pr=pr, gamma=gamma, noct=noct, tilt_gain=tilt_gain
        )
        wind_mwh = wind_pu * capacity_mw * step
        pv_mwh = pv_pu * capacity_mw * step
        p50 = wind_mwh + pv_mwh
        unc = uncertainty_for_row(
            row, rulebook, cut_in=cut_in, rated=rated, cut_out=cut_out, hub_height=hub_height, time_init=init
        )
        k = unc["k"]
        for name, fired in unc["triggers"].items():
            if fired:
                trigger_counts[name] += 1
        if unc["capped"]:
            capped_count += 1
        p10 = max(0.0, p50 * (1.0 - k))
        p90 = p50 * (1.0 + k)
        acc = buckets.setdefault(
            code, {"rows": 0, "wind": 0.0, "pv": 0.0, "p10": 0.0, "p50": 0.0, "p90": 0.0, "k_sum": 0.0, "k_max": 0.0}
        )
        acc["rows"] += 1
        acc["wind"] += wind_mwh
        acc["pv"] += pv_mwh
        acc["p10"] += p10
        acc["p50"] += p50
        acc["p90"] += p90
        acc["k_sum"] += k
        acc["k_max"] = max(acc["k_max"], k)

    segments: list[dict[str, Any]] = []
    for code in _segment_order(rulebook):
        if code not in buckets:
            continue
        acc = buckets[code]
        quant = {"p10": acc["p10"], "p50": acc["p50"], "p90": acc["p90"]}
        q_dec = quant[declared_quantile]
        lower, upper = q_dec * (1.0 - b), q_dec * (1.0 + b)
        excess = {name: max(0.0, abs(value - q_dec) - b * q_dec) for name, value in quant.items()}
        exposure = {name: estimate_excess_charge(excess[name], exc) for name in _QUANTILES}
        codes = ts.get("segment_codes", {}) or {}
        segment: dict[str, Any] = {
            "segment": code,
            "segment_name": codes.get(code, code),
            "rows": acc["rows"],
            "wind_energy_mwh": _r(acc["wind"]),
            "pv_energy_mwh": _r(acc["pv"]),
            "k_mean": _r(acc["k_sum"] / acc["rows"], 4),
            "k_max": _r(acc["k_max"], 4),
            "declared_energy_mwh": _r(q_dec),
            "band_lower_mwh": _r(lower),
            "band_upper_mwh": _r(upper),
            "estimate_note": _ESTIMATE_NOTE,
        }
        for name in _QUANTILES:
            segment[f"{name}_energy_mwh"] = _r(quant[name])
            segment[f"{name}_excess_estimate_mwh"] = _r(excess[name])
            segment[f"{name}_exposure_estimate_yuan"] = _r(exposure[name], 2)
        segments.append(segment)

    daily: dict[str, Any] = {}
    for name in _QUANTILES:
        daily[f"{name}_energy_mwh"] = _r(sum(s[f"{name}_energy_mwh"] for s in segments))
        daily[f"{name}_excess_estimate_mwh"] = _r(sum(s[f"{name}_excess_estimate_mwh"] for s in segments))
        daily[f"{name}_exposure_estimate_yuan"] = _r(
            sum(s[f"{name}_exposure_estimate_yuan"] or 0.0 for s in segments), 2
        )
    daily["wind_energy_mwh"] = _r(sum(s["wind_energy_mwh"] for s in segments))
    daily["pv_energy_mwh"] = _r(sum(s["pv_energy_mwh"] for s in segments))
    daily["total_exposure_estimate_yuan"] = daily["p50_exposure_estimate_yuan"]
    daily["estimate_note"] = "总敞口估算取 p50 中性档为基准，三档分列见上；" + _ESTIMATE_NOTE

    def judge(rule: str, value: Any, count: int, trigger: str) -> dict[str, Any]:
        return {
            "rule": rule,
            "field_path": rule,
            "value": value,
            "placeholder": placeholder,
            "source": source,
            "triggered": int(count),
            "trigger": trigger,
        }

    applied = len(segments)
    judgements = [
        judge("uncertainty.steep_segment_factor", _number(u.get("steep_segment_factor")), trigger_counts["steep_segment"], "cut_in < hub_ws < rated 的逐行触发次数"),
        judge("uncertainty.near_cutout_factor", _number(u.get("near_cutout_factor")), trigger_counts["near_cutout"], "hub_ws ≥ 0.8×cut_out 且未切出的逐行触发次数"),
        judge("uncertainty.broken_cloud_factor", _number(u.get("broken_cloud_factor")), trigger_counts["broken_cloud"], "0.3 < cldt < 0.8 且有日照的逐行触发次数"),
        judge("uncertainty.lead_time_growth_per_day", _number(u.get("lead_time_growth_per_day")), trigger_counts["lead_time"], "距起报天数 D ≥ 1 的逐行触发次数；D 来自行内时间与 time_init"),
        judge("uncertainty.k_cap", _number(u.get("k_cap"), 1.0), capped_count, "k 达到上限的行数"),
        judge("deviation.tolerance_band_pct", band_pct, applied, "免考核带应用段数（每段一次）"),
        judge("deviation.band_basis", band_basis, applied, "免考核带的基准口径（占位待核对）"),
        judge("deviation.excess_charge.formula", exc.get("formula"), applied, "超带公式应用段数"),
        judge("deviation.excess_charge.coefficient", exc.get("coefficient"), applied, "超带系数应用段数"),
        judge("deviation.excess_charge.reference_price_value", exc.get("reference_price_value"), applied, "参考价应用段数"),
        judge("deviation.excess_charge.cap_yuan", exc.get("cap_yuan"), 0 if exc.get("cap_yuan") is None else applied, "超带上限（null 表示不设上限，待核对）"),
        judge("uncertainty.method_note", str(u.get("method_note") or QUANTILE_CAVEAT), applied, "经验近似口径，全量输出统一标注"),
    ]

    gaps = list(rulebook.rulebook_gaps)
    if band_basis and band_basis != "declared_energy":
        gaps.append(f"band_basis={band_basis} 非 declared_energy：免考核带仍按申报电量口径估算（占位待核对）")
    if exc.get("formula") != "linear" or exc.get("coefficient") is None or exc.get("reference_price_value") is None:
        gaps.append("deviation.excess_charge 缺少可用的 linear 公式字段，敞口金额未估算")
    data_gaps: list[str] = []
    if init is None and rows:
        data_gaps.append("time_init 缺失，lead-time 按 D=0 处理")
    if skipped:
        data_gaps.append(f"{skipped} 行时间无法解析、未参与时段归组")

    return {
        "segments": segments,
        "daily": daily,
        "judgements": judgements,
        "rulebook_version": rulebook.rulebook_version,
        "content_hash": rulebook.content_hash,
        "quantile_caveat": QUANTILE_CAVEAT,
        "method_note": str(u.get("method_note") or QUANTILE_CAVEAT),
        "disclaimer": DISCLAIMER,
        "rulebook_gaps": gaps,
        "data_gaps": data_gaps,
        "recommended_quantile": "p50",
        "recommended_quantile_reason": "中性口径（占位规则，待核对）；规则计算，不做策略寻优",
        "declared_quantile": declared_quantile,
        "params": {
            "capacity_mw": capacity_mw,
            "cut_in": cut_in,
            "rated": rated,
            "cut_out": cut_out,
            "curve_mode": "custom" if curve else "default_cubic",
            "hub_height": hub_height,
            "pr": pr,
            "tilt_gain": tilt_gain,
            "step_hours": step,
        },
        "rows_in": len(rows),
        "rows_aggregated": sum(s["rows"] for s in segments),
    }
