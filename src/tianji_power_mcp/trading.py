"""盘前交易快照：96 点时段聚合 + 风险窗口标注（纯计算模块，非功率预测）。

本模块只做纯函数：不读写文件、不发网络请求、不依赖墙钟。输入 rows 与 rulebook
（dict 或 Rulebook 对象），输出按山西 96 点时段表分组的理论电量、经验区间、风险
flags、判据引用与缺口声明；工具层接线由后续工单负责。

口径红线：
- P10/P50/P90 复用 strategy.py 的「气象条件化经验带宽」，非统计分位数；
- 负电价/深谷/晚高峰爬坡 flags 全部由 rulebook 占位阈值 + 本地数据计算；
- load_index 由 96 点 t2m/rh2m/ws10m 派生的 HDD/CDD/体感温度紧凑汇总，基准温度与
  Steadman 经验式为内部占位、非官方规则、非负荷预测，仅叙事辅助（占位待核对）；
- 晚高峰无净负荷数据，仍以风光理论出力最陡下降作占位替代；load_index 只作背景，
  不替代净负荷爬坡。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from . import power, pv, strategy
from .derive import (
    RESAMPLE_DATA_GAP,
    RESAMPLE_METHOD,
    RESAMPLE_SOURCE,
    apparent_temperature,
    cdd,
    hdd,
    parse_iso_datetime,
    resample_1h_to_15min,
    wind_at_height,
)
from .window import CST

DISCLAIMER = (
    "理论出力为演示模型，非功率预测；申报参考基于占位规则，不可用于正式申报，"
    "须以交易中心正式规则为准"
)
_QUANTILES = ("p10", "p50", "p90")
_DEEP_VALLEY = "deep_valley"
_STEP_HOURS = 0.25
_POINTS_PER_DAY = 96
_RAMP_PROXY = (
    "load_index 仅作背景、不替代净负荷爬坡；无净负荷实测，仍以风光理论出力最陡下降"
    "作占位替代；占位规则"
)
_LOAD_INDEX_SOURCE = (
    "internal/experience 占位待核对：load_index 基准温度与 Steadman 体感经验式均为"
    "内部占位，非官方规则、非负荷预测"
)
_LOAD_INDEX_NOTE = (
    "96 点均值与度时累计=Σ逐点值×step_hours；HDD/CDD 由逐点 t2m 与基准温度之差算得，"
    "体感温度为 Steadman 经验式（由露点反推水汽压），无辐射与服装修正，仅叙事辅助，"
    "不声称人体舒适度或负荷预测；基准温度与系数占位待核对"
)
_NEGATIVE_RULE = "risk_flags.negative_price_window.price_below_yuan_per_mwh"
_DEEP_RULE = "risk_flags.deep_valley_high_risk"
_RAMP_RULE = "risk_flags.evening_ramp_window"
_SHIFT_RULE = "risk_flags.ramp_shift_alert_minutes"
_RAMP_FIELD = "evening_ramp_window"
_SHIFT_FIELD = "ramp_shift_alert_minutes"


def _r(value: float, digits: int = 6) -> float:
    return round(float(value), digits)


def _num(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _add_gap(gaps: list[str], text: str) -> None:
    if text not in gaps:
        gaps.append(text)


def _finite_base(value: Any, name: str) -> float | None:
    """显式基准温度：None 表示未覆盖；布尔/非数值/非有限 fail-fast。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 须为有限数值或 None，收到 {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} 须为有限数值或 None，收到 {value!r}")
    return number


def _rulebook_base(config: Any, name: str, default: float, gaps: list[str]) -> float:
    """规则基准温度：仅接受数值且有限；缺字段/非法记 rulebook_gap 并回退默认值，不造阈值。"""
    raw = config.get(name) if isinstance(config, dict) else None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not math.isfinite(float(raw))
    ):
        _add_gap(
            gaps,
            f"load_index.{name} 缺失或非数值，回退默认 {default:.1f}℃（占位待核对）",
        )
        return default
    return float(raw)


def _mean(values: list[float]) -> float | None:
    return _r(sum(values) / len(values)) if values else None


