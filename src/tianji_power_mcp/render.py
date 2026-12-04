"""固版输出（render profile）：把分析结果固化成字节稳定的成稿。

设计契约（0.5.0，与用户确认）：
- profile 是纯函数：同一份取数 → 一字不差的 markdown；舍入位数、日期格式、段落与列序全部写死；
- 溯源只写数据属性（起报时刻、窗口），不写渲染时间——缓存命中后重渲染不应改变成稿；
- 改格式必须升 format_version + 记 CHANGELOG + 重做金样本（tests/fixtures/*.golden.md，CI 看护）；
- 「要点」段由规则从数据直接计算（极值 / 阈值命中 / 缺口声明），不是模型写的；
- 返回 markdown 的同时携带结构化 payload，供追问与非 LLM 消费者复用。
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from . import daily, hints, power, pv, strategy
from .window import CST, iso

if TYPE_CHECKING:  # 仅类型标注：render 层不加载规则文件，Rulebook 由调用方传入
    from .rulebook import Rulebook

# 风险行固定关心的灾种顺序（展示名取 hints 事件里的中文 name）
RISK_HAZARDS = ("wind_strong", "wind_turbine", "icing", "heavy_rain", "cold", "heat")

# t_res → 每行代表的小时数（0.7.0 已知事项：此前 profile 累计固定按 1h 步长）。
# 未知分辨率一律 fail-fast，不静默回退到 1h。
_T_RES_STEP_HOURS = {"1h": 1.0, "15min": 0.25}


def _step_hours_for_t_res(t_res) -> tuple[str, float]:
    """返回 (归一化 t_res, 每行小时数)；非 '1h'/'15min' 直接报错。"""
    key = str(t_res).strip().lower()
    if key not in _T_RES_STEP_HOURS:
        raise ValueError(
            f"t_res 只能是 '1h' 或 '15min'，收到 {t_res!r}；"
            "无法推导 step_hours，不静默回退到 1h 步长"
        )
    return key, _T_RES_STEP_HOURS[key]


def _parse(stamp):
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CST)
    return moment.astimezone(CST)


def _short_date(stamp) -> str:
    """'2026-11-19T18:00+08:00' → '11-19'。"""
    moment = _parse(stamp)
    return moment.strftime("%m-%d") if moment else "—"


def _short_datetime(stamp) -> str:
    """'2026-11-19T18:00+08:00' → '11-19 18:00'。"""
    moment = _parse(stamp)
    return moment.strftime("%m-%d %H:%M") if moment else "—"


def _full_datetime(stamp) -> str:
    """起报时刻保留完整年份：'2026-11-19 08:00'。"""
    moment = _parse(stamp)
    return moment.strftime("%Y-%m-%d %H:%M") if moment else "—"


def _hour_zh(stamp) -> str:
    """峰值出现时刻：'11-21 12时'。"""
    moment = _parse(stamp)
    return f"{moment.strftime('%m-%d %H')}时" if moment else "—"


def _num(value, digits: int = 1, dash: str = "—") -> str:
    return dash if value is None else f"{float(value):.{digits}f}"


def _g(value, dash: str = "—") -> str:
    """整数语义的数（小时数等）：7.0 → '7'。"""
    return dash if value is None else f"{float(value):g}"


def _three_day_outlook(
    series,
    window,
    location,
    *,
    hub_height=power.DEFAULT_PARAMS["hub_height"],
    cut_in=power.DEFAULT_PARAMS["cut_in"],
    rated=power.DEFAULT_PARAMS["rated"],
    cut_out=power.DEFAULT_PARAMS["cut_out"],
    capacity_mw=power.DEFAULT_PARAMS["capacity_mw"],
    curve=None,
    pr=pv.DEFAULT_PARAMS["pr"],
    tilt_gain=pv.DEFAULT_PARAMS["tilt_gain"],
    t_res: str = "1h",
) -> dict:
    t_res_key, step_hours = _step_hours_for_t_res(t_res)
    rows = series.rows
    result = daily.daily_summary(
        rows,
        kind="both",
        step_hours=step_hours,
        hub_height=hub_height,
        cut_in=cut_in,
        rated=rated,
        cut_out=cut_out,
        capacity_mw=capacity_mw,
        curve=curve,
        pr=pr,
        tilt_gain=tilt_gain,
    )
    detected = hints.detect(rows, scenario="wind", cut_out=cut_out)
    days = result["days"]
    totals = result["totals"]

    partial_bits = []
    if days and days[0]["hours"] < 24:
        partial_bits.append(f"首日仅 {_g(days[0]['hours'])} 小时")
    if len(days) > 1 and days[-1]["hours"] < 24:
        partial_bits.append(f"末日仅 {_g(days[-1]['hours'])} 小时")
    partial_note = ("，" + "、".join(partial_bits)) if partial_bits else ""
    coverage_note = (series.coverage.describe()["note"] if series.coverage else "—")

    label = window.label or f"未来{window.hours}小时"
    lines: list[str] = []
    lines.append(f"# {location} {label}风光展望")
    lines.append("")
    lines.append(
        f"起报 {_full_datetime(series.time_init)} ｜ "
        f"窗口 {_short_datetime(iso(window.start))} → {_short_datetime(iso(window.end))}"
        f"（{_g(totals['hours'])}h{partial_note}）"
    )
    lines.append(f"口径：{_g(capacity_mw)}MW 默认功率曲线 ｜ 光伏 GHI×PR{_g(pr)}（理论演示，非功率预测）")
    lines.append("")
    lines.append("| 日期 | 时段 | 气温℃ | 100m风 均值/极大 m/s | 云量 | 光伏 MWh | 风电 MWh | 零出力 h |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for day in days:
        t2m = day["t2m"]
        temp = "—" if not t2m else f"{_num(t2m['min'])}~{_num(t2m['max'])}"
        ws = day["ws100m"]
        wind_txt = "—" if not ws else f"{_num(ws['mean'])}/{_num(ws['max'])}"
        cldt = day["cldt"]
        cloud_txt = "—" if not cldt else _num(cldt["mean"], 2)
        lines.append(
            f"| {_short_date(day['date'])} | {day['span']} | {temp} | {wind_txt} | {cloud_txt} "
            f"| {_num(day['pv']['energy_mwh'])} | {_num(day['wind']['energy_mwh'])} "
            f"| {_g(day['wind']['zero_output_hours'])} |"
        )
    lines.append(
        f"| 合计 | {_g(totals['hours'])}h | — | — | — "
        f"| {_num(totals['pv']['energy_mwh'])} | {_num(totals['wind']['energy_mwh'])} "
        f"| {_g(totals['wind']['zero_output_hours'])} |"
    )

    lines.append("")
    lines.append("要点：")
    wind_days = list(days)
    best = max(wind_days, key=lambda d: d["wind"]["energy_mwh"])
    worst = min(wind_days, key=lambda d: d["wind"]["energy_mwh"])
    if best is worst:
        seg = f"- 风电：本时段 {best['wind']['energy_mwh']:.1f} MWh"
        if best["wind"]["zero_output_hours"]:
            seg += f"，零出力 {_g(best['wind']['zero_output_hours'])}h"
        lines.append(seg)
    else:
        seg = (
            f"- 风电：最大日 {_short_date(best['date'])}（{best['wind']['energy_mwh']:.1f} MWh），"
            f"最小日 {_short_date(worst['date'])}（{worst['wind']['energy_mwh']:.1f} MWh）"
        )
        if totals["wind"]["zero_output_hours"]:
            seg += f"，零出力合计 {_g(totals['wind']['zero_output_hours'])}h"
        lines.append(seg)

    pv_tot = totals["pv"]
    peak_day = max(days, key=lambda d: d["pv"]["peak_mw"] or 0.0)
    pv_peak_time = peak_day["pv"]["peak_time"]
    lines.append(
        f"- 光伏：合计 {pv_tot['energy_mwh']:.1f} MWh"
        f"（容量因子 {pv_tot['capacity_factor'] * 100:.1f}%），"
        f"峰值 {_num(pv_tot['peak_mw'], 2)} MW（{_hour_zh(pv_peak_time)}）"
    )

    tp_sum = totals.get("tp_sum_mm")
    if tp_sum:
        lines.append(f"- 降水：窗口合计 {tp_sum:.1f} mm")
    else:
        lines.append("- 降水：全程无有效降水")

    temps = [(row.get("t2m"), row.get("time")) for row in rows if row.get("t2m") is not None]
    if temps:
        tmin = min(temps, key=lambda pair: pair[0])
        tmax = max(temps, key=lambda pair: pair[0])
        lines.append(
            f"- 气温：最低 {tmin[0]:.1f}℃（{_hour_zh(tmin[1])}），最高 {tmax[0]:.1f}℃（{_hour_zh(tmax[1])}）"
        )
    else:
        lines.append("- 气温：数据缺失")

    by_hazard: dict[str, list[dict]] = {}
    for event in detected["events"]:
        by_hazard.setdefault(event["hazard"], []).append(event)
    parts = []
    for hazard in RISK_HAZARDS:
        group = by_hazard.get(hazard)
        if group:
            hours_sum = sum(item["hours"] for item in group)
            parts.append(f"{group[0]['name']}{len(group)}段（共{hours_sum}h）")
    lines.append("- 风险：" + ("；".join(parts) if parts else "无大风/覆冰/强降水事件"))

    lines.append("")
    lines.append("数据说明：")
    lines.append(f"- 覆盖：{coverage_note}")
    if detected["data_gaps"]:
        lines.append(f"- 提示缺口：{'；'.join(detected['data_gaps'])}")
    lines.append(
        "- 免责：理论出力为演示模型（功率曲线 / 辐照×PR×温度修正），非功率预测；"
        "参考提示，非正式气象预报，不构成生产指令"
    )

    return {
        "profile": "three_day_outlook",
        "format_version": 1,
        "markdown": "\n".join(lines) + "\n",
        "payload": {
            "t_res": t_res_key,
            "step_hours": step_hours,
            "daily": result,
            "events": detected["events"],
            "data_gaps": detected["data_gaps"],
        },
    }


def _segment_time_spans(rulebook) -> dict[str, list[tuple[str, str]]]:
    """从 rulebook 的 96 点 time_segments.point_map 纯推导各档时间范围。

    - 分辨率与时段划分只取 rulebook 数据（resolution_minutes / point_map），不硬编码时段；
    - 连续同档点合并为一段，半开区间 [start, end)：end 是段末最后一个点的结束时刻，
      满 24 小时显示 "24:00" 而非 "00:00"；
    - 不连续的多段按时间先后排列；point_map 是单日 96 点，不跨午夜。
    """
    ts = rulebook.data.get("time_segments", {}) or {}
    point_map = ts.get("point_map", []) or []
    flat: list[str] = []
    for row in point_map:
        if isinstance(row, list):
            flat.extend(str(item) for item in row)
        elif row is not None:
            flat.append(str(row))

    resolution = ts.get("resolution_minutes", 15)
    try:
        step = int(resolution)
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

    spans: dict[str, list[tuple[str, str]]] = {}
    index = 0
    while index < len(flat):
        code = flat[index]
        end = index + 1
        while end < len(flat) and flat[end] == code:
            end += 1
        spans.setdefault(code, []).append((clock(index), clock(end)))
        index = end
    return spans


def _day_ahead_trading_brief(
    series,
    window,
    location,
    *,
    hub_height=power.DEFAULT_PARAMS["hub_height"],
    cut_in=power.DEFAULT_PARAMS["cut_in"],
    rated=power.DEFAULT_PARAMS["rated"],
    cut_out=power.DEFAULT_PARAMS["cut_out"],
    capacity_mw=power.DEFAULT_PARAMS["capacity_mw"],
    curve=None,
    pr=pv.DEFAULT_PARAMS["pr"],
    tilt_gain=pv.DEFAULT_PARAMS["tilt_gain"],
    declared_quantile="p50",
    rulebook: Rulebook | None = None,
    t_res: str = "1h",
) -> dict:
    """日前交易盘前简报：把 L3 策略结果固版成字节稳定的成稿。

    render 层保持零文件 IO / 零网络 / 无墙钟：L2 Rulebook 必须由调用方加载后显式传入；
    起报时刻只取 series.time_init（缺失时用窗口起点），不读墙钟。
    """
    if rulebook is None:
        raise ValueError(
            "day_ahead_trading_brief 需要显式传入 rulebook：render 层保持零文件 IO，"
            "请由调用方加载 L2 规则后以 rulebook= 传入"
        )

    t_res_key, step_hours = _step_hours_for_t_res(t_res)
    init = getattr(series, "time_init", None) or iso(window.start)
    out = strategy.build_strategy(
        series.rows,
        rulebook,
        hub_height=hub_height,
        cut_in=cut_in,
        rated=rated,
        cut_out=cut_out,
        capacity_mw=capacity_mw,
        curve=curve,
        pr=pr,
        tilt_gain=tilt_gain,
        step_hours=step_hours,
        declared_quantile=declared_quantile,
        time_init=init,
    )
    spans = _segment_time_spans(rulebook)
    # 每个时段附上由 point_map 推导的时间范围（新 dict，不改 strategy 的产物）
    segments = [
        {**seg, "time_spans": [list(pair) for pair in spans.get(seg["segment"], [])]}
        for seg in out["segments"]
    ]
    totals = out["daily"]

    def segment_label(seg) -> str:
        ranges = seg.get("time_spans") or []
        if not ranges:
            return seg["segment_name"]
        return seg["segment_name"] + " " + "、".join(f"{start}–{end}" for start, end in ranges)

    def show(value) -> str:
        """判据值可能是数值、字符串或 null；统一成确定、可读的文本。"""
        if value is None:
            return "—"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return _g(value)
        return str(value)

    def exposure_cell(data) -> str:
        """敞口估算三档并列：顺序固定 p10 → p50 → p90，沿用 _g 数字口径。"""
        return " / ".join(
            _g(data[f"{name}_exposure_estimate_yuan"]) for name in ("p10", "p50", "p90")
        )

    lines: list[str] = []
    lines.append(f"# {location} 日前交易盘前简报")
    lines.append("")
    lines.append(
        f"起报 {_full_datetime(init)} ｜ 窗口 {_short_datetime(iso(window.start))} → {_short_datetime(iso(window.end))}"
        f"（{_g(window.hours)}h）"
    )
    lines.append(
        f"口径：{_g(capacity_mw)}MW 默认功率曲线 ｜ 光伏 GHI×PR{_g(pr)}（理论演示，非功率预测）"
        f" ｜ 申报分位 {declared_quantile}"
    )
    lines.append("")
    lines.append("| 时段(时间) | 风电 MWh | 光伏 MWh | P10 MWh | P50 MWh | P90 MWh | 申报 MWh | 免考核带 MWh | 敞口估算 元 (p10/p50/p90) |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for seg in segments:
        lines.append(
            f"| {segment_label(seg)} | {_g(seg['wind_energy_mwh'])} | {_g(seg['pv_energy_mwh'])} "
            f"| {_g(seg['p10_energy_mwh'])} | {_g(seg['p50_energy_mwh'])} | {_g(seg['p90_energy_mwh'])} "
            f"| {_g(seg['declared_energy_mwh'])} "
            f"| {_g(seg['band_lower_mwh'])}~{_g(seg['band_upper_mwh'])} "
            f"| {exposure_cell(seg)} |"
        )
    declared_sum = sum(seg["declared_energy_mwh"] for seg in segments)
    lower_sum = sum(seg["band_lower_mwh"] for seg in segments)
    upper_sum = sum(seg["band_upper_mwh"] for seg in segments)
    lines.append(
        f"| 合计 | {_g(totals['wind_energy_mwh'])} | {_g(totals['pv_energy_mwh'])} "
        f"| {_g(totals['p10_energy_mwh'])} | {_g(totals['p50_energy_mwh'])} | {_g(totals['p90_energy_mwh'])} "
        f"| {_g(declared_sum)} | {_g(lower_sum)}~{_g(upper_sum)} "
        f"| {exposure_cell(totals)} |"
    )

    lines.append("")
    lines.append("要点：")
    lines.append(
        f"- 申报参考：推荐分位 {out['recommended_quantile']}；{out['recommended_quantile_reason']}；"
        f"本次申报分位 {out['declared_quantile']}"
    )
    if segments:
        peak = max(segments, key=lambda seg: seg["k_max"])
        cap_value = next(
            (item["value"] for item in out["judgements"] if item["rule"] == "uncertainty.k_cap"), None
        )
        lines.append(
            f"- 不确定度：最大 k_max 时段 {peak['segment_name']}（{_g(peak['k_max'])}），"
            f"k 由规则条件叠加并受 k_cap={show(cap_value)} 封顶"
        )
    lines.append(
        f"- 越带估算：p10 超带 {_g(totals['p10_excess_estimate_mwh'])} MWh"
        f" / 敞口 {_g(totals['p10_exposure_estimate_yuan'])} 元；"
        f"p50 超带 {_g(totals['p50_excess_estimate_mwh'])} MWh"
        f" / 敞口 {_g(totals['p50_exposure_estimate_yuan'])} 元；"
        f"p90 超带 {_g(totals['p90_excess_estimate_mwh'])} MWh"
        f" / 敞口 {_g(totals['p90_exposure_estimate_yuan'])} 元"
    )
    lines.append(
        f"- 电量：风电 {_g(totals['wind_energy_mwh'])} MWh，光伏 {_g(totals['pv_energy_mwh'])} MWh，"
        f"P50 合计 {_g(totals['p50_energy_mwh'])} MWh"
    )

    lines.append("")
    lines.append("规则依据：")
    lines.append(f"- rulebook_version：{rulebook.rulebook_version}")
    lines.append(f"- content_hash：{rulebook.content_hash}")
    lines.append(f"- effective_date：{rulebook.effective_date}")
    lines.append("- 判据引用（rule=value ｜ 占位 ｜ 来源 ｜ 触发次数）：")
    for item in out["judgements"]:
        flag = "占位规则，待核对" if item["placeholder"] else "正式规则"
        source = str(item["source"]) or "—"
        lines.append(
            f"  - {item['rule']}={show(item['value'])} ｜ {flag} ｜ 来源：{source} "
            f"｜ 触发 {item['triggered']} 次（{item['trigger']}）"
        )
    lines.append(f"- 分位口径：{out['quantile_caveat']}")

    lines.append("")
    lines.append("数据说明：")
    coverage_note = series.coverage.describe()["note"] if series.coverage else "—"
    lines.append(f"- 覆盖：{coverage_note}")
    gaps = list(out["data_gaps"]) + list(out["rulebook_gaps"])
    if not gaps:
        lines.append("- 缺口：无")
    else:
        for gap in out["data_gaps"]:
            lines.append(f"- 数据缺口：{gap}")
        for gap in out["rulebook_gaps"]:
            lines.append(f"- 规则缺口：{gap}")
    lines.append(
        "- 免责：理论出力为演示模型（功率曲线 / 辐照×PR×温度修正），非功率预测；"
        "参考提示，非正式气象预报，不构成生产指令"
    )
    lines.append(
        "- 免责：申报参考基于占位规则，非正式申报指令，不可用于正式申报，须以交易中心正式规则为准"
    )

    return {
        "profile": "day_ahead_trading_brief",
        "format_version": 2,
        "markdown": "\n".join(lines) + "\n",
        "payload": {
            "time_spans_note": "时段范围由 rulebook point_map 推导，半开区间",
            "exposure_note": "敞口=越带电量×占位系数×参考价，三档并列 p10/p50/p90，估算非结算值",
            "t_res": t_res_key,
            "step_hours": step_hours,
            "segments": segments,
            "daily": totals,
            "judgements": out["judgements"],
            "rulebook_version": rulebook.rulebook_version,
            "content_hash": rulebook.content_hash,
            "effective_date": rulebook.effective_date,
            "declared_quantile": out["declared_quantile"],
            "recommended_quantile": out["recommended_quantile"],
            "quantile_caveat": out["quantile_caveat"],
            "data_gaps": out["data_gaps"],
            "rulebook_gaps": out["rulebook_gaps"],
        },
    }


PROFILES: dict[str, dict] = {
    "three_day_outlook": {
        "version": 1,
        "title": "三日风光展望",
        "description": "风光双算：逐日表 + 规则要点 + 固定口径与免责；period 建议「未来N天」，也可自定义时段",
        "render": _three_day_outlook,
    },
    "day_ahead_trading_brief": {
        "version": 2,
        "title": "日前交易盘前简报",
        "description": (
            "按山西时段表给出申报参考、P10/P50/P90、敞口估算与规则依据；"
            "时段列由 rulebook point_map 推导标注时间范围（半开区间）；"
            "敞口估算为三档并列（p10/p50/p90），估算非结算值；"
            "占位规则，不可用于正式申报。成稿请原样转述给用户，数字与警示不得改写删减；"
            "如需补充解读，请在成稿之外另起说明"
        ),
        "render": _day_ahead_trading_brief,
    },
}


def render_profile(series, window, location: str, profile: str = "three_day_outlook", **params) -> dict:
    """按 profile 渲染固版成稿；未知 profile 抛 ValueError（调用方转成错误响应）。"""
    entry = PROFILES.get(profile)
    if entry is None:
        names = ", ".join(f"{key}（{value['title']}）" for key, value in PROFILES.items())
        raise ValueError(f"未知 profile：{profile!r}；可用：{names}")
    return entry["render"](series, window, location, **params)
