"""日内预期差信号：本地两期起报快照的纯计算对比（零额度、非功率预测）。

消费 client.py 归档的两期 payload（含 ``run_time_init`` 与 ``rows``），
按相同长度的对齐窗口逐行比较 100m 风速、辐照、理论电量，并用确定性阈值
输出「出力上修/下修/基本持平」的规则判定。

口径红线（不可越过）：
- 这是本地两期起报对比，不是预测更新；输出固定携带 disclaimer。
- signal 只由确定性阈值规则产生，不声称任何预测精度或统计显著性。
- 缺上一期快照属于数据缺口：显性化进 data_gaps，绝不回源取数（零额度承诺）。

纯函数纪律（对齐 strategy.py）：
- 不读写文件、不发网络请求、不依赖墙钟；时间只来自行内 time 与 payload 的 run_time_init。
- 仅依赖标准库与同包确定性模块（power / pv / derive / window）。同一输入必得同一输出。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from . import power, pv
from .derive import parse_iso_datetime, wind_at_height
from .window import CST

DISCLAIMER = "非预测更新，仅为本地两期起报对比"

# 以下阈值均为占位待核对（设计文档 §3.2 只要求「确定性阈值规则」，未给数值）
UP_REVISION_RATIO = 0.05      # 占位待核对：对齐窗口理论电量相对上修超过 +5% 判为出力上修
DOWN_REVISION_RATIO = -0.05   # 占位待核对：相对下修低于 -5% 判为出力下修
EVENING_RAMP_START_MIN = 17 * 60  # 占位待核对：晚高峰观察窗口起，与 rulebook 占位值 17:00-21:00 一致
EVENING_RAMP_END_MIN = 21 * 60    # 占位待核对：晚高峰观察窗口止（不含）

_STEP_MINUTES_TO_HOURS = {15: 0.25, 60: 1.0}  # 对齐 strategy.py 的 step_hours ∈ {0.25, 1.0}


def _as_float(value: Any) -> float | None:
    """非数值/None 返回 None；不把缺失当 0，避免伪造 Δ。"""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_time(stamp: Any) -> datetime | None:
    """解析行内时间；无时区按东八区补齐，不用墙钟（对齐 strategy.py）。"""
    if not stamp:
        return None
    try:
        moment = parse_iso_datetime(str(stamp))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CST)
    return moment.astimezone(CST)


def _clean(value: float | None) -> float | None:
    """把 -0.0 归一为 0.0，保证金样本字节稳定。"""
    if value is None or value == 0.0:
        return 0.0 if value is not None else None
    return value


def _run_init_of(payload: dict | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    value = payload.get("run_time_init")
    return value if isinstance(value, str) and value else None


def _rows_of(payload: dict | None) -> list[dict]:
    """只读兼容转换：client.py 快照 / fixture 的 rows 都是 dict 列表。"""
    if not isinstance(payload, dict):
        return []
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _derive_step_hours(rows: list[dict]) -> tuple[float, list[str]]:
    """从行 time 间距推导步长：15min→0.25h，60min→1.0h（与 strategy.py 一致）。

    取相邻时刻差值的众数（并列取先出现者），避免个别乱序行误导整体步长；
    无法判定时按 1h 处理并记缺口，不抛异常。
    """
    gaps: list[str] = []
    moments = [_parse_time(row.get("time")) for row in rows]
    unresolved = sum(1 for moment in moments if moment is None)
    if unresolved:
        gaps.append(f"{unresolved} 行 time 无法解析，未参与步长推导与爬坡时刻计算")
    deltas: list[int] = []
    for earlier, later in zip(moments, moments[1:]):
        if earlier is None or later is None:
            continue
        minutes = int(round((later - earlier).total_seconds() / 60.0))
        if minutes > 0:
            deltas.append(minutes)
    if not deltas:
        return 1.0, gaps + ["行 time 间距不足以判定步长，按 1h 处理"]
    counts: dict[int, int] = {}
    for minutes in deltas:
        counts[minutes] = counts.get(minutes, 0) + 1
    mode = max(counts, key=lambda minutes: (counts[minutes], -deltas.index(minutes)))
    step = _STEP_MINUTES_TO_HOURS.get(mode)
    if step is None:
        gaps.append(f"行 time 间距众数为 {mode} 分钟（非 15/60），按 1h 处理")
        step = 1.0
    return step, gaps


def _field_delta(
    latest_rows: list[dict], previous_rows: list[dict], field: str
) -> tuple[dict[str, float | None], list[str]]:
    """同一字段的均值 Δ 与峰值 Δ（latest − previous）；缺值行剔除并记缺口。"""
    gaps: list[str] = []
    latest_values: list[float] = []
    previous_values: list[float] = []
    for rows, values, label in (
        (latest_rows, latest_values, "latest"),
        (previous_rows, previous_values, "previous"),
    ):
        for row in rows:
            value = _as_float(row.get(field))
            if value is None:
                gaps.append(f"{label} 行 {field} 缺失或非数值，未参与 Δ 计算")
            else:
                values.append(value)
    # 同一缺口文案可能重复很多行，去重保序，避免 data_gaps 爆炸
    gaps = list(dict.fromkeys(gaps))
    if not latest_values or not previous_values:
        return {"mean_delta": None, "peak_delta": None}, gaps + [
            f"{field} 两期至少一期无有效值，Δ 无法计算"
        ]
    latest_mean = sum(latest_values) / len(latest_values)
    previous_mean = sum(previous_values) / len(previous_values)
    return {
        "mean_delta": _clean(latest_mean - previous_mean),
        "peak_delta": _clean(max(latest_values) - max(previous_values)),
    }, gaps


def _theoretical_energy(rows: list[dict], capacity_mw: float, step_hours: float) -> tuple[float, float]:
    """薄封装：逐行复用 power/pv 的标幺出力（与 strategy.py 同一口径），不复制模型。"""
    wind_mwh = 0.0
    pv_mwh = 0.0
    for row in rows:
        # 先归一非数值字段，避免下游 power/pv 在脏数据上抛异常（缺失按零出力处理并记缺口）
        hub_ws = wind_at_height(_as_float(row.get("ws10m")), _as_float(row.get("ws100m")), 100.0)
        wind_pu = power.pu_from_wind(hub_ws, 3.0, 12.0, 25.0)
        pv_pu = pv.pu_from_ghi(_as_float(row.get("ssrd")), _as_float(row.get("t2m")))
        wind_mwh += wind_pu * capacity_mw * step_hours
        pv_mwh += pv_pu * capacity_mw * step_hours
    return wind_mwh, pv_mwh


def _evening_ramp_moment(rows: list[dict], capacity_mw: float) -> tuple[int | None, str | None]:
    """晚高峰爬坡时刻（占位规则，待核对）。

    规则：在 17:00–21:00（北京时，不含 21:00）内取有有效 time 的行，逐行算
    风电+光伏理论出力（MW）；相邻行间下降最陡的一步（mw_prev − mw_next 最大）
    的**结束时刻**记为爬坡时刻，用当日分钟数表示；并列取更早时刻。
    下降量代表光伏退坡带来的净负荷上爬，出力上升窗口下取最大（可能仍为负）值。
    """
    entries: list[tuple[datetime, int, float]] = []
    for row in rows:
        moment = _parse_time(row.get("time"))
        if moment is None:
            continue
        minute_of_day = moment.hour * 60 + moment.minute
        if not (EVENING_RAMP_START_MIN <= minute_of_day < EVENING_RAMP_END_MIN):
            continue
        hub_ws = wind_at_height(_as_float(row.get("ws10m")), _as_float(row.get("ws100m")), 100.0)
        wind_pu = power.pu_from_wind(hub_ws, 3.0, 12.0, 25.0)
        pv_pu = pv.pu_from_ghi(_as_float(row.get("ssrd")), _as_float(row.get("t2m")))
        entries.append((moment, minute_of_day, (wind_pu + pv_pu) * capacity_mw))
    entries.sort(key=lambda item: item[0])
    if len(entries) < 2:
        return None, "晚高峰窗口内可用行不足 2 行，爬坡时刻无法判定"
    best_drop: float | None = None
    best_minute: int | None = None
    for (_, _, mw_before), (moment_after, minute_after, mw_after) in zip(entries, entries[1:]):
        drop = mw_before - mw_after
        if best_drop is None or drop > best_drop or (drop == best_drop and minute_after < best_minute):
            best_drop, best_minute = drop, minute_after
    return best_minute, None


def compute_revision(
    latest: dict, previous: dict, capacity_mw: float = 5.0
) -> dict[str, Any]:
    """两期本地快照 → 日内预期差信号；纯函数，缺上一期时只返回缺口（零额度）。

    窗口对齐：不接收 period；两期都按**起报后的行序号**对齐（同长度窗口），
    行长不等时各取前 N 行（N=较短者），差异写入 data_gaps。
    步长：由对齐后行 time 间距推导（15min/1h），两期不一致时以 latest 为准并记缺口。
    signal：对齐窗口风光理论总电量相对变化 Δ/上期总量；>UP_REVISION_RATIO 为
    「出力上修」，<DOWN_REVISION_RATIO 为「出力下修」，其余「基本持平」；无有效
    上期总量时为 None 并记缺口。判定为确定性阈值规则，非预测精度声明。
    """
    gaps: list[str] = []
    latest_rows = _rows_of(latest)
    previous_rows = _rows_of(previous)
    latest_init = _run_init_of(latest)
    previous_init = _run_init_of(previous)

    result: dict[str, Any] = {
        "latest_run_init": latest_init,
        "previous_run_init": previous_init,
        "d_ws100m": {"mean_delta": None, "peak_delta": None},
        "d_ssrd": {"mean_delta": None, "peak_delta": None},
        "d_energy_mwh": {"wind": None, "pv": None},
        "ramp_shift_minutes": None,
        "signal": None,
        "data_gaps": gaps,
        "disclaimer": DISCLAIMER,
    }
    if not latest_rows:
        gaps.append("最新一期快照缺失或 rows 为空：未做任何 Δ 计算（零额度，不回源取数）")
    if not previous_rows:
        gaps.append("上一期快照缺失或 rows 为空：未做任何 Δ 计算（零额度，不回源取数）")
    if latest_rows and previous_rows:
        if latest_init is None:
            gaps.append("latest.run_time_init 缺失，仅按行序号对齐")
        if previous_init is None:
            gaps.append("previous.run_time_init 缺失，仅按行序号对齐")
    if not latest_rows or not previous_rows:
        return result

    if len(latest_rows) != len(previous_rows):
        gaps.append(
            f"两期行数不等（latest={len(latest_rows)}, previous={len(previous_rows)}）："
            f"按较短窗口前 {min(len(latest_rows), len(previous_rows))} 行对齐，多出行未参与对比"
        )
    aligned_n = min(len(latest_rows), len(previous_rows))
    latest_aligned = latest_rows[:aligned_n]
    previous_aligned = previous_rows[:aligned_n]

    step_latest, step_gaps = _derive_step_hours(latest_aligned)
    step_previous, prev_step_gaps = _derive_step_hours(previous_aligned)
    gaps.extend(step_gaps)
    for gap in prev_step_gaps:
        if gap not in gaps:
            gaps.append(gap.replace("行 time", "上一期行 time"))
    if step_latest != step_previous:
        gaps.append(f"两期步长不一致（latest={step_latest}h, previous={step_previous}h）：按 latest 步长计算电量 Δ")
    step = step_latest

    delta_ws, ws_gaps = _field_delta(latest_aligned, previous_aligned, "ws100m")
    delta_ssrd, ssrd_gaps = _field_delta(latest_aligned, previous_aligned, "ssrd")
    gaps.extend(ws_gaps)
    gaps.extend(ssrd_gaps)

    latest_wind, latest_pv = _theoretical_energy(latest_aligned, capacity_mw, step)
    previous_wind, previous_pv = _theoretical_energy(previous_aligned, capacity_mw, step)
    wind_delta = _clean(latest_wind - previous_wind)
    pv_delta = _clean(latest_pv - previous_pv)

    latest_ramp, latest_ramp_gap = _evening_ramp_moment(latest_aligned, capacity_mw)
    previous_ramp, previous_ramp_gap = _evening_ramp_moment(previous_aligned, capacity_mw)
    if latest_ramp_gap:
        gaps.append("latest：" + latest_ramp_gap)
    if previous_ramp_gap:
        gaps.append("previous：" + previous_ramp_gap)
    if latest_ramp is not None and previous_ramp is not None:
        result["ramp_shift_minutes"] = _clean(float(latest_ramp - previous_ramp))

    previous_total = previous_wind + previous_pv
    total_delta = wind_delta + pv_delta
    if previous_total > 0.0:
        ratio = total_delta / previous_total
        if ratio > UP_REVISION_RATIO:
            result["signal"] = "出力上修"
        elif ratio < DOWN_REVISION_RATIO:
            result["signal"] = "出力下修"
        else:
            result["signal"] = "基本持平"
    else:
        gaps.append("上一期对齐窗口风光理论总电量为 0，signal 无法按相对阈值判定")

    result["d_ws100m"] = delta_ws
    result["d_ssrd"] = delta_ssrd
    result["d_energy_mwh"] = {"wind": wind_delta, "pv": pv_delta}
    return result
