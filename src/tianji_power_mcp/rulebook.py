"""L2 规则层：rulebook 加载、20 条 fail-fast 校验、生效期检查与 diff。

运行时只用标准库 json / dataclasses，只读 rulebook.json：优先包内
rules/shanxi/rulebook.json（随包分发），缺失时回退仓库根同名文件（源码/CI 兼容）；
不解析 YAML（设计 §4.4，YAML 的构建期转写见 scripts/rulebook_to_json.py）。
任何校验失败 fail-fast 抛 RulebookError，绝不静默降级到内置占位值。
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SUPPORTED_MARKETS = ("shanxi",)
NOTES_SUFFIX = "__source_notes"
_MARKET_RULES = Path("rules") / "shanxi" / "rulebook.json"
_PACKAGE_DIR = Path(__file__).resolve().parent


def resolve_default_path(package_dir: Path) -> Path:
    """默认规则路径：优先包内副本（随包分发），否则回退仓库根（源码/CI/测试兼容）。

    两处 JSON 由 scripts/rulebook_to_json.py 同一次转写写出、字节一致，
    因此切换加载位置不会改变 content_hash（基于文件原始字节）。
    """
    package_copy = package_dir / _MARKET_RULES
    if package_copy.is_file():
        return package_copy
    return package_dir.parents[1] / _MARKET_RULES


REPO_ROOT = _PACKAGE_DIR.parents[1]
DEFAULT_PATH = resolve_default_path(_PACKAGE_DIR)
MARKER = "占位待核对"

_MISSING = object()
_SEGMENTS = ("deep_valley", "valley", "flat", "peak", "sharp_peak")
_FACTORS = (
    "steep_segment_factor",
    "near_cutout_factor",
    "broken_cloud_factor",
    "lead_time_growth_per_day",
    "k_cap",
)


class RulebookError(ValueError):
    """rulebook 加载或校验失败；消息形如 field=<路径>: <原因>。"""


def _fmt(path: tuple[Any, ...] | list[Any]) -> str:
    out = ""
    for part in path:
        if isinstance(part, int):
            out += f"[{part}]"
        elif not out:
            out += str(part)
        else:
            out += "." + str(part)
    return out or "<root>"


def _fail(path: tuple[Any, ...], reason: str) -> None:
    raise RulebookError(f"field={_fmt(path)}: {reason}")


def _get(data: Any, path: tuple[Any, ...]) -> Any:
    node = data
    for part in path:
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            return _MISSING
    return node


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _has_notes(value: Any) -> bool:
    if isinstance(value, str):
        return MARKER in value
    if isinstance(value, (list, tuple)):
        return any(_has_notes(item) for item in value)
    return False


def _self_marked(value: Any) -> bool:
    return isinstance(value, str) and ("占位" in value or "待核对" in value)


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace(" ", "T")
    if text.endswith("24:00"):
        try:
            return datetime.fromisoformat(text[:-5] + "00:00") + timedelta(days=1)
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _validate(data: dict[str, Any]) -> None:
    """严格按设计 §5.3 的 1~20 顺序校验，失败即抛。"""
    # 1 format_version
    version = data.get("format_version", _MISSING)
    if version is _MISSING or isinstance(version, bool) or not isinstance(version, int) or version != 1:
        _fail(("format_version",), "必填整数且等于 1")

    # 2 market
    market = data.get("market", _MISSING)
    if market not in SUPPORTED_MARKETS:
        _fail(("market",), f"必填，枚举仅 {', '.join(SUPPORTED_MARKETS)}")

    # 3 rulebook_version
    rb_version = data.get("rulebook_version", _MISSING)
    if not isinstance(rb_version, str) or not rb_version.strip():
        _fail(("rulebook_version",), "必填非空字符串")

    # 4 effective_date（未来日期允许加载，由 check_effective 输出缺口）
    effective = data.get("effective_date", _MISSING)
    if _parse_date(effective) is None:
        _fail(("effective_date",), "必填 ISO 日期（YYYY-MM-DD）")

    # 5 status
    status = data.get("status", _MISSING)
    if status not in ("placeholder", "provisional", "official"):
        _fail(("status",), "必填，枚举 placeholder / provisional / official")
    source = data.get("source", _MISSING)
    if status == "official":
        official_text = isinstance(source, str) and (
            re.search(r"https?://", source, re.I)
            or re.search(r"[A-Za-z0-9_\-.]+\.(pdf|docx?|txt|md|xlsx?)\b", source, re.I)
        )
        if not official_text:
            _fail(("status",), "official 必须提供官方文本 source URL 或文件名")

    # 6 source
    if not isinstance(source, str) or not source.strip():
        _fail(("source",), "必填字符串")
    if status == "placeholder" and "占位" not in source:
        _fail(("source",), "status=placeholder 时必须包含「占位」字样")

    # 7 point_map
    point_map = _get(data, ("time_segments", "point_map"))
    if not isinstance(point_map, list):
        _fail(("time_segments", "point_map"), "必填数组")
    flat: list[Any] = []
    for row_index, row in enumerate(point_map):
        if isinstance(row, list):
            flat.extend(row)
        else:
            flat.append(row)
    if len(flat) != 96:
        _fail(("time_segments", "point_map"), f"展开后需恰好 96 项，实际 {len(flat)}")
    codes = _get(data, ("time_segments", "segment_codes"))

    # 8 segment_codes
    if not isinstance(codes, dict) or any(name not in codes for name in _SEGMENTS):
        _fail(("time_segments", "segment_codes"), f"必填且至少含五档 {', '.join(_SEGMENTS)}")
    for index, code in enumerate(flat):
        if code not in codes:
            _fail(("time_segments", "point_map", index), f"时段代码 {code!r} 不在 segment_codes 中")

    # 9 declaration.deadline / timezone
    deadline = _get(data, ("declaration", "deadline"))
    match = re.fullmatch(r"D-(\d{1,3})\s+(\d{1,2}):(\d{2})", deadline or "") if isinstance(deadline, str) else None
    if not match or int(match.group(2)) > 23 or int(match.group(3)) > 59:
        _fail(("declaration", "deadline"), "必填，形如 D-1 HH:MM 且时分合法")
    timezone_name = _get(data, ("declaration", "deadline_timezone"))
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError, OSError):
        _fail(("declaration", "deadline_timezone"), "时区不可解析")

    # 10 power_limits_mw
    power_limits = _get(data, ("declaration", "power_limits_mw"))
    for key in ("min", "max"):
        value = _get(power_limits, (key,))
        if not _is_number(value) or value < 0:
            _fail(("declaration", "power_limits_mw", key), "必填非负数值")
    if _get(power_limits, ("min",)) > _get(power_limits, ("max",)):
        _fail(("declaration", "power_limits_mw"), "min ≤ max")

    # 11 energy_limits_mwh
    energy_limits = _get(data, ("declaration", "energy_limits_mwh"))
    for key in ("min_per_day", "max_per_day"):
        value = _get(energy_limits, (key,))
        if not _is_number(value) or value < 0:
            _fail(("declaration", "energy_limits_mwh", key), "必填非负数值")
    if _get(energy_limits, ("min_per_day",)) > _get(energy_limits, ("max_per_day",)):
        _fail(("declaration", "energy_limits_mwh"), "min_per_day ≤ max_per_day")

    # 12 price_limits_yuan_per_mwh（允许负价）
    price_limits = _get(data, ("declaration", "price_limits_yuan_per_mwh"))
    for key in ("min", "max"):
        if not _is_number(_get(price_limits, (key,))):
            _fail(("declaration", "price_limits_yuan_per_mwh", key), "必填数值")
    if _get(price_limits, ("min",)) > _get(price_limits, ("max",)):
        _fail(("declaration", "price_limits_yuan_per_mwh"), "min ≤ max")

    # 13 tolerance_band_pct
    tolerance = _get(data, ("deviation", "tolerance_band_pct"))
    if not _is_number(tolerance) or not 0 <= tolerance <= 100:
        _fail(("deviation", "tolerance_band_pct"), "必填数值，0 ≤ x ≤ 100")

    # 14 band_basis
    band_basis = _get(data, ("deviation", "band_basis"))
    if band_basis not in ("declared_energy", "installed_capacity"):
        _fail(("deviation", "band_basis"), "枚举 declared_energy / installed_capacity")

    # 15 excess_charge
    charge = _get(data, ("deviation", "excess_charge"))
    formula = _get(charge, ("formula",))
    if formula not in ("linear", "tiered"):
        _fail(("deviation", "excess_charge", "formula"), "枚举 linear / tiered")
    coefficient = _get(charge, ("coefficient",))
    if not _is_number(coefficient) or coefficient < 0:
        _fail(("deviation", "excess_charge", "coefficient"), "必填非负数")
    reference = _get(charge, ("reference_price",))
    if reference not in ("monthly_average", "day_ahead_clearing"):
        _fail(("deviation", "excess_charge", "reference_price"), "枚举 monthly_average / day_ahead_clearing")

    # 16 station.maintenance
    maintenance = _get(data, ("station", "maintenance"))
    if not isinstance(maintenance, list):
        _fail(("station", "maintenance"), "必填数组")
    for index, item in enumerate(maintenance):
        if not isinstance(item, dict):
            _fail(("station", "maintenance", index), "元素须为映射")
        for key in ("start", "end", "derated_mw", "source"):
            if key not in item:
                _fail(("station", "maintenance", index, key), "元素必填字段缺失")
        start, end = _parse_datetime(item["start"]), _parse_datetime(item["end"])
        if start is None:
            _fail(("station", "maintenance", index, "start"), "日期时间不可解析")
        if end is None:
            _fail(("station", "maintenance", index, "end"), "日期时间不可解析")
        if start >= end:
            _fail(("station", "maintenance", index, "start"), "start < end")

    # 17 station.curtailment_priority
    priority_list = _get(data, ("station", "curtailment_priority"))
    if not isinstance(priority_list, list):
        _fail(("station", "curtailment_priority"), "必填数组")
    for index, item in enumerate(priority_list):
        if not isinstance(item, dict):
            _fail(("station", "curtailment_priority", index), "元素须为映射")
        if item.get("type") not in ("wind", "pv"):
            _fail(("station", "curtailment_priority", index, "type"), "枚举 wind / pv")
        priority = item.get("priority", _MISSING)
        if isinstance(priority, bool) or not isinstance(priority, int) or priority < 0:
            _fail(("station", "curtailment_priority", index, "priority"), "必填非负整数")

    # 18 uncertainty.*
    uncertainty = _get(data, ("uncertainty",))
    for name in _FACTORS:
        value = _get(uncertainty, (name,))
        if not _is_number(value) or not 0 <= value <= 1:
            _fail(("uncertainty", name), "必填数值且 ∈ [0,1]")
    k_cap = _get(uncertainty, ("k_cap",))
    for name in _FACTORS[:-1]:
        if _get(uncertainty, (name,)) > k_cap:
            _fail(("uncertainty", "k_cap"), f"k_cap ≥ {name}")

    # 19 risk_flags.evening_ramp_window
    window = _get(data, ("risk_flags", "evening_ramp_window"))
    match = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", window) if isinstance(window, str) else None
    if not match or any(int(match.group(i)) > limit for i, limit in ((1, 23), (2, 59), (3, 23), (4, 59))):
        _fail(("risk_flags", "evening_ramp_window"), "必填 HH:MM-HH:MM 且时分合法")

    # 20 全文件：每个叶子须自带 source / 占位文本，或继承 source_notes 标注
    def walk(node: Any, path: tuple[Any, ...], inherited: bool, is_root: bool) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if not isinstance(key, str) or key.endswith(NOTES_SUFFIX):
                    continue
                if is_root:
                    # 文件头 source / source_notes 是全局说明，不 blanket 覆盖所有字段；
                    # 顶层字段靠各自的 <字段>__source_notes 或自身占位文本满足本条。
                    child = _has_notes(node.get(key + NOTES_SUFFIX))
                else:
                    own = _has_notes(node.get("source")) or any(
                        _has_notes(v) for k, v in node.items() if k.endswith(NOTES_SUFFIX)
                    )
                    child = inherited or own or _has_notes(node.get(key + NOTES_SUFFIX))
                walk(value, path + (key,), child, False)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, path + (index,), inherited, False)
        elif not inherited and not _self_marked(node):
            _fail(path, "叶子字段缺少 source 或继承的「占位待核对」source_notes 标注")

    walk(data, (), False, True)


def _gaps(effective_date: str, today: date | str | None) -> tuple[str, ...]:
    as_of = _parse_date(today) if isinstance(today, str) else today
    if as_of is None:
        as_of = date.today()
    return () if date.fromisoformat(effective_date) <= as_of else ("规则未生效",)


@dataclass(frozen=True)
class Rulebook:
    data: dict[str, Any]
    market: str
    rulebook_version: str
    content_hash: str
    effective_date: str
    rulebook_gaps: tuple[str, ...] = ()
    source_path: str = ""

    def validate(self) -> None:
        _validate(self.data)

    def check_effective(self, today: date | str | None = None) -> dict[str, Any]:
        """纯函数：返回生效状态与缺口；today 可注入以保证可测。"""
        as_of = _parse_date(today) if isinstance(today, str) else today
        if as_of is None:
            as_of = date.today()
        gaps = _gaps(self.effective_date, as_of)
        return {
            "effective": not gaps,
            "effective_date": self.effective_date,
            "as_of": as_of.isoformat(),
            "rulebook_gaps": list(gaps),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "market": self.market,
            "rulebook_version": self.rulebook_version,
            "content_hash": self.content_hash,
            "effective_date": self.effective_date,
            "status": self.data.get("status"),
            "rulebook_gaps": list(self.rulebook_gaps),
            "rulebook": deepcopy(self.data),
        }

    def __getitem__(self, key: str) -> Any:
        return self.data[key]


def load(
    market: str,
    *,
    path: str | Path | None = None,
    today: date | str | None = None,
) -> Rulebook:
    """只读加载 rulebook.json，校验通过后返回 Rulebook。"""
    if market not in SUPPORTED_MARKETS:
        raise RulebookError(f"不支持的市场 {market!r}；支持清单：{', '.join(SUPPORTED_MARKETS)}")
    target = Path(path) if path is not None else DEFAULT_PATH
    if not target.is_file():
        raise RulebookError(f"rulebook 文件不存在：{target}")
    raw = target.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RulebookError(f"field=<root>: rulebook.json 解析失败（{exc}）") from exc
    if not isinstance(data, dict):
        raise RulebookError("field=<root>: rulebook.json 根节点必须是映射")
    _validate(data)
    return Rulebook(
        data=data,
        market=data["market"],
        rulebook_version=data["rulebook_version"],
        content_hash=sha256(raw).hexdigest()[:12],
        effective_date=data["effective_date"],
        rulebook_gaps=_gaps(data["effective_date"], today),
        source_path=str(target),
    )


def _as_data(item: Rulebook | dict[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(item, Rulebook):
        return item.data
    if isinstance(item, dict):
        return item
    if isinstance(item, (str, Path)):
        loaded = json.loads(Path(item).read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise RulebookError("field=<root>: 根节点必须是映射")
        return loaded
    raise TypeError(f"diff 不支持的类型：{type(item).__name__}")


def _flatten(value: Any, prefix: tuple[Any, ...] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(value, dict):
        for key, child in value.items():
            out.update(_flatten(child, prefix + (key,)))
    elif isinstance(value, list):
        if not value:
            out[_fmt(prefix)] = []
        for index, child in enumerate(value):
            out.update(_flatten(child, prefix + (index,)))
    else:
        out[_fmt(prefix)] = deepcopy(value)
    return out


def diff(old: Rulebook | dict[str, Any] | str | Path, new: Rulebook | dict[str, Any] | str | Path) -> list[dict[str, Any]]:
    """逐字段比较，返回 [{field_path, old, new, placeholder_changed}]（设计 §6.3）。

    只报变化、不判断对错；``*__source_notes`` 旁注键不单独成条，只用于判定
    ``placeholder_changed``：旁注含 provisional / official / 占位依次归类，
    无旁注的字段继承顶层 status。列表按 field_path 排序。
    """
    old_data, new_data = _as_data(old), _as_data(new)
    old_flat, new_flat = _flatten(old_data), _flatten(new_data)
    before = {key: value for key, value in old_flat.items() if not key.endswith(NOTES_SUFFIX)}
    after = {key: value for key, value in new_flat.items() if not key.endswith(NOTES_SUFFIX)}
    old_notes = {key: value for key, value in old_flat.items() if key.endswith(NOTES_SUFFIX)}
    new_notes = {key: value for key, value in new_flat.items() if key.endswith(NOTES_SUFFIX)}
    old_status = str(old_data.get("status") or "placeholder")
    new_status = str(new_data.get("status") or "placeholder")

    def state(notes_map: dict[str, Any], field_path: str, top_status: str) -> str:
        value = notes_map.get(field_path + NOTES_SUFFIX)
        if isinstance(value, str):
            text = value
        elif isinstance(value, (list, tuple)):
            text = "；".join(part for part in value if isinstance(part, str))
        else:
            text = ""
        if "provisional" in text:
            return "provisional"
        if "official" in text:
            return "official"
        if "占位" in text or MARKER in text:
            return "placeholder"
        return top_status if top_status in ("placeholder", "provisional", "official") else "placeholder"

    changes: list[dict[str, Any]] = []
    for field_path in sorted(set(before) | set(after)):
        old_value, new_value = before.get(field_path), after.get(field_path)
        if old_value != new_value:
            changes.append({
                "field_path": field_path,
                "old": old_value,
                "new": new_value,
                "placeholder_changed": (
                    state(old_notes, field_path, old_status) != state(new_notes, field_path, new_status)
                ),
            })
    return changes
