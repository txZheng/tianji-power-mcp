"""派生量计算：温湿、风切变、风力等级、降水相态、1h→15min 线性插值重采样。纯函数，便于离线测试。"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

# 蒲福风力等级上限（m/s，10 米高度标准）
BEAUFORT_UPPER = [0.2, 1.5, 3.3, 5.4, 7.9, 10.7, 13.8, 17.1, 20.7, 24.4, 28.4, 32.6]
BEAUFORT_NAMES = ["0级", "1级", "2级", "3级", "4级", "5级", "6级", "7级", "8级", "9级", "10级", "11级", "12级+"]


def dew_point(t2m: float | None, rh2m: float | None) -> float | None:
    """Magnus 公式；相对湿度按百分比输入。"""
    if t2m is None or rh2m is None:
        return None
    rh = min(max(float(rh2m), 0.1), 100.0)
    a, b = 17.62, 243.12
    gamma = math.log(rh / 100.0) + a * float(t2m) / (b + float(t2m))
    return b * gamma / (a - gamma)


def _finite(value: object) -> float | None:
    """数值且有限才返回 float；None/布尔/非数值/非有限一律 None，不静默变 0。"""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def hdd(t2m: float | None, base: float = 18.0) -> float | None:
    """供暖度日单时点增量（℃）：max(0, base - t2m)；缺测或非法输入返回 None。"""
    temp, floor = _finite(t2m), _finite(base)
    if temp is None or floor is None:
        return None
    return max(0.0, floor - temp)


def cdd(t2m: float | None, base: float = 26.0) -> float | None:
    """制冷度日单时点增量（℃）：max(0, t2m - base)；缺测或非法输入返回 None。"""
    temp, floor = _finite(t2m), _finite(base)
    if temp is None or floor is None:
        return None
    return max(0.0, temp - floor)


def apparent_temperature(
    t2m: float | None, rh2m: float | None, ws10m: float | None
) -> float | None:
    """Steadman 经验式体感温度（℃）：td=dew_point(t2m,rh2m)，
    e=6.105*exp(17.27*td/(237.7+td))（hPa，由露点反推水汽压），
    AT=t2m+0.33*e-0.70*ws10m-4.00；ws10m 单位 m/s。

    无辐射与服装修正，仅作叙事辅助，不声称人体舒适度或负荷预测；属内部占位、
    非官方规则（占位待核对）。任一输入缺测/非法/非有限返回 None。
    """
    temp, rh, ws = _finite(t2m), _finite(rh2m), _finite(ws10m)
    if temp is None or rh is None or ws is None:
        return None
    try:
        td = dew_point(temp, rh)
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    if td is None or abs(237.7 + td) < 1e-9:
        return None
    vapor_pressure = 6.105 * math.exp(17.27 * td / (237.7 + td))
    return temp + 0.33 * vapor_pressure - 0.70 * ws - 4.00


def shear_alpha(ws10m: float | None, ws100m: float | None) -> float:
    """由 10m/100m 风速反算幂律指数，异常时退回 0.143（中性层结经验值）。"""
    if ws10m and ws100m and ws10m > 0.5 and ws100m > ws10m:
        alpha = math.log(ws100m / ws10m) / math.log(10.0)
        return min(max(alpha, 0.05), 0.40)
    return 0.143


def wind_at_height(ws10m: float | None, ws100m: float | None, height_m: float) -> float | None:
    """把风速外推到指定高度。100m 直接用 ws100m，避免重复换算。"""
    if ws100m is None and ws10m is None:
        return None
    if height_m <= 10 and ws10m is not None:
        return float(ws10m)
    if ws100m is None:
        if ws10m is None:
            return None
        return float(ws10m) * (height_m / 10.0) ** 0.143
    if abs(height_m - 100.0) < 1e-6:
        return float(ws100m)
    alpha = shear_alpha(ws10m, ws100m)
    return float(ws100m) * (height_m / 100.0) ** alpha


def beaufort_level(ws: float | None) -> int:
    if ws is None:
        return 0
    for level, upper in enumerate(BEAUFORT_UPPER, start=0):
        if ws <= upper:
            return level
    return 12


def beaufort_name(ws: float | None) -> str:
    return BEAUFORT_NAMES[beaufort_level(ws)]


def apparent_daytime(ssrd: float | None) -> bool:
    """用短波辐射判断白天：>50 W/㎡ 视为有日照。比算太阳高度角更省事且不引入时区误差。"""
    return ssrd is not None and float(ssrd) > 50.0


def snow_fraction(pres: float | None, tp: float | None) -> float | None:
    """降雪占总降水的比例，用于相态判定；缺任一或总量近零时返回 None。"""
    if pres is None or tp is None or float(tp) <= 1e-6:
        return None
    return min(max(float(pres) / float(tp), 0.0), 1.0)


def enrich(row: dict) -> dict:
    """在一行原始数据上补齐派生量，不修改入参。"""
    out = dict(row)
    out["dpt2m"] = dew_point(row.get("t2m"), row.get("rh2m"))
    out["hub_ws100"] = wind_at_height(row.get("ws10m"), row.get("ws100m"), 100.0)
    out["force"] = beaufort_level(row.get("ws10m"))
    out["daytime"] = apparent_daytime(row.get("ssrd"))
    out["snow_frac"] = snow_fraction(row.get("pres"), row.get("tp"))
    return out


# 15min 回退标注（供 0.8.0 工具层复用，避免各处硬编码文案漂移）
RESAMPLE_SOURCE = "resampled_from_1h"
RESAMPLE_METHOD = "linear"
RESAMPLE_DATA_GAP = (
    "上游未授权 15min，由 1h 线性插值重采样（各分辨率独立计算，允许细微差别，"
    "不得当作原生 15min 数据）"
)

# 风向是环形量（0° 与 360° 同向），线性插值会把 350°→10° 插成 180°，无物理意义，
# 故与阶跃保持同口径处理。将来新增方位/角度类字段按同一口径加入本集合。
_CIRCULAR_FIELDS = frozenset({"wd10m", "wd100m"})
_RESAMPLE_METHODS = ("linear", "step_hold")


def parse_iso_datetime(text: str) -> datetime:
    """解析 ISO 时间文本，兼容 Python 3.10。

    3.10 的 ``datetime.fromisoformat`` 不接受 ``Z`` 后缀（3.11+ 才放宽）；
    先把 UTC 的 ``Z`` 归一化为 ``+00:00`` 再解析，调用方原有的文本形状不受影响。
    """
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    return datetime.fromisoformat(normalized)


def _time_style(time_text: str) -> str:
    """按输入 time 的文本形状选择 isoformat 的 timespec，保证回写格式同构。"""
    clock = time_text.split("T", 1)[-1].split("+", 1)[0].split("-", 1)[0]
    if "." in clock:
        return "microseconds"
    if clock.count(":") >= 2:
        return "seconds"
    return "minutes"


def resample_1h_to_15min(rows: list[dict], method: str = "linear") -> list[dict]:
    """1h 行 → 15min 行（:00/:15/:30/:45），默认线性插值。

    ``method="linear"``：连续数值字段在相邻两小时之间按 0 / 0.25 / 0.5 / 0.75
    插值，整点精确等于原生小时值；风向等环形字段（``_CIRCULAR_FIELDS``）不插值、
    保持阶跃；末行无后继时保持该小时值；非数值字段原样保持。

    ``method="step_hold"``：整行复制（0.7.0 旧口径），保留作向后兼容与守恒测试
    参照，纯函数行为不变。

    2026-12-05 用户拍板覆盖 0.7.0 决议：每种时间分辨率各自独立计算功率/电量，
    不要求跨分辨率守恒，细微差别可接受；插值重建不得当作原生 15min 数据、
    不声称精度。纯函数：不读文件、不打日志、不依赖墙钟；时间按输入格式回写，
    不改时区。行缺 time 或 time 非法时 fail-fast，并带上行索引。
    """
    if method not in _RESAMPLE_METHODS:
        raise ValueError(
            "仅支持 method='linear'（默认，线性插值）或 'step_hold'（阶跃保持）；"
            f"收到 {method!r}"
        )
    if not rows:
        return []

    parsed: list[tuple[str, datetime, str]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or "time" not in row:
            raise ValueError(f"第 {index} 行缺少 time 字段，无法重采样")
        raw = row["time"]
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"第 {index} 行 time 非法: {raw!r}")
        try:
            start = parse_iso_datetime(raw)
        except ValueError as exc:
            raise ValueError(f"第 {index} 行 time 无法解析: {raw!r}") from exc
        parsed.append((raw, start, _time_style(raw)))

    out: list[dict] = []
    for index, row in enumerate(rows):
        raw, start, timespec = parsed[index]
        following = rows[index + 1] if method == "linear" and index + 1 < len(rows) else None
        for k in range(4):
            sub = dict(row)
            if following is not None:
                frac = k / 4
                for name, value in row.items():
                    if name == "time" or name in _CIRCULAR_FIELDS:
                        continue
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        continue
                    end = following.get(name)
                    if isinstance(end, bool) or not isinstance(end, (int, float)):
                        continue
                    sub[name] = value + (end - value) * frac
            formatted = (start + timedelta(minutes=15 * k)).isoformat(timespec=timespec)
            if raw.endswith("Z") and formatted.endswith("+00:00"):
                formatted = formatted[:-6] + "Z"
            sub["time"] = formatted
            out.append(sub)
    return out
