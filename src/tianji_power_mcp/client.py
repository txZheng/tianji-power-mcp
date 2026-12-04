"""天机 /v2 客户端（自包含，仅用标准库）。

模板设计（v0.2，起报对齐版）
- **数据锚在起报时刻**：接口只返回「最新」一次起报（北京时 08:00 / 20:00），
  没有选择起报时次的参数；`fcst_days*24 + fcst_hours` 是**总时长**，数据从 `time_init + 1h` 开始。
  所以「未来 24 小时」这类说法必须换算成「从起报算起够不够 24 小时」，否则拿到的是
  「起报 +1h 起 24 小时」——最坏情况只有 3 小时落在未来。
- **多要余量再裁剪**：按预期起报估算需要几天，额外多要 `pad_hours` 小时；
  拿到数据后用响应里的 `time_init` 与首末时间核对，尾部不够补取一次，
  最后裁到调用方要的窗口，并把覆盖情况（`coverage`）带回去。
- **一次请求取齐**：全部已授权要素拼成一个请求，之后所有工具从同一份缓存投影。
- **额度自保护**：进程级调用预算 + 缓存（内存 + 落盘，按起报翻页失效）+ 参数前置校验。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import elements
from .config import RUNTIME_ROOT, Settings, load_settings
from .window import CST, Window, expected_run_init, iso, now_cst, rolling_window

CACHE_TTL_SECONDS = 600.0
# 状态目录锚定 RUNTIME_ROOT（0.5.2）：凭据文件所在的部署根——装进 venv 时是运行
# 目录而非 venv 内部（venv 重建不丢缓存与台账）；源码运行时等于仓库根，行为不变
DENIED_STORE = RUNTIME_ROOT / ".runtime" / "denied.json"
# 额度台账：每次真实请求（含失败尝试）追加一行，get_capability 可查累计/今日用量
USAGE_STORE = RUNTIME_ROOT / ".runtime" / "usage.jsonl"
# 落盘缓存：整段取数结果写盘，跨进程复用；锚定起报，05:00/17:00 翻页即失效
CACHE_DIR = RUNTIME_ROOT / ".runtime" / "cache"
# 落盘缓存的硬上限：有效条目天然不会超过一个起报周期（12 小时），24 小时只是兜底
DISK_CACHE_MAX_AGE_SECONDS = 86400.0
# 起报快照（0.6.0 / 设计 4.2）：主缓存翻页覆盖前归档旧条目，按起报时次命名、
# 只读不写，供 0.8.0 的 forecast_revision 做零额度对比。与 .runtime/cache 同级。
SNAPSHOT_DIR = RUNTIME_ROOT / ".runtime" / "snapshots"
SNAPSHOT_MAX_DEFAULT = 2

MAX_HOURS = 240
MAX_START_HOUR = 72
# 订阅实际口径（get_capability 的 t_res_allowed）：当前订阅仅授权 1h。
# 15min 见于 API 文档但订阅未授权（上游 20010「时间分辨率未授权: 15min」），故不列入能力申报。
T_RES_ALLOWED = ("1h",)
# 文档口径／请求路径支持的分辨率格式：normalize_t_res 仍接受 15min（格式合法），
# 15min 计算链路（step_hours=0.25）完整保留，订阅将来授权后可直接使用。
T_RES_DOCUMENTED = ("1h", "15min")
_RESOLUTION = {"1h": timedelta(hours=1), "15min": timedelta(minutes=15)}


class TianjiError(RuntimeError):
    """API 或本地预算类错误，消息面向调用方（要能直接给 agent 看）。"""


class AuthError(TianjiError):
    pass


class FieldDenied(TianjiError):
    def __init__(self, fields: list[str], message: str):
        super().__init__(message)
        self.fields = fields


class RegionDenied(TianjiError):
    pass


class QuotaExhausted(TianjiError):
    pass


class BudgetExhausted(TianjiError):
    pass


class FetchLimitExceeded(TianjiError):
    """订阅限制（20009 / 10006）：请求的天数超过可查范围。"""


class ResolutionDenied(TianjiError):
    """时间分辨率未授权（20010，文档清单之外）：fail-fast，不重试。"""


class ApiNotEnabled(TianjiError):
    """API 未启用（20014）：订阅层面拒绝，fail-fast，不重试。"""


@dataclass
class Coverage:
    """这次取到的数据相对请求窗口的覆盖情况。"""

    requested_from: str
    requested_to: str
    run_time_init: str | None = None
    data_from: str | None = None
    data_to: str | None = None
    complete: bool = True
    missing_head_hours: int = 0
    missing_tail_hours: int = 0
    fcst_days: int = 0
    retried: bool = False

    def describe(self) -> dict:
        text = "完整覆盖请求窗口" if self.complete else self._gap_text()
        return {
            "requested_from": self.requested_from,
            "requested_to": self.requested_to,
            "run_time_init": self.run_time_init,
            "data_from": self.data_from,
            "data_to": self.data_to,
            "complete": self.complete,
            "missing_head_hours": self.missing_head_hours,
            "missing_tail_hours": self.missing_tail_hours,
            "fcst_days": self.fcst_days,
            "retried": self.retried,
            "note": text,
        }

    def _gap_text(self) -> str:
        parts = []
        if self.missing_head_hours:
            parts.append(
                f"窗口开头 {self.missing_head_hours} 小时缺数据：晚于最新起报（{self.run_time_init}）的部分无法回补"
            )
        if self.missing_tail_hours:
            parts.append(f"窗口末尾 {self.missing_tail_hours} 小时缺数据：超出可取的预报时长")
        return "；".join(parts) or "覆盖不完整"


@dataclass
class Series:
    rows: list[dict] = field(default_factory=list)
    units: dict[str, str] = field(default_factory=dict)
    fields: list[str] = field(default_factory=list)
    time_init: str | None = None
    calls: int = 0
    cached: bool = False
    dropped: list[str] = field(default_factory=list)
    # 缓存里的完整行数（含窗口外余量）
    dataset_rows: int = 0
    fcst_days: int = 0
    coverage: Coverage | None = None
    retried: bool = False

    def project(self, wanted: list[str]) -> "Series":
        """从完整数据集里投影出需要的列，不产生任何请求。"""
        keep = [name for name in wanted if name in self.fields]
        missing = [name for name in wanted if name not in keep]
        rows = [
            {"time": row.get("time"), **{name: row.get(name) for name in keep if name in row}}
            for row in self.rows
        ]
        return Series(
            rows=rows,
            units={name: self.units[name] for name in keep if name in self.units},
            fields=keep,
            time_init=self.time_init,
            calls=self.calls,
            cached=self.cached,
            dropped=[*self.dropped, *missing],
            dataset_rows=self.dataset_rows,
            fcst_days=self.fcst_days,
            coverage=self.coverage,
            retried=self.retried,
        )

    def window(self, hours: int) -> "Series":
        """按调用方请求的时段裁剪行；缓存本身仍保留整天数据供同日复用。"""
        try:
            n = max(1, min(int(hours), MAX_HOURS))
        except (TypeError, ValueError):
            n = MAX_HOURS
        if len(self.rows) <= n:
            return self
        trimmed = copy.copy(self)
        trimmed.rows = self.rows[:n]
        return trimmed

    def meta(self, client: "TianjiClient") -> dict:
        body = {
            "rows": len(self.rows),
            "fields": self.fields,
            "units": self.units,
            "time_init": self.time_init,
            "calls_used": self.calls,
            "calls_total": client.calls,
            "cache_hit": self.cached,
            "dropped_fields": self.dropped,
            "fcst_days": self.fcst_days,
        }
        if self.coverage:
            body["coverage"] = self.coverage.describe()
        return body


def parse_location(location: str) -> tuple[float, float]:
    """接受 'lon,lat'（经度在前，与 API 一致）。"""
    if not isinstance(location, str) or "," not in location:
        raise TianjiError(f"location 必须是 '经度,纬度' 字符串，例如 '112.55,37.87'，收到 {location!r}")
    lon_s, lat_s = (part.strip() for part in location.split(",", 1))
    try:
        lon, lat = float(lon_s), float(lat_s)
    except ValueError as exc:
        raise TianjiError(f"location 经纬度必须都是数字，收到 {location!r}") from exc
    if not -180.0 <= lon <= 180.0:
        raise TianjiError(f"经度超出范围 [-180,180]：{lon}")
    if not -90.0 <= lat <= 90.0:
        raise TianjiError(f"纬度超出范围 [-90,90]：{lat}")
    return lon, lat


def normalize_t_res(value: str) -> str:
    """只允许 1h / 15min，其余在发请求前就拦掉（免得白烧额度）。"""
    text = str(value or "1h").strip().lower()
    if text not in T_RES_DOCUMENTED:
        raise TianjiError(
            f"t_res 只能是 {' 或 '.join(T_RES_DOCUMENTED)}；服务端仅提供 15min/1h 分辨率"
            f"（3h 实测返回 20010）。收到 {value!r}"
        )
    return text


def _bucket_hours(hours: int) -> int:
    """把取数窗口向上取整到整天，让同一天的后续提问都能命中缓存。"""
    return max(24, -(-hours // 24) * 24)


def _row_time(row: dict) -> datetime | None:
    stamp = row.get("time")
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(str(stamp))
    except ValueError:
        return None


def _cache_filename(key: tuple[str, str]) -> str:
    loc, t_res = key
    return f"{loc.replace(',', '_')}_{t_res}.json"


def _parse_run_init(value) -> datetime | None:
    """把接口返回的 time_init 解析成带时区的时刻，用于判断起报是否翻页。"""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CST)
    return moment.astimezone(CST)


def _snapshot_max() -> int:
    """归档保留期数：TJW_SNAPSHOT_MAX 可在进程运行时调整，坏值回退默认 2。"""
    try:
        return max(1, int(os.environ.get("TJW_SNAPSHOT_MAX", str(SNAPSHOT_MAX_DEFAULT))))
    except (TypeError, ValueError):
        return SNAPSHOT_MAX_DEFAULT


def _snapshot_group(key: tuple[str, str]) -> str:
    """快照子目录：与主缓存文件名同源（<loc>_<t_res>），只是不带扩展名。"""
    return _cache_filename(key)[: -len(".json")]


def _snapshot_path(snapshot_dir: Path, key: tuple[str, str], run_init: str) -> Path:
    """按起报时次命名；去掉路径分隔符，避免外部传入的 run_init 越出快照目录。"""
    name = str(run_init).strip().replace("/", "-").replace("\\", "-")
    return snapshot_dir / _snapshot_group(key) / f"{name}.json"


def _atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + os.replace：快照要么完整可见，要么完全不可见。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".tmp-{os.getpid()}-{time.time_ns()}-{path.name}"
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _prune_snapshots(group_dir: Path, keep: int) -> None:
    """按起报时刻排序，只留最近 keep 期；读不出来的文件名按字典序排（排前面先淘汰）。"""
    files = [path for path in group_dir.glob("*.json") if path.is_file()]

    def sort_key(path: Path):
        moment = _parse_run_init(path.stem)
        if moment is None:
            return (1, 0.0, path.name)
        return (0, moment.timestamp(), path.name)

    for old in sorted(files, key=sort_key)[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass


def _read_snapshot(
    location: str, t_res: str, run_init: str, snapshot_dir: Path | None = None
) -> dict | None:
    """只读归档快照：不联网、不改文件；缺失/损坏/过期/起报不符一律 None。"""
    if not run_init:
        return None
    try:
        lon, lat = parse_location(location)
        t_res = normalize_t_res(t_res)
    except TianjiError:
        return None
    key = (f"{lon:.4f},{lat:.4f}", t_res)
    path = _snapshot_path(Path(snapshot_dir) if snapshot_dir else SNAPSHOT_DIR, key, run_init)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        return None
    if _parse_run_init(payload.get("run_time_init")) != _parse_run_init(run_init):
        return None
    saved_at = payload.get("saved_at")
    if not isinstance(saved_at, (int, float)) or time.time() - float(saved_at) > DISK_CACHE_MAX_AGE_SECONDS:
        return None
    return payload


def load_snapshot(
    location: str, t_res: str, run_init: str, *, snapshot_dir: Path | None = None
) -> dict | None:
    """0.8.0 消费入口：取本地上一期起报快照（零网络、零额度），不可用返回 None。"""
    if os.environ.get("TJW_DISK_CACHE", "1") == "0":
        return None
    return _read_snapshot(location, t_res, run_init, snapshot_dir)


class TianjiClient:
    def __init__(
        self,
        settings: Settings | None = None,
        denied_store: Path | None = None,
        usage_store: Path | None = None,
        cache_store: Path | None = None,
        snapshot_store: Path | None = None,
        now_fn=None,
    ):
        self.settings = settings or load_settings()
        self._now = now_fn or now_cst
        self.calls = 0
        self._cache: dict[tuple[str, str], tuple[float, Series]] = {}
        self.denied_store = Path(denied_store) if denied_store else DENIED_STORE
        self.usage_store = Path(usage_store) if usage_store else USAGE_STORE
        self.cache_dir = Path(cache_store) if cache_store else CACHE_DIR
        self.snapshot_dir = Path(snapshot_store) if snapshot_store else SNAPSHOT_DIR
        self.dynamic_denied: dict[str, str] = self._load_denied()
        # 历史侧独立状态：缓存不随起报翻页失效、无 24h 上限；动态剔除也不污染预报黑名单。
        self._history_cache: dict[tuple[str, ...], object] = {}
        self._history_denied: dict[str, str] = {}

    # ---------- 额度与黑名单 ----------

    def _load_denied(self) -> dict[str, str]:
        if self.denied_store.is_file():
            try:
                return json.loads(self.denied_store.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return {}
        return {}

    def _save_denied(self) -> None:
        try:
            self.denied_store.parent.mkdir(parents=True, exist_ok=True)
            self.denied_store.write_text(
                json.dumps(self.dynamic_denied, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass  # 落盘失败不影响主流程

    # ---------- 额度台账 ----------

    def _log_usage(self, loc: str, days: int, t_res: str, outcome: str) -> None:
        """每次真实请求（含失败尝试）追加一行 JSONL；落盘失败不影响主流程。"""
        try:
            self.usage_store.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts": iso(self._now()),
                "loc": loc,
                "days": int(days),
                "t_res": t_res,
                "outcome": outcome,
            }
            with self.usage_store.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def usage_summary(self) -> dict:
        """本地台账口径：累计与今日的真实请求次数（含失败尝试）。"""
        total = today = today_ok = 0
        today_key = iso(self._now())[:10]
        if self.usage_store.is_file():
            try:
                for line in self.usage_store.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    total += 1
                    if str(entry.get("ts", "")).startswith(today_key):
                        today += 1
                        if entry.get("outcome") == "ok":
                            today_ok += 1
            except OSError:
                pass
        return {
            "file": str(self.usage_store),
            "total_calls": total,
            "today_calls": today,
            "today_ok": today_ok,
            "note": "本地台账：统计真实发出的请求（含失败尝试），与 API 侧计费口径可能略有差异",
        }

    def history_usage_summary(self) -> dict:
        """历史侧独立台账（按订阅分账）：预报 usage_summary() 口径不受影响。"""
        from . import history

        return history.usage_summary(self)

    # ---------- 历史取数（数据层地基；get_history 工具注册在后续工单） ----------

    def series_for_history(
        self,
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
        tz: int = 8,
    ):
        """历史逐时取数：路由 → 前置校验 → 拆链接 → 合并 → 覆盖 → 额度台账。

        参数含义与「待联调确认」项见 ``history.series_for_history``。本方法只做薄转发，
        白名单/路由/校验/缓存/台账全部落在 history.py，便于独立离线测试。
        """
        from . import history

        return history.series_for_history(
            self,
            location,
            base_time,
            fields,
            fcst_days,
            fcst_hours,
            t_res,
            time_start,
            time_end,
            init_hours=init_hours,
            subscription=subscription,
            limit=limit,
            credentials=credentials,
            tz=tz,
        )

    # ---------- 落盘缓存 ----------

    def _archive_previous(self, key: tuple[str, str], path: Path, new_init: str | None) -> None:
        """主缓存翻页前归档旧条目；归档只读旧文件，不改主缓存的失效策略。"""
        if not new_init or not path.is_file():
            return
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return
        if not isinstance(old, dict):
            return
        old_init = old.get("run_time_init")
        if not old_init or _parse_run_init(old_init) == _parse_run_init(new_init):
            return  # 同一起报（或无法判定），不产生归档
        target = _snapshot_path(self.snapshot_dir, key, old_init)
        if target.exists():
            _prune_snapshots(target.parent, _snapshot_max())  # 已归档的同起报不再覆盖
            return
        payload = dict(old)
        payload["archived_at"] = time.time()
        try:
            _atomic_write_text(target, json.dumps(payload, ensure_ascii=False))
            _prune_snapshots(target.parent, _snapshot_max())
        except (OSError, TypeError, ValueError):
            pass  # 归档失败不影响主流程

    def _save_disk(self, key: tuple[str, str], series: Series) -> None:
        """整段取数结果原子写盘，供之后的进程直接复用；失败不影响主流程。"""
        if not self.settings.disk_cache:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "saved_at": time.time(),
                "run_time_init": series.time_init,
                "fcst_days": series.fcst_days,
                "fields": list(series.fields),
                "units": dict(series.units),
                "dropped": list(series.dropped),
                "dataset_rows": series.dataset_rows,
                "rows": series.rows,
            }
            path = self.cache_dir / _cache_filename(key)
            self._archive_previous(key, path, series.time_init)  # 先归档旧期，再覆盖主缓存
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def load_snapshot(self, location: str, t_res: str, run_init: str) -> dict | None:
        """实例版只读入口：沿用本客户端的 RUNTIME_ROOT 锚点与 TJW_DISK_CACHE 开关。"""
        if not self.settings.disk_cache:
            return None
        return _read_snapshot(location, t_res, run_init, self.snapshot_dir)

    def _load_disk(self, key: tuple[str, str], init_est: datetime) -> Series | None:
        """读盘上的有效条目：起报一致（未翻页）且未超硬上限才可用。"""
        if not self.settings.disk_cache:
            return None
        path = self.cache_dir / _cache_filename(key)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if _parse_run_init(payload.get("run_time_init")) != init_est:
            return None  # 起报已翻页：旧数据不能再当「最新」用
        saved_at = payload.get("saved_at")
        if not isinstance(saved_at, (int, float)) or time.time() - float(saved_at) > DISK_CACHE_MAX_AGE_SECONDS:
            return None
        rows = payload.get("rows")
        if not isinstance(rows, list) or not rows:
            return None
        return Series(
            rows=rows,
            units=payload.get("units") or {},
            fields=payload.get("fields") or [],
            time_init=payload.get("run_time_init"),
            dropped=payload.get("dropped") or [],
            dataset_rows=int(payload.get("dataset_rows") or len(rows)),
            fcst_days=int(payload.get("fcst_days") or 0),
        )

    def _spend(self) -> None:
        if self.calls >= self.settings.max_calls:
            raise BudgetExhausted(
                f"已达进程调用预算上限 {self.settings.max_calls} 次（TJW_MAX_CALLS 可调）。"
                "额度有限，请缩小范围或复用已有结果。"
            )
        self.calls += 1

    # ---------- 单次请求 ----------

    def _request(self, params: dict[str, object], path: str = "") -> dict:
        """发一次 GET；`path` 为空时 URL 与历史行为逐字相同（预报端点兼容）。

        历史端点传 ``path="/history/point"``，拼成 ``<base_url>/history/point?<query>``。
        路径只接受以 ``/`` 开头的单次 path，不接受查询串/片段，避免参数被拼进 URL 之外。
        """
        if path and (not path.startswith("/") or "?" in path or "#" in path or "://" in path):
            raise TianjiError(f"非法的 endpoint path：{path!r}")
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v != ""})
        base = self.settings.base_url
        url = f"{base}?{query}" if not path else f"{base.rstrip('/')}{path}?{query}"
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.settings.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                raise TianjiError(f"HTTP {exc.code}：{body[:200]}") from exc
        except urllib.error.URLError as exc:
            raise TianjiError(f"网络不可达：{exc.reason}") from exc

        code = payload.get("code")
        message = str(payload.get("message") or "")
        if code == 200:
            return payload
        if code == 20003:
            raise FieldDenied(_extract_field_names(message), message)
        if code in (20007, 20008, 20017):
            # 20007/20008 = 经纬度超范围（历史端点）；20017 = 区域未授权（预报端点）
            raise RegionDenied(f"经纬度/区域不可用（{code}）：{message}")
        if code == 20010:
            # 时间分辨率未授权（历史实测 15min：HTTP 403 / code=20010）
            raise ResolutionDenied(f"时间分辨率未授权（{code}）：{message}")
        if code == 20014:
            raise ApiNotEnabled(f"API 未启用（{code}）：{message}")
        if code == 10005:
            raise QuotaExhausted(f"订阅额度已用尽：{message}")
        if code in (10012, 10013):
            raise AuthError(f"鉴权失败（{code}）：{message}")
        if code == 20001:
            raise AuthError(f"订阅参数缺失（{code}）：{message}")
        if code in (20009, 10006):
            # 10006 = 数据时效不可达；沿用 FetchLimitExceeded，供上层按可取范围处理
            raise FetchLimitExceeded(f"API 错误 code={code}：{message}")
        if code in (500, 10001):
            raise TianjiError(f"服务异常（{code}）：{message}")
        raise TianjiError(f"API 错误 code={code}：{message}")

    # ---------- 一次取齐（按天） ----------

    def _fetch_days(self, location: str, days: int, t_res: str) -> Series:
        """取回从「起报 +1h」开始、共 `days*24` 小时的全部已授权要素。"""
        lon, lat = parse_location(location)
        days = max(1, min(int(days), self.settings.max_fetch_days))
        want_rows = days * 24 * (4 if t_res == "15min" else 1)

        wanted = [code for code in elements.ALL_FIELDS if code not in self.dynamic_denied]
        if not wanted:
            raise TianjiError("所有要素都在运行时黑名单里，无可用要素")

        merged: dict[str, dict] = {}
        units: dict[str, str] = {}
        time_init: str | None = None
        used: list[str] = []
        dropped: list[str] = []

        def fetch(attempt: list[str]) -> None:
            nonlocal time_init
            if not attempt:
                return
            params = {
                "fields": ",".join(attempt),
                "loc": f"{lon},{lat}",
                "fcst_days": days,
                "fcst_hours": 0,
                "t_res": t_res,
                "tz": self.settings.tz,
                "key": self.settings.api_key,
                "subscriptionId": self.settings.subscription_id,
            }
            self._spend()
            try:
                payload = self._request(params)
            except FieldDenied as exc:
                self._log_usage(f"{lon},{lat}", days, t_res, "denied_fields")
                removed = [name for name in exc.fields if name in attempt]
                rest = [name for name in attempt if name not in exc.fields]
                if not removed or not rest:
                    raise
                dropped.extend(removed)
                for name in removed:
                    self.dynamic_denied[name] = str(exc)
                self._save_denied()
                fetch(rest)
                return
            except TianjiError as exc:
                self._log_usage(f"{lon},{lat}", days, t_res, f"failed:{type(exc).__name__}")
                # 要素数量超限（20011）：二分重试，调用方无感
                if "20011" in str(exc) and len(attempt) > 1:
                    mid = len(attempt) // 2
                    fetch(attempt[:mid])
                    fetch(attempt[mid:])
                    return
                raise
            self._log_usage(f"{lon},{lat}", days, t_res, "ok")

            data = payload.get("data") or {}
            time_init = time_init or data.get("time_init")
            units.update(data.get("units") or {})
            for row in data.get("data") or []:
                stamp = row.get("time")
                if stamp is None:
                    continue
                merged.setdefault(stamp, {"time": stamp}).update(
                    {k: v for k, v in row.items() if k != "time"}
                )
            used.extend(attempt)

        fetch(wanted)

        rows = [merged[stamp] for stamp in sorted(merged)][:want_rows]
        return Series(
            rows=rows,
            units={k: units[k] for k in units if k in used},
            fields=used,
            time_init=time_init,
            calls=self.calls,
            dropped=dropped,
            dataset_rows=len(rows),
            fcst_days=days,
        )

    # ---------- 窗口取数 ----------

    def series_for_window(self, location: str, window: Window, t_res: str = "1h") -> Series:
        """按绝对窗口取数：多要余量 → 校验覆盖 → 裁到窗口内。"""
        lon, lat = parse_location(location)
        t_res = normalize_t_res(t_res)
        resolution = _RESOLUTION[t_res]
        key = (f"{lon:.4f},{lat:.4f}", t_res)

        now = self._now()
        init_est = expected_run_init(now, self.settings.run_lag_hours)
        needed_hours = int(math.ceil((window.end - init_est).total_seconds() / 3600)) + self.settings.pad_hours
        days = max(1, math.ceil(needed_hours / 24))
        days = min(days, self.settings.max_fetch_days)

        raw = None
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < CACHE_TTL_SECONDS:
            cached = copy.copy(hit[1])
            cached.cached = True
            cached.calls = self.calls
            if _covers(cached, window, resolution):
                raw = cached
            elif cached.fcst_days < self.settings.max_fetch_days:
                # 缓存不够长：按缓存天数往上加一天，而不是重复请求同样长度
                days = min(self.settings.max_fetch_days, max(days, cached.fcst_days + 1))
        if raw is None:
            disk = self._load_disk(key, init_est)
            if disk is not None:
                # 盘上条目有效：升格为内存缓存，本进程后续提问也走 L1
                disk.calls = self.calls
                self._cache[key] = (time.time(), disk)
                if _covers(disk, window, resolution):
                    raw = copy.copy(disk)
                    raw.cached = True
                elif disk.fcst_days < self.settings.max_fetch_days:
                    days = min(self.settings.max_fetch_days, max(days, disk.fcst_days + 1))
        if raw is None:
            raw = self._fetch_with_fallback(location, days, t_res)
            self._cache[key] = (time.time(), raw)
            self._save_disk(key, raw)

        raw = self._ensure_tail(location, raw, days, t_res, window, resolution)
        return self._trim(raw, window, resolution)

    def _fetch_with_fallback(self, location: str, days: int, t_res: str) -> Series:
        """订阅限制（20009/10006）时逐步降天数，尽量取到能取的长度。"""
        attempt = max(1, int(days))
        last_error: Exception | None = None
        while attempt >= 1:
            try:
                return self._fetch_days(location, attempt, t_res)
            except FetchLimitExceeded as exc:
                last_error = exc
                limit = _limit_days_from_error(str(exc))
                attempt = limit if (limit and limit < attempt) else attempt - 1
        if last_error:
            raise last_error
        raise TianjiError("取数失败：没有可用的天数")

    def _ensure_tail(
        self,
        location: str,
        raw: Series,
        days: int,
        t_res: str,
        window: Window,
        resolution: timedelta,
    ) -> Series:
        """尾部不够（发布延迟/估算偏乐观）时补取一次，最多加一天。"""
        if raw.cached:
            return raw
        if _covers(raw, window, resolution):
            return raw
        coverage = _coverage(raw, window, resolution)
        if coverage.missing_tail_hours <= 0:
            return raw
        if days >= self.settings.max_fetch_days or self.calls >= self.settings.max_calls:
            return raw
        base_days = raw.fcst_days or days
        bigger = self._fetch_with_fallback(location, min(base_days + 1, self.settings.max_fetch_days), t_res)
        bigger.retried = True
        lon, lat = parse_location(location)
        key = (f"{lon:.4f},{lat:.4f}", t_res)
        self._cache[key] = (time.time(), bigger)
        self._save_disk(key, bigger)
        return bigger

    def _trim(self, raw: Series, window: Window, resolution: timedelta) -> Series:
        rows = []
        for row in raw.rows:
            moment = _row_time(row)
            if moment is None:
                continue
            if window.start <= moment < window.end:
                rows.append(row)
        trimmed = copy.copy(raw)
        trimmed.rows = rows
        trimmed.coverage = _coverage(raw, window, resolution)
        return trimmed

    # ---------- 兼容接口 ----------

    def dataset(
        self,
        location: str,
        hours: int = 24,
        start_hour: int = 0,
        t_res: str = "1h",
    ) -> Series:
        """（兼容旧接口）从此刻起 `hours` 小时的完整要素集。"""
        return self.series_for_window(location, rolling_window(hours, self._now()), t_res)

    def query(
        self,
        location: str,
        fields: list[str],
        hours: int = 24,
        start_hour: int = 0,
        t_res: str = "1h",
    ) -> Series:
        """（兼容旧接口）按需投影：先按窗口取数，再裁列。"""
        series = self.series_for_window(location, rolling_window(hours, self._now()), t_res)
        return series.project(fields)

    def capability(self) -> dict:
        return {
            "authorized": elements.table(),
            "denied_known": elements.DENIED,
            "denied_runtime": self.dynamic_denied,
            "limits": {
                "max_fields_per_request": elements.MAX_FIELDS_PER_REQUEST,
                "max_calls_per_process": self.settings.max_calls,
                "calls_used": self.calls,
                "hours_max": MAX_HOURS,
                "max_fetch_days": self.settings.max_fetch_days,
                "t_res_allowed": list(T_RES_ALLOWED),
                "t_res_note": (
                    "15min 见于 API 文档但当前订阅未授权（上游 20010「时间分辨率未授权: 15min」），"
                    "请求路径（step_hours=0.25）仍保留、授权后可直接使用；"
                    "t_res_allowed 按订阅实际口径申报，当前仅 1h。"
                ),
                "cache_ttl_seconds": CACHE_TTL_SECONDS,
                "disk_cache": {
                    "enabled": self.settings.disk_cache,
                    "dir": str(self.cache_dir),
                    "validity": "锚定起报：05:00/17:00 翻页即失效（另设 24 小时硬上限），跨进程复用、不额外消耗额度",
                },
            },
            "run_anchor": {
                "run_hours_cst": [8, 20],
                "switch_at_cst": ["05:00", "17:00"],
                "assumed_lag_hours": self.settings.run_lag_hours,
                "pad_hours": self.settings.pad_hours,
                "now": iso(now_cst()),
                "expected_run_init": iso(expected_run_init(now_cst(), self.settings.run_lag_hours)),
                "note": (
                    "接口只返回最新一次起报，没有选择起报时次的参数；数据锚在 time_init+1h。"
                    "08 时起报约 17:00 可用、20 时起报约次日 05:00 可用（切换点 05:00 / 17:00）。"
                    "客户端按「预期起报 + 余量」取数，再用响应里的 time_init 校正覆盖情况。"
                ),
            },
            "strategy": (
                "一次请求取齐全部已授权要素并缓存；风电/光伏/理论出力/原始取数都从同一份"
                "缓存按需投影，同一坐标与窗口的后续提问不再产生请求；"
                "整段结果同时落盘，跨进程按起报翻页（05:00/17:00）失效复用。"
            ),
            "usage": self.usage_summary(),
            "endpoint": self.settings.masked(),
        }


def _covers(series: Series, window: Window, resolution: timedelta) -> bool:
    if not series.rows:
        return False
    first = _row_time(series.rows[0])
    last = _row_time(series.rows[-1])
    if first is None or last is None:
        return False
    return first <= window.start and last + resolution >= window.end


def _coverage(series: Series, window: Window, resolution: timedelta) -> Coverage:
    first = _row_time(series.rows[0]) if series.rows else None
    last = _row_time(series.rows[-1]) if series.rows else None
    head = tail = 0
    if first is not None and first > window.start:
        head = int(math.ceil((first - window.start).total_seconds() / 3600))
    if last is not None:
        data_end = last + resolution
        if data_end < window.end:
            tail = int(math.ceil((window.end - data_end).total_seconds() / 3600))
    else:
        tail = window.hours
        head = window.hours
    return Coverage(
        requested_from=iso(window.start),
        requested_to=iso(window.end),
        run_time_init=series.time_init,
        data_from=iso(first) if first else None,
        data_to=iso(last) if last else None,
        complete=(head == 0 and tail == 0),
        missing_head_hours=head,
        missing_tail_hours=tail,
        fcst_days=series.fcst_days,
        retried=series.retried,
    )


def _limit_days_from_error(message: str) -> int | None:
    match = re.search(r"最多查询\s*(\d+)\s*天", message)
    if match:
        return int(match.group(1))
    return None


def _extract_field_names(message: str) -> list[str]:
    """从 '... 未授权要素: a, b' 里抠出要素名。"""
    for marker in ("未授权要素:", "未授权要素：", "unauthorized element:"):
        if marker in message:
            tail = message.split(marker, 1)[1]
            return [part.strip() for part in tail.replace("，", ",").split(",") if part.strip()]
    return []
