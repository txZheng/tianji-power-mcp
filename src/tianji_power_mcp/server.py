"""MCP 服务入口：天机气象 · 电力提示。

点位级电力气象提示、要素取数与风电/光伏理论出力演示，并面向山西电力现货
提供盘前决策支持（规则占位版）。理论出力为演示模型，非功率预测，不声称预测精度；
占位规则不可用于正式申报。所有工具都只做"基于天气数据的提示"。
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from . import __version__, daily, derive, elements, hints, history, power, pv, render, revision, rulebook, trading
from .client import (
    ResolutionDenied,
    TianjiClient,
    TianjiError,
    _parse_run_init,
    _snapshot_group,
    normalize_t_res,
    parse_location,
)
from .config import load_settings
from .window import Window, parse_period, rolling_window

SOURCE = "数据来源：中科天机气象 API"
DISCLAIMER = "参考提示，非正式气象预报；不构成生产指令"

# 规则工具的可注入点：默认只读仓库内 rules/shanxi/rulebook.json；离线测试注入 fixture。
RULEBOOK_PATH: str | None = None
RULEBOOK_TODAY: str | None = None
ZERO_QUOTA_API = {"calls_used": 0, "calls_total": 0, "cache_hit": False, "mode": "local_rulebook"}
SNAPSHOT_API = {"calls_used": 0, "calls_total": 0, "cache_hit": True, "mode": "local_snapshot"}
_PLACEHOLDER_GAP = "规则为占位，待核对"
_PROVISIONAL_GAP = (
    "规则为 provisional（A 类按 V16.0 官方文本，其余 internal/experience 占位；"
    "142号未复核），不可用于正式申报"
)
_PLACEHOLDER_DISCLAIMER = (
    "占位规则，不可用于正式申报；理论出力为演示模型，非功率预测，不声称预测精度"
)

INSTRUCTIONS = (
    "面向电力行业的天气提示工具，提供大风、覆冰、低温、高温、强降水、云遮挡等提示，"
    "以及基于默认功率曲线的理论出力演示。坐标格式为 '经度,纬度'，经度在前。"
    "所有结果都带触发条件与证据，请把 data_gaps 一并转述，不要省略。"
)

server = MCPServer(
    name="tianji-power",
    title="天机气象 · 电力提示",
    description="基于天机气象数据的电力行业天气提示（大风/覆冰/低温/高温/强降水/云遮挡）",
    instructions=INSTRUCTIONS,
    version=__version__,
)

_clients: dict[str, TianjiClient] = {}

DEFAULT_FIELDS: dict[str, list[str]] = {
    "wind": ["t2m", "rh2m", "ws10m", "ws100m", "wd100m", "tp", "pres", "cldt", "cldl"],
    "pv": ["t2m", "rh2m", "ssrd", "cldt", "cldh", "cldl", "tp", "pres", "ws10m"],
    "grid": ["t2m", "rh2m", "ws10m", "wd100m", "tp", "pres", "cldt", "cldl", "psz"],
    "general": ["t2m", "rh2m", "ws10m", "ws100m", "tp", "pres", "cldt", "cldl", "psz"],
}


def _client() -> TianjiClient:
    """按订阅 ID 复用客户端，缓存与调用计数因此可以跨工具调用生效。"""
    settings = load_settings()
    key = settings.subscription_id
    if key not in _clients:
        _clients[key] = TianjiClient(settings)
    return _clients[key]


def _window_for(period: str, hours: int) -> Window:
    """把 period（人话时段）或 hours（从现在起算）解析成绝对窗口。"""
    if period:
        try:
            window = parse_period(period)
        except ValueError as exc:
            raise TianjiError(str(exc)) from exc
        if window is None:
            raise TianjiError(
                f"无法识别的时段：{period!r}。可用写法：未来24小时 / 未来7天 / 今天 / 明天下午 / "
                "2026-12-01 / 2026-12-01~2026-12-03"
            )
        return window
    return rolling_window(hours)


def _require_rows(series, window: Window) -> dict | None:
    """窗口里一行数据都没有时，别让下游把「空」误读成「没有事件」。"""
    if series.rows:
        return None
    described = window.describe()
    gap = series.coverage.describe()["note"] if series.coverage else ""
    return _error(
        TianjiError(f"窗口 {described['from']} ~ {described['to']} 内没有可取到的数据。{gap}".strip())
    )


def _envelope(
    payload: dict,
    series,
    extra: dict[str, Any] | None = None,
    *,
    api: dict[str, Any] | None = None,
) -> dict:
    """成功响应统一封装；api 可显式传入（本地零额度工具不触发凭据加载与取数）。"""
    body = {
        "ok": True,
        "source": SOURCE,
        "disclaimer": DISCLAIMER,
        "api": api if api is not None else series.meta(_client()),
    }
    if extra:
        body.update(extra)
    body["data"] = payload
    return body


def _error(exc: Exception) -> dict:
    return {
        "ok": False,
        "error": str(exc),
        "error_type": type(exc).__name__,
        "source": SOURCE,
        "hint": "额度有限，确认坐标与时段后重试；要素未授权请先调用 get_capability 查看可用清单。",
    }


# ---------- 15min 工具层回退（HANDOFF §21 决议） ----------


def _known_t_res_allowed(client: Any) -> list[str] | None:
    """读本地能力申报（零请求）；无 capability 接口或字段时返回 None 表示未知。"""
    probe = getattr(client, "capability", None)
    if not callable(probe):
        return None
    try:
        body = probe()
    except Exception:  # 能力探测失败按未知处理，仍走 20010 运行时回退
        return None
    if not isinstance(body, dict):
        return None
    limits = body.get("limits")
    if not isinstance(limits, dict):
        return None
    allowed = limits.get("t_res_allowed")
    if not isinstance(allowed, (list, tuple)):
        return None
    return [str(item) for item in allowed]


# 回退 reason 复用 derive 的标注口径，避免与 data_gap 措辞再次漂移
_RESAMPLE_REASON_TAIL = derive.RESAMPLE_DATA_GAP.replace("上游未授权 15min，由 1h ", "已本地")


def _resample_series(series: Any, *, reason: str):
    """1h → 15min 本地重采样（默认线性插值，step_hold 可选）；返回替换 rows 的副本与显性标注。"""
    rows = derive.resample_1h_to_15min(series.rows, method=derive.RESAMPLE_METHOD)
    resampled = copy.copy(series)
    resampled.rows = rows
    note = {
        "source": derive.RESAMPLE_SOURCE,
        "interpolation": derive.RESAMPLE_METHOD,
        "method": derive.RESAMPLE_METHOD,
        "from_t_res": "1h",
        "to_t_res": "15min",
        "reason": reason,
        "data_gap": derive.RESAMPLE_DATA_GAP,
    }
    return resampled, note


def _series_for_resolution(client: Any, location: str, window: Window, t_res: str):
    """按 t_res 取数；15min 未授权时本地 fail-fast 回退到 1h 重采样。

    返回 ``(series, note)``：note=None 表示原生分辨率；非 None 时携带 source /
    interpolation / data_gap 标注。下游必须把 series.rows（已重采样）与
    t_res='15min' 一起传入，否则按 0.25h 累计会把 1h 行少算 4 倍电量。
    """
    want = str(t_res or "1h").strip().lower()
    if want not in ("1h", "15min"):
        raise TianjiError(f"t_res 只能是 1h 或 15min，收到 {t_res!r}")
    allowed = _known_t_res_allowed(client)
    if want == "1h" or (allowed is not None and "15min" in allowed):
        return client.series_for_window(location, window, want), None
    if allowed is not None:
        # 已知未授权：不发注定被 20010 拒绝的请求
        series = client.series_for_window(location, window, "1h")
        return _resample_series(
            series,
            reason=f"能力申报 t_res_allowed 不含 15min，{_RESAMPLE_REASON_TAIL}（未发 15min 请求）",
        )
    # 能力未知：尝试 15min，遇 20010 再回退
    try:
        return client.series_for_window(location, window, want), None
    except (ResolutionDenied,) as exc:
        series = client.series_for_window(location, window, "1h")
        return _resample_series(series, reason=f"15min 请求被拒（{exc}），{_RESAMPLE_REASON_TAIL}")
    except TianjiError as exc:
        if "20010" not in str(exc):
            raise
        series = client.series_for_window(location, window, "1h")
        return _resample_series(series, reason=f"15min 请求被拒（{exc}），{_RESAMPLE_REASON_TAIL}")


def _resample_gaps(note: dict | None, result: dict) -> dict | None:
    """回退标注写进 payload：source/interpolation 同级 + RESAMPLE_DATA_GAP 进 data_gaps。"""
    if note is None:
        return None
    payload = dict(note)
    gaps = list(result.get("data_gaps") or [])
    if derive.RESAMPLE_DATA_GAP not in gaps:
        gaps.append(derive.RESAMPLE_DATA_GAP)
    result["data_gaps"] = gaps
    result["resample"] = payload
    return payload


# ---------- forecast_revision 的本地快照发现（零额度，只读） ----------


def _snapshot_pair(client: Any, location: str, t_res: str, hours: int):
    """从快照目录推断最近两期；返回 (latest, previous, gaps)。不联网、不改文件。"""
    lon, lat = parse_location(location)
    group = _snapshot_group((f"{lon:.4f},{lat:.4f}", t_res))
    directory = Path(client.snapshot_dir) / group
    candidates: list[tuple[float, str]] = []
    if directory.is_dir():
        for path in directory.glob("*.json"):
            moment = _parse_run_init(path.stem)
            rank = moment.timestamp() if moment is not None else float("-inf")
            candidates.append((rank, path.stem))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    payloads: list[dict] = []
    for _, run_init in candidates:
        payload = client.load_snapshot(location, t_res, run_init)
        if isinstance(payload, dict) and isinstance(payload.get("rows"), list) and payload["rows"]:
            payloads.append(payload)
            if len(payloads) >= 2:
                break
    gaps: list[str] = []
    if not payloads:
        gaps.append("本地快照目录无可用快照（零额度，不回源取数）")
    elif len(payloads) == 1:
        gaps.append("只有一期本地快照，缺上一期（首次运行必然缺上一期；零额度，不回源取数）")

    limit = max(1, int(hours)) * (4 if t_res == "15min" else 1)
    cropped: list[dict] = []
    for payload in payloads:
        rows = payload["rows"]
        if len(rows) > limit:
            payload = dict(payload)
            payload["rows"] = rows[:limit]
        cropped.append(payload)
    latest = cropped[0] if cropped else None
    previous = cropped[1] if len(cropped) >= 2 else None
    return latest, previous, gaps


def _history_grid(start_date: str, end_date: str, init_hours: list[int]):
    """日期区间 → history 层的 baseTime 锚点 + 自然日跨度（含首尾）。"""
    def parse(value: str):
        text = str(value or "").strip()
        for pattern in ("%Y-%m-%d", "%Y%m%d"):
            try:
                return datetime.strptime(text, pattern).date()
            except ValueError:
                continue
        raise TianjiError(f"日期须为 YYYY-MM-DD 或 YYYYMMDD，收到 {value!r}")

    start, end = parse(start_date), parse(end_date)
    if end < start:
        raise TianjiError(f"end_date 不得早于 start_date：{start_date!r} > {end_date!r}")
    base_time = f"{start.strftime('%Y%m%d')}{int(init_hours[0]):02d}"
    return base_time, (end - start).days + 1


@server.tool(description="查看已授权要素、已知不可用要素、调用预算与端点。开工前先调用它，避免浪费额度。")
def get_capability() -> dict:
    client = _client()
    body = client.capability()
    body.update(
        {
            "source": SOURCE,
            "disclaimer": DISCLAIMER,
            "scenarios": {name: sorted(hazards) for name, hazards in hints.SCENARIO_HAZARDS.items()},
            "thresholds": hints.THRESHOLDS,
            "power_defaults": power.DEFAULT_PARAMS,
        }
    )
    return body


def _collect_source_notes(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """把散落在各字段的 <field>__source_notes 收成「字段路径 → source 标注」。"""
    suffix = rulebook.NOTES_SUFFIX
    notes: dict[str, Any] = {}
    for key, value in data.items():
        if key.endswith(suffix):
            notes[prefix + key[: -len(suffix)]] = value
        elif isinstance(value, dict):
            notes.update(_collect_source_notes(value, f"{prefix}{key}."))
    if not prefix and "source_notes" in data:
        notes["(root)"] = data["source_notes"]
    return notes


def _yaml_available() -> bool:
    """运行环境是否可导入 PyYAML；不写入运行时依赖。"""
    try:
        import yaml  # noqa: F401
    except ImportError:
        return False
    return True


def _compare_path(value: str) -> Path:
    """compare_with 接受绝对路径或仓库相对路径；只读本地文件。"""
    target = Path(value)
    return target if target.is_absolute() else rulebook.REPO_ROOT / target


def _load_compare_rulebook(target: Path, today: str | None) -> rulebook.Rulebook:
    """本地旧规则：JSON 直接加载；YAML 仅在 PyYAML 可用时经构建期转换逻辑读取。"""
    if not target.is_file():
        raise rulebook.RulebookError(f"compare_with 规则文件不存在：{target}")
    if target.suffix.lower() in (".yaml", ".yml"):
        if not _yaml_available():
            raise rulebook.RulebookError(
                "compare_with 指向 YAML，但运行环境没有 PyYAML；"
                "请先运行 scripts/rulebook_to_json.py 生成 JSON 后传 JSON 路径"
            )
        import importlib.util
        import tempfile

        script = rulebook.REPO_ROOT / "scripts" / "rulebook_to_json.py"
        spec = importlib.util.spec_from_file_location("_rulebook_to_json", script)
        if spec is None or spec.loader is None:
            raise rulebook.RulebookError(f"构建期转换脚本不可用：{script}")
        converter = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(converter)
            rendered = converter.convert(target)
        except (SystemExit, OSError, ValueError) as exc:
            raise rulebook.RulebookError(f"YAML 转换失败：{exc}") from exc
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rulebook.json"
            path.write_text(rendered, encoding="utf-8")
            return rulebook.load("shanxi", path=path, today=today)
    return rulebook.load("shanxi", path=target, today=today)


@server.tool(
    description=(
        "查看当前生效的规则版本、96 点时段表、申报与考核参数及 source 标注。"
        "compare_with 可传本地旧规则 JSON 文件路径，零额度返回规则差异摘要；"
        "占位规则，不可用于正式申报。零额度。"
    )
)
def get_rulebook(market: str = "shanxi", compare_with: str = "") -> dict:
    """只读本地 rulebook.json：零额度、不创建客户端、不发任何请求。

    compare_with 为本地旧规则文件路径（JSON 直接读；YAML 依赖构建期转换逻辑），
    给定时在成功响应中额外返回 rulebook_compare；留空时默认输出与金样本完全一致。
    """
    try:
        rb = rulebook.load(market, path=RULEBOOK_PATH, today=RULEBOOK_TODAY)
    except (rulebook.RulebookError, OSError, TypeError, ValueError) as exc:
        result = _error(exc)
        result.update(
            {
                "source": "本地规则文件（占位待核对）",
                "hint": "零额度只读本地规则文件；确认 market 与规则文件字段后重试。",
                "market": market,
                "supported_markets": list(rulebook.SUPPORTED_MARKETS),
                "load_errors": [str(exc)],
                "rulebook_gaps": [_PLACEHOLDER_GAP, "规则加载失败"],
            }
        )
        return result

    data = rb.data
    gaps = []
    if data.get("status") == "placeholder":
        gaps.append(_PLACEHOLDER_GAP)
    elif data.get("status") != "official":
        gaps.append(_PROVISIONAL_GAP)
    gaps.extend(rb.rulebook_gaps)
    extra: dict[str, Any] = {
        "source": data.get("source") or SOURCE,
        "disclaimer": data.get("disclaimer") or _PLACEHOLDER_DISCLAIMER,
        "rulebook_version": rb.rulebook_version,
        "content_hash": rb.content_hash,
        "effective_date": rb.effective_date,
        "status": data.get("status"),
        "time_segments": data.get("time_segments", {}),
        "declaration": data.get("declaration", {}),
        "deviation": data.get("deviation", {}),
        "station": data.get("station", {}),
        "uncertainty": data.get("uncertainty", {}),
        "source_notes": _collect_source_notes(data),
        "rulebook_gaps": gaps,
        "load_errors": [],
    }
    if compare_with:
        try:
            old_rb = _load_compare_rulebook(_compare_path(compare_with), RULEBOOK_TODAY)
        except (rulebook.RulebookError, OSError, ValueError) as exc:
            result = _error(exc)
            result.update(
                {
                    "source": "本地规则文件（占位待核对）",
                    "hint": (
                        "compare_with 仅接受本地旧规则文件：JSON 可直接读取；"
                        "YAML 需先运行 scripts/rulebook_to_json.py 生成 JSON。"
                        "零额度，不发任何请求。"
                    ),
                    "market": market,
                    "supported_markets": list(rulebook.SUPPORTED_MARKETS),
                    "load_errors": [str(exc)],
                    "rulebook_gaps": [_PLACEHOLDER_GAP, "规则对比失败"],
                }
            )
            return result
        changes = rulebook.diff(old_rb, rb)
        extra["rulebook_compare"] = {
            "old": {
                "version": old_rb.rulebook_version,
                "hash": old_rb.content_hash,
                "status": str(old_rb.data.get("status") or ""),
                "path": str(old_rb.source_path),
            },
            "new": {
                "version": rb.rulebook_version,
                "hash": rb.content_hash,
                "status": str(data.get("status") or ""),
            },
            "diff": changes,
            "summary": {
                "changes": len(changes),
                "placeholder_changed": sum(1 for item in changes if item["placeholder_changed"]),
            },
        }
    return _envelope(
        rb.to_dict(),
        None,
        api=dict(ZERO_QUOTA_API),
        extra=extra,
    )


@server.tool(
    description=(
        "指定点位的电力气象提示：大风/覆冰/低温/高温/强降水/云遮挡，按事件合并并给出触发条件。"
        "period 支持人话时段（未来24小时 / 今天 / 明天下午 / 2026-12-01~2026-12-03），"
        "留空则从现在起 hours 小时；scenario 可选 wind（风电）/pv（光伏）/grid（电网）/general。"
    )
)
def power_weather_hint(
    location: str,
    period: str = "",
    hours: int = 24,
    scenario: str = "general",
    cut_out: float = 25.0,
) -> dict:
    scenario = scenario if scenario in DEFAULT_FIELDS else "general"
    try:
        window = _window_for(period, hours)
        series = _client().series_for_window(location, window).project(DEFAULT_FIELDS[scenario])
    except TianjiError as exc:
        return _error(exc)
    empty = _require_rows(series, window)
    if empty:
        return empty
    result = hints.detect(series.rows, scenario=scenario, cut_out=cut_out)
    result["window"] = {
        "location": location,
        **window.describe(),
        "first": series.rows[0]["time"] if series.rows else None,
        "last": series.rows[-1]["time"] if series.rows else None,
    }
    return _envelope(result, series)


@server.tool(
    description=(
        "风电/光伏关心的关键要素逐时快照（含轮毂风速、露点、风力等级等派生量）。"
        "period 支持人话时段，留空则从现在起 hours 小时。"
        "默认 t_res=1h；请求 15min 且订阅未授权时本地线性重采样（step_hold 仍可选）并显式标注。"
    )
)
def wind_solar_snapshot(location: str, period: str = "", hours: int = 24, t_res: str = "1h") -> dict:
    fields = ["t2m", "rh2m", "ssrd", "ws10m", "ws100m", "wd100m", "cldt", "tp"]
    note = None
    try:
        window = _window_for(period, hours)
        series, note = _series_for_resolution(_client(), location, window, t_res)
        series = series.project(fields)
    except TianjiError as exc:
        return _error(exc)
    empty = _require_rows(series, window)
    if empty:
        return empty
    rows = []
    for row in series.rows:
        rich = derive.enrich(row)
        rows.append(
            {
                "time": rich.get("time"),
                "t2m": rich.get("t2m"),
                "rh2m": rich.get("rh2m"),
                "dpt2m": round(rich["dpt2m"], 2) if rich.get("dpt2m") is not None else None,
                "ssrd": rich.get("ssrd"),
                "ws10m": rich.get("ws10m"),
                "ws100m": rich.get("ws100m"),
                "wd100m": rich.get("wd100m"),
                "force": f"{rich['force']}级",
                "cldt": rich.get("cldt"),
                "tp": rich.get("tp"),
            }
        )
    result: dict[str, Any] = {"rows": rows}
    if note:
        _resample_gaps(note, result)
    return _envelope(result, series)


@server.tool(
    description=(
        "理论出力演示（非功率预测）。period 支持人话时段，留空则从现在起 hours 小时。"
        "kind=wind 按功率曲线把风速映射为出力，"
        "切入/额定/切出、轮毂高度、容量、自定义 curve 均可指定；"
        "kind=pv 按辐照度×性能比×温度修正算光伏出力，pr/tilt_gain 可指定。"
        "t_res=15min 时按 15 分钟分辨率取数，能量按每行 0.25 小时累计（默认 1h）。"
        "请求 15min 且订阅未授权时本地线性重采样（step_hold 仍可选）并显式标注。"
    )
)
def theoretical_power(
    location: str,
    period: str = "",
    hours: int = 24,
    kind: str = "wind",
    hub_height: float = 100.0,
    cut_in: float = 3.0,
    rated: float = 12.0,
    cut_out: float = 25.0,
    capacity_mw: float = 5.0,
    curve: list[list[float]] | None = None,
    pr: float = 0.82,
    tilt_gain: float = 1.0,
    t_res: str = "1h",
) -> dict:
    kind = (kind or "wind").strip().lower()
    if kind not in ("wind", "pv"):
        return _error(ValueError(f"kind 只能是 wind 或 pv，收到 {kind!r}"))
    step_hours = 0.25 if str(t_res).strip().lower() == "15min" else 1.0
    note = None
    try:
        if kind == "wind":
            power.check_params(cut_in, rated, cut_out, hub_height, capacity_mw, step_hours=step_hours)
            window = _window_for(period, hours)
            series, note = _series_for_resolution(_client(), location, window, t_res)
            series = series.project(["ws10m", "ws100m", "t2m"])
            result = power.simulate(
                series.rows,
                hub_height=hub_height,
                cut_in=cut_in,
                rated=rated,
                cut_out=cut_out,
                capacity_mw=capacity_mw,
                curve=curve,
                step_hours=step_hours,
            )
        else:
            pv.check_params(capacity_mw, pr, -0.004, tilt_gain, step_hours=step_hours)
            window = _window_for(period, hours)
            series, note = _series_for_resolution(_client(), location, window, t_res)
            series = series.project(["ssrd", "t2m"])
            result = pv.simulate(
                series.rows,
                capacity_mw=capacity_mw,
                pr=pr,
                tilt_gain=tilt_gain,
                step_hours=step_hours,
            )
    except (ValueError, TianjiError) as exc:
        return _error(exc)
    empty = _require_rows(series, window)
    if empty:
        return empty
    if note:
        _resample_gaps(note, result)
    return _envelope(result, series)


@server.tool(
    description=(
        "逐日汇总：把窗口按自然日聚合成日表（温度/湿度/风速/辐照/云量/降水），"
        "首/末日不足整天时 span 会标注实际时段；降水是小时率，日量按逐时求和。"
        "kind=general 仅气象；kind=wind / pv / both 附加逐日理论电量、容量因子与零出力小时"
        "（演示模型，非功率预测，参数口径同 theoretical_power）。"
        "period 支持人话时段（未来3天 / 明天 / 2026-12-01~2026-12-03），留空则从现在起 hours 小时。"
        "复用同一份缓存，同坐标的后续提问不额外消耗额度。"
        "默认 t_res=1h；请求 15min 且订阅未授权时本地线性重采样（step_hold 仍可选）并显式标注。"
    )
)
def daily_summary(
    location: str,
    period: str = "",
    hours: int = 24,
    kind: str = "general",
    hub_height: float = 100.0,
    cut_in: float = 3.0,
    rated: float = 12.0,
    cut_out: float = 25.0,
    capacity_mw: float = 5.0,
    curve: list[list[float]] | None = None,
    pr: float = 0.82,
    tilt_gain: float = 1.0,
    t_res: str = "1h",
) -> dict:
    kind = (kind or "general").strip().lower()
    if kind not in ("general", "wind", "pv", "both"):
        return _error(ValueError(f"kind 只能是 general / wind / pv / both，收到 {kind!r}"))
    want_wind = kind in ("wind", "both")
    want_pv = kind in ("pv", "both")
    note = None
    try:
        if want_wind:
            power.check_params(cut_in, rated, cut_out, hub_height, capacity_mw)
        if want_pv:
            pv.check_params(capacity_mw, pr, -0.004, tilt_gain)
        window = _window_for(period, hours)
        fields = ["t2m", "rh2m", "ws10m", "ws100m", "cldt", "tp", "pres", "ssrd"]
        series, note = _series_for_resolution(_client(), location, window, t_res)
        series = series.project(fields)
    except (ValueError, TianjiError) as exc:
        return _error(exc)
    empty = _require_rows(series, window)
    if empty:
        return empty
    step_hours = 0.25 if str(t_res).strip().lower() == "15min" else 1.0
    result = daily.daily_summary(
        series.rows,
        kind=kind,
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
    result["window"] = {
        "location": location,
        **window.describe(),
        "first": series.rows[0]["time"] if series.rows else None,
        "last": series.rows[-1]["time"] if series.rows else None,
    }
    if note:
        _resample_gaps(note, result)
    return _envelope(result, series)


@server.tool(
    description=(
        "固版输出：按 profile 把分析固化成字节稳定的成稿（markdown），要点由规则从数据计算，"
        "口径、警示与免责的位置固定。当前 profile：three_day_outlook（三日风光展望："
        "逐日表 + 规则要点 + 数据说明，风光双算，功率参数可指定）；"
        "day_ahead_trading_brief（日前交易盘前简报：按山西时段表给出申报参考、P10/P50/P90、"
        "敞口估算与规则依据；占位规则，不可用于正式申报）。"
        "period 支持人话时段（默认「未来3天」）。**成稿请原样转述给用户，数字与警示不得改写删减**；"
        "如需补充解读，请在成稿之外另起说明。新 profile 的成稿同样请原样转述给用户，数字与警示不得改写删减。"
        "复用缓存，同坐标不额外消耗额度。"
    )
)
def render_report(
    location: str,
    period: str = "未来3天",
    profile: str = "three_day_outlook",
    hub_height: float = 100.0,
    cut_in: float = 3.0,
    rated: float = 12.0,
    cut_out: float = 25.0,
    capacity_mw: float = 5.0,
    curve: list[list[float]] | None = None,
    pr: float = 0.82,
    tilt_gain: float = 1.0,
    t_res: str = "1h",
    rulebook_version: str = "",
) -> dict:
    profile = (profile or "").strip() or "three_day_outlook"
    if profile not in render.PROFILES:
        names = ", ".join(f"{key}（{value['title']}）" for key, value in render.PROFILES.items())
        return _error(ValueError(f"未知 profile：{profile!r}；可用：{names}"))
    rb = None
    if profile == "day_ahead_trading_brief":
        # 只有新 profile 需要规则；three_day_outlook 路径不加载，保持零开销。
        try:
            rb = rulebook.load("shanxi", path=RULEBOOK_PATH, today=RULEBOOK_TODAY)
        except (rulebook.RulebookError, OSError, TypeError, ValueError) as exc:
            return _error(exc)
        wanted = (rulebook_version or "").strip()
        if wanted and wanted != rb.rulebook_version:
            return _error(
                TianjiError(
                    f"当前无历史版本快照：请求的 rulebook_version={wanted!r}，"
                    f"当前生效版本为 {rb.rulebook_version!r}（content_hash={rb.content_hash}）；"
                    "历史版本快照能力排期 0.8.0，移除 rulebook_version 即可按当前生效版本出稿"
                )
            )
    try:
        power.check_params(cut_in, rated, cut_out, hub_height, capacity_mw)
        pv.check_params(capacity_mw, pr, -0.004, tilt_gain)
        window = _window_for(period, 72)
        # 15min 未授权时取 1h 本地重采样；series.rows 已是 15min，下面仍传 t_res='15min'，
        # 否则 profile 按 0.25h 累计原始 1h 行会少算 4 倍电量（0.8.0 交接）。
        series, resample_note = _series_for_resolution(_client(), location, window, t_res)
    except (ValueError, TianjiError) as exc:
        return _error(exc)
    empty = _require_rows(series, window)
    if empty:
        return empty
    params = {
        "hub_height": hub_height,
        "cut_in": cut_in,
        "rated": rated,
        "cut_out": cut_out,
        "capacity_mw": capacity_mw,
        "curve": curve,
        "pr": pr,
        "tilt_gain": tilt_gain,
        "t_res": t_res,
    }
    if rb is not None:
        params["rulebook"] = rb
    try:
        result = render.render_profile(series, window, location, profile, **params)
    except ValueError as exc:
        return _error(exc)
    result["window"] = {
        "location": location,
        **window.describe(),
        "first": series.rows[0]["time"] if series.rows else None,
        "last": series.rows[-1]["time"] if series.rows else None,
    }
    extras: dict[str, Any] = {}
    payload = _resample_gaps(resample_note, result.setdefault("payload", {})) if resample_note else None
    if payload:
        extras["resample"] = payload
        extras["data_gaps"] = [derive.RESAMPLE_DATA_GAP]
    return _envelope(result, series, extra=extras)


@server.tool(
    description=(
        "唯一的取数入口：返回指定时段内全部已授权要素（服务端不支持筛选，故一次取全）。"
        "period 支持人话时段（未来24小时 / 今天 / 明天 / 2026-12-01~2026-12-03），"
        "留空则从现在起 hours 小时。其他加工类工具会复用同一份缓存，**不需要**先调用本工具。"
        "fields 可选，用于投影列；limit>0 时只截断本次返回的行数。"
        "响应里的 api.coverage 说明数据相对请求窗口的覆盖情况，complete=false 时请把缺失小时数转述给用户。"
        "默认 t_res=1h；请求 15min 且订阅未授权时本地线性重采样（step_hold 仍可选）并显式标注。"
    )
)
def get_dataset(
    location: str,
    period: str = "",
    hours: int = 24,
    t_res: str = "1h",
    fields: list[str] | None = None,
    limit: int = 0,
) -> dict:
    unknown: list[str] = []
    denied: list[str] = []
    if fields:
        codes, unknown, denied = elements.resolve(fields)
        if not codes:
            return {
                "ok": False,
                "error": f"没有可用要素。未知：{unknown}；未授权：{denied}",
                "hint": "先用 get_capability 查看可用要素清单。",
                "source": SOURCE,
            }
    else:
        codes = list(elements.ALL_FIELDS)

    resample_note = None
    try:
        window = _window_for(period, hours)
        series, resample_note = _series_for_resolution(_client(), location, window, t_res)
        series = series.project(codes)
    except TianjiError as exc:
        return _error(exc)

    empty = _require_rows(series, window)
    if empty:
        return empty
    window_rows = len(series.rows)
    # total_rows 指这次取回的完整数据集行数（从起报锚定、含窗口外余量），不是本次返回的行数
    total = int(series.dataset_rows or window_rows)
    cut = max(0, int(limit or 0))
    rows = series.rows[:cut] if cut > 0 else series.rows
    notes: list[str] = []
    if total > window_rows:
        notes.append(f"缓存完整数据集 {total} 行（自起报锚定），本次窗口 {window_rows} 行，余量供后续提问复用")
    if len(rows) < window_rows:
        notes.append(f"limit 只截断本次返回：已返回前 {len(rows)} 行，其它工具仍用完整数据")
    coverage = series.coverage.describe() if series.coverage else None
    if coverage and not coverage["complete"]:
        notes.append(coverage["note"])
    note = "；".join(notes) + "。" if notes else ""
    payload: dict[str, Any] = {
        "window": window.describe(),
        "rows": rows,
        "window_rows": window_rows,
        "total_rows": total,
        "returned_rows": len(rows),
        "truncated": len(rows) < window_rows,
        "note": note,
        "unknown_fields": unknown,
        "denied_fields": {code: elements.DENIED.get(code, "未授权") for code in denied},
    }
    if resample_note:
        _resample_gaps(resample_note, payload)
    return _envelope(payload, series)


@server.tool(
    description=(
        "零额度：本地对比最新起报与上一期起报快照，输出风速/辐照/理论电量 ΔMWh 与爬坡时刻漂移，"
        "包装为日内预期差信号。仅读本地快照目录，不发真实请求；无上一期快照时只报告缺口。"
        "返回空 Δ / 存在 data_gaps 时必须原样转述 data_gaps 缺口，禁止自行计算或估算数值补位。"
    )
)
def forecast_revision(
    location: str,
    hours: int = 24,
    t_res: str = "1h",
    capacity_mw: float = 5.0,
) -> dict:
    try:
        want = normalize_t_res(t_res)
        client = _client()
        latest, previous, discovery_gaps = _snapshot_pair(client, location, want, hours)
        result = revision.compute_revision(latest or {}, previous or {}, capacity_mw=capacity_mw)
    except (TianjiError, ValueError, OSError) as exc:
        return _error(exc)
    result["data_gaps"] = discovery_gaps + result["data_gaps"]
    return _envelope(
        result,
        None,
        api=dict(SNAPSHOT_API),
        extra={
            "source": "本地起报快照（零额度，仅本地，不发真实请求）",
            "snapshot_source": "local_snapshot",
            "disclaimer": revision.DISCLAIMER,
            "data_gaps": result["data_gaps"],
            "rulebook_gaps": [],
            "location": location,
            "hours": hours,
            "t_res": want,
        },
    )


@server.tool(
    description=(
        "按山西 96 点时段表聚合风光理论出力与电量，标注负电价/深谷高危窗口与晚高峰净负荷爬坡；"
        "规则为占位待核对，不可用于正式申报。独立新工具，零额外额度（复用缓存）。"
        "load_index 为 96 点 HDD/CDD/体感温度紧凑汇总，基准温度与 Steadman 经验式为内部占位、"
        "非官方规则、非负荷预测，仅叙事辅助（占位待核对）；晚高峰爬坡仍由风光理论出力差值计算。"
        "hdd_base_c/cdd_base_c 可覆盖规则基准温度（默认依次为 18/26℃，规则缺失或非数值记 gap 回退默认）。"
        "默认 t_res=1h；请求 15min 且订阅未授权时本地线性重采样（step_hold 仍可选）并显式标注。"
    )
)
def trading_snapshot(
    location: str,
    period: str = "明天",
    t_res: str = "1h",
    capacity_mw: float = 5.0,
    pr: float = 0.82,
    tilt_gain: float = 1.0,
    hub_height: float = 100.0,
    curve: list[list[float]] | None = None,
    rulebook_version: str = "",
    hdd_base_c: float | None = None,
    cdd_base_c: float | None = None,
) -> dict:
    try:
        rb = rulebook.load("shanxi", path=RULEBOOK_PATH, today=RULEBOOK_TODAY)
    except (rulebook.RulebookError, OSError, TypeError, ValueError) as exc:
        return _error(exc)
    wanted = (rulebook_version or "").strip()
    if wanted and wanted != rb.rulebook_version:
        return _error(
            TianjiError(
                f"当前无历史版本快照：请求的 rulebook_version={wanted!r}，"
                f"当前生效版本为 {rb.rulebook_version!r}（content_hash={rb.content_hash}）；"
                "历史版本快照能力排期 0.8.0，移除 rulebook_version 即可按当前生效版本出稿"
            )
        )
    try:
        window = _window_for(period, 24)
        series, note = _series_for_resolution(_client(), location, window, t_res)
        empty = _require_rows(series, window)
        if empty:
            return empty
        # note 非空说明 rows 已重采样为 15min；否则 15min 原生或 1h 原路。
        effective = "15min" if note else str(t_res or "1h").strip().lower()
        result = trading.build_trading_snapshot(
            series.rows,
            rb,
            capacity_mw=capacity_mw,
            pr=pr,
            tilt_gain=tilt_gain,
            hub_height=hub_height,
            curve=curve,
            t_res=effective,
            hdd_base_c=hdd_base_c,
            cdd_base_c=cdd_base_c,
        )
    except (ValueError, TianjiError) as exc:
        return _error(exc)

    resample = _resample_gaps(note, result)
    if resample is None and result.get("resample"):
        # 1h 原生路径：build_trading_snapshot 内部已 step_hold 重采样，补齐 interpolation 标注
        native = dict(result["resample"])
        native.setdefault("interpolation", derive.RESAMPLE_METHOD)
        result["resample"] = native
        resample = native
        if derive.RESAMPLE_DATA_GAP not in result["data_gaps"]:
            result["data_gaps"].append(derive.RESAMPLE_DATA_GAP)
    extra: dict[str, Any] = {
        "disclaimer": trading.DISCLAIMER,
        "data_gaps": result["data_gaps"],
        "rulebook_gaps": result["rulebook_gaps"],
        "rulebook_version": result["rulebook_version"],
        "content_hash": result["content_hash"],
        "window": result["window"],
    }
    if resample:
        extra["resample"] = resample
    return _envelope(result, series, extra=extra)


_HISTORY_TIME_HINT = "12 位 yyyyMMddHHmm（如 202612040000）"


def _validate_history_time_window(time_start: str, time_end: str) -> tuple[str, str]:
    """历史窗口参数本地校验：12 位 yyyyMMddHHmm、日历合法、start<=end；空串表示不发送。

    格式与闭区间口径来自两轮真实探针（HANDOFF §9）；校验不通过一律 fail-fast，
    不得进入 history 层，更不得发出任何请求。
    """
    def check(name: str, value: str) -> tuple[str, datetime | None]:
        text = value if isinstance(value, str) else str(value)
        if text == "":
            return text, None
        if not re.fullmatch(r"[0-9]{12}", text):
            raise TianjiError(f"{name} 须为 {_HISTORY_TIME_HINT}，收到 {value!r}")
        try:
            parsed = datetime.strptime(text, "%Y%m%d%H%M")
        except ValueError as exc:
            raise TianjiError(f"{name} 须为 {_HISTORY_TIME_HINT}：日期时间不存在，收到 {value!r}") from exc
        return text, parsed

    start, start_dt = check("time_start", time_start)
    end, end_dt = check("time_end", time_end)
    if start_dt is not None and end_dt is not None and end_dt < start_dt:
        raise TianjiError(f"time_end 不得早于 time_start：{time_start!r} > {time_end!r}")
    return start, end


@server.tool(
    description=(
        "历史气象数据取数：按日期区间与起报时次返回逐时行与覆盖情况，供回测与误差统计复用；"
        "两订阅自动路由，仅 t_res=1h；按链接调用次数计费（N 天 × M 时次），真实调用需按次授权。"
        "取数前先说明预计消耗（链接数 = 日期数 × 起报时次数），再发真实请求。"
        "口语化 / 不完整的时间范围若无法唯一确定起止（如只说「4 点以后」未给终点），"
        "先向用户提问确认，不得自行推断补齐后出数。"
        f"可选 time_start / time_end 原样透传为 timeStart / timeEnd，须为 {_HISTORY_TIME_HINT}，"
        "闭区间含两端 [timeStart, timeEnd]；默认空串不发送，非法值本地拒绝、不发请求。"
    )
)
def get_history(
    location: str,
    start_date: str,
    end_date: str,
    init_hours: list[int] | None = None,
    t_res: str = "1h",
    fields: list[str] | None = None,
    limit: int = 0,
    subscription: str = "auto",
    time_start: str = "",
    time_end: str = "",
) -> dict:
    """time_start / time_end 按 12 位 yyyyMMddHHmm 本地校验后原样透传为 timeStart / timeEnd；
    格式已实测（HANDOFF §9），窗口为闭区间含两端；默认空串不发送，非法值 fail-fast 不发请求。
    口语化 / 不完整的时间范围无法唯一确定起止时先向用户提问确认，不得自行推断补齐后出数；
    取数前先说明预计消耗（链接数 = 日期数 × 起报时次数）。"""
    try:
        time_start, time_end = _validate_history_time_window(time_start, time_end)
        hours = history.normalize_init_hours(init_hours)
        base_time, span = _history_grid(start_date, end_date, hours)
        client = _client()
        series = client.series_for_history(
            location,
            base_time,
            fields,
            span,
            t_res=t_res,
            init_hours=hours,
            subscription=subscription,
            limit=limit,
            time_start=time_start,
            time_end=time_end,
        )
    except (TianjiError, ValueError, TypeError) as exc:
        return _error(exc)
    quota = series.quota_usage or {}
    api = {
        "calls_used": series.calls,
        "calls_total": quota.get("max_calls_per_process") or 0,
        "cache_hit": bool(series.cached),
        "mode": "history_by_link",
        "links": quota.get("links", 0),
        "actual_calls": quota.get("actual_calls", 0),
    }
    return _envelope(
        series.as_dict(),
        None,
        api=api,
        extra={
            "source": "中科天机历史气象 API（按链接调用次数计费）",
            "disclaimer": DISCLAIMER + "；历史真实调用需按次授权，不用于正式申报",
            "quota_note": (
                "按链接计费：N 天 × M 起报时次 = N×M 次调用；缓存命中 0 次；真实调用需按次授权"
            ),
            "base_time": base_time,
            "requested_days": span,
            "subscription": series.subscription,
            "data_gaps": [],
        },
    )


def main() -> None:
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