def _load_index(
    points: list[dict[str, Any]],
    *,
    hdd_base: float,
    cdd_base: float,
    gaps: list[str],
) -> dict[str, Any]:
    """按 96 点聚合负荷侧派生量；缺测点不补 0，只用有效点计算并记 data_gap。"""
    hdd_values = [hdd(row.get("t2m"), base=hdd_base) for row in points]
    cdd_values = [cdd(row.get("t2m"), base=cdd_base) for row in points]
    apparent_values = [
        apparent_temperature(row.get("t2m"), row.get("rh2m"), row.get("ws10m"))
        for row in points
    ]
    hdd_ok = [value for value in hdd_values if value is not None]
    cdd_ok = [value for value in cdd_values if value is not None]
    apparent_ok = [value for value in apparent_values if value is not None]
    if len(hdd_ok) != len(points):
        _add_gap(
            gaps,
            "load_index.hdd_mean_c/hdd_degree_hours：部分点 t2m 缺测，仅用有效点计算，未用 0 补位",
        )
    if len(cdd_ok) != len(points):
        _add_gap(
            gaps,
            "load_index.cdd_mean_c/cdd_degree_hours：部分点 t2m 缺测，仅用有效点计算，未用 0 补位",
        )
    if len(apparent_ok) != len(points):
        _add_gap(
            gaps,
            "load_index.apparent_temperature_c：部分点 t2m/rh2m/ws10m 缺测，仅用有效点计算，未用 0 补位",
        )
    return {
        "points": len(points),
        "step_hours": _STEP_HOURS,
        "hdd_base_c": _r(hdd_base),
        "cdd_base_c": _r(cdd_base),
        "hdd_mean_c": _mean(hdd_ok),
        "cdd_mean_c": _mean(cdd_ok),
        "hdd_degree_hours": _r(sum(hdd_ok) * _STEP_HOURS) if hdd_ok else None,
        "cdd_degree_hours": _r(sum(cdd_ok) * _STEP_HOURS) if cdd_ok else None,
        "apparent_temperature_c": {
            "mean": _mean(apparent_ok),
            "min": _r(min(apparent_ok)) if apparent_ok else None,
            "max": _r(max(apparent_ok)) if apparent_ok else None,
        },
        "placeholder": True,
        "source": _LOAD_INDEX_SOURCE,
        "note": _LOAD_INDEX_NOTE,
    }


def _parse_time(stamp: Any):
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


class _RulebookView:
    """strategy.build_strategy 所需的最小规则视图；不改动传入的 rulebook。"""

    def __init__(
        self,
        data: dict[str, Any],
        rulebook_version: str,
        content_hash: str,
        rulebook_gaps: list[str],
        hash_basis: str,
    ) -> None:
        self.data = data
        self.rulebook_version = rulebook_version
        self.content_hash = content_hash
        self.rulebook_gaps = rulebook_gaps
        self.hash_basis = hash_basis


