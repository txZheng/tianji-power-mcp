"""派生量计算：温湿、风切变、风力等级、降水相态、1h→15min 阶跃保持重采样。纯函数，便于离线测试。"""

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
RESAMPLE_METHOD = "step_hold"
RESAMPLE_DATA_GAP = "上游未授权 15min，由 1h 阶跃保持重采样"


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


def resample_1h_to_15min(rows: list[dict], method: str = "step_hold") -> list[dict]:
    """1h 行 → 15min 行，阶跃保持（:00/:15/:30/:45，字段值原样保持）。

    只支持 ``step_hold``：线性插值不守恒——日出/日落边界会多算亮行，
    风速立方映射后风电/光伏电量会超阈——故绝不用于电量累计。
    纯函数：不读文件、不打日志、不依赖墙钟；时间按输入格式回写，不改时区。
    行缺 time 或 time 非法时 fail-fast，并带上行索引。
    """
    if method != "step_hold":
        raise ValueError(
            "仅支持 method='step_hold'（阶跃保持）；"
            "线性插值不守恒（电量累计红线），本函数不实现线性插值"
        )
    if not rows:
        return []

    out: list[dict] = []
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
        timespec = _time_style(raw)
        for k in range(4):
            sub = dict(row)
            formatted = (start + timedelta(minutes=15 * k)).isoformat(timespec=timespec)
            if raw.endswith("Z") and formatted.endswith("+00:00"):
                formatted = formatted[:-6] + "Z"
            sub["time"] = formatted
            out.append(sub)
    return out