def _rulebook_view(rulebook: Any) -> _RulebookView:
    """兼容 dict 与 Rulebook 对象；dict 缺 content_hash 时用规范化 JSON 计算，不编造文件哈希。"""
    if isinstance(rulebook, dict):
        data: dict[str, Any] = rulebook
        version = str(data.get("rulebook_version") or "")
        content = data.get("content_hash")
        if isinstance(content, str) and content:
            basis = "rulebook_field"
        else:
            canonical = json.dumps(
                data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            content = hashlib.sha256(canonical).hexdigest()[:12]
            basis = "canonical_json"
        gaps = [str(item) for item in (data.get("rulebook_gaps") or ())]
    else:
        data = dict(getattr(rulebook, "data", {}) or {})
        version = str(getattr(rulebook, "rulebook_version", "") or "")
        content = str(getattr(rulebook, "content_hash", "") or "")
        gaps = [str(item) for item in (getattr(rulebook, "rulebook_gaps", ()) or ())]
        basis = "file_bytes" if content else "unavailable"
    if not content:
        content = hashlib.sha256(
            json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:12]
        basis = "canonical_json"
    # 本模块不读墙钟：dict 入参的生效性由调用方在 rulebook.load(today=...) 时判定，
    # 已算好的 rulebook_gaps 经 view 原样透传。
    return _RulebookView(data, version, content, gaps, basis)


def _point_map(data: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """展开 96 点映射并校验（时段表是聚合的地基，缺/坏即 fail-fast）。"""
    ts = data.get("time_segments", {}) or {}
    point_map = ts.get("point_map", []) or []
    if not isinstance(point_map, list):
        raise ValueError("field=time_segments.point_map: 必填数组")
    flat: list[str] = []
    for row in point_map:
        if isinstance(row, list):
            flat.extend(str(item) for item in row)
        elif row is not None:
            flat.append(str(row))
    if len(flat) != _POINTS_PER_DAY:
        raise ValueError(
            f"field=time_segments.point_map: 展开后需恰好 {_POINTS_PER_DAY} 项，实际 {len(flat)}"
        )
    codes = ts.get("segment_codes", {}) or {}
    if not isinstance(codes, dict):
        raise ValueError("field=time_segments.segment_codes: 必填映射")
    for index, code in enumerate(flat):
        if code not in codes:
            raise ValueError(f"field=time_segments.point_map[{index}]: 时段代码 {code!r} 不在 segment_codes 中")
    return flat, ts


def _segment_time_spans(flat: list[str], ts: dict[str, Any]) -> dict[str, list[list[str]]]:
    """按 point_map 推导各档半开时间范围；逻辑与 render._segment_time_spans 一致。

    本地实现而非 import render：trading 属 L3，不应反向依赖 L4 profile 层。
    """
    try:
        step = int(ts.get("resolution_minutes", 15))
    except (TypeError, ValueError):
        step = 15
    if step <= 0:
        step = 15

    def clock(index: int) -> str:
        minutes = index * step
        if minutes >= 24 * 60:
            return "24:00"
        hour, minute = divmod(minutes, 60)
        return f"{hour:02d}:{minute:02d}"

    spans: dict[str, list[list[str]]] = {}
    index = 0
    while index < len(flat):
        code = flat[index]
        end = index + 1
        while end < len(flat) and flat[end] == code:
            end += 1
        spans.setdefault(code, []).append([clock(index), clock(end)])
        index = end
    return spans


def _theory_mw(
    row: dict[str, Any],
    *,
    capacity_mw: float,
    pr: float,
    tilt_gain: float,
    hub_height: float,
    curve: list[list[float]] | None,
) -> float:
    """逐点理论出力（MW），公式与 strategy.build_strategy 的 P50 口径一致。"""
    hub_ws = wind_at_height(row.get("ws10m"), row.get("ws100m"), hub_height)
    if curve:
        wind_pu = power.pu_from_curve(hub_ws, curve)
    else:
        wind_pu = power.pu_from_wind(
            hub_ws,
            power.DEFAULT_PARAMS["cut_in"],
            power.DEFAULT_PARAMS["rated"],
            power.DEFAULT_PARAMS["cut_out"],
        )
    pv_pu = pv.pu_from_ghi(row.get("ssrd"), row.get("t2m"), pr=pr, tilt_gain=tilt_gain)
    return (wind_pu + pv_pu) * capacity_mw


def _judge(
    rule: str,
    value: Any,
    count: int,
    trigger: str,
    placeholder: bool,
    source: str,
) -> dict[str, Any]:
    """复用 strategy 的判据引用结构（字段顺序与键名一致）。"""
    return {
        "rule": rule,
        "field_path": rule,
        "value": value,
        "placeholder": bool(placeholder),
        "source": source,
        "triggered": int(count),
        "trigger": trigger,
    }


def _window_bounds(text: Any) -> tuple[int, int] | None:
    """解析 HH:MM-HH:MM（允许跨午夜），分钟数；非法返回 None。"""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", str(text))
    if not match:
        return None
    parts = [int(match.group(i)) for i in range(1, 5)]
    if parts[1] > 59 or parts[3] > 59 or any(parts[i] > 23 for i in (0, 2)):
        return None
    return parts[0] * 60 + parts[1], parts[2] * 60 + parts[3]


def _evening_ramp(
    rows: list[dict[str, Any]],
    risk_flags: dict[str, Any],
    *,
    capacity_mw: float,
    pr: float,
    tilt_gain: float,
    hub_height: float,
    curve: list[list[float]] | None,
    placeholder: bool,
    source: str,
    gaps: list[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """晚高峰窗口内风光理论出力下降最陡的 15min 跳变（净负荷爬坡占位替代）。"""
    bounds = _window_bounds(risk_flags.get(_RAMP_FIELD))
    if bounds is None:
        _add_gap(gaps, f"{_RAMP_RULE} 缺失或格式非法，晚高峰爬坡未标注")
        return None, None, None
    start, end = bounds
    best: dict[str, Any] | None = None
    previous: tuple[Any, float, str] | None = None
    for row in rows:
        moment = _parse_time(row.get("time"))
        if moment is None:
            previous = None
            continue
        minute = moment.hour * 60 + moment.minute
        in_window = minute >= start and minute < end if start < end else (minute >= start or minute < end)
        mw = _theory_mw(
            row,
            capacity_mw=capacity_mw,
            pr=pr,
            tilt_gain=tilt_gain,
            hub_height=hub_height,
            curve=curve,
        )
        if in_window and previous is not None:
            prev_moment, prev_mw, prev_raw = previous
            contiguous = (
                prev_moment.date() == moment.date()
                and (moment - prev_moment).total_seconds() == 15 * 60
            )
            delta = mw - prev_mw
            if contiguous and delta < 0 and (best is None or delta < best["_delta"]):
                best = {
                    "_delta": delta,
                    "time": str(row.get("time")),
                    "from_time": prev_raw,
                    "ramp_mw": _r(-delta),
                    "delta_mw": _r(delta),
                }
        previous = (moment, mw, str(row.get("time")))
    if best is None:
        return None, None, _judge(
            _RAMP_RULE,
            risk_flags.get(_RAMP_FIELD),
            0,
            "晚高峰观察窗口内未出现理论出力下降（占位替代，非净负荷实测）",
            placeholder,
            source,
        )
    ramp = {
        "time": best["time"],
        "from_time": best["from_time"],
        "ramp_mw": best["ramp_mw"],
        "delta_mw": best["delta_mw"],
        "window": str(risk_flags.get(_RAMP_FIELD)),
        "shift_alert_minutes": _num(risk_flags.get(_SHIFT_FIELD)) if _SHIFT_FIELD in risk_flags else None,
        "rule": _RAMP_RULE,
        "proxy": _RAMP_PROXY,
        "placeholder": bool(placeholder),
        "source": source,
    }
    if _SHIFT_FIELD not in risk_flags:
        _add_gap(gaps, f"{_SHIFT_RULE} 缺失，爬坡漂移告警未标注")
    judgement = _judge(
        _RAMP_RULE,
        risk_flags.get(_RAMP_FIELD),
        1,
        "观察窗口内风光理论出力最陡下降时刻；无净负荷数据，占位替代",
        placeholder,
        source,
    )
    return ramp, None, judgement


def _disclaimer(data: dict[str, Any]) -> str:
    text = str(data.get("disclaimer") or DISCLAIMER)
    if "占位规则" not in text or "不可用于正式申报" not in text:
        text += "；" + DISCLAIMER
    return text


def build_trading_snapshot(
    rows: list[dict],
    rulebook: dict,
    *,
    capacity_mw: float = 5.0,
    pr: float = 0.82,
    tilt_gain: float = 1.0,
    hub_height: float = 100.0,
    curve: list | None = None,
    t_res: str = "15min",
    hdd_base_c: float | None = None,
    cdd_base_c: float | None = None,
) -> dict:
    """纯函数：逐点数据 + 规则 → 96 点时段快照、风险 flags 与判据引用。

    t_res="1h" 时先走 derive.resample_1h_to_15min（默认 linear 插值重建，
    各分辨率独立计算、不要求跨分辨率守恒，细微差别可接受），再在本地按 96 点
    粒度聚合；不发任何请求。重建不是原生 15min 数据，标注由 data_gaps 显性给出。
    dict 规则缺阈值段时记 rulebook_gaps，不编造阈值。
    load_index 基准温度优先级：显式入参 > rulebook.load_index > 函数默认 18/26；
    显式入参非有限/非数值 fail-fast，规则缺字段或非法记 gap 后回退默认值。
    """
    if t_res not in ("15min", "1h"):
        raise ValueError(f"t_res 只能是 15min 或 1h，收到 {t_res!r}")

    view = _rulebook_view(rulebook)
    data = view.data
    flat, ts = _point_map(data)
    codes = ts.get("segment_codes", {}) or {}
    status = str(data.get("status", "placeholder"))
    placeholder = status != "official"
    source = strategy.PLACEHOLDER_SOURCE if placeholder else str(data.get("source", ""))

    rulebook_gaps: list[str] = list(view.rulebook_gaps)
    data_gaps: list[str] = []
    resample: dict[str, Any] | None = None
    if t_res == "1h":
        points = resample_1h_to_15min(rows)
        resample = {
            "from_t_res": "1h",
            "to_t_res": "15min",
            "source": RESAMPLE_SOURCE,
            "method": RESAMPLE_METHOD,
        }
        data_gaps.append(RESAMPLE_DATA_GAP)
    else:
        points = list(rows)

    # 经验带宽全部复用 strategy（不重造分位数逻辑）；step_hours 固定 0.25。
    strategy_out = strategy.build_strategy(
        points,
        view,
        capacity_mw=capacity_mw,
        pr=pr,
        tilt_gain=tilt_gain,
        hub_height=hub_height,
        curve=curve,
        step_hours=_STEP_HOURS,
    )

    stats: dict[str, dict[str, float]] = {}
    for row in points:
        code = strategy.segment_code_for_time(row.get("time"), view)
        if code is None:
            continue
        mw = _theory_mw(
            row,
            capacity_mw=capacity_mw,
            pr=pr,
            tilt_gain=tilt_gain,
            hub_height=hub_height,
            curve=curve,
        )
        acc = stats.setdefault(code, {"energy": 0.0, "peak": 0.0, "points": 0.0})
        acc["energy"] += mw * _STEP_HOURS
        acc["peak"] = max(acc["peak"], mw)
        acc["points"] += 1

    spans = _segment_time_spans(flat, ts)
    segments: list[dict[str, Any]] = []
    for seg in strategy_out["segments"]:
        code = seg["segment"]
        acc = stats.get(code, {"energy": 0.0, "peak": 0.0, "points": 0.0})
        enriched = dict(seg)
        enriched["energy_mwh"] = acc["energy"]
        enriched["mean_mw"] = _r(acc["energy"] / (acc["points"] * _STEP_HOURS)) if acc["points"] else 0.0
        enriched["peak_mw"] = _r(acc["peak"])
        enriched["points"] = int(acc["points"])
        enriched["time_spans"] = [list(pair) for pair in spans.get(code, [])]
        segments.append(enriched)

    flags: dict[str, Any] = {
        "negative_price_windows": [],
        "deep_valley_windows": [],
        "evening_peak_ramp": None,
    }
    extra_judgements: list[dict[str, Any]] = []
    risk_flags = data.get("risk_flags", {}) or {}
    prices = ts.get("segment_prices", {}) or {}

    negative = risk_flags.get("negative_price_window")
    prices_ok = isinstance(prices, dict) and bool(prices)
    negative_ok = (
        isinstance(negative, dict)
        and "price_below_yuan_per_mwh" in negative
        and "require_segment" in negative
    )
    if not prices_ok:
        _add_gap(rulebook_gaps, "time_segments.segment_prices 阈值段缺失，负电价风险窗口未标注")
    if not negative_ok:
        _add_gap(rulebook_gaps, "risk_flags.negative_price_window 阈值段缺失，负电价风险窗口未标注")
    elif prices_ok:
        threshold = _num(negative.get("price_below_yuan_per_mwh"))
        required = list(negative.get("require_segment") or ())
        for seg in segments:
            code = seg["segment"]
            if code not in required:
                continue
            if code not in prices:
                _add_gap(rulebook_gaps, f"time_segments.segment_prices.{code} 缺失，该段未做负电价标注")
                continue
            price = _num(prices.get(code))
            if price < threshold:
                flags["negative_price_windows"].append(
                    {
                        "segment": code,
                        "segment_name": codes.get(code, code),
                        "time_spans": seg["time_spans"],
                        "price_yuan_per_mwh": price,
                        "threshold_yuan_per_mwh": threshold,
                        "rule": "risk_flags.negative_price_window",
                        "proxy": "占位规则：分时价 < 阈值 且时段属于 require_segment（价格 < 0 且深谷）",
                        "placeholder": bool(placeholder),
                        "source": source,
                    }
                )
        extra_judgements.append(
            _judge(
                _NEGATIVE_RULE,
                negative.get("price_below_yuan_per_mwh"),
                len(flags["negative_price_windows"]),
                "分时价 < 阈值 且时段属于 require_segment 的段数（占位规则）",
                placeholder,
                source,
            )
        )

    if "deep_valley_high_risk" not in risk_flags:
        _add_gap(rulebook_gaps, f"{_DEEP_RULE} 缺失，深谷高危窗口未标注")
    elif not isinstance(risk_flags.get("deep_valley_high_risk"), bool):
        _add_gap(rulebook_gaps, f"{_DEEP_RULE} 类型非法（应为布尔），深谷高危窗口未标注")
    else:
        if risk_flags["deep_valley_high_risk"]:
            for seg in segments:
                if seg["segment"] == _DEEP_VALLEY:
                    flags["deep_valley_windows"].append(
                        {
                            "segment": _DEEP_VALLEY,
                            "segment_name": codes.get(_DEEP_VALLEY, _DEEP_VALLEY),
                            "time_spans": seg["time_spans"],
                            "rule": _DEEP_RULE,
                            "proxy": "占位规则：深谷时段按 rulebook 开关标注高危",
                            "placeholder": bool(placeholder),
                            "source": source,
                        }
                    )
        extra_judgements.append(
            _judge(
                _DEEP_RULE,
                risk_flags.get("deep_valley_high_risk"),
                len(flags["deep_valley_windows"]),
                "深谷高危开关为 true 的段数（占位规则）",
                placeholder,
                source,
            )
        )

    ramp, ramp_gap, ramp_judgement = _evening_ramp(
        points,
        risk_flags,
        capacity_mw=capacity_mw,
        pr=pr,
        tilt_gain=tilt_gain,
        hub_height=hub_height,
        curve=curve,
        placeholder=placeholder,
        source=source,
        gaps=rulebook_gaps,
    )
    flags["evening_peak_ramp"] = ramp
    if ramp_gap:
        _add_gap(rulebook_gaps, ramp_gap)
    if ramp_judgement is not None:
        extra_judgements.append(ramp_judgement)
    if _RAMP_FIELD in risk_flags:
        extra_judgements.append(
            _judge(
                _SHIFT_RULE,
                risk_flags.get(_SHIFT_FIELD),
                0,
                "无上一期起报快照，爬坡漂移告警未计算（占位规则）",
                placeholder,
                source,
            )
        )

    # load_index：基准温度 显式入参 > rulebook.load_index > 函数默认；缺测不补 0。
    explicit_hdd = _finite_base(hdd_base_c, "hdd_base_c")
    explicit_cdd = _finite_base(cdd_base_c, "cdd_base_c")
    load_config = data.get("load_index")
    effective_hdd = (
        explicit_hdd
        if explicit_hdd is not None
        else _rulebook_base(load_config, "hdd_base_c", 18.0, rulebook_gaps)
    )
    effective_cdd = (
        explicit_cdd
        if explicit_cdd is not None
        else _rulebook_base(load_config, "cdd_base_c", 26.0, rulebook_gaps)
    )
    _add_gap(
        rulebook_gaps,
        "load_index 基准/体感经验式为内部占位，非官方规则、非负荷预测（占位待核对）",
    )
    load_index = _load_index(
        points,
        hdd_base=effective_hdd,
        cdd_base=effective_cdd,
        gaps=data_gaps,
    )
    data_gaps.extend(str(item) for item in strategy_out["data_gaps"])
    rulebook_gaps.extend(str(item) for item in strategy_out["rulebook_gaps"])
    seen: set[str] = set()
    rulebook_gaps = [item for item in rulebook_gaps if not (item in seen or seen.add(item))]

    first = _parse_time(points[0].get("time")) if points else None
    last = _parse_time(points[-1].get("time")) if points else None
    total = {
        "energy_mwh": sum(seg["energy_mwh"] for seg in segments),
        "points": sum(seg["points"] for seg in segments),
    }
    for name in _QUANTILES:
        total[f"{name}_energy_mwh"] = sum(seg[f"{name}_energy_mwh"] for seg in segments)

    return {
        "window": {
            "from": str(points[0].get("time")) if points else None,
            "to": str(points[-1].get("time")) if points else None,
            "points": len(points),
            "first_moment": first.isoformat() if first is not None else None,
            "last_moment": last.isoformat() if last is not None else None,
        },
        "segments": segments,
        "total": total,
        "flags": flags,
        "judgements": list(strategy_out["judgements"]) + extra_judgements,
        "rulebook_version": view.rulebook_version,
        "content_hash": view.content_hash,
        "content_hash_basis": view.hash_basis,
        "load_index": load_index,
        "data_gaps": data_gaps,
        "rulebook_gaps": rulebook_gaps,
        "disclaimer": _disclaimer(data),
        "quantile_caveat": strategy_out["quantile_caveat"],
        "method_note": strategy_out["method_note"],
        "params": {
            "capacity_mw": capacity_mw,
            "pr": pr,
            "tilt_gain": tilt_gain,
            "hub_height": hub_height,
            "curve_mode": "custom" if curve else "default_cubic",
            "t_res_in": t_res,
            "t_res_aggregated": "15min",
            "step_hours": _STEP_HOURS,
        },
        "resample": resample,
        "rows_in": len(rows),
        "points_aggregated": len(points),
        "points_in_map": _POINTS_PER_DAY,
    }
